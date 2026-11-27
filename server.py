# server.py
"""
Financial Squawk Box — FastAPI Backend
Real-time financial news aggregation, AI filtering, TTS audio squawk,
and LLM-powered automated trading engine.
"""

import asyncio
import contextlib
import json
import os
import logging
import secrets
import time
from datetime import datetime
from collections import deque
from typing import List, Optional, Set
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from starlette.requests import HTTPConnection
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from dotenv import load_dotenv

from ingestion import (
    Headline, headline_queue, trading_queue, confirmation_queue,
    rss_ingester, sources_snapshot,
)
import econ_calendar
import latency
import briefing
import filings
import signal_card
import subscriber_api
import track_record
import watchlist as watchlist_mod
import polling
import surprise
from filters import analyze_headline_ex
from tts_engine import synthesize_headline
from llm_engine import get_llm_engine
from signal_manager import get_signal_manager
from executor import create_executor, execution_loop, price_monitor_loop
from database import get_db
from card_service import CardService
import trading_config as cfg

load_dotenv()

# ═══════════════════════════════════════════════════════════════
#  Logging
# ═══════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s │ %(name)-24s │ %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger("squawkbox")

# ═══════════════════════════════════════════════════════════════
#  FastAPI App
# ═══════════════════════════════════════════════════════════════

VERSION = "2.2.0"

# Background tasks started by the lifespan handler (cancelled on shutdown)
_tasks: List[asyncio.Task] = []
_started_monotonic: Optional[float] = None


def _spawn(coro, name: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=name)
    _tasks.append(task)
    return task


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start every engine on boot; cancel background tasks and close resources on shutdown."""
    await _startup()
    try:
        yield
    finally:
        await _shutdown()


def _reads_require_auth() -> bool:
    """Dashboard read routes and /ws need the key when SQUAWK_API_KEY is set or SQUAWK_REQUIRE_AUTH_READS is on."""
    if os.getenv("SQUAWK_API_KEY", "").strip():
        return True
    return os.getenv("SQUAWK_REQUIRE_AUTH_READS", "").strip().lower() in ("1", "true", "yes", "on")


def _read_key_valid(provided: Optional[str], host: str = "") -> bool:
    configured = os.getenv("SQUAWK_API_KEY", "").strip()
    if configured:
        return bool(provided) and secrets.compare_digest(provided, configured)
    return host in LOCAL_HOSTS        # SQUAWK_REQUIRE_AUTH_READS without a key: localhost only


_OPEN_API_PATHS = ("/api/health",)


async def require_read_access(conn: HTTPConnection):
    """
    Global guard for the dashboard's GET /api/* routes (the paid card feed, briefing, track record, ...).
    /api/v1 has its own per-subscriber keys, /api/health stays open for probes, and the websocket authenticates itself.
    """
    if conn.scope.get("type") != "http" or conn.scope.get("method") not in ("GET", "HEAD"):
        return
    path = conn.url.path
    if not path.startswith("/api/") or path.startswith("/api/v1/") or path in _OPEN_API_PATHS:
        return
    if not _reads_require_auth():
        return
    host = conn.client.host if conn.client else ""
    if not _read_key_valid(conn.headers.get("x-api-key"), host):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


app = FastAPI(title="Squawk Box", version=VERSION, lifespan=lifespan, dependencies=[Depends(require_read_access)])


# ─── CORS: locked to configured origins (default: the local dashboard) ───
def _cors_origins() -> List[str]:
    raw = os.getenv("SQUAWK_CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    return [o.strip() for o in raw.split(",") if o.strip()]


if os.getenv("SQUAWK_SUBSCRIBER_API", "1").strip().lower() not in ("0", "false", "no", "off"):
    app.include_router(subscriber_api.router)        # /api/v1: key-authenticated, independent of the dashboard auth

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_methods=["GET", "POST"],
    allow_headers=["X-API-Key", "Content-Type", "X-Requested-With"],
)


# ─── Auth for mutating endpoints ────────────────────────────────
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "squawkbox"


def _origin_allowed(origin: str) -> bool:
    """An Origin/Referer is acceptable if it is a configured CORS origin or any localhost origin."""
    if not origin:
        return True
    origin = origin.strip()
    if origin in _cors_origins():
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and (parsed.hostname or "") in LOCAL_HOSTS


async def require_write_access(request: Request, x_api_key: Optional[str] = Header(default=None)):
    """
    Guard for endpoints that change trading state.
    SQUAWK_API_KEY set   -> request must carry a matching X-API-Key header (a custom header that a
                            cross-site HTML form cannot send).
    SQUAWK_API_KEY unset -> request must come from localhost AND carry `X-Requested-With: squawkbox`
                            (also unsendable by cross-site forms) AND, if the browser sent an Origin or
                            Referer, it must be an allowlisted/localhost origin. The client IP alone is not
                            enough: a malicious page open in the local browser also connects from localhost.
    """
    configured = os.getenv("SQUAWK_API_KEY", "").strip()
    if configured:
        if not x_api_key or not secrets.compare_digest(x_api_key, configured):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")
        return
    host = request.client.host if request.client else ""
    if host not in LOCAL_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="Set SQUAWK_API_KEY to use this endpoint from a non-local address",
        )
    for name in ("origin", "referer"):
        value = request.headers.get(name)
        if value and not _origin_allowed(value):
            raise HTTPException(status_code=403, detail=f"Cross-origin request refused ({name})")
    if request.headers.get(CSRF_HEADER, "").strip().lower() != CSRF_VALUE and not x_api_key:
        raise HTTPException(status_code=403, detail=f"Missing {CSRF_HEADER}: {CSRF_VALUE} header")

# ─── State ──────────────────────────────────────────────────────
recent_headlines: deque = deque(maxlen=200)
connected_clients: Set[WebSocket] = set()
stats = {
    "total": 0,
    "by_source": {},
    "by_category": {},
    "boot_time": None
}

card_service = CardService(lambda: get_db())     # resolved at call time so tests can monkeypatch get_db
track_recorder = track_record.TrackRecorder(lambda: get_db(), track_record.HttpBarProvider())
_card_fast: dict = {}        # headline id -> fast-path card task (the slow path waits for it)
_card_fast_started: dict = {}    # headline id -> monotonic start, for the TTL sweep
CARD_FAST_TTL_SEC = 120.0


def _register_card_fast(headline_id: str, task: asyncio.Task) -> None:
    """
    Track a fast-path card task for the slow path to await. The entry removes itself when the task finishes (a headline the slow
    path never sees would otherwise leak it), and entries older than CARD_FAST_TTL_SEC are swept as a backstop.
    """
    now = time.monotonic()
    for hid in [h for h, t0 in _card_fast_started.items() if now - t0 > CARD_FAST_TTL_SEC]:
        _card_fast.pop(hid, None)
        _card_fast_started.pop(hid, None)
    _card_fast[headline_id] = task
    _card_fast_started[headline_id] = now

    def _forget(t: asyncio.Task, hid: str = headline_id) -> None:
        if _card_fast.get(hid) is t:
            _card_fast.pop(hid, None)
            _card_fast_started.pop(hid, None)
    task.add_done_callback(_forget)

# Trading engine globals (initialized at startup)
_executor = None
_signal_manager = None

# ─── Static Files ──────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
AUDIO_DIR = os.path.join(STATIC_DIR, "audio")
os.makedirs(AUDIO_DIR, exist_ok=True)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ═══════════════════════════════════════════════════════════════
#  HTTP Routes — Original
# ═══════════════════════════════════════════════════════════════

@app.get("/")
async def index():
    """Serve the main dashboard."""
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/headlines")
async def get_headlines():
    """Return recent headlines buffer."""
    return JSONResponse(list(recent_headlines))


@app.get("/api/stats")
async def get_stats():
    """Return pipeline statistics."""
    return JSONResponse(stats)


@app.get("/api/sources")
async def get_sources():
    """Return the source registry with per-source health."""
    return JSONResponse(sources_snapshot())


@app.get("/api/latency")
async def get_latency(window_min: float = 1440.0):
    """
    Detection and pipeline latency: overall and per source (median / p90 detect lag, first-to-report
    rate). `window_min` (1-10080) selects the look-back window; the default is 24 hours.
    """
    window_min = max(1.0, min(10080.0, window_min))
    return JSONResponse(latency.tracker.stats(window_sec=window_min * 60.0))


@app.get("/api/calendar")
async def get_calendar_events(hours: float = 72.0, impact: Optional[str] = None, currencies: Optional[str] = None):
    """
    Upcoming economic releases from the free weekly calendar, plus fetch status and the burst-polling
    schedule. `impact` is high|medium|low (default SQUAWK_CALENDAR_MIN_IMPACT), `currencies` a comma list
    (default SQUAWK_CALENDAR_CURRENCIES), `hours` the look-ahead (1-168).
    """
    if impact is not None and impact.strip().lower() not in econ_calendar.IMPACT_RANK:
        raise HTTPException(status_code=422, detail="impact must be one of: high, medium, low")
    ccys = tuple(c.strip().upper() for c in currencies.split(",") if c.strip()) if currencies else None
    return JSONResponse(econ_calendar.get_calendar().snapshot(
        hours=max(1.0, min(168.0, hours)), min_impact=impact, currencies=ccys))


@app.get("/api/releases")
async def get_releases(limit: int = 50):
    """Recent DATA_RELEASE signals (surprise engine), newest first."""
    db = await get_db()
    return JSONResponse(await db.get_recent_releases(max(1, min(500, limit))))


@app.get("/api/cards")
async def get_cards(limit: int = 100, status: Optional[str] = None, category: Optional[str] = None,
                    asset: Optional[str] = None, min_confidence: float = 0.0, since_ms: Optional[float] = None):
    """
    Fundamental signal cards, newest first (latest state: conflicts and invalidations included). Filters:
    `status` active|invalidated, `category` (a filter category or DATA_RELEASE), `asset` (e.g. DXY, TICKER:AAPL),
    `min_confidence`, `since_ms` (epoch ms).
    """
    if status is not None and status not in ("active", "invalidated"):
        raise HTTPException(status_code=422, detail="status must be active or invalidated")
    limit = max(1, min(500, limit))
    db = await get_db()
    rows = await db.get_cards(limit=500 if (status or category or asset or min_confidence) else limit, since_ms=since_ms)
    want_asset = signal_card.canon_asset(asset) if asset else None
    if asset and want_asset is None:
        raise HTTPException(status_code=422, detail="unknown asset")
    out = []
    for c in rows:
        if status and c.get("status") != status:
            continue
        if category and c.get("category") != category.upper():
            continue
        if want_asset and not any(a["asset"] == want_asset for a in c.get("assets", [])):
            continue
        if c.get("confidence", 0) < min_confidence:
            continue
        out.append(c)
    return JSONResponse(out[:limit])


@app.get("/api/track-record")
async def get_track_record(include_invalidated: bool = True, since_ms: Optional[float] = None):
    """
    How the cards did: hit rate, mean and median directional return at +1/+5/+15/+60 min, overall and by category, source,
    confidence bucket, asset and origin, every figure with its sample size and an "insufficient data (<30)" flag. Unpriced
    assets are excluded and counted under `coverage`. See track_record.py for the method.
    """
    return JSONResponse(await track_recorder.report(include_invalidated=include_invalidated, since_ms=since_ms))


@app.get("/api/briefing")
async def get_briefing(format: str = "md", hours: Optional[float] = None, top: Optional[int] = None):
    """The pre-market briefing on demand: `format` md (default), html or json. See briefing.py."""
    if format not in ("md", "html", "json"):
        raise HTTPException(status_code=422, detail="format must be md, html or json")
    try:
        bcfg = briefing.BriefingConfig.from_env()
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))
    db = await get_db()
    data = await briefing.build(db, bcfg, calendar=econ_calendar.get_calendar(), top=None if top is None else max(1, min(50, top)),
                                lookback_hours=None if hours is None else max(1.0, min(72.0, hours)))
    if format == "json":
        return JSONResponse(data)
    if format == "html":
        from fastapi.responses import HTMLResponse
        return HTMLResponse(briefing.render_html(data))
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(briefing.render_markdown(data), media_type="text/markdown; charset=utf-8")


@app.get("/api/watchlist")
async def get_watchlist():
    """The operator watchlist (tickers, companies, themes). Subscriber terms are per-key delivery filters and not part of it."""
    return JSONResponse({**watchlist_mod.current.to_dict(), "file": watchlist_mod.default_path()})


_watchlist_lock = asyncio.Lock()
_watchlist_applied: Optional[tuple] = None          # (body, id of the Watchlist it produced): debounces identical repeats


@app.put("/api/watchlist", dependencies=[Depends(require_write_access)])
async def put_watchlist(request: Request):
    """Replace the watchlist: {"tickers": [...], "companies": [{"name", "ticker", "aliases"}], "themes": [{"name", "keywords"}]}."""
    global _watchlist_applied
    raw = await request.body()
    if len(raw) > 262_144:
        raise HTTPException(status_code=413, detail="Body too large")
    async with _watchlist_lock:                      # one rebuild at a time
        current = watchlist_mod.current
        if _watchlist_applied == (raw, id(current)):
            return JSONResponse({**current.to_dict(), "file": watchlist_mod.default_path()})     # same body again: nothing to recompile
        try:
            # Building compiles every matcher regex (up to 500 entries): not on the event loop.
            wl = await asyncio.to_thread(lambda: watchlist_mod.Watchlist.from_dict(json.loads(raw or b"{}")))
        except (ValueError, TypeError, KeyError) as e:
            raise HTTPException(status_code=422, detail=str(e) or "invalid watchlist")
        path = await asyncio.to_thread(wl.save)
        watchlist_mod.set_current(wl)
        _watchlist_applied = (raw, id(wl))
    return JSONResponse({**wl.to_dict(), "file": path})


@app.get("/api/filings/status")
async def filings_status():
    """SEC 8-K intelligence: whether it is on and how the CIK -> ticker map is doing."""
    tm = filings.get_ticker_map()
    return JSONResponse({"enabled": filings.filings_enabled(), "ticker_map": {
        "companies": len(tm), "source": tm.source, "loaded_at": tm.loaded_at, "last_error": tm.last_error,
        "cache": tm.cache_path}})


@app.get("/api/health")
async def health():
    """Liveness / readiness: uptime, ingesters, Ollama, database and executor state."""
    snapshot = sources_snapshot()
    enabled = [x for x in snapshot if x.get("enabled")]
    statuses = [x["health"]["status"] for x in enabled if x.get("health")]
    ingesters = {
        "sources_enabled": len(enabled),
        "sources_ok": statuses.count("ok"),
        "sources_degraded": statuses.count("degraded"),
        "sources_down": statuses.count("down"),
        "sources_pending": statuses.count("pending"),
        "telegram": any(x["id"] == "telegram" for x in snapshot),
        "tasks_running": sum(1 for t in _tasks if not t.done()),
    }

    ollama_ok = False
    llm_info = {"provider": cfg.LLM_PROVIDER, "base_url": cfg.OLLAMA_BASE_URL, "model": cfg.OLLAMA_MODEL}
    try:
        llm = await get_llm_engine()
        await llm.check_health()
        ollama_ok = llm.is_healthy
        if hasattr(llm, "provider"):
            llm_info = llm.provider.describe()
    except Exception as e:
        logger.debug(f"Health: LLM check failed: {e}")

    db_ok = False
    try:
        db = await get_db()
        cursor = await db._db.execute("SELECT 1")
        await cursor.fetchone()
        db_ok = True
    except Exception as e:
        logger.debug(f"Health: DB check failed: {e}")

    uptime = round(time.monotonic() - _started_monotonic, 1) if _started_monotonic else 0.0
    status = "ok" if (db_ok and ollama_ok and ingesters["sources_ok"] > 0) else "degraded"
    body = {
        "status": status,
        "version": VERSION,
        "uptime_sec": uptime,
        "ingesters": ingesters,
        # "ollama" is kept for backwards compatibility; it reflects whichever provider is active.
        "ollama": {"reachable": ollama_ok, "url": llm_info["base_url"], "model": llm_info["model"]},
        "llm": {
            **llm_info,
            "reachable": ollama_ok,
            "fallback_enabled": cfg.LLM_FALLBACK_ENABLED,
        },
        "db": {"ok": db_ok},
        "executor": {
            "mode": _executor.mode if _executor else cfg.trading_mode(),
            "type": cfg.EXECUTOR_TYPE,
            "ready": _executor is not None,
        },
        "trading_enabled": _signal_manager.trading_enabled if _signal_manager else False,
        "websocket_clients": len(connected_clients),
    }
    return JSONResponse(body, status_code=200 if db_ok else 503)


@app.get("/api/prices")
async def get_prices():
    """Return live prices for all tracked instruments."""
    from price_feed import get_price_feed
    feed = await get_price_feed()
    return JSONResponse(feed.get_status())


# ═══════════════════════════════════════════════════════════════
#  HTTP Routes — Trading
# ═══════════════════════════════════════════════════════════════

@app.get("/api/trading/status")
async def trading_status():
    """Return full trading engine status."""
    global _executor, _signal_manager
    llm = await get_llm_engine()
    return JSONResponse({
        "trading_enabled": _signal_manager.trading_enabled if _signal_manager else False,
        "mode": _executor.mode if _executor else cfg.trading_mode(),
        "executor": _executor.get_status() if _executor else {},
        "signal_manager": _signal_manager.stats if _signal_manager else {},
        "llm_engine": llm.stats if llm else {},
        "llm_healthy": llm.is_healthy if llm else False,
    })


@app.get("/api/trading/positions")
async def get_positions():
    """Return current open positions."""
    global _executor
    if not _executor:
        return JSONResponse([])
    return JSONResponse(_executor.get_open_positions())


@app.get("/api/trading/trades")
async def get_trades():
    """Return trade history."""
    db = await get_db()
    trades = await db.get_trade_history(100)
    return JSONResponse(trades)


@app.get("/api/trading/signals")
async def get_signals():
    """Return recent LLM signals."""
    db = await get_db()
    signals = await db.get_recent_signals(50)
    return JSONResponse(signals)


@app.get("/api/trading/performance")
async def get_performance():
    """Return trading performance statistics."""
    db = await get_db()
    perf = await db.get_performance_stats()
    equity_history = await db.get_equity_history(200)
    sentiment = await db.get_sentiment_distribution(100)
    return JSONResponse({
        "performance": perf,
        "equity_history": equity_history,
        "sentiment_distribution": sentiment,
    })


@app.post("/api/trading/toggle", dependencies=[Depends(require_write_access)])
async def toggle_trading(request: Request):
    """Enable/disable auto-trading. Body {"enabled": bool} sets it; an empty body flips it (legacy)."""
    global _signal_manager
    desired: Optional[bool] = None
    raw = await request.body()
    if raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=422, detail="Body must be JSON like {\"enabled\": true}")
        if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
            raise HTTPException(status_code=422, detail='"enabled" must be a boolean')
        desired = payload["enabled"]
    if _signal_manager:
        _signal_manager.trading_enabled = (not _signal_manager.trading_enabled) if desired is None else desired
        status = "ENABLED" if _signal_manager.trading_enabled else "DISABLED"
        logger.info(f"🔄 Trading {status} via API")

        await broadcast_trading_event("trading_toggle", {
            "enabled": _signal_manager.trading_enabled
        })

        return JSONResponse({"trading_enabled": _signal_manager.trading_enabled})
    return JSONResponse({"error": "Signal manager not initialized"}, status_code=500)


@app.post("/api/trading/close-all", dependencies=[Depends(require_write_access)])
async def close_all_positions():
    """Emergency close all positions."""
    global _executor
    if _executor:
        total_pnl = await _executor.close_all("API_CLOSE_ALL")
        return JSONResponse({"closed": True, "total_pnl": round(total_pnl, 2)})
    return JSONResponse({"error": "Executor not initialized"}, status_code=500)


@app.post("/api/trading/close/{position_id}", dependencies=[Depends(require_write_access)])
async def close_position(position_id: str):
    """Close a specific position."""
    global _executor
    if _executor:
        pnl = await _executor.close_position(position_id, "API_MANUAL_CLOSE")
        if pnl is not None:
            return JSONResponse({"closed": True, "pnl": round(pnl, 2)})
        return JSONResponse({"error": "Position not found"}, status_code=404)
    return JSONResponse({"error": "Executor not initialized"}, status_code=500)


# ═══════════════════════════════════════════════════════════════
#  WebSocket
# ═══════════════════════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """Real-time headline and trading data streaming to browser clients."""
    if not _origin_allowed(ws.headers.get("origin", "")):
        logger.warning(f"WebSocket refused: origin {ws.headers.get('origin')!r} is not allowlisted")
        await ws.close(code=1008)
        return
    await ws.accept()
    if _reads_require_auth():
        host = ws.client.host if ws.client else ""
        provided = ws.headers.get("x-api-key")
        ok = _read_key_valid(provided, host) if provided else False
        if not ok:
            # No key in the handshake: the first message must be {"type": "auth", "key": "..."} (browsers cannot set headers).
            try:
                first = await asyncio.wait_for(ws.receive_text(), timeout=WS_AUTH_TIMEOUT_SEC)
                msg = json.loads(first)
                ok = isinstance(msg, dict) and msg.get("type") == "auth" and _read_key_valid(str(msg.get("key") or ""), host)
            except Exception:
                ok = False
        if not ok:
            await ws.close(code=1008)
            return
    connected_clients.add(ws)
    logger.info(f"Client connected ({len(connected_clients)} total)")

    try:
        # Send recent headlines on connect (newest first)
        init_batch = list(recent_headlines)[:50]
        if init_batch:
            await ws.send_json({"type": "init", "headlines": init_batch})

        recent_cards = [c.to_dict() for c in reversed(card_service.engine.cards()[-100:])]
        if recent_cards:
            await ws.send_json({"type": "cards_init", "cards": recent_cards})

        # Send stats
        await ws.send_json({"type": "stats", "data": stats})

        # Send current trading status
        if _executor and _signal_manager:
            await ws.send_json({
                "type": "trading_status",
                "data": {
                    "enabled": _signal_manager.trading_enabled,
                    "mode": _executor.mode,
                    "executor": _executor.get_status(),
                }
            })

        # Keep-alive loop
        while True:
            data = await ws.receive_text()
            # Handle client messages (e.g., ping)
            if data == "ping":
                await ws.send_json({"type": "pong"})

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        connected_clients.discard(ws)
        logger.info(f"Client disconnected ({len(connected_clients)} total)")


WS_SEND_TIMEOUT_SEC = 2.0
WS_AUTH_TIMEOUT_SEC = 5.0


async def _send_to_all(message: str):
    """
    Send one message to every client concurrently. A slow or dead client is dropped after
    WS_SEND_TIMEOUT_SEC instead of delaying everyone else (or the next headline).
    """
    clients = list(connected_clients)
    if not clients:
        return

    async def _one(ws):
        try:
            await asyncio.wait_for(ws.send_text(message), WS_SEND_TIMEOUT_SEC)
            return None
        except Exception:
            return ws

    dead = {ws for ws in await asyncio.gather(*(_one(ws) for ws in clients)) if ws is not None}
    connected_clients.difference_update(dead)


async def broadcast_headline(headline_dict: dict):
    """Push a headline to all connected WebSocket clients."""
    await _send_to_all(json.dumps({"type": "headline", "data": headline_dict}))


async def broadcast_trading_event(event_type: str, data: dict):
    """Push a trading event to all connected WebSocket clients."""
    await _send_to_all(json.dumps({"type": event_type, "data": data}))


# ═══════════════════════════════════════════════════════════════
#  Dispatcher — Central Processing Pipeline (Original - Headlines)
# ═══════════════════════════════════════════════════════════════

async def _generate_and_push_audio(hd: dict):
    try:
        audio_file = await synthesize_headline(hd['title'])
        audio_url = f"/static/audio/{audio_file}"
        hd['audio_url'] = audio_url
        if connected_clients:
            await _send_to_all(json.dumps({"type": "audio_ready", "id": hd['id'], "audio_url": audio_url}))
    except Exception as e:
        logger.warning(f"TTS skipped for {hd['id']}: {e}")


_bg_tasks: Set[asyncio.Task] = set()


def _fire_and_forget(coro, name: str) -> asyncio.Task:
    """Run a coroutine in the background, keeping a strong reference until it finishes."""
    task = asyncio.create_task(coro, name=name)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


release_deduper = surprise.ReleaseDeduper()


async def _store_release(release: dict, headline_id: Optional[str], source: str):
    try:
        db = await get_db()
        await db.insert_release(release, headline_id, source, latency.ms_to_iso(latency.now_ms()))
    except Exception as e:
        logger.warning(f"Could not persist DATA_RELEASE: {e}")


async def publish_release(release: dict, headline_id: Optional[str] = None, source: str = "") -> None:
    """Push a DATA_RELEASE to clients and alerts and persist it. Rules-based: no LLM is involved."""
    await broadcast_trading_event("data_release", {"headline_id": headline_id, "release": release})
    try:
        from notifier import get_notifier
        get_notifier().notify_release(release)
    except Exception as e:
        logger.debug(f"release alert failed: {e}")
    _fire_and_forget(_store_release(release, headline_id, source), "store_release")
    logger.info(f"DATA_RELEASE {release['line']}")


def _calendar_release(rel, event):
    """Callback for a calendar feed that publishes actuals (the free feed does not)."""
    r = rel.to_dict()
    if release_deduper.is_new(rel):
        _fire_and_forget(publish_release(r, None, "CALENDAR"), "calendar_release")


async def publish_headline(headline: Headline) -> dict:
    """
    The fast path. Everything here happens BEFORE any LLM call and never awaits the LLM:
    DATA_RELEASE parsing, stamp, store, WebSocket broadcast, immediate alerts, background TTS.
    """
    new_releases = []
    for rel in surprise.analyze(headline.title, calendar=econ_calendar.get_calendar()):
        d = rel.to_dict()
        d["duplicate"] = not release_deduper.is_new(rel)       # same figure already reported by another source
        headline.releases.append(d)
        if not d["duplicate"]:
            new_releases.append(d)
    if new_releases:
        headline.stamp("signalled")                              # first signal for this headline, no LLM involved
    headline.stamp("broadcast")                  # handed to the WebSocket fan-out below
    latency.tracker.note_headline(headline)
    h_dict = headline.to_dict()

    recent_headlines.appendleft(h_dict)
    stats["total"] += 1
    stats["by_source"][headline.source] = stats["by_source"].get(headline.source, 0) + 1
    stats["by_category"][headline.category] = stats["by_category"].get(headline.category, 0) + 1

    await broadcast_headline(h_dict)
    logger.info(
        f"▶ [{headline.source}] {headline.category} "
        f"({headline.sentiment}) → {len(connected_clients)} clients"
    )

    if headline.fast_lane:
        from notifier import get_notifier
        get_notifier().notify_headline(headline)     # synchronous O(1) enqueue, never raises

    for d in new_releases:
        await publish_release(d, headline.id, headline.source_label or headline.source_id)

    _register_card_fast(headline.id, _fire_and_forget(card_service.on_headline(headline), f"cards:{headline.id}"))
    _fire_and_forget(_generate_and_push_audio(h_dict), f"tts:{headline.id}")
    return h_dict


async def dispatcher():
    """Reads the headline queue and publishes each headline immediately."""
    logger.info("Dispatcher online — processing headline queue")

    while True:
        try:
            headline: Headline = await headline_queue.get()
            await publish_headline(headline)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Dispatcher error: {e}")
            await asyncio.sleep(1)


async def confirmation_dispatcher():
    """
    Receives headlines that gained a cross-source confirmation, refreshes the
    stored copy and tells the dashboard (headline_update event).
    """
    while True:
        try:
            headline: Headline = await confirmation_queue.get()
            h_dict = headline.to_dict()
            for i, existing in enumerate(recent_headlines):
                if existing.get("id") == h_dict["id"]:
                    h_dict["audio_url"] = existing.get("audio_url")
                    recent_headlines[i] = h_dict
                    break
            await broadcast_trading_event("headline_update", {
                "id": h_dict["id"],
                "confirmations": h_dict["confirmations"],
                "confirmation_sources": h_dict["confirmation_sources"],
                "combined_reliability": h_dict["combined_reliability"],
                "priority": h_dict["priority"],
            })
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Confirmation dispatcher error: {e}")
            await asyncio.sleep(1)


# ═══════════════════════════════════════════════════════════════
#  Trading Dispatcher — LLM Analysis Pipeline
# ═══════════════════════════════════════════════════════════════

def _signal_payload(llm_signal) -> dict:
    return {
        "direction": llm_signal.direction,
        "instrument": llm_signal.instrument,
        "confidence": llm_signal.confidence,
        "urgency": llm_signal.urgency,
        "magnitude": llm_signal.magnitude,
        "reasoning": llm_signal.reasoning,
        "is_tradeable": llm_signal.is_tradeable,
        "signal_source": llm_signal.signal_source,
        "timestamp": llm_signal.timestamp,
    }


async def _await_card_fast_path(headline_id: str) -> None:
    """The retraction check of the fast path must finish before the slow path may create a card for the same headline."""
    task = _card_fast.pop(headline_id, None)
    _card_fast_started.pop(headline_id, None)
    if task is not None:
        try:
            await asyncio.shield(task)
        except Exception:
            pass


async def _card_listener(event: dict) -> None:
    """Card events go to the dashboard and the alert channels."""
    await broadcast_trading_event(event["type"], event["card"])
    try:
        from notifier import get_notifier
        card = event["card"]
        if event["type"] == "card":
            get_notifier().notify_card(card)
        elif card.get("status") == "invalidated":
            get_notifier().notify_card(card, invalidated=True)
    except Exception as e:
        logger.debug(f"card alert failed: {e}")


async def analyze_for_signal(hl: Headline, llm_engine, signal_mgr):
    """
    Slow path, run as a background task per headline. The headline is already on screen; the signal
    arrives afterwards as a `headline_update` carrying the same headline id (plus the legacy
    `trade_signal` event).
    """
    try:
        llm_signal = await llm_engine.analyze_headline(
            headline_text=hl.title,
            headline_id=hl.id,
            source=hl.source,
            category=hl.category,
            sentiment=hl.sentiment,
            priority=hl.priority,
            confirmations=hl.confirmations,
            confirming_sources=list(hl.confirmation_sources),
            reliability=hl.combined_reliability,
            impact=hl.impact,
        )
        await _await_card_fast_path(hl.id)
        if not llm_signal:
            await card_service.on_signal(hl, None)
            return None

        hl.stamp("signalled")
        latency.tracker.note_headline(hl)
        payload = _signal_payload(llm_signal)
        hl.signal = payload
        for stored in recent_headlines:           # reconnecting clients get the signal with the headline
            if stored.get("id") == hl.id:
                stored["signal"] = payload
                stored["stamps"] = dict(hl.stamps)
                break

        # Broadcast to the UI regardless of the trading decision
        await broadcast_trading_event("trade_signal", {
            **payload,
            "headline_id": hl.id,
            "headline": llm_signal.headline_text[:120],
        })
        await broadcast_trading_event("headline_update", {"id": hl.id, "signal": payload})

        await card_service.on_signal(hl, llm_signal)

        # Route through the signal manager (risk checks); execution gates live there, including the kill switch
        if llm_signal.is_tradeable:
            await signal_mgr.process_signal(llm_signal)
        return llm_signal
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Trading analysis error: {e}")
        return None


async def trading_dispatcher():
    """
    Reads the trading queue and hands qualifying headlines to the signal pipeline. It only spawns
    tasks: a slow or hung LLM can delay a signal but never the dispatcher, the headline broadcast or
    the next headline's analysis. Signals are produced even while auto-trading is switched off (the kill
    switch is a risk gate inside SignalManager), so the dashboard and alerts keep working.
    """
    logger.info("Trading Dispatcher online — LLM analysis pipeline ready")

    llm_engine = await get_llm_engine()
    signal_mgr = get_signal_manager()

    while True:
        try:
            headline: Headline = await trading_queue.get()
            if headline.priority < cfg.MIN_PRIORITY_FOR_TRADING:
                _card_fast.pop(headline.id, None)          # no slow path will ever await this headline's fast-path task
                _card_fast_started.pop(headline.id, None)
                continue
            _fire_and_forget(analyze_for_signal(headline, llm_engine, signal_mgr), f"signal:{headline.id}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Trading dispatcher error: {e}")
            await asyncio.sleep(1)


# ═══════════════════════════════════════════════════════════════
#  Trade Event Callback (Executor → WebSocket)
# ═══════════════════════════════════════════════════════════════

async def _trade_event_callback(event_type: str, data: dict):
    """Called by the executor when trades open/close/update."""
    await broadcast_trading_event(event_type, data)


# ═══════════════════════════════════════════════════════════════
#  Startup — Launch All Engines
# ═══════════════════════════════════════════════════════════════

async def _startup():
    global _executor, _signal_manager, _started_monotonic

    _started_monotonic = time.monotonic()
    stats["boot_time"] = datetime.now().isoformat()

    logger.info("═" * 60)
    logger.info("  ⚡ SQUAWK BOX v2.0 — News Engine + LLM Trading")
    logger.info("  Real-time aggregation • DeepSeek R1 AI • Auto-Trading")
    logger.info("═" * 60)

    # ─── Initialize Database ─────────────────────────────────
    await get_db()
    logger.info("✓ Database connected")

    # ─── Initialize Trading Engine ───────────────────────────
    _signal_manager = get_signal_manager()
    _executor = create_executor()
    _executor.on_trade_event(_trade_event_callback)
    if hasattr(_executor, "initialize"):
        await _executor.initialize()                     # exchange executors: balance + position reconciliation
    # Never record a starting-equity baseline from an unverified balance (e.g. exchange unreachable at boot);
    # the executor supplies it via ensure_baseline() once its startup sync succeeds.
    balance_ok = getattr(_executor, "balance_verified", True)
    if not balance_ok:
        logger.error("Exchange balance unverified at startup: not recording a starting-equity baseline; "
                     "new entries are refused until the exchange sync succeeds")
    await _signal_manager.load_state(_executor.equity if balance_ok else None)   # restore daily P&L / trades

    mode = {"PAPER": "📝 PAPER", "TESTNET": "🧪 TESTNET"}.get(_executor.mode, "🔴 LIVE")
    logger.info(f"✓ Trading Engine: {mode} mode | Max positions: {cfg.MAX_OPEN_POSITIONS}")

    # ─── Initialize LLM Engine ───────────────────────────────
    llm = await get_llm_engine()
    llm_status = "✓ CONNECTED" if llm.is_healthy else "⚠ UNAVAILABLE (will retry)"
    logger.info(f"✓ LLM Engine ({llm.provider.name}/{llm.provider.model}): {llm_status}"
                + ("" if llm.is_healthy or not cfg.LLM_FALLBACK_ENABLED else " - rules fallback active"))

    # ─── Launch Core Tasks ───────────────────────────────────
    db = await get_db()
    restored = await latency.load(db)
    _spawn(latency.flusher(db), 'latency_flusher')                   # write-behind persistence
    logger.info(f"✓ Latency stats restored: {restored} rows")
    if econ_calendar.calendar_enabled():
        from ingestion import burst_watcher
        service = econ_calendar.get_calendar()
        service.on_release = _calendar_release
        await service.attach_store(db)
        _spawn(service.run(), 'calendar')                                # weekly calendar + burst schedule
        _spawn(burst_watcher(polling.burst_plan), 'burst_watcher')       # wakes pollers when a window opens
        logger.info(f"✓ Economic calendar: {service.status.events} cached events")
    else:
        logger.info("Economic calendar: disabled (SQUAWK_CALENDAR=0)")
    card_service.add_listener(_card_listener)
    try:
        bcfg = briefing.BriefingConfig.from_env()
        if bcfg.enabled:
            async def _deliver(markdown: str, _data: dict):
                from notifier import get_notifier
                n = get_notifier().notify_briefing(markdown)
                logger.info(f"Briefing queued as {n} message(s)" if n else "Briefing built; no alert channel configured")

            sched = briefing.BriefingScheduler(lambda: get_db(), bcfg, _deliver, lambda: econ_calendar.get_calendar())
            _spawn(sched.run(), 'briefing')
            logger.info(f"✓ Briefing: daily {bcfg.at.strftime('%H:%M')} {bcfg.tz} ({','.join(bcfg.days)})")
    except ValueError as e:
        logger.error(f"Briefing disabled: {e}")
    subscriber_api.state.db_getter = lambda: get_db()
    try:
        await subscriber_api.state.ensure_store()          # opens SQLite and creates the schema off the event loop
    except Exception as e:
        logger.warning(f"Subscriber key store not opened at startup: {e}")
    watchlist_mod.set_current(await asyncio.to_thread(watchlist_mod.Watchlist.load))
    if filings.filings_enabled():
        _spawn(filings.get_ticker_map().run(), 'sec_ticker_map')                 # CIK -> ticker for 8-K headlines
    logger.info(f"✓ Watchlist: {len(watchlist_mod.current.tickers)} tickers, {len(watchlist_mod.current.companies)} companies, "
                f"{len(watchlist_mod.current.themes)} themes")
    card_service.add_listener(subscriber_api.state.hub.on_card_event)       # SSE streams
    try:
        from webhooks import WebhookDispatcher
        subscriber_api.state.webhooks = WebhookDispatcher(subscriber_api.state.store)
        card_service.add_listener(subscriber_api.state.webhooks.on_card_event)   # per-subscriber webhooks
        subscriber_api.state.webhooks.unregister = lambda: card_service.remove_listener(subscriber_api.state.webhooks.on_card_event)
        n_keys = len(await asyncio.to_thread(subscriber_api.state.store.list))
        n_hooks = len(await asyncio.to_thread(subscriber_api.state.store.webhook_subscribers))
        logger.info(f"✓ Subscriber API: {n_keys} keys, {n_hooks} with webhooks")
    except Exception as e:
        logger.warning(f"Subscriber webhooks disabled: {e}")
    if track_record.tracking_enabled():
        card_service.add_listener(track_recorder.on_card_event)
        _spawn(track_recorder.run(), 'track_recorder')                   # prices each card leg at +1/+5/+15/+60 min
    else:
        logger.info("Track record: disabled (SQUAWK_TRACK_RECORD=0)")
    restored_cards = await card_service.start()
    logger.info(f"✓ Signal cards: {restored_cards} restored" + ("" if card_service.cfg.enabled else " (disabled: SQUAWK_CARDS=0)"))
    _spawn(dispatcher(), 'dispatcher')                              # Headlines → UI
    _spawn(confirmation_dispatcher(), 'confirmation_dispatcher')                 # Cross-source confirmations → UI
    _spawn(rss_ingester(analyze_headline_ex), 'rss_ingester')            # All registry sources

    # ─── Initialize Live Price Feed ──────────────────────────
    from price_feed import get_price_feed
    price_feed = await get_price_feed()
    _spawn(price_feed.run_refresh_loop(), 'price_feed')             # Background price refresh
    logger.info(f"✓ Live Price Feed: {price_feed.get_status()['live_count']}/{price_feed.get_status()['total_instruments']} instruments online")

    # ─── Launch Trading Tasks ────────────────────────────────
    _spawn(trading_dispatcher(), 'trading_dispatcher')                      # Headlines → LLM → Signals
    _spawn(execution_loop(_executor), 'execution_loop')                 # Signals → Trades
    _spawn(price_monitor_loop(_executor), 'price_monitor')             # SL/TP monitoring

    # ─── Alert webhooks (Discord / Slack / Telegram bot) ─────
    from notifier import get_notifier
    notifier = get_notifier()
    await notifier.start()
    logger.info(f"Notifier: {', '.join(notifier.channels) if notifier.enabled else 'disabled (no webhook configured)'}")

    # ─── Optional: Telegram ──────────────────────────────────
    api_id = (os.getenv('TG_API_ID') or '').strip()
    api_hash = (os.getenv('TG_API_HASH') or '').strip()
    if api_id and api_hash:
        try:
            from ingestion import telegram_ingester
            _spawn(
                telegram_ingester(headline_queue, analyze_headline_ex, int(api_id), api_hash),
                'telegram_ingester',
            )
            logger.info("Telegram Ingester: ENABLED (skips itself if no authorized session)")
        except Exception as e:
            logger.warning(f"Telegram Ingester: DISABLED ({e})")
    else:
        logger.info("Telegram Ingester: skipped (TG_API_ID / TG_API_HASH not set) - RSS and SEC sources still run")

    logger.info("─" * 60)
    logger.info("  Dashboard:     http://localhost:8000")
    logger.info("  Trading API:   http://localhost:8000/api/trading/status")
    logger.info(f"  Auto-Trading:  {'ENABLED' if cfg.TRADING_ENABLED else 'DISABLED'}")
    logger.info("─" * 60)


# ═══════════════════════════════════════════════════════════════
#  Shutdown — cancel tasks, close resources
# ═══════════════════════════════════════════════════════════════

async def _shutdown():
    """Graceful shutdown: cancel background tasks, then close clients and connections."""
    logger.info("Shutting down - cancelling background tasks")
    tasks = list(_tasks)
    _tasks.clear()
    for t in tasks:
        t.cancel()
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for t, r in zip(tasks, results):
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                logger.warning(f"Task {t.get_name()} ended with error: {r}")

    for ws in list(connected_clients):
        with contextlib.suppress(Exception):
            await ws.close()
    connected_clients.clear()

    async def _safe(name, coro):
        try:
            await coro
        except Exception as e:
            logger.warning(f"Shutdown: {name} failed: {e}")

    import llm_engine
    import price_feed
    import database
    import notifier as notifier_mod
    if notifier_mod._notifier is not None:
        await _safe("notifier", notifier_mod._notifier.stop())
    notifier_mod.reset_notifier()
    if llm_engine._engine_instance:
        await _safe("llm", llm_engine._engine_instance.stop())
    if price_feed._feed_instance:
        await _safe("price_feed", price_feed._feed_instance.stop())
    await _safe("track_recorder", track_recorder.provider.close())
    if subscriber_api.state.webhooks is not None:
        await _safe("webhooks", subscriber_api.state.webhooks.close())
    if _executor is not None and hasattr(_executor, "cleanup"):
        await _safe("executor", _executor.cleanup())
    if database._db_instance:
        await _safe("database", database._db_instance.close())
    # Reset singletons so a later lifespan (e.g. a reload or test) starts clean
    llm_engine._engine_instance = None
    price_feed._feed_instance = None
    database._db_instance = None
    logger.info("Shutdown complete")


# ═══════════════════════════════════════════════════════════════
#  Entry Point
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "server:app",
        host=os.getenv("SQUAWK_HOST", "127.0.0.1"),
        port=int(os.getenv("SQUAWK_PORT", "8000")),
        log_level="info"
    )
