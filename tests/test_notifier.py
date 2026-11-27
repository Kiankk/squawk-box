"""Alert webhooks. HTTP is mocked: nothing here touches the network."""
import asyncio


import notifier as notifier_mod
import signal_manager as sm_mod
from llm_engine import LLMSignal
from notifier import (
    DISCORD, SLACK, TELEGRAM, Notifier, NotifierConfig, RateLimiter, build_request, format_message,
)
from signal_manager import SignalManager


class Resp:
    def __init__(self, status=200, headers=None):
        self.status, self.headers = status, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Session:
    """Replays queued Resp / Exception items per call; records every POST."""

    def __init__(self, *items):
        self.items, self.posts, self.closed = list(items), [], False

    def post(self, url, json=None):
        self.posts.append((url, json))
        item = self.items.pop(0) if self.items else Resp(200)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        self.closed = True


def cfg_all(**kw):
    base = dict(discord_url="https://discord.test/api/webhooks/1/SECRETTOKEN", slack_url="https://hooks.slack.test/T/B/X",
                telegram_token="123:ABC", telegram_chat_id="42", backoff_sec=0.5, max_retries=3)
    base.update(kw)
    return NotifierConfig(**base)


def make(cfg, *items, clock=None):
    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)

    session = Session(*items)
    kwargs = {"clock": clock} if clock else {}
    return Notifier(cfg, session_factory=lambda: session, sleep=fake_sleep, **kwargs), session, sleeps


def llm_sig(direction="LONG", conf=0.9, category="FED_SPEAK", signal_source="llm", text="Fed cuts rates"):
    return LLMSignal(direction=direction, instrument="ES", confidence=conf, urgency="IMMEDIATE", magnitude="LARGE",
                     reasoning="why", headline_text=text, headline_id="h", source="WEB/RSS", category=category,
                     timestamp="t", signal_source=signal_source)


# --- config / enabling -------------------------------------------------

def test_disabled_without_any_webhook(monkeypatch):
    for k in ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    n = Notifier(NotifierConfig.from_env())
    assert not n.enabled and n.notify_signal(llm_sig()) is False


def test_telegram_needs_token_and_chat_id():
    assert NotifierConfig(telegram_token="t").channels() == []
    assert NotifierConfig(telegram_token="t", telegram_chat_id="1").channels() == [TELEGRAM]


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://d")
    monkeypatch.setenv("NOTIFY_MIN_CONFIDENCE", "0.9")
    monkeypatch.setenv("NOTIFY_MIN_PRIORITY", "3")
    monkeypatch.setenv("NOTIFY_TRADES", "0")
    monkeypatch.setenv("NOTIFY_RATE_PER_MIN", "not-a-number")
    c = NotifierConfig.from_env()
    assert c.channels() == [DISCORD] and c.min_confidence == 0.9 and c.min_priority == 3
    assert c.notify_trades is False and c.rate_per_min == 20


# --- filtering ----------------------------------------------------------

def test_signal_thresholds_confidence_priority_direction():
    n, _, _ = make(cfg_all(min_confidence=0.8, min_priority=2))
    assert n.notify_signal(llm_sig(conf=0.9)) is True
    assert n.notify_signal(llm_sig(conf=0.79)) is False                      # below confidence
    assert n.notify_signal(llm_sig(category="EARNINGS")) is False             # priority 1 < 2
    assert n.notify_signal(llm_sig(direction="NO_TRADE")) is False
    assert n.notify_signal(llm_sig(category="EARNINGS"), priority=3) is True  # explicit priority wins
    assert len(n._queue) == 2


def test_trade_events_queue_and_can_be_switched_off():
    n, _, _ = make(cfg_all())
    pos = {"direction": "LONG", "instrument": "BTC", "entry_price": 100.0, "position_usd": 1000.0,
           "stop_loss": 99.0, "take_profit": 102.0, "headline_text": "h"}
    assert n.notify_trade("trade_executed", {"position": pos, "signal": {"confidence": 0.9}, "paper": True})
    assert not n.notify_trade("trade_executed", {"position": pos, "signal": {"confidence": 0.5}})
    assert n.notify_trade("trade_closed", {"direction": "LONG", "instrument": "BTC", "pnl": 5.0, "reason": "TP"})
    assert not n.notify_trade("position_update", {})
    n2, _, _ = make(cfg_all(notify_trades=False))
    assert not n2.notify_trade("trade_closed", {"pnl": 1})


# --- formatting ---------------------------------------------------------

def test_formatting_per_channel():
    ev = {"kind": "signal", "direction": "SHORT", "instrument": "BTC", "confidence": 0.82,
          "headline_text": "Hack drains exchange @everyone", "category": "CRYPTO", "source": "WEB/RSS",
          "urgency": "IMMEDIATE", "magnitude": "LARGE", "reasoning": "contagion"}
    d, s, t = (format_message(ev, c) for c in (DISCORD, SLACK, TELEGRAM))
    assert d.startswith("**SIGNAL SHORT BTC**") and s.startswith("*SIGNAL SHORT BTC*") and t.startswith("SIGNAL SHORT BTC")
    assert "82%" in d and "contagion" in d
    assert "@everyone" not in d                                   # mentions defused


def test_fallback_signals_are_flagged_in_the_message():
    ev = {"kind": "signal", "direction": "LONG", "instrument": "ES", "confidence": 0.7, "signal_source": "rules_fallback"}
    assert "RULES FALLBACK" in format_message(ev, SLACK)


def test_trade_close_formatting_and_truncation():
    ev = {"kind": "trade_close", "direction": "LONG", "instrument": "BTC", "entry_price": 100, "exit_price": 99,
          "pnl": -10.0, "pnl_pct": -1.0, "reason": "STOP_LOSS", "equity": 9990}
    msg = format_message(ev, DISCORD)
    assert "STOP_LOSS" in msg and "-$10.00" in msg and "(-1.00%)" in msg
    long_ev = {"kind": "signal", "direction": "LONG", "instrument": "ES", "confidence": 0.9,
               "headline_text": "x" * 5000, "reasoning": "y" * 5000}
    assert len(format_message(long_ev, DISCORD)) <= 1900


def test_build_request_shapes():
    c = cfg_all()
    assert build_request(DISCORD, "hi", c)[1]["content"] == "hi"
    assert build_request(DISCORD, "hi", c)[1]["allowed_mentions"] == {"parse": []}
    assert build_request(SLACK, "hi", c) == (c.slack_url, {"text": "hi"})
    url, payload = build_request(TELEGRAM, "hi", c)
    assert url == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert payload["chat_id"] == "42" and payload["text"] == "hi"


# --- delivery, retries, backoff ----------------------------------------

async def test_delivers_to_every_configured_channel():
    n, session, _ = make(cfg_all())
    n.notify_signal(llm_sig())
    await n.drain()
    urls = [u for u, _ in session.posts]
    assert len(urls) == 3 and any("discord" in u for u in urls) and any("slack" in u for u in urls)
    assert any("api.telegram.org" in u for u in urls)
    assert n.stats["sent"] == 3 and n.stats["failed"] == 0


async def test_retries_5xx_and_network_errors_with_exponential_backoff():
    n, session, sleeps = make(cfg_all(slack_url="", telegram_token=""),
                              Resp(503), OSError("reset"), Resp(500), Resp(204))
    n.notify_signal(llm_sig())
    await n.drain()
    assert len(session.posts) == 4 and n.stats["sent"] == 1
    assert sleeps == [0.5, 1.0, 2.0] and n.stats["retries"] == 3


async def test_gives_up_after_max_retries():
    n, session, sleeps = make(cfg_all(slack_url="", telegram_token="", max_retries=2), Resp(500), Resp(500), Resp(500))
    n.notify_signal(llm_sig())
    await n.drain()
    assert len(session.posts) == 3 and n.stats["failed"] == 1 and n.stats["sent"] == 0 and len(sleeps) == 2


async def test_429_honours_retry_after():
    n, _, sleeps = make(cfg_all(slack_url="", telegram_token=""), Resp(429, {"Retry-After": "7"}), Resp(200))
    n.notify_signal(llm_sig())
    await n.drain()
    assert sleeps == [7.0] and n.stats["sent"] == 1


async def test_4xx_is_not_retried():
    n, session, sleeps = make(cfg_all(slack_url="", telegram_token=""), Resp(404))
    n.notify_signal(llm_sig())
    await n.drain()
    assert len(session.posts) == 1 and not sleeps and n.stats["failed"] == 1


async def test_failure_logs_never_contain_secrets(caplog):
    n, _, _ = make(cfg_all(slack_url="", telegram_token="", max_retries=1), OSError("boom SECRETTOKEN"), Resp(500))
    n.notify_signal(llm_sig())
    with caplog.at_level("DEBUG", logger="squawkbox.notifier"):
        await n.drain()
    assert "SECRETTOKEN" not in caplog.text and "OSError" in caplog.text


# --- rate limiting / bounded queue -------------------------------------

def test_rate_limiter_token_bucket():
    now = [0.0]
    rl = RateLimiter(2, clock=lambda: now[0])
    assert rl.allow() and rl.allow() and not rl.allow()
    now[0] += 30.0                                   # 2/min -> one token per 30s
    assert rl.allow() and not rl.allow()


async def test_rate_limit_skips_excess_alerts():
    now = [0.0]
    n, session, _ = make(cfg_all(slack_url="", telegram_token="", rate_per_min=2), clock=lambda: now[0])
    for _ in range(5):
        n.notify_signal(llm_sig())
    await n.drain()
    assert len(session.posts) == 2 and n.stats["rate_limited"] == 3


def test_full_queue_drops_oldest_and_never_blocks():
    n, _, _ = make(cfg_all(queue_size=3))
    for i in range(10):
        assert n.notify_signal(llm_sig(text=f"headline {i}"))
    assert len(n._queue) == 3 and n.stats["dropped_full"] == 7
    assert [e["headline_text"] for e in n._queue] == ["headline 7", "headline 8", "headline 9"]


async def test_worker_runs_in_background_and_stops_cleanly():
    n, session, _ = make(cfg_all(slack_url="", telegram_token=""))
    await n.start()
    n.notify_signal(llm_sig())
    for _ in range(50):
        if session.posts:
            break
        await asyncio.sleep(0.01)
    assert len(session.posts) == 1
    await n.stop()
    assert session.closed


async def test_worker_survives_a_failing_sender():
    n, session, _ = make(cfg_all(slack_url="", telegram_token="", max_retries=0), OSError("x"), Resp(200))
    await n.start()
    n.notify_signal(llm_sig(text="one"))
    n.notify_signal(llm_sig(text="two"))
    for _ in range(100):
        if len(session.posts) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(session.posts) == 2 and n.stats["failed"] == 1 and n.stats["sent"] == 1
    await n.stop()


# --- wiring -------------------------------------------------------------

async def test_signal_manager_never_fails_because_of_notifier(monkeypatch):
    class Exploding:
        def notify_signal(self, *_a, **_k):
            raise RuntimeError("notifier bug")

    class FakeDB:
        async def insert_signal(self, s):
            pass

    async def _db():
        return FakeDB()

    monkeypatch.setattr(sm_mod, "get_db", _db)
    monkeypatch.setattr(notifier_mod, "_notifier", Exploding())
    mgr = SignalManager()
    # The notifier is a best-effort side channel: process_signal must still complete.
    try:
        ts = await mgr.process_signal(llm_sig(conf=0.9, category="FED_SPEAK"))
    finally:
        notifier_mod.reset_notifier()
    assert ts is not None


async def test_executor_events_reach_notifier(monkeypatch):
    import executor as executor_mod
    from executor import PaperExecutor
    from signal_manager import TradeSignal

    captured = []

    class Spy:
        def notify_trade(self, event_type, data):
            captured.append((event_type, data))

    class FakeDB:
        async def insert_trade(self, t):
            pass

        async def close_trade(self, *a):
            pass

        async def save_risk_state(self, *a, **k):
            pass

    class Feed:
        async def get_price(self, _):
            return 100.0

    async def _db():
        return FakeDB()

    mgr = SignalManager()
    monkeypatch.setattr(executor_mod, "get_db", _db)
    monkeypatch.setattr(sm_mod, "get_db", _db)
    monkeypatch.setattr(executor_mod, "get_signal_manager", lambda: mgr)
    monkeypatch.setattr(notifier_mod, "_notifier", Spy())
    ex = PaperExecutor()
    ex._price_feed = Feed()
    ts = TradeSignal(id="ts", signal_id="h", instrument="BTC", symbol="BTCUSDT", direction="LONG", confidence=0.9,
                     position_size_usd=1000.0, stop_loss_pct=1.0, take_profit_pct=2.0, urgency="IMMEDIATE",
                     magnitude="MEDIUM", reasoning="r", headline_text="h")
    try:
        pos = await ex.execute_signal(ts)
        await ex.close_position(pos.id, "TEST")
    finally:
        notifier_mod.reset_notifier()
    kinds = [k for k, _ in captured]
    assert kinds == ["trade_executed", "trade_closed"] and captured[0][1]["paper"] is True
