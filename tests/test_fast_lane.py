"""The fast path (publish_headline) must never wait on the LLM (analyze_for_signal)."""
import asyncio
import json

import pytest

import ingestion
import latency
import notifier as notifier_mod
import polling
import server
from ingestion import Headline
from notifier import Notifier, NotifierConfig, format_message


class FakeClock:
    def __init__(self, ms=1_800_000_000_000.0):
        self.ms = ms

    def __call__(self):
        return self.ms

    def advance(self, ms):
        self.ms += ms


class FakeWS:
    def __init__(self, hang=False):
        self.messages, self.hang = [], hang

    async def send_text(self, text):
        if self.hang:
            await asyncio.sleep(3600)
        self.messages.append(json.loads(text))

    def types(self):
        return [m["type"] for m in self.messages]


class FakeSignal:
    direction, instrument, confidence, urgency, magnitude = "SHORT", "ES", 0.82, "IMMEDIATE", "LARGE"
    reasoning, signal_source, timestamp = "hot print", "llm", "2026-11-27T14:00:00"
    headline_text = "Fed's Powell: rates to stay higher"
    is_tradeable = True


class BlockingLLM:
    """analyze_headline blocks until released, like a slow model."""

    def __init__(self):
        self.release = asyncio.Event()
        self.calls = []

    async def analyze_headline(self, **kw):
        self.calls.append(kw["headline_id"])
        await self.release.wait()
        return FakeSignal()


class RecordingSignalManager:
    def __init__(self):
        self.processed = []

    async def process_signal(self, sig):
        self.processed.append(sig)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    clock = FakeClock()
    previous = latency.set_clock(clock)
    latency.tracker.clear()
    for q in (ingestion.headline_queue, ingestion.trading_queue, ingestion.confirmation_queue):
        while not q.empty():
            q.get_nowait()
    server.recent_headlines.clear()
    server.connected_clients.clear()
    monkeypatch.setattr(server, "synthesize_headline", _no_tts)
    notifier_mod.reset_notifier()
    yield clock
    server.connected_clients.clear()
    server.recent_headlines.clear()
    notifier_mod.reset_notifier()
    latency.set_clock(previous)
    latency.tracker.clear()


async def _no_tts(text):
    raise RuntimeError("tts disabled in tests")


def make_notifier():
    n = Notifier(NotifierConfig(discord_url="https://discord.example/hook", min_priority=2))
    notifier_mod._notifier = n
    return n


def official(clock, **kw):
    base = dict(id="h1", timestamp="14:00:00", source="WEB/RSS", category="FED_SPEAK", sentiment="NEUTRAL",
                title="Fed's Powell: rates to stay higher", priority=3, source_id="fed_monetary",
                source_label="Federal Reserve - Monetary Policy", reliability=0.99, first_seen_ms=clock(),
                fast_lane=True)
    base.update(kw)
    return Headline(**base)


async def test_headline_is_broadcast_and_alerted_while_the_llm_is_still_running(env):
    clock = env
    ws = FakeWS()
    server.connected_clients.add(ws)
    notifier = make_notifier()
    llm, mgr = BlockingLLM(), RecordingSignalManager()
    hl = official(clock)

    task = asyncio.create_task(server.analyze_for_signal(hl, llm, mgr))     # LLM call starts and hangs
    await asyncio.sleep(0)
    assert llm.calls == ["h1"] and not task.done()

    clock.advance(40)
    await server.publish_headline(hl)                                         # must complete with the LLM blocked

    assert ws.types() == ["headline"]
    assert ws.messages[0]["data"]["fast_lane"] is True and ws.messages[0]["data"]["pipeline_ms"] == 40
    assert "broadcast" in hl.stamps and "signalled" not in hl.stamps
    assert [e["kind"] for e in notifier._queue] == ["headline"]               # alerted before any signal exists
    assert "before analysis" in format_message(notifier._queue[0], "discord")
    assert mgr.processed == []

    clock.advance(900)
    llm.release.set()                                                         # the model finally answers
    await task
    assert ws.types() == ["headline", "trade_signal", "headline_update"]
    update = ws.messages[2]["data"]
    assert update["id"] == "h1" and update["signal"]["direction"] == "SHORT" and update["signal"]["instrument"] == "ES"
    assert ws.messages[1]["data"]["headline_id"] == "h1"
    assert hl.stamps["signalled"] - hl.stamps["broadcast"] == 900
    assert server.recent_headlines[0]["signal"]["confidence"] == 0.82         # stored for reconnecting clients
    assert mgr.processed and mgr.processed[0].direction == "SHORT"
    rec = latency.tracker.records["h1"]
    assert rec.pipeline_ms == 40 and rec.signal_ms == 940


async def test_dispatchers_do_not_block_on_a_hung_llm(monkeypatch, env):
    """Real queues, real dispatcher loops, a model that never answers: every headline still reaches the client."""
    ws = FakeWS()
    server.connected_clients.add(ws)
    llm, mgr = BlockingLLM(), RecordingSignalManager()

    async def get_llm():
        return llm

    monkeypatch.setattr(server, "get_llm_engine", get_llm)
    monkeypatch.setattr(server, "get_signal_manager", lambda: mgr)
    tasks = [asyncio.create_task(server.dispatcher()), asyncio.create_task(server.trading_dispatcher())]
    try:
        for i in range(3):
            await ingestion.fan_out(official(env, id=f"h{i}", title=f"Fed headline number {i}"))
        for _ in range(50):
            await asyncio.sleep(0)
            if ws.types().count("headline") == 3 and len(llm.calls) == 3:
                break
        assert ws.types().count("headline") == 3                        # all published
        assert len(llm.calls) == 3                                       # all analyses started concurrently
        assert ingestion.trading_queue.empty() and ingestion.headline_queue.empty()
        assert "headline_update" not in ws.types()                       # LLM still hung, nothing waited for it
    finally:
        llm.release.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*list(server._bg_tasks), return_exceptions=True)


async def test_signals_are_produced_while_auto_trading_is_off(monkeypatch, env):
    class OffManager(RecordingSignalManager):
        trading_enabled = False

    llm, mgr = BlockingLLM(), OffManager()
    llm.release.set()
    ws = FakeWS()
    server.connected_clients.add(ws)

    async def get_llm():
        return llm

    monkeypatch.setattr(server, "get_llm_engine", get_llm)
    monkeypatch.setattr(server, "get_signal_manager", lambda: mgr)
    task = asyncio.create_task(server.trading_dispatcher())
    try:
        await ingestion.trading_queue.put(official(env))
        for _ in range(50):
            await asyncio.sleep(0)
            if "headline_update" in ws.types():
                break
        assert "headline_update" in ws.types()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_slow_websocket_client_does_not_delay_others(monkeypatch):
    monkeypatch.setattr(server, "WS_SEND_TIMEOUT_SEC", 0.05)
    slow, fast = FakeWS(hang=True), FakeWS()
    server.connected_clients.update({slow, fast})
    await server.broadcast_trading_event("ping_test", {"x": 1})
    assert fast.types() == ["ping_test"]
    assert slow not in server.connected_clients and fast in server.connected_clients   # hung client dropped


async def test_low_reliability_and_low_priority_are_not_alerted_early(env):
    n = make_notifier()
    assert not n.notify_headline(official(env, fast_lane=False, reliability=0.8))
    assert not n.notify_headline(official(env, priority=1))
    assert n.notify_headline(official(env))
    n.config.notify_fast_headlines = False
    assert not n.notify_headline(official(env))
    disabled = Notifier(NotifierConfig())                                        # no webhook configured
    assert not disabled.notify_headline(official(env))


def test_fast_lane_flag_comes_from_source_reliability(monkeypatch):
    from filters import analyze_headline_ex
    from ingestion import build_headline
    from sources import Source
    hi = Source(id="hi", label="Hi", url="https://e.com/f", poll_interval=10, reliability=0.99,
                passthrough_priority=2, category_hint="FED_SPEAK")
    lo = Source(id="lo", label="Lo", url="https://e.com/f", poll_interval=10, reliability=0.6,
                passthrough_priority=2, category_hint="FED_SPEAK")
    assert build_headline(hi, "Fed's Powell speaks", "", None, analyze_headline_ex).fast_lane is True
    assert build_headline(lo, "Fed's Powell speaks", "", None, analyze_headline_ex).fast_lane is False
    monkeypatch.setenv("SQUAWK_FAST_LANE_MIN_RELIABILITY", "0.5")
    assert polling.is_fast_lane(0.6) is True


async def test_card_fast_entries_do_not_leak():
    import asyncio
    import time as _time
    import server

    server._card_fast.clear()
    server._card_fast_started.clear()

    async def quick():
        return []

    t = asyncio.create_task(quick())
    server._register_card_fast("h-done", t)
    assert "h-done" in server._card_fast
    await t
    await asyncio.sleep(0)
    assert "h-done" not in server._card_fast and "h-done" not in server._card_fast_started      # popped by the done callback

    stuck = asyncio.create_task(asyncio.sleep(60))
    server._register_card_fast("h-stuck", stuck)
    server._card_fast_started["h-stuck"] = _time.monotonic() - server.CARD_FAST_TTL_SEC - 1
    t2 = asyncio.create_task(asyncio.sleep(60))
    server._register_card_fast("h-new", t2)                                                       # the next registration sweeps the expired one
    assert "h-stuck" not in server._card_fast and "h-new" in server._card_fast
    for x in (stuck, t2):
        x.cancel()
    await asyncio.gather(stuck, t2, return_exceptions=True)
    server._card_fast.clear()
    server._card_fast_started.clear()
