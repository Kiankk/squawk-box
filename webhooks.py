# webhooks.py
"""
Outbound per-subscriber webhooks for card events.

For each card event the dispatcher checks every subscriber that has a webhook: plan and key entitlements first (a card the
subscriber is not entitled to is never sent, and legs they may not see are trimmed), then their own filters (minimum
confidence, categories, assets, watchlist). Matching events are delivered by one sequential worker per subscriber, so a slow
or dead endpoint delays only that subscriber and events arrive in order.

A delivery is an HTTPS POST of JSON with

    X-Squawk-Signature   v1=<hex HMAC-SHA256 of "<timestamp>.<body>" keyed with the subscriber's webhook secret>
    X-Squawk-Timestamp   unix seconds, fresh on every attempt (reject old ones to stop replays)
    X-Squawk-Event       card | card_update
    X-Squawk-Event-Id    the event sequence number (the same cursor as /api/v1/cards and SSE ids)
    X-Squawk-Delivery    unique per event and subscriber, identical across retries (use it to deduplicate)

Retries: network errors, HTTP 5xx, 408 and 429 are retried with exponential backoff (honouring Retry-After) up to
SQUAWK_WEBHOOK_MAX_ATTEMPTS; any other 4xx is final. Redirects are not followed. Every outcome is logged in
`webhook_deliveries` (never the payload or the secret).
"""

import asyncio
import json
import logging
import os
import time
import uuid
from collections import deque
from typing import Awaitable, Callable, Deque, Dict, Optional, Tuple

import subscribers as subs

logger = logging.getLogger("squawkbox.webhooks")

Sender = Callable[[str, Dict[str, str], bytes], Awaitable[Tuple[Optional[int], Optional[float], str]]]


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def allow_insecure_webhooks() -> bool:
    return os.getenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", "0").strip().lower() in ("1", "true", "yes", "on")


class PublicOnlyResolver:
    """
    aiohttp resolver for webhook hosts: resolves once, refuses the connection unless every address is publicly routable, and
    hands aiohttp only those validated IPs. aiohttp connects to the IP while keeping the URL's Host header and TLS server name,
    so there is no second resolution a hostile DNS server could answer differently. SQUAWK_WEBHOOK_ALLOW_INSECURE skips the check.
    """

    async def resolve(self, host: str, port: int = 0, family: int = 0):
        import socket
        loop = asyncio.get_running_loop()
        if allow_insecure_webhooks():
            infos = await loop.run_in_executor(None, socket.getaddrinfo, host, port or None, family, socket.SOCK_STREAM)
            pairs = [(i[0], i[4][0].split("%", 1)[0]) for i in infos]
        else:
            pairs = await loop.run_in_executor(None, subs.resolve_public, host, port, family)
        return [{"hostname": host, "host": ip, "port": port, "family": fam, "proto": 0, "flags": socket.AI_NUMERICHOST}
                for fam, ip in pairs]

    async def close(self) -> None:
        return None


class WebhookDispatcher:
    def __init__(self, store: subs.KeyStore, sender: Optional[Sender] = None,
                 sleep: Callable[[float], Awaitable] = asyncio.sleep, clock: Callable[[], float] = time.time,
                 max_attempts: Optional[int] = None, base_backoff: float = 1.0, max_backoff: float = 60.0,
                 queue_size: int = 200, timeout_sec: Optional[float] = None):
        self.store = store
        self._sleep = sleep
        self._clock = clock
        self.max_attempts = max(1, max_attempts if max_attempts is not None else _env_int("SQUAWK_WEBHOOK_MAX_ATTEMPTS", 5))
        self.base_backoff, self.max_backoff = base_backoff, max_backoff
        self.queue_size = queue_size
        self.timeout_sec = timeout_sec if timeout_sec is not None else float(_env_int("SQUAWK_WEBHOOK_TIMEOUT_SEC", 10))
        self._sender = sender or self._http_send
        self._queues: Dict[str, Deque[dict]] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._session = None
        self.closed = False
        self.unregister: Optional[Callable[[], None]] = None      # set by the owner: detaches on_card_event from the card service
        self.stats = {"queued": 0, "delivered": 0, "failed": 0, "retries": 0, "dropped_full": 0, "filtered": 0}

    # ─── producer ───

    async def on_card_event(self, event: dict) -> None:
        """Card listener. Never raises into the pipeline."""
        if self.closed:
            return
        try:
            for sub in await asyncio.to_thread(self.store.webhook_subscribers):
                view = sub.entitled(event["card"])
                if view is None or not subs.card_matches_filters(view, sub.filters):
                    self.stats["filtered"] += 1
                    continue
                self._enqueue(sub.key_id, {**event, "card": view, "delivery": uuid.uuid4().hex})
        except Exception as e:
            logger.warning(f"webhook dispatch failed: {e}")

    def _enqueue(self, key_id: str, item: dict) -> None:
        if self.closed:
            return                                        # shut down: never start a delivery task again
        q = self._queues.setdefault(key_id, deque())
        if len(q) >= self.queue_size:
            q.popleft()
            self.stats["dropped_full"] += 1
        q.append(item)
        self.stats["queued"] += 1
        task = self._tasks.get(key_id)
        if task is None or task.done():
            self._tasks[key_id] = asyncio.create_task(self._drain(key_id), name=f"webhook:{key_id}")

    async def _drain(self, key_id: str) -> None:
        q = self._queues[key_id]
        while q:
            item = q.popleft()
            sub = await asyncio.to_thread(self.store.get, key_id)
            if sub is None or not sub.active or not sub.webhook_url or not sub.webhook_secret:
                q.clear()
                return
            await self._deliver(sub, item)

    async def wait_idle(self) -> None:
        """Wait until every queued delivery has finished (tests and shutdown)."""
        while True:
            tasks = [t for t in self._tasks.values() if not t.done()]
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        # Stop the producers first, so nothing can queue a new task while the old ones are being cancelled.
        self.closed = True
        if self.unregister is not None:
            try:
                self.unregister()
            except Exception as e:
                logger.debug(f"webhook listener was not registered: {e}")
        for t in list(self._tasks.values()):
            t.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._queues.clear()
        if self._session is not None:
            await self._session.close()

    # ─── delivery ───

    def _body(self, item: dict) -> bytes:
        return json.dumps({"id": item["seq"], "type": item["type"], "ts_ms": item["ts_ms"], "card": item["card"]},
                          separators=(",", ":")).encode()

    async def _deliver(self, sub: subs.Subscriber, item: dict) -> bool:
        body = self._body(item)
        status: Optional[int] = None
        error = ""
        for attempt in range(1, self.max_attempts + 1):
            ts = int(self._clock())
            headers = {
                "Content-Type": "application/json", "User-Agent": "squawkbox-webhook/1",
                "X-Squawk-Signature": subs.sign_payload(sub.webhook_secret, ts, body), "X-Squawk-Timestamp": str(ts),
                "X-Squawk-Event": item["type"], "X-Squawk-Event-Id": str(item["seq"]), "X-Squawk-Delivery": item["delivery"],
            }
            retry_after = None
            try:
                status, retry_after, error = await self._sender(sub.webhook_url, headers, body)
            except Exception as e:
                status, error = None, f"{type(e).__name__}: {e}"
            if status is not None and 200 <= status < 300:
                self.stats["delivered"] += 1
                await asyncio.to_thread(self.store.log_delivery, sub.key_id, item["seq"], attempt, True, status)
                return True
            retryable = status is None or status >= 500 or status in (408, 429)
            if not retryable or attempt == self.max_attempts:
                break
            self.stats["retries"] += 1
            delay = min(self.max_backoff, self.base_backoff * (2 ** (attempt - 1)))
            await self._sleep(max(delay, min(retry_after or 0.0, self.max_backoff)))
        self.stats["failed"] += 1
        await asyncio.to_thread(self.store.log_delivery, sub.key_id, item["seq"], attempt, False, status,
                                error or (f"HTTP {status}" if status else "no response"))
        logger.warning(f"webhook delivery to {sub.key_id} failed for event {item['seq']} ({error or status})")
        return False

    def _new_session(self):
        import aiohttp
        # use_dns_cache off: every connection resolves through PublicOnlyResolver, which validates and pins the addresses.
        connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver(), use_dns_cache=False)
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_sec), connector=connector)

    async def _http_send(self, url: str, headers: Dict[str, str], body: bytes):
        """
        (status, retry_after_sec, error). The URL is re-validated now (registration may predate a policy change) and the
        connection goes to an address that was resolved once and checked: see PublicOnlyResolver. Redirects are never followed.
        """
        try:
            subs.validate_webhook_url(url, allow_insecure_webhooks())
        except ValueError as e:
            return None, None, f"webhook URL refused: {e}"
        if self._session is None or self._session.closed:
            self._session = self._new_session()
        try:
            async with self._session.post(url, data=body, headers=headers, allow_redirects=False) as resp:
                retry_after = None
                try:
                    retry_after = float(resp.headers.get("Retry-After", ""))
                except ValueError:
                    pass
                return resp.status, retry_after, ""
        except Exception as e:
            if isinstance(getattr(e, "os_error", e), subs.NonPublicAddress):
                return None, None, "host does not resolve to a public address"
            return None, None, f"{type(e).__name__}"
