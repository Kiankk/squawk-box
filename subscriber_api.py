# subscriber_api.py
"""
The paid, key-authenticated API under /api/v1 (see docs/SUBSCRIBER_API.md):

    GET    /api/v1/me         who am I: plan, entitlements, rate limit, webhook
    GET    /api/v1/cards      polling with a `since` cursor (the card event sequence number)
    GET    /api/v1/stream     Server-Sent Events, replay from Last-Event-ID, then live
    GET/PUT/DELETE /api/v1/webhook   the subscriber's own webhook URL and filters
    GET/PUT /api/v1/watchlist        the subscriber's watchlist terms (tickers, companies, themes)

Authentication is `Authorization: Bearer <key>` or `X-API-Key: <key>`. Every KeyStore call from async code goes through
`asyncio.to_thread`: the store uses blocking sqlite3 on the same file as the aiosqlite connection, and a blocking write on the event
loop thread can deadlock against an aiosqlite transaction that is waiting for a loop turn to commit. These routes never use the dashboard's
SQUAWK_API_KEY / CSRF logic: the dashboard endpoints are untouched, and a browser never attaches these headers on its own,
so the key-authenticated writes here are not CSRF-able either.
"""

import asyncio
import json
import logging
import math
import time
from collections import OrderedDict, deque
from typing import Awaitable, Callable, Deque, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

import subscribers as subs

logger = logging.getLogger("squawkbox.api")

router = APIRouter(prefix="/api/v1")

SCAN_BATCH = 200
SCAN_BATCHES = 10
TAIL_SCAN = 500
OVERFLOW = {"overflow": True}


def _env_float(name: str, default: float) -> float:
    import os
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


class CardHub:
    """In-process fan-out of card events to SSE streams. A stream that cannot keep up is closed and replays on reconnect."""

    def __init__(self, queue_size: int = 500):
        self.queue_size = queue_size
        self._queues: set = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
        self._queues.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._queues.discard(q)

    @property
    def size(self) -> int:
        return len(self._queues)

    async def on_card_event(self, event: dict) -> None:
        for q in list(self._queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(OVERFLOW)


class FailureLimiter:
    """Bad-key attempts per client address per minute; stops key guessing without penalising valid clients."""

    def __init__(self, max_failures: int = 20, window_sec: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.max_failures, self.window, self._clock = max_failures, window_sec, clock
        self._hits: "OrderedDict[str, Deque[float]]" = OrderedDict()     # least recently used first
        self.max_addresses = 5000

    def blocked(self, ip: str) -> bool:
        q = self._hits.get(ip)
        if not q:
            return False
        cutoff = self._clock() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return len(q) >= self.max_failures

    def record(self, ip: str) -> None:
        self._hits.setdefault(ip, deque()).append(self._clock())
        self._hits.move_to_end(ip)
        while len(self._hits) > self.max_addresses:
            self._hits.popitem(last=False)             # evict the least recently seen address, never the whole table


class ApiState:
    def __init__(self):
        self._store: Optional[subs.KeyStore] = None
        self.limits = subs.RateLimits()
        self.failures = FailureLimiter()
        self.hub = CardHub()
        self.streams: Dict[str, int] = {}
        self.db_getter: Optional[Callable[[], Awaitable]] = None
        self.webhooks = None
        self.on_watchlist_change: Optional[Callable[[], Awaitable]] = None     # called after a subscriber changes their watchlist filter

    @property
    def store(self) -> subs.KeyStore:
        if self._store is None:
            import trading_config as cfg
            self._store = subs.KeyStore(cfg.DB_PATH)
        return self._store

    async def ensure_store(self) -> subs.KeyStore:
        """Open the key store in a worker thread (connect + schema) so the first request does not block the loop."""
        if self._store is None:
            import trading_config as cfg
            self._store = await asyncio.to_thread(subs.KeyStore, cfg.DB_PATH)
        return self._store

    @store.setter
    def store(self, value: Optional[subs.KeyStore]) -> None:
        self._store = value

    async def db(self):
        if self.db_getter is None:
            from database import get_db
            return await get_db()
        return await self.db_getter()


state = ApiState()


# ═══════════════════════════════════════════════════════════════
#  Authentication
# ═══════════════════════════════════════════════════════════════

def extract_key(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return (request.headers.get("x-api-key") or "").strip() or None


async def authed(request: Request, response: Response) -> subs.Subscriber:
    ip = request.client.host if request.client else "?"
    sub = await asyncio.to_thread(state.store.authenticate, extract_key(request))
    if sub is None:
        # Only requests carrying an invalid or unknown key are throttled: a valid key is never locked out by someone else's
        # bad attempts from the same address (shared NAT, a proxy).
        if state.failures.blocked(ip):
            raise HTTPException(status_code=429, detail="Too many failed authentication attempts", headers={"Retry-After": "60"})
        state.failures.record(ip)
        raise HTTPException(status_code=401, detail="Invalid, revoked or missing API key",
                            headers={"WWW-Authenticate": "Bearer"})
    allowed, remaining, retry_after = state.limits.take(sub)
    limit_headers = {"X-RateLimit-Limit": str(sub.rate_per_min), "X-RateLimit-Remaining": str(remaining)}
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded",
                            headers={**limit_headers, "Retry-After": str(max(1, math.ceil(retry_after)))})
    for k, v in limit_headers.items():
        response.headers[k] = v
    request.state.subscriber = sub
    return sub


def _query_filters(min_confidence: float, categories: Optional[str], assets: Optional[str], watchlist: Optional[str]) -> dict:
    try:
        return subs.clean_filters({"min_confidence": min_confidence or None, "categories": categories, "assets": assets,
                                   "watchlist": watchlist})
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def visible(sub: subs.Subscriber, event: dict, qfilters: dict) -> Optional[dict]:
    """The event as `sub` may see it with the caller's own query filters applied, or None."""
    view = sub.entitled(event["card"])
    if view is None or not subs.card_matches_filters(view, qfilters):
        return None
    return {"seq": event["seq"], "type": event["type"], "ts_ms": event["ts_ms"], "card": view}


# ═══════════════════════════════════════════════════════════════
#  Endpoints
# ═══════════════════════════════════════════════════════════════

@router.get("/me")
async def me(sub: subs.Subscriber = Depends(authed)):
    return {**sub.public(), "webhooks_allowed": sub.webhooks_allowed}


@router.get("/cards")
async def cards(since: Optional[str] = None, limit: int = 100, min_confidence: float = 0.0,
                categories: Optional[str] = None, assets: Optional[str] = None, watchlist: Optional[str] = None,
                sub: subs.Subscriber = Depends(authed)):
    """
    Card events oldest first. `since=<seq>` returns events after that cursor; keep the returned `cursor` and pass it next
    time. `since=latest` returns no events and the current cursor. Without `since` you get the most recent events (the last
    500 are scanned). Events are `card` (new) and `card_update` (conflicts, invalidation) and carry the card as the
    subscriber may see it. `has_more` means call again with the new cursor.
    """
    qf = _query_filters(min_confidence, categories, assets, watchlist)
    limit = max(1, min(200, limit))
    db = await state.db()
    max_seq = await db.max_card_seq()
    if since == "latest":
        return {"cursor": max_seq, "events": [], "has_more": False}
    tail = since is None
    try:
        cursor = max(0, max_seq - TAIL_SCAN) if tail else int(since)
    except ValueError:
        raise HTTPException(status_code=422, detail="since must be an integer cursor or 'latest'")
    if cursor < 0:
        raise HTTPException(status_code=422, detail="since must not be negative")
    out: List[dict] = []
    full = False
    for _ in range(SCAN_BATCHES):
        batch = await db.get_card_events(cursor, SCAN_BATCH)
        if not batch:
            break
        for ev in batch:
            cursor = ev["seq"]                       # the cursor advances past events this key may not see
            v = visible(sub, ev, qf)
            if v is not None:
                out.append(v)
            if not tail and len(out) >= limit:
                full = True
                break
        if full or len(batch) < SCAN_BATCH:
            break
    if tail:
        out = out[-limit:]
    return {"cursor": cursor, "events": out, "has_more": cursor < max_seq}


def sse_frame(event: dict) -> str:
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n"


class StreamSlot:
    """One counted concurrent stream. Reserved synchronously in the handler, released exactly once (generator end or cleanup)."""

    def __init__(self, key_id: str):
        self.key_id = key_id
        self._released = False
        state.streams[key_id] = state.streams.get(key_id, 0) + 1

    def release(self) -> None:
        if not self._released:
            self._released = True
            state.streams[self.key_id] = max(0, state.streams.get(self.key_id, 1) - 1)


async def stream_events(sub: subs.Subscriber, hub: CardHub, db, last_id: int, qfilters: dict,
                        keepalive_sec: float, replay_max: int,
                        still_valid: Callable[[], Awaitable[bool]], is_disconnected: Callable[[], Awaitable[bool]],
                        slot: Optional[StreamSlot] = None):
    """Async generator of SSE text: replay events after `last_id`, then live ones, with keepalive comments."""
    queue = hub.subscribe()                          # subscribe first: nothing can fall between replay and live
    slot = slot or StreamSlot(sub.key_id)
    try:
        yield "retry: 3000\n\n"
        last_sent = last_id
        max_seq = await db.max_card_seq()
        if max_seq - last_id > replay_max:
            skipped_to = max_seq - replay_max
            yield f"event: gap\ndata: {json.dumps({'from': last_id, 'to': skipped_to})}\n\n"
            last_sent = skipped_to
        while True:
            batch = await db.get_card_events(last_sent, SCAN_BATCH)
            if not batch:
                break
            for ev in batch:
                last_sent = ev["seq"]
                v = visible(sub, ev, qfilters)
                if v is not None:
                    yield sse_frame(v)
        while True:
            try:
                ev = await asyncio.wait_for(queue.get(), keepalive_sec)
            except asyncio.TimeoutError:
                if not await still_valid() or await is_disconnected():
                    return
                yield ": ping\n\n"
                continue
            if ev is OVERFLOW:
                yield "event: overflow\ndata: {}\n\n"      # too slow: reconnect with Last-Event-ID to replay
                return
            if ev["seq"] > last_sent + 1:
                # A gap: the events in between are not in this queue (they arrived out of order or were dropped). Read them
                # from the database, in order, instead of skipping them.
                while last_sent < ev["seq"]:
                    missed = [m for m in await db.get_card_events(last_sent, SCAN_BATCH) if m["seq"] <= ev["seq"]]
                    if not missed:
                        break
                    for m in missed:
                        last_sent = m["seq"]
                        mv = visible(sub, m, qfilters)
                        if mv is not None:
                            yield sse_frame(mv)
            if ev["seq"] <= last_sent:
                continue
            last_sent = ev["seq"]
            v = visible(sub, ev, qfilters)
            if v is not None:
                yield sse_frame(v)
            if not await still_valid():
                return
    finally:
        hub.unsubscribe(queue)
        slot.release()


async def _key_still_active(key_id: str) -> bool:
    s = await asyncio.to_thread(state.store.get, key_id)
    return s is not None and s.active


@router.get("/stream")
async def stream(request: Request, last_event_id: Optional[str] = None, min_confidence: float = 0.0,
                 categories: Optional[str] = None, assets: Optional[str] = None, watchlist: Optional[str] = None,
                 sub: subs.Subscriber = Depends(authed)):
    """
    Server-Sent Events. Send `Last-Event-ID` (EventSource does this on reconnect) or `?last_event_id=` to replay what you
    missed, then receive `card` and `card_update` events live. Each event's `id` is the cursor `/api/v1/cards` uses.
    `: ping` comments arrive every SQUAWK_SSE_KEEPALIVE_SEC. A `gap` event means more than SQUAWK_SSE_REPLAY_MAX events
    were missed and the oldest were skipped; `overflow` means this client was too slow and should reconnect.
    """
    qf = _query_filters(min_confidence, categories, assets, watchlist)
    raw = request.headers.get("last-event-id") or last_event_id
    try:
        last_id = int(raw) if raw not in (None, "") else None
    except ValueError:
        raise HTTPException(status_code=422, detail="Last-Event-ID must be an integer")
    if state.streams.get(sub.key_id, 0) >= sub.max_streams:
        raise HTTPException(status_code=429, detail=f"This plan allows {sub.max_streams} concurrent stream(s)",
                            headers={"Retry-After": "5"})
    slot = StreamSlot(sub.key_id)                    # reserved with no await since the check above: concurrent calls cannot slip past
    try:
        db = await state.db()
        if last_id is None:
            last_id = await db.max_card_seq()        # a fresh connection starts from now
        gen = stream_events(
            sub, state.hub, db, last_id, qf, _env_float("SQUAWK_SSE_KEEPALIVE_SEC", 15.0),
            int(_env_float("SQUAWK_SSE_REPLAY_MAX", 1000)),
            lambda: _key_still_active(sub.key_id), request.is_disconnected, slot)
    except BaseException:
        slot.release()
        raise
    return StreamingResponse(gen, media_type="text/event-stream", background=BackgroundTask(slot.release),
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


@router.get("/webhook")
async def get_webhook(sub: subs.Subscriber = Depends(authed)):
    return {"url": sub.webhook_url or None, "filters": sub.filters, "webhooks_allowed": sub.webhooks_allowed,
            "recent_deliveries": await asyncio.to_thread(state.store.deliveries, sub.key_id, 10)}


@router.put("/webhook")
async def put_webhook(request: Request, sub: subs.Subscriber = Depends(authed)):
    """
    Set the webhook: {"url": "https://...", "min_confidence": 0.7, "categories": [...], "assets": [...], "watchlist": [...],
    "rotate_secret": false}. Filters you leave out are kept (the watchlist included); send an empty value to clear one. The
    signing secret is returned once, when it is generated.
    """
    if not sub.webhooks_allowed:
        raise HTTPException(status_code=403, detail="Your plan does not include webhooks")
    raw = await request.body()
    if len(raw) > 32_768:
        raise HTTPException(status_code=413, detail="Body too large")
    try:
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        from webhooks import allow_insecure_webhooks
        url = subs.validate_webhook_url(str(body.get("url", "")), allow_insecure_webhooks())
        filters = subs.clean_filters(body)
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=422, detail=str(e) or "invalid body")
    # Merge, do not replace: a filter the request does not mention (the watchlist, above all) is kept; one it mentions
    # with an empty value ("categories": []) is cleared.
    sent = {k for k in ("min_confidence", "categories", "assets", "watchlist") if k in body}
    filters = {**{k: v for k, v in sub.filters.items() if k not in sent}, **filters}
    secret = await asyncio.to_thread(state.store.set_webhook, sub.key_id, url, filters,
                                     rotate_secret=bool(body.get("rotate_secret")))
    if "watchlist" in sent and state.on_watchlist_change is not None:
        await state.on_watchlist_change()
    out = {"url": url, "filters": filters}
    if secret:
        out["secret"] = secret
        out["secret_note"] = "Shown once. Verify X-Squawk-Signature = v1=HMAC_SHA256(secret, timestamp + '.' + body)."
    return JSONResponse(out)


@router.delete("/webhook")
async def delete_webhook(sub: subs.Subscriber = Depends(authed)):
    await asyncio.to_thread(state.store.clear_webhook, sub.key_id)
    return {"url": None}


@router.get("/watchlist")
async def get_watchlist(sub: subs.Subscriber = Depends(authed)):
    return {"terms": sub.filters.get("watchlist", [])}


@router.put("/watchlist")
async def put_watchlist(request: Request, sub: subs.Subscriber = Depends(authed)):
    """
    Replace your watchlist: {"terms": ["AAPL", "$NVDA", "Federal Reserve", "AI chips"]}, at most 100 terms. A term matches a
    ticker leg or appears as whole words in a card's headline or thesis. The terms are a filter on what is delivered to you
    (cards, stream, webhook): they do not change what the server watches, prioritises or analyses for anyone, yours included.
    """
    raw = await request.body()
    if len(raw) > 65_536:
        raise HTTPException(status_code=413, detail="Body too large")
    try:
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict) or not isinstance(body.get("terms", []), list):
            raise ValueError('body must be {"terms": [...]}')
        terms = subs.clean_filters({"watchlist": body.get("terms")}).get("watchlist", [])
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=422, detail=str(e) or "invalid body")
    filters = {k: v for k, v in sub.filters.items() if k != "watchlist"}
    if terms:
        filters["watchlist"] = terms
    await asyncio.to_thread(state.store.set_filters, sub.key_id, filters)
    if state.on_watchlist_change is not None:
        await state.on_watchlist_change()
    return {"terms": terms}
