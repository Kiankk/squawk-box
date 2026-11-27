"""Pieces shared between the live path and the backtest: injectable clock, SL/TP and trailing helpers."""
import pytest

import trading_config as cfg
from executor import Position, compute_sl_tp, ratchet_trailing_stop
from llm_engine import LLMSignal
from signal_manager import SignalManager, utc_today


def sig(instrument="BTC", direction="LONG", hid="h"):
    return LLMSignal(direction=direction, instrument=instrument, confidence=0.9, urgency="IMMEDIATE",
                     magnitude="MEDIUM", reasoning="r", headline_text="h", headline_id=hid,
                     source="WEB/RSS", category="FED_SPEAK", timestamp="t")


def test_compute_sl_tp_long_and_short():
    assert compute_sl_tp("LONG", 100.0, 1.0, 2.0) == (99.0, 102.0)
    assert compute_sl_tp("SHORT", 100.0, 1.0, 2.0) == (101.0, 98.0)


def test_ratchet_trailing_stop_only_tightens(monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", True)
    p = Position(id="p", signal_id="s", instrument="BTC", symbol="BTCUSDT", direction="LONG", entry_price=100.0,
                 quantity=1, position_usd=100, stop_loss=99.0, take_profit=110.0, high_watermark=100.0)
    assert not ratchet_trailing_stop(p)                # not yet in profit by the activation threshold
    p.high_watermark = 101.0
    assert ratchet_trailing_stop(p) and p.stop_loss > 99.0 and p.trailing_active
    before = p.stop_loss
    p.high_watermark = 100.5                           # a lower watermark must never loosen the stop
    assert not ratchet_trailing_stop(p) and p.stop_loss == before


def test_ratchet_disabled(monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", False)
    p = Position(id="p", signal_id="s", instrument="BTC", symbol="X", direction="SHORT", entry_price=100.0,
                 quantity=1, position_usd=100, stop_loss=101.0, take_profit=90.0, high_watermark=95.0)
    assert not ratchet_trailing_stop(p) and p.stop_loss == 101.0


async def test_simulated_clock_drives_cooldowns_and_daily_reset():
    now = [1_700_000_000.0]
    m = SignalManager(clock=lambda: now[0], persist=False)
    assert await m.process_signal(sig("BTC", hid="a")) is not None
    # same instrument inside the 300s signal throttle -> rejected, no wall-clock sleeping needed
    now[0] += 100
    assert await m.process_signal(sig("BTC", hid="b")) is None
    assert any(k.startswith("SIGNAL_THROTTLE") for k in m.stats["rejection_reasons"])
    now[0] += 400
    assert await m.process_signal(sig("BTC", hid="c")) is not None
    # loss cooldown runs on the simulated clock too
    m.on_trade_opened("ETH")
    m.on_trade_closed("ETH", -5.0)
    assert await m.process_signal(sig("NQ", hid="d")) is None
    now[0] += cfg.COOLDOWN_AFTER_LOSS_SEC + 1
    assert await m.process_signal(sig("NQ", hid="e")) is not None


async def test_simulated_clock_resets_daily_counters_at_utc_midnight():
    day1 = 1_700_000_000.0                              # 2023-11-14 22:13 UTC
    now = [day1]
    m = SignalManager(clock=lambda: now[0], persist=False)
    m._daily_pnl, m._daily_trade_count = -50.0, 4
    now[0] = day1 + 3 * 3600                            # past UTC midnight
    await m.process_signal(sig())
    assert m.stats["daily_pnl"] == 0.0 and m.stats["daily_trade_count"] == 0
    assert m.stats["trading_day"] == utc_today(now[0]) == "2023-11-15"


async def test_persist_false_never_touches_the_database(monkeypatch):
    import signal_manager as sm_mod

    async def boom():
        raise AssertionError("database must not be used")

    monkeypatch.setattr(sm_mod, "get_db", boom)
    m = SignalManager(persist=False)
    assert await m.process_signal(sig()) is not None
    await m.flush(100.0)


def test_percent_limit_uses_injected_starting_equity(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 10_000.0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 2.0)
    assert SignalManager(starting_equity=5000.0, persist=False).daily_loss_limit_usd == pytest.approx(100.0)
