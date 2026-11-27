"""Daily loss circuit breaker: persistence across restarts, UTC rollover, percent limit."""
import pytest

import signal_manager as sm_mod
import trading_config as cfg
from database import TradingDatabase
from llm_engine import LLMSignal
from signal_manager import SignalManager, utc_today


def sig(instrument="BTC", hid="h1"):
    return LLMSignal(direction="LONG", instrument=instrument, confidence=0.9, urgency="IMMEDIATE",
                     magnitude="MEDIUM", reasoning="r", headline_text="h", headline_id=hid,
                     source="WEB/RSS", category="FED_SPEAK", timestamp="2026-11-27T10:00:00")


@pytest.fixture
async def real_db(tmp_path, monkeypatch):
    db = TradingDatabase(str(tmp_path / "t.db"))
    await db.connect()

    async def _get_db():
        return db

    monkeypatch.setattr(sm_mod, "get_db", _get_db)
    yield db
    await db.close()


async def test_db_risk_state_roundtrip(real_db):
    assert await real_db.get_risk_state("2026-01-01") is None
    await real_db.save_risk_state("2026-01-01", -12.5, 3, 10000.0)
    await real_db.save_risk_state("2026-01-01", -20.0, 4, 99999.0)   # start_equity is kept from the first write
    row = await real_db.get_risk_state("2026-01-01")
    assert row == {"day": "2026-01-01", "daily_pnl": -20.0, "trade_count": 4, "start_equity": 10000.0}


async def test_daily_loss_survives_restart(real_db):
    m1 = SignalManager()
    await m1.load_state(10000.0)
    m1.on_trade_opened("BTC")
    m1.on_trade_closed("BTC", -cfg.MAX_DAILY_LOSS_USD - 1)
    await m1.flush(9400.0)

    m2 = SignalManager()                       # simulated process restart
    await m2.load_state(10000.0)
    assert m2.stats["daily_pnl"] == pytest.approx(-cfg.MAX_DAILY_LOSS_USD - 1)
    assert m2.stats["daily_trade_count"] == 1
    assert await m2.process_signal(sig()) is None
    assert "DAILY_LOSS_LIMIT_HIT" in m2.stats["rejection_reasons"]


async def test_trade_count_survives_restart(real_db, monkeypatch):
    m1 = SignalManager()
    await m1.load_state(10000.0)
    for inst in ("BTC", "ETH", "NQ"):
        m1.on_trade_opened(inst)
    await m1.flush()
    m2 = SignalManager()
    await m2.load_state()
    assert m2.stats["daily_trade_count"] == 3
    monkeypatch.setattr(cfg, "MAX_DAILY_TRADES", 3)
    m2._open_position_count = 0                # open positions are not restored, only the daily counters
    assert await m2.process_signal(sig("ES")) is None
    assert "MAX_DAILY_TRADES" in m2.stats["rejection_reasons"]


async def test_previous_day_row_is_ignored(real_db):
    await real_db.save_risk_state("2000-01-01", -9999.0, 50, 10000.0)
    m = SignalManager()
    await m.load_state(10000.0)
    assert m.stats["daily_pnl"] == 0.0 and m.stats["daily_trade_count"] == 0


async def test_utc_rollover_resets_and_persists_new_day(real_db):
    m = SignalManager()
    await m.load_state(10000.0)
    m._daily_pnl, m._daily_trade_count = -100.0, 5
    m._current_date = "2000-01-01"             # pretend the process has been up since an older UTC day
    await m.flush(9900.0)
    assert m.stats["daily_pnl"] == 0.0 and m.stats["daily_trade_count"] == 0
    row = await real_db.get_risk_state(utc_today())
    assert row["daily_pnl"] == 0.0 and row["trade_count"] == 0
    assert row["start_equity"] == pytest.approx(10000.0)


async def test_flush_never_raises(monkeypatch):
    async def boom():
        raise RuntimeError("db gone")
    monkeypatch.setattr(sm_mod, "get_db", boom)
    m = SignalManager()
    await m.flush(1.0)                         # must swallow the error
    await m.load_state(1.0)


# --- MAX_DAILY_LOSS_PCT is enforced -------------------------------

def test_percent_limit_is_tighter_than_usd(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 500.0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 1.0)
    m = SignalManager()
    m._day_start_equity = 10000.0
    assert m.daily_loss_limit_usd == pytest.approx(100.0)
    assert m.stats["daily_loss_limit_usd"] == pytest.approx(100.0)


def test_usd_limit_is_tighter_when_equity_large(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 500.0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 5.0)
    m = SignalManager()
    m._day_start_equity = 1_000_000.0
    assert m.daily_loss_limit_usd == pytest.approx(500.0)


def test_limits_can_be_disabled_individually(monkeypatch):
    m = SignalManager()
    m._day_start_equity = 2000.0
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 5.0)
    assert m.daily_loss_limit_usd == pytest.approx(100.0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 0)
    assert m.daily_loss_limit_usd == float("inf")


async def test_percent_limit_blocks_signal(real_db, monkeypatch):
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 500.0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 1.0)
    m = SignalManager()
    m._day_start_equity = 10000.0
    m._daily_pnl = -100.0                      # hits 1% of 10k although well under $500
    assert await m.process_signal(sig()) is None
    assert "DAILY_LOSS_LIMIT_HIT" in m.stats["rejection_reasons"]


# ═══ daily rollover ordering ═══════════════════════════════════════

def _utc(h, m, day=5):
    import datetime as _dt
    return _dt.datetime(2026, 1, day, h, m, tzinfo=_dt.timezone.utc).timestamp()


def test_trade_closed_after_midnight_lands_on_the_new_day():
    now = [_utc(23, 50)]
    m = SignalManager(clock=lambda: now[0], persist=False, starting_equity=1000.0)
    m.on_trade_opened("BTC")
    assert m.stats["trading_day"] == "2026-01-05" and m.stats["daily_trade_count"] == 1
    now[0] = _utc(0, 10, day=6)
    m.on_trade_closed("BTC", -450.0)
    assert m.stats["trading_day"] == "2026-01-06"
    assert m.stats["daily_pnl"] == -450.0                      # not wiped by a later reset


def test_trade_opened_and_adopted_after_midnight_count_on_the_new_day():
    now = [_utc(23, 50)]
    m = SignalManager(clock=lambda: now[0], persist=False, starting_equity=1000.0)
    m.on_trade_opened("BTC")
    now[0] = _utc(0, 5, day=6)
    m.on_trade_opened("ETH")
    assert m.stats["daily_trade_count"] == 1                   # ETH is the first trade of the new day
    now[0] = _utc(0, 6, day=6)
    m.adopt_position("GOLD")
    assert m.stats["daily_trade_count"] == 1 and m.stats["trading_day"] == "2026-01-06"
