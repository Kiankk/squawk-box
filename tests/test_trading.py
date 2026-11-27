import time

import pytest

import executor as executor_mod
import signal_manager as sm_mod
import trading_config as cfg
from executor import PaperExecutor, Position
from llm_engine import LLMSignal
from signal_manager import SignalManager, TradeSignal


class FakeDB:
    def __init__(self):
        self.signals, self.trades, self.closed = [], [], []

    async def insert_signal(self, s):
        self.signals.append(s)

    async def insert_trade(self, t):
        self.trades.append(t)

    async def close_trade(self, *a):
        self.closed.append(a)

    async def get_risk_state(self, day):
        return None

    async def save_risk_state(self, *a, **k):
        pass


class FakeFeed:
    def __init__(self, prices):
        self.prices = dict(prices)

    async def get_price(self, instrument):
        return self.prices.get(instrument, 0.0)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()

    async def _get_db():
        return fake

    monkeypatch.setattr(sm_mod, "get_db", _get_db)
    monkeypatch.setattr(executor_mod, "get_db", _get_db)
    return fake


@pytest.fixture
def mgr(db, monkeypatch):
    m = SignalManager()
    monkeypatch.setattr(executor_mod, "get_signal_manager", lambda: m)
    return m


def sig(direction="LONG", instrument="BTC", confidence=0.9, magnitude="MEDIUM", hid="h1"):
    return LLMSignal(direction=direction, instrument=instrument, confidence=confidence, urgency="IMMEDIATE",
                     magnitude=magnitude, reasoning="r", headline_text="headline", headline_id=hid,
                     source="WEB/RSS", category="FED_SPEAK", timestamp="2026-11-27T10:00:00")


# --- signal manager risk rules ----------------------------------

async def test_approved_signal_sizing_and_sl_tp(mgr):
    ts = await mgr.process_signal(sig(confidence=0.95))
    assert isinstance(ts, TradeSignal)
    inst = cfg.INSTRUMENT_CONFIG["BTC"]
    assert ts.position_size_usd == round(inst["max_position_usd"] * cfg.POSITION_SIZE_TIERS["large"], 2)
    assert ts.stop_loss_pct == round(inst["stop_loss_pct"], 3)
    assert ts.take_profit_pct == round(inst["stop_loss_pct"] * cfg.DEFAULT_TAKE_PROFIT_RATIO, 3)
    assert mgr.signal_queue.qsize() == 1


async def test_confidence_tiers(mgr):
    assert mgr._calculate_position_size(0.76, 1000) == 300
    assert mgr._calculate_position_size(0.86, 1000) == 600
    assert mgr._calculate_position_size(0.94, 1000) == 1000


async def test_magnitude_scales_sl_tp(mgr):
    big = await mgr.process_signal(sig(instrument="ES", magnitude="LARGE", hid="a"))
    small = await mgr.process_signal(sig(instrument="NQ", magnitude="SMALL", hid="b"))
    base_es = cfg.INSTRUMENT_CONFIG["ES"]["stop_loss_pct"]
    base_nq = cfg.INSTRUMENT_CONFIG["NQ"]["stop_loss_pct"]
    assert big.stop_loss_pct == round(base_es * 1.5, 3)
    assert small.stop_loss_pct == round(base_nq * 0.7, 3)


async def test_low_confidence_rejected(mgr):
    assert await mgr.process_signal(sig(confidence=cfg.MIN_CONFIDENCE - 0.01)) is None
    assert any(k.startswith("LOW_CONFIDENCE") for k in mgr.stats["rejection_reasons"])


async def test_no_trade_and_disabled_rejected(mgr):
    assert await mgr.process_signal(sig(direction="NO_TRADE")) is None
    mgr.trading_enabled = False
    assert await mgr.process_signal(sig()) is None
    assert "TRADING_DISABLED" in mgr.stats["rejection_reasons"]


async def test_unknown_instrument_rejected(mgr):
    assert await mgr.process_signal(sig(instrument="DOGE")) is None
    assert any(k.startswith("UNKNOWN_INSTRUMENT") for k in mgr.stats["rejection_reasons"])


async def test_signal_throttle_same_instrument(mgr):
    assert await mgr.process_signal(sig(hid="a")) is not None
    assert await mgr.process_signal(sig(hid="b")) is None
    assert any(k.startswith("SIGNAL_THROTTLE") for k in mgr.stats["rejection_reasons"])


async def test_conflicting_signals_rejected(mgr):
    # An opposite-direction signal inside the conflict window blocks the new one.
    mgr._recent_signals.append({"signal": sig(direction="SHORT", hid="old"), "timestamp": time.time()})
    assert await mgr.process_signal(sig(direction="LONG", hid="new")) is None
    assert "CONFLICTING_SIGNALS" in mgr.stats["rejection_reasons"]


async def test_conflict_outside_window_ignored(mgr):
    old_ts = time.time() - cfg.CONFLICTING_SIGNAL_WINDOW_SEC - 5
    mgr._recent_signals.append({"signal": sig(direction="SHORT", hid="old"), "timestamp": old_ts})
    assert await mgr.process_signal(sig(direction="LONG", hid="new")) is not None


async def test_trade_cooldown_per_instrument(mgr):
    mgr.on_trade_opened("BTC")
    mgr.on_trade_closed("BTC", 5.0)          # profitable close: only the trade cooldown applies
    assert await mgr.process_signal(sig()) is None
    assert any(k.startswith("TRADE_COOLDOWN") for k in mgr.stats["rejection_reasons"])
    mgr._cooldowns["BTC"] = time.time() - cfg.COOLDOWN_PER_INSTRUMENT_SEC - 1
    assert await mgr.process_signal(sig(hid="later")) is not None


async def test_loss_cooldown_blocks_all_instruments(mgr):
    mgr.on_trade_opened("ETH")
    mgr.on_trade_closed("ETH", -10.0)
    assert await mgr.process_signal(sig(instrument="BTC")) is None
    assert any(k.startswith("LOSS_COOLDOWN") for k in mgr.stats["rejection_reasons"])


async def test_max_open_positions(mgr):
    for inst in ("BTC", "ETH", "NQ"):
        mgr.on_trade_opened(inst)
    assert mgr.stats["open_positions"] == cfg.MAX_OPEN_POSITIONS
    assert await mgr.process_signal(sig(instrument="ES")) is None
    assert "MAX_POSITIONS_REACHED" in mgr.stats["rejection_reasons"]


async def test_already_in_instrument(mgr):
    mgr.on_trade_opened("BTC")
    mgr._cooldowns.clear()
    assert await mgr.process_signal(sig(instrument="BTC")) is None
    assert "ALREADY_IN_BTC" in mgr.stats["rejection_reasons"]


async def test_daily_loss_limit(mgr):
    mgr._daily_pnl = -cfg.MAX_DAILY_LOSS_USD
    assert await mgr.process_signal(sig()) is None
    assert "DAILY_LOSS_LIMIT_HIT" in mgr.stats["rejection_reasons"]


async def test_max_daily_trades(mgr):
    mgr._daily_trade_count = cfg.MAX_DAILY_TRADES
    assert await mgr.process_signal(sig()) is None
    assert "MAX_DAILY_TRADES" in mgr.stats["rejection_reasons"]


async def test_daily_counters_reset_on_new_day(mgr):
    mgr._daily_pnl = -999
    mgr._daily_trade_count = 99
    mgr._current_date = "2000-01-01"
    await mgr.process_signal(sig())
    assert mgr._daily_pnl == 0 and mgr._daily_trade_count == 0


async def test_every_signal_persisted(mgr, db):
    await mgr.process_signal(sig(direction="NO_TRADE"))
    await mgr.process_signal(sig(confidence=0.1, hid="x"))
    assert len(db.signals) == 2


def test_on_trade_closed_never_negative_and_reset(mgr):
    mgr.on_trade_closed("BTC", 1.0)
    assert mgr.stats["open_positions"] == 0
    mgr.on_trade_opened("BTC")
    mgr.reset_positions()
    assert mgr.stats["open_positions"] == 0 and not mgr._open_instruments


# --- Position math ----------------------------------------------

def make_pos(direction="LONG", entry=100.0, qty=10.0, sl=99.0, tp=102.0):
    return Position(id="p", signal_id="s", instrument="BTC", symbol="BTCUSDT", direction=direction,
                    entry_price=entry, quantity=qty, position_usd=entry * qty, stop_loss=sl, take_profit=tp)


def test_long_pnl_and_triggers():
    p = make_pos("LONG")
    p.update_pnl(101.0)
    assert p.unrealized_pnl == pytest.approx(10.0)
    assert not p.should_stop_loss(99.5) and p.should_stop_loss(99.0) and p.should_stop_loss(98)
    assert not p.should_take_profit(101.9) and p.should_take_profit(102.0)


def test_short_pnl_and_triggers():
    p = make_pos("SHORT", sl=101.0, tp=98.0)
    p.update_pnl(99.0)
    assert p.unrealized_pnl == pytest.approx(10.0)
    p.update_pnl(102.0)
    assert p.unrealized_pnl == pytest.approx(-20.0)
    assert p.should_stop_loss(101.0) and not p.should_stop_loss(100.5)
    assert p.should_take_profit(98.0) and not p.should_take_profit(98.5)


def test_high_watermark_tracks_best_price():
    long_p = make_pos("LONG")
    for px in (101, 103, 102):
        long_p.update_pnl(px)
    assert long_p.high_watermark == 103
    short_p = make_pos("SHORT", sl=101.0, tp=98.0)
    for px in (99, 97, 98):
        short_p.update_pnl(px)
    assert short_p.high_watermark == 97


# --- Paper executor ---------------------------------------------

def trade_signal(direction="LONG", usd=1000.0, sl=1.0, tp=2.0, instrument="BTC"):
    return TradeSignal(id="ts", signal_id="h1", instrument=instrument, symbol="BTCUSDT", direction=direction,
                       confidence=0.9, position_size_usd=usd, stop_loss_pct=sl, take_profit_pct=tp,
                       urgency="IMMEDIATE", magnitude="MEDIUM", reasoning="r", headline_text="h")


@pytest.fixture
def paper(mgr):
    ex = PaperExecutor()
    ex._price_feed = FakeFeed({"BTC": 100.0})
    return ex


async def test_open_long_sets_sl_tp_and_quantity(paper, db):
    pos = await paper.execute_signal(trade_signal("LONG"))
    assert pos.quantity == pytest.approx(10.0)
    assert pos.stop_loss == pytest.approx(99.0) and pos.take_profit == pytest.approx(102.0)
    assert len(db.trades) == 1 and paper.get_status()["open_positions"] == 1


async def test_open_short_sets_sl_tp(paper):
    pos = await paper.execute_signal(trade_signal("SHORT"))
    assert pos.stop_loss == pytest.approx(101.0) and pos.take_profit == pytest.approx(98.0)


async def test_close_updates_equity_and_manager(paper, mgr, db):
    pos = await paper.execute_signal(trade_signal("LONG"))
    paper._price_feed.prices["BTC"] = 101.0
    start = paper.equity
    pnl = await paper.close_position(pos.id, "TEST")
    assert pnl == pytest.approx(10.0)
    assert paper.equity == pytest.approx(start + 10.0) and paper.realized_pnl == pytest.approx(10.0)
    assert not paper.positions and mgr.stats["open_positions"] == 0
    assert db.closed[0][3] == pytest.approx(1.0)       # pnl_pct of $1000 position
    assert await paper.close_position("nope") is None


async def test_stop_loss_triggers_close(paper, db):
    await paper.execute_signal(trade_signal("LONG"))
    paper._price_feed.prices["BTC"] = 98.9
    await paper.update_prices()
    assert not paper.positions
    assert db.closed[0][4] == "STOP_LOSS"
    assert paper.realized_pnl == pytest.approx(-11.0)


async def test_take_profit_triggers_close(paper, db):
    await paper.execute_signal(trade_signal("SHORT"))
    paper._price_feed.prices["BTC"] = 97.9
    await paper.update_prices()
    assert not paper.positions and db.closed[0][4] == "TAKE_PROFIT"
    assert paper.realized_pnl == pytest.approx(21.0)


async def test_trailing_stop_ratchets_up(paper, monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", True)
    pos = await paper.execute_signal(trade_signal("LONG", sl=1.0, tp=5.0))
    paper._price_feed.prices["BTC"] = 100.5          # +0.5% >= 0.3% activation, below TP
    await paper.update_prices()
    assert pos.trailing_active
    assert pos.stop_loss == pytest.approx(100.5 * (1 - cfg.TRAILING_STOP_DISTANCE_PCT / 100), abs=1e-3)
    paper._price_feed.prices["BTC"] = 100.2          # pullback must not lower the stop
    before = pos.stop_loss
    await paper.update_prices()
    assert pos.stop_loss == before


async def test_max_duration_autoclose(paper, db, monkeypatch):
    monkeypatch.setattr(cfg, "MAX_TRADE_DURATION_SEC", 0)
    await paper.execute_signal(trade_signal("LONG"))
    await paper.update_prices()
    assert not paper.positions and db.closed[0][4] == "MAX_DURATION"


async def test_close_all(paper, mgr):
    await paper.execute_signal(trade_signal("LONG"))
    paper._price_feed.prices["ETH"] = 50.0
    await paper.execute_signal(trade_signal("LONG", instrument="ETH"))
    paper._price_feed.prices["BTC"] = 101.0
    total = await paper.close_all("EMERGENCY")
    assert not paper.positions and total == pytest.approx(10.0 + 0.0)
    assert mgr.stats["open_positions"] == 0


async def test_zero_price_does_not_open_position(paper):
    paper._price_feed.prices["BTC"] = 0.0
    assert await paper.execute_signal(trade_signal("LONG")) is None
    assert not paper.positions


async def test_cleanup_is_safe(paper):
    await paper.cleanup()
