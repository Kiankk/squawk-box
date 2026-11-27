import asyncio

import pytest
from fastapi.testclient import TestClient

import server
import trading_config as cfg
from executor import PaperExecutor
from signal_manager import SignalManager


class FakeFeed:
    async def get_price(self, instrument):
        return 100.0


class FakeCursor:
    async def fetchone(self):
        return (1,)


class FakeInnerDB:
    async def execute(self, *_):
        return FakeCursor()


class FakeDB:
    _db = FakeInnerDB()

    async def get_trade_history(self, n):
        return [{"id": "t1"}]

    async def get_recent_signals(self, n):
        return []

    async def get_performance_stats(self):
        return {"total_trades": 0}

    async def get_equity_history(self, n):
        return []

    async def get_sentiment_distribution(self, n):
        return {"BULLISH": 0, "BEARISH": 0, "NEUTRAL": 0}

    async def insert_trade(self, t):
        pass

    async def close_trade(self, *a):
        pass

    async def save_risk_state(self, *a, **k):
        pass


class FakeLLM:
    is_healthy = True
    stats = {"total_calls": 0}

    async def check_health(self):
        return True


@pytest.fixture
def env(monkeypatch):
    async def _db():
        return FakeDB()

    async def _llm():
        return FakeLLM()

    mgr = SignalManager()
    ex = PaperExecutor()
    ex._price_feed = FakeFeed()
    monkeypatch.setattr(server, "get_db", _db)
    monkeypatch.setattr(server, "get_llm_engine", _llm)
    monkeypatch.setattr(server, "_signal_manager", mgr)
    monkeypatch.setattr(server, "_executor", ex)
    import executor as executor_mod
    monkeypatch.setattr(executor_mod, "get_signal_manager", lambda: mgr)
    monkeypatch.setattr(executor_mod, "get_db", _db)
    monkeypatch.delenv("SQUAWK_API_KEY", raising=False)
    return mgr, ex


@pytest.fixture
def local(env):
    return TestClient(server.app, client=("127.0.0.1", 50000), headers={"X-Requested-With": "squawkbox"})


@pytest.fixture
def bare_local(env):
    """Localhost client that does NOT send the custom CSRF header (like a cross-site form post)."""
    return TestClient(server.app, client=("127.0.0.1", 50000))


@pytest.fixture
def remote(env):
    return TestClient(server.app, client=("203.0.113.9", 50000), headers={"X-Requested-With": "squawkbox"})


def test_read_endpoints_open_to_everyone(remote):
    assert remote.get("/api/headlines").status_code == 200
    assert remote.get("/api/stats").status_code == 200
    assert remote.get("/api/trading/trades").json() == [{"id": "t1"}]
    assert remote.get("/api/trading/positions").json() == []
    assert remote.get("/api/trading/status").json()["mode"] == "PAPER"
    assert remote.get("/api/trading/performance").status_code == 200


def test_trading_status_exposes_starting_equity(local):
    ex = local.get("/api/trading/status").json()["executor"]
    assert ex["starting_equity"] == cfg.PAPER_STARTING_EQUITY
    assert ex["equity"] == cfg.PAPER_STARTING_EQUITY


def test_frontend_has_no_hardcoded_starting_equity():
    import pathlib
    js = (pathlib.Path(server.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
    assert "data.equity - 10000" not in js
    assert "state.startingEquity" in js


def test_index_served(local):
    r = local.get("/")
    assert r.status_code == 200 and "SQUAWK" in r.text.upper()


def test_sources_endpoint(local):
    rows = local.get("/api/sources").json()
    assert len(rows) >= 30
    row = next(r for r in rows if r["id"] == "fed_press")
    assert {"label", "url", "poll_interval", "reliability", "enabled", "category_hint", "health"} <= set(row)
    assert "status" in row["health"] and "consecutive_failures" in row["health"]


def test_health_endpoint(local):
    body = local.get("/api/health").json()
    assert body["status"] in ("ok", "degraded")
    assert body["db"]["ok"] is True and body["ollama"]["reachable"] is True
    assert body["executor"]["mode"] == "PAPER" and body["executor"]["ready"] is True
    assert body["ingesters"]["sources_enabled"] >= 30
    assert "uptime_sec" in body and "version" in body


def test_health_reports_db_failure(local, monkeypatch):
    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(server, "get_db", boom)
    r = local.get("/api/health")
    assert r.status_code == 503 and r.json()["db"]["ok"] is False


@pytest.mark.parametrize("path", ["/api/trading/toggle", "/api/trading/close-all", "/api/trading/close/pos_x"])
def test_mutating_endpoints_local_only_without_key(path, local, remote):
    assert remote.post(path).status_code == 403
    assert local.post(path).status_code in (200, 404)


def test_toggle_flips_trading(local, env):
    mgr, _ = env
    before = mgr.trading_enabled
    assert local.post("/api/trading/toggle").json() == {"trading_enabled": (not before)}


def test_close_unknown_position_404(local):
    assert local.post("/api/trading/close/nope").status_code == 404


def test_close_all_reports_total_pnl(local):
    assert local.post("/api/trading/close-all").json() == {"closed": True, "total_pnl": 0.0}


def test_api_key_required_when_configured(env, monkeypatch):
    monkeypatch.setenv("SQUAWK_API_KEY", "s3cret")
    # Even a remote client may mutate with the right key; local without it may not.
    remote = TestClient(server.app, client=("203.0.113.9", 1))
    local = TestClient(server.app, client=("127.0.0.1", 1))
    assert remote.post("/api/trading/toggle").status_code == 401
    assert remote.post("/api/trading/toggle", headers={"X-API-Key": "wrong"}).status_code == 401
    assert local.post("/api/trading/toggle").status_code == 401
    assert remote.post("/api/trading/toggle", headers={"X-API-Key": "s3cret"}).status_code == 200
    # dashboard reads need the key too (the paid card feed)
    assert remote.get("/api/stats").status_code == 401
    assert remote.get("/api/stats", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_cors_locked_to_configured_origins(local):
    ok = local.get("/api/stats", headers={"Origin": "http://localhost:8000"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:8000"
    bad = local.get("/api/stats", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


def test_websocket_init_and_ping(local):
    server.recent_headlines.clear()
    server.recent_headlines.appendleft({"id": "1", "title": "Fed holds", "source": "WEB/RSS"})
    with local.websocket_connect("/ws") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "init" and msg["headlines"][0]["id"] == "1"
        assert ws.receive_json()["type"] == "stats"
        ws.send_text("ping")
        # trading_status may precede the pong
        seen = [ws.receive_json()["type"] for _ in range(2)]
        assert "pong" in seen
    server.recent_headlines.clear()


async def test_shutdown_cancels_background_tasks(env, monkeypatch):
    async def forever():
        await asyncio.sleep(3600)

    t1 = server._spawn(forever(), "t1")
    t2 = server._spawn(forever(), "t2")
    await asyncio.sleep(0)
    await server._shutdown()
    assert t1.cancelled() and t2.cancelled()
    assert server._tasks == []


def test_on_event_not_used():
    import inspect
    assert "on_event" not in inspect.getsource(server)


# ═══ CSRF / cross-origin protection ════════════════════════════════

_MUTATING = ["/api/trading/toggle", "/api/trading/close-all", "/api/trading/close/pos_x"]
_FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("path", _MUTATING)
def test_evil_origin_form_post_is_rejected(path, bare_local, env):
    mgr, _ = env
    before = mgr.trading_enabled
    r = bare_local.post(path, headers={"Origin": "http://evil.example", **_FORM}, content="x=1")
    assert r.status_code == 403
    assert mgr.trading_enabled == before


@pytest.mark.parametrize("path", _MUTATING)
def test_form_post_without_custom_header_is_rejected_even_without_origin(path, bare_local):
    assert bare_local.post(path, headers=_FORM, content="x=1").status_code == 403
    assert bare_local.post(path).status_code == 403


@pytest.mark.parametrize("path", _MUTATING)
def test_custom_header_with_evil_origin_is_rejected(path, local):
    assert local.post(path, headers={"Origin": "http://evil.example"}).status_code == 403
    assert local.post(path, headers={"Referer": "http://evil.example/x"}).status_code == 403


def test_allowlisted_origin_with_header_is_accepted(local):
    r = local.post("/api/trading/close-all", headers={"Origin": "http://localhost:8000"})
    assert r.status_code == 200


def test_toggle_accepts_explicit_enabled_flag(local, env):
    mgr, _ = env
    assert local.post("/api/trading/toggle", json={"enabled": False}).json() == {"trading_enabled": False}
    assert local.post("/api/trading/toggle", json={"enabled": False}).json() == {"trading_enabled": False}
    assert local.post("/api/trading/toggle", json={"enabled": True}).json() == {"trading_enabled": True}
    assert mgr.trading_enabled is True
    assert local.post("/api/trading/toggle", json={"enabled": "yes"}).status_code == 422


def test_websocket_rejects_non_allowlisted_origin(local):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with local.websocket_connect("/ws", headers={"Origin": "http://evil.example"}) as ws:
            ws.receive_json()
    with local.websocket_connect("/ws", headers={"Origin": "http://127.0.0.1:8000"}) as ws:
        assert ws.receive_json()["type"] in ("init", "stats")


# ─── Read-route auth (SQUAWK_API_KEY / SQUAWK_REQUIRE_AUTH_READS) ───

READ_PATHS = ["/api/cards", "/api/track-record", "/api/briefing?format=json", "/api/headlines", "/api/releases",
              "/api/watchlist", "/api/stats"]


def test_reads_require_key_when_api_key_configured(remote, monkeypatch):
    monkeypatch.setenv("SQUAWK_API_KEY", "s3cret")
    for p in READ_PATHS:
        assert remote.get(p).status_code == 401, p
        assert remote.get(p, headers={"X-API-Key": "wrong"}).status_code == 401, p
    assert remote.get("/api/stats", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert remote.get("/api/health").status_code == 200       # probes stay open
    assert remote.get("/").status_code == 200                 # the dashboard shell holds no data


def test_reads_require_key_with_flag_and_no_key(remote, local, monkeypatch):
    monkeypatch.setenv("SQUAWK_REQUIRE_AUTH_READS", "1")
    assert remote.get("/api/cards").status_code == 401
    assert local.get("/api/stats").status_code == 200         # no key configured: localhost only


def test_reads_open_by_default(remote):
    assert remote.get("/api/stats").status_code == 200


def test_websocket_requires_key(env, monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    monkeypatch.setenv("SQUAWK_API_KEY", "s3cret")
    c = TestClient(server.app, client=("203.0.113.9", 50000))
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws") as ws:
            ws.send_text("ping")
            ws.receive_json()
    with c.websocket_connect("/ws") as ws:
        ws.send_text('{"type": "auth", "key": "s3cret"}')
        assert ws.receive_json()["type"] in ("init", "cards_init", "stats")
    with c.websocket_connect("/ws", headers={"X-API-Key": "s3cret"}) as ws:
        assert ws.receive_json()["type"] in ("init", "cards_init", "stats")


def test_dashboard_js_sends_key():
    import pathlib
    root = pathlib.Path(server.STATIC_DIR)
    assert "X-API-Key" in (root / "auth.js").read_text(encoding="utf-8")
    assert "auth.js" in (root / "index.html").read_text(encoding="utf-8")
    assert "type: 'auth'" in (root / "app.js").read_text(encoding="utf-8")
