"""
Backtest harness. Hand-built bars prove the no-lookahead and stop-first rules; the synthetic sample
dataset exercises the whole pipeline. Nothing here touches the network.
"""
import csv
import json
import os

import pytest

import trading_config as cfg
from backtest import export as export_mod
from backtest.cli import main as cli_main
from backtest.data import (
    DataError, ReplayHeadline, fetch_ccxt_bars, load_headlines, load_price_dir, load_recorded_signals, make_bars,
    parse_ts,
)
from backtest.engine import Backtester, BacktestConfig
from backtest.metrics import breakdown, max_drawdown, summarize
from backtest.report import render_html

T0 = 1_767_571_200.0                      # 2026-01-05T00:00:00Z
DT = 60.0
SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backtest", "sample")


@pytest.fixture(autouse=True)
def _no_trailing(monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", False)
    monkeypatch.setattr(cfg, "MAX_TRADE_DURATION_SEC", 100 * 3600)


def bars_of(inst, ohlc, t0=T0, dt=DT):
    return make_bars(inst, [(t0 + i * dt, o, h, l, c) for i, (o, h, l, c) in enumerate(ohlc)], dt)


def flat(price, n):
    return [(price, price, price, price)] * n


def head(ts, inst="BTC", direction="LONG", hid="h1", title="Fed announces surprise emergency rate cut", **kw):
    return ReplayHeadline(
        ts=ts, title=title, source="fed_press", id=hid, category="FED_SPEAK", priority=3,
        recorded={"direction": direction, "instrument": inst, "confidence": 0.9, "urgency": "IMMEDIATE",
                  "magnitude": "MEDIUM"}, **kw)


def run(bars, headlines, **cfg_kw):
    cfg_kw.setdefault("signal_mode", "recorded")
    cfg_kw.setdefault("fee_bps", 0.0)
    cfg_kw.setdefault("slippage_bps", 0.0)
    return Backtester(bars, BacktestConfig(**cfg_kw)).run(headlines)


# ═══ no lookahead ═══════════════════════════════════════════════

def test_headline_inside_bar_t_cannot_fill_at_bar_t_price():
    # bar0 opens at 100, bar1 opens at 110. A headline at t0+30s sits INSIDE bar0.
    ohlc = [(100, 100.5, 99.5, 100), (110, 110.5, 109.5, 110)] + flat(110, 10)
    res = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 30)])
    tr = res.trades[0]
    assert tr.entry_ts == T0 + DT
    assert tr.entry_price == pytest.approx(110.0)           # next bar open, NOT bar0's 100
    assert tr.entry_price != pytest.approx(100.0)


def test_headline_exactly_on_a_bar_open_still_fills_next_bar():
    ohlc = [(100, 100, 100, 100), (110, 110, 110, 110), (120, 120, 120, 120)] + flat(120, 5)
    res = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + DT)])        # exactly bar1's open time
    assert res.trades[0].entry_ts == T0 + 2 * DT
    assert res.trades[0].entry_price == pytest.approx(120.0)


def test_latency_delays_the_fill():
    ohlc = [(100 + i, 100 + i, 100 + i, 100 + i) for i in range(10)]
    res = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 10)], latency_sec=150)
    assert res.trades[0].entry_ts == T0 + 3 * DT             # first open strictly after 10+150s = bar at +180s


def test_no_later_bar_means_no_trade():
    res = run({"BTC": bars_of("BTC", flat(100, 3))}, [head(T0 + 5 * DT)])
    assert res.trades == [] and res.counters["no_entry_bar"] == 1


def test_missing_price_data_is_counted_not_crashing():
    res = run({"ETH": bars_of("ETH", flat(100, 5))}, [head(T0 + 5)])
    assert res.trades == [] and res.counters["no_price_data"] == 1


def test_every_sample_trade_enters_strictly_after_its_headline():
    heads = load_headlines(os.path.join(SAMPLE, "headlines.jsonl"))
    res = Backtester(load_price_dir(os.path.join(SAMPLE, "prices")), BacktestConfig(min_confidence=0.6)).run(heads)
    assert res.trades
    for t in res.trades:
        assert t.entry_ts > t.signal_ts
        assert t.exit_ts > t.entry_ts


# ═══ stop-first and bar-by-bar exits ═════════════════════════════

# BTC: 2% stop / 4% take-profit at MEDIUM magnitude. Entry at 100 -> stop 98, target 104.

def test_stop_fills_first_when_stop_and_target_touch_in_the_same_bar():
    ohlc = [(100, 100, 100, 100), (100, 105, 97, 101)] + flat(101, 5)       # bar1 high 105>=104 AND low 97<=98
    res = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)])
    tr = res.trades[0]
    assert tr.reason == "STOP_LOSS" and tr.exit_price == pytest.approx(98.0)
    assert tr.pnl < 0


def test_target_fills_when_only_the_target_is_touched():
    ohlc = [(100, 100, 100, 100), (100, 105, 99, 104)] + flat(104, 5)
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0]
    assert tr.reason == "TAKE_PROFIT" and tr.exit_price == pytest.approx(104.0) and tr.pnl > 0


def test_short_stop_first_too():
    ohlc = [(100, 100, 100, 100), (100, 103, 95, 99)] + flat(99, 5)         # short: stop 102, target 96
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1, direction="SHORT")]).trades[0]
    assert tr.reason == "STOP_LOSS" and tr.exit_price == pytest.approx(102.0)


def test_stop_gap_fills_at_the_worse_open_not_the_stop_level():
    ohlc = [(100, 100, 100, 100), (100, 100.5, 99.5, 100), (95, 96, 94, 95)] + flat(95, 4)   # bar2 opens through 98
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0]
    assert tr.reason == "STOP_LOSS" and tr.exit_price == pytest.approx(95.0)


def test_stop_and_target_can_trigger_on_the_entry_bar_itself():
    ohlc = [(100, 100, 100, 100), (100, 99, 97, 98)] + flat(98, 4)          # entry bar1 open 100, low 97<=98
    ohlc[1] = (100, 100.2, 97, 98)
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0]
    assert tr.entry_ts == T0 + DT and tr.exit_ts == T0 + 2 * DT and tr.reason == "STOP_LOSS"


def test_exit_becomes_visible_to_risk_gates_only_at_bar_end(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_OPEN_POSITIONS", 1)
    monkeypatch.setattr(cfg, "COOLDOWN_AFTER_LOSS_SEC", 0)
    # BTC is stopped out inside bar2 (entered at bar1's open). ETH headlines arrive mid-bar2 and after it.
    btc = [(100, 100, 100, 100), (100, 100.2, 99.8, 100), (100, 100, 97, 98)] + flat(98, 8)
    eth = flat(50, 11)
    mid_bar2 = T0 + 2 * DT + 30
    after_bar2 = T0 + 3 * DT + 1
    res = run({"BTC": bars_of("BTC", btc), "ETH": bars_of("ETH", eth)},
              [head(T0 + 1, "BTC", hid="a"), head(mid_bar2, "ETH", hid="b"), head(after_bar2, "ETH", hid="c")])
    assert [t.headline_id for t in res.trades] == ["a", "c"]
    assert res.rejections.get("MAX_POSITIONS_REACHED") == 1


def test_trailing_stop_applies_from_the_next_bar_not_the_same_bar(monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", True)
    monkeypatch.setattr(cfg, "TRAILING_STOP_ACTIVATION_PCT", 0.3)
    monkeypatch.setattr(cfg, "TRAILING_STOP_DISTANCE_PCT", 0.2)
    # Entry at bar1's open 100 (stop 98, target 104). Bar1 spikes to 101 (-> trailing stop 100.798) and then
    # falls to 99.5 inside the SAME bar: the position must survive bar1 because the ratchet only takes
    # effect from the next bar. Bar2 opens at 100.2, already below 100.798, so it is stopped at that open.
    ohlc = [(100, 100, 100, 100), (100, 101, 99.5, 100), (100.2, 100.3, 100.1, 100.2)] + flat(100.2, 3)
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0]
    assert tr.exit_ts == T0 + 3 * DT                       # end of bar2, not bar1
    assert tr.reason == "STOP_LOSS" and tr.exit_price == pytest.approx(100.2)
    # Without trailing the same path never stops out.
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", False)
    assert run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0].reason == "END_OF_DATA"


def test_max_duration_exits_at_bar_close(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_TRADE_DURATION_SEC", 5 * 60)
    ohlc = [(100, 100, 100, 100)] + [(100, 100.4, 99.9, 100.1)] * 12
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)]).trades[0]
    assert tr.reason == "MAX_DURATION" and tr.exit_ts - tr.entry_ts == 5 * 60 and tr.exit_price == pytest.approx(100.1)


def test_end_of_data_closes_open_positions():
    tr = run({"BTC": bars_of("BTC", flat(100, 4))}, [head(T0 + 1)]).trades[0]
    assert tr.reason == "END_OF_DATA" and tr.exit_ts == T0 + 4 * DT


# ═══ fees, slippage, sizing ══════════════════════════════════════

def test_fees_and_slippage_are_charged_adversely():
    ohlc = [(100, 100, 100, 100), (100, 105, 99.5, 104.5)] + flat(104.5, 3)
    res = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1)], fee_bps=10, slippage_bps=10)
    tr = res.trades[0]
    assert tr.entry_price == pytest.approx(100.1)                         # LONG pays up on entry
    assert tr.reason == "TAKE_PROFIT"
    expected_tp = round(100.1 * 1.04, 4)
    assert tr.exit_price == pytest.approx(expected_tp)                    # limit fill: no slippage on targets
    qty = tr.position_usd / 100.1
    assert tr.quantity == pytest.approx(qty)
    assert tr.fees == pytest.approx(0.001 * (100.1 * qty + expected_tp * qty))
    assert tr.pnl == pytest.approx((expected_tp - 100.1) * qty - tr.fees)


def test_stop_exit_pays_slippage_short_entry_sells_lower():
    ohlc = [(100, 100, 100, 100), (100, 103, 99, 102)] + flat(102, 3)
    tr = run({"BTC": bars_of("BTC", ohlc)}, [head(T0 + 1, direction="SHORT")], slippage_bps=10).trades[0]
    assert tr.entry_price == pytest.approx(99.9)                          # SHORT sells lower
    stop = round(99.9 * 1.02, 4)
    assert tr.exit_price == pytest.approx(stop * 1.001)                   # buys back higher


def test_sizing_comes_from_the_production_signal_manager():
    res = run({"BTC": bars_of("BTC", flat(100, 6))}, [head(T0 + 1)])
    inst = cfg.INSTRUMENT_CONFIG["BTC"]
    assert res.trades[0].position_usd == pytest.approx(inst["max_position_usd"] * cfg.POSITION_SIZE_TIERS["medium"])


# ═══ risk rules run on simulated time ════════════════════════════

def test_risk_gates_apply_in_backtest_signal_throttle_and_conflict():
    ohlc = flat(100, 30)
    heads = [head(T0 + 1, hid="a"), head(T0 + 100, hid="b")]              # same instrument within 300s
    res = run({"BTC": bars_of("BTC", ohlc)}, heads)
    assert len(res.trades) == 1
    assert any(k.startswith(("SIGNAL_THROTTLE", "ALREADY_IN")) for k in res.rejections)


def test_daily_loss_breaker_halts_trading_in_backtest(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 5.0)
    monkeypatch.setattr(cfg, "COOLDOWN_AFTER_LOSS_SEC", 0)
    losing = [(100, 100, 100, 100), (100, 100, 97, 98)] + flat(98, 40)
    heads = [head(T0 + 1, hid="a"), head(T0 + 20 * DT, hid="b", inst="ETH")]
    eth = flat(50, 45)
    res = run({"BTC": bars_of("BTC", losing), "ETH": bars_of("ETH", eth)}, heads)
    assert [t.headline_id for t in res.trades] == ["a"]
    assert "DAILY_LOSS_LIMIT_HIT" in res.rejections


def test_below_confidence_signals_are_not_traded():
    h = head(T0 + 1)
    h.recorded["confidence"] = 0.4
    res = run({"BTC": bars_of("BTC", flat(100, 6))}, [h])
    assert res.trades == [] and res.counters["non_tradeable"] == 1


def test_backtest_does_not_leak_min_confidence_override():
    before = cfg.MIN_CONFIDENCE
    run({"BTC": bars_of("BTC", flat(100, 6))}, [head(T0 + 1)], min_confidence=0.5)
    assert cfg.MIN_CONFIDENCE == before


# ═══ rules mode end-to-end on the synthetic sample ═══════════════

def sample_run(**kw):
    heads = load_headlines(os.path.join(SAMPLE, "headlines.jsonl"))
    bars = load_price_dir(os.path.join(SAMPLE, "prices"))
    return Backtester(bars, BacktestConfig(**kw)).run(heads)


def test_sample_run_is_deterministic_and_consistent():
    a, b = sample_run(min_confidence=0.6), sample_run(min_confidence=0.6)
    assert [t.to_dict() for t in a.trades] == [t.to_dict() for t in b.trades]
    assert a.synthetic is True
    assert a.counters["filtered_out"] == 2                                 # the listicle and the bakery story
    assert a.counters["trades"] == len(a.trades) > 5
    assert a.ending_equity == pytest.approx(a.config.starting_equity + sum(t.pnl for t in a.trades))
    curve_ts = [c[0] for c in a.equity_curve]
    assert curve_ts == sorted(curve_ts)


def test_default_threshold_trades_fewer_than_lowered_threshold():
    assert len(sample_run().trades) < len(sample_run(min_confidence=0.6).trades)


def test_recorded_mode_replays_recorded_llm_signals(tmp_path):
    heads = load_headlines(os.path.join(SAMPLE, "headlines.jsonl"))
    recorded = {heads[0].id: {"direction": "LONG", "instrument": "ES", "confidence": 0.9,
                              "magnitude": "MEDIUM", "signal_source": "llm"}}
    bars = load_price_dir(os.path.join(SAMPLE, "prices"))
    res = Backtester(bars, BacktestConfig(signal_mode="recorded")).run(heads, recorded)
    assert len(res.trades) == 1 and res.trades[0].signal_source == "llm"
    assert res.counters["no_recorded_signal"] > 0


# ═══ metrics ═════════════════════════════════════════════════════

class FT:                                   # minimal trade stand-in
    def __init__(self, pnl, category="A", source="s", instrument="BTC", day=0, pct=None, hold=600):
        self.pnl, self.category, self.source, self.instrument = pnl, category, source, instrument
        self.pnl_pct = pct if pct is not None else pnl / 10.0
        self.fees = 1.0
        self.entry_ts = T0 + day * 86400
        self.exit_ts = self.entry_ts + hold


def test_summary_metrics_known_values():
    trades = [FT(100), FT(-50), FT(30), FT(-20)]
    curve = [(0, 1000), (1, 1100), (2, 1050), (3, 1080), (4, 1060)]
    s = summarize(trades, 1000.0, curve)
    assert s["trades"] == 4 and s["win_rate_pct"] == 50.0
    assert s["profit_factor"] == pytest.approx(130 / 70, abs=1e-3)
    assert s["expectancy"] == pytest.approx(15.0)
    assert s["total_pnl"] == pytest.approx(60.0) and s["return_pct"] == pytest.approx(6.0)
    assert s["max_drawdown"] == pytest.approx(50.0) and s["max_drawdown_pct"] == pytest.approx(50 / 1100 * 100, abs=1e-3)
    assert s["fees_paid"] == 4.0 and s["avg_win"] == pytest.approx(65.0) and s["avg_loss"] == pytest.approx(-35.0)


def test_profit_factor_undefined_without_losses_and_empty_summary():
    assert summarize([FT(5), FT(6)], 100.0)["profit_factor"] is None
    e = summarize([], 100.0)
    assert e["trades"] == 0 and e["win_rate_pct"] == 0.0 and e["sharpe_daily"] is None


def test_max_drawdown_function():
    assert max_drawdown([(0, 100), (1, 120), (2, 90), (3, 130)]) == (30, pytest.approx(25.0))
    assert max_drawdown([(0, 100), (1, 101)]) == (0.0, 0.0)


def test_daily_sharpe_needs_variance_and_two_days():
    assert summarize([FT(10, day=0)], 1000.0)["sharpe_daily"] is None
    s = summarize([FT(10, day=0), FT(-5, day=1), FT(20, day=2)], 1000.0)
    assert s["sharpe_daily"] is not None and s["sharpe_days"] == 3


def test_breakdowns_group_by_key():
    rows = breakdown([FT(10, category="X"), FT(-4, category="X"), FT(7, category="Y")], "category")
    by = {r["category"]: r for r in rows}
    assert by["X"]["trades"] == 2 and by["X"]["total_pnl"] == 6 and by["X"]["win_rate_pct"] == 50.0
    assert by["Y"]["profit_factor"] is None
    assert rows[0]["category"] == "Y" or rows[0]["total_pnl"] >= rows[-1]["total_pnl"]


# ═══ data loading ════════════════════════════════════════════════

def test_parse_ts_formats():
    assert parse_ts("2026-01-05T00:00:00Z") == T0
    assert parse_ts("2026-01-05 00:00:00") == T0                  # sqlite style, naive = UTC
    assert parse_ts("2026-01-05T01:00:00+01:00") == T0
    assert parse_ts(int(T0)) == T0 and parse_ts(int(T0 * 1000)) == T0
    with pytest.raises(DataError):
        parse_ts("garbage")


def test_load_headlines_csv_jsonl_and_errors(tmp_path):
    j = tmp_path / "h.jsonl"
    j.write_text('{"timestamp":"2026-01-05T01:00:00Z","title":"B"}\n\n{"timestamp":"2026-01-05T00:00:00Z","title":"A","synthetic":true}\n')
    hs = load_headlines(str(j))
    assert [h.title for h in hs] == ["A", "B"] and hs[0].synthetic and not hs[1].synthetic
    c = tmp_path / "h.csv"
    c.write_text("timestamp,headline_text,source,direction,instrument,confidence\n2026-01-05T00:00:00Z,Hello,x,LONG,BTC,0.8\n")
    h = load_headlines(str(c))[0]
    assert h.title == "Hello" and h.recorded["direction"] == "LONG"
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"title":"no time"}\n')
    with pytest.raises(DataError, match="missing timestamp"):
        load_headlines(str(bad))
    with pytest.raises(DataError):
        load_headlines(str(tmp_path / "nope.csv"))
    (tmp_path / "x.txt").write_text("")
    with pytest.raises(DataError):
        load_headlines(str(tmp_path / "x.txt"))


def test_price_loader_sorts_dedupes_and_drops_invalid_bars(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    (d / "btc.csv").write_text(
        "time,open,high,low,close,volume\n"
        "2026-01-05T00:01:00Z,101,102,100,101,1\n"
        "2026-01-05T00:00:00Z,100,101,99,100,1\n"
        "2026-01-05T00:00:00Z,100,101,99,100,1\n"        # duplicate
        "2026-01-05T00:02:00Z,100,90,95,100,1\n"         # high < low: invalid
        "2026-01-05T00:03:00Z,abc,1,1,1,1\n")            # unparseable
    bars = load_price_dir(str(d))["BTC"]
    assert bars.ts == [T0, T0 + 60] and bars.bar_sec == 60.0
    assert bars.first_index_after(T0) == 1 and bars.first_index_after(T0 + 60) is None


def test_single_price_file_with_instrument_column(tmp_path):
    f = tmp_path / "all.csv"
    f.write_text("timestamp,instrument,open,high,low,close\n2026-01-05T00:00:00Z,btc,1,2,1,2\n2026-01-05T00:01:00Z,btc,2,3,2,3\n"
                 "2026-01-05T00:00:00Z,eth,5,6,5,6\n")
    out = load_price_dir(str(f))
    assert set(out) == {"BTC", "ETH"} and len(out["BTC"]) == 2


def test_price_loader_errors(tmp_path):
    with pytest.raises(DataError):
        load_price_dir(str(tmp_path / "missing"))
    (tmp_path / "bad.csv").write_text("a,b\n1,2\n")
    d = tmp_path / "d"
    d.mkdir()
    (d / "BTC.csv").write_text("a,b\n1,2\n")
    with pytest.raises(DataError, match="missing column"):
        load_price_dir(str(d))


def test_ccxt_fetch_pages_through_a_fake_exchange():
    class FakeEx:
        def __init__(self):
            self.calls = []

        def parse_timeframe(self, tf):
            return 60

        def fetch_ohlcv(self, symbol, tf, since, limit):
            self.calls.append((symbol, since))
            ts = [since + i * 60_000 for i in range(3)]
            return [[t, 10, 11, 9, 10, 1] for t in ts]

    ex = FakeEx()
    since = int(T0 * 1000)
    bars = fetch_ccxt_bars(ex, "BTC", "1m", since, since + 8 * 60_000)
    assert len(ex.calls) >= 3 and ex.calls[0][0] == "BTC/USDT"
    assert bars.ts[0] == T0 and bars.bar_sec == 60.0 and bars.ts == sorted(set(bars.ts))
    with pytest.raises(DataError):
        fetch_ccxt_bars(ex, "ES", "1m", since, since + 1)


def test_recorded_signals_file(tmp_path):
    f = tmp_path / "s.jsonl"
    f.write_text('{"headline_id":"a","direction":"LONG","instrument":"BTC","confidence":0.9}\n')
    assert load_recorded_signals(str(f))["a"]["direction"] == "LONG"
    f.write_text('{"direction":"LONG"}\n')
    with pytest.raises(DataError):
        load_recorded_signals(str(f))


# ═══ exporter round trip ═════════════════════════════════════════

async def test_export_from_trading_db_then_replay(tmp_path):
    from database import TradingDatabase
    path = str(tmp_path / "t.db")
    db = TradingDatabase(path)
    await db.connect()
    await db.insert_signal({"id": "s1", "timestamp": "2026-01-05T00:00:30", "headline_id": "hid1",
                            "headline_text": "Fed announces surprise emergency rate cut", "source": "fed_press",
                            "category": "FED_SPEAK", "direction": "LONG", "instrument": "BTC", "confidence": 0.9,
                            "urgency": "IMMEDIATE", "magnitude": "MEDIUM", "reasoning": "why"})
    await db._db.execute("UPDATE signals SET created_at = '2026-01-05 00:00:30' WHERE id = 's1'")
    await db._db.commit()
    await db.close()

    rows = export_mod.export_signals(path)
    assert rows[0]["timestamp"] == "2026-01-05T00:00:30Z" and rows[0]["priority"] == 3
    assert rows[0]["id"] == "hid1" and rows[0]["signal_source"] == "llm"
    assert export_mod.export_signals(path, since="2026-01-06") == []
    assert export_mod.export_signals(path, until="2026-01-05T00:00:30Z") == []

    out = tmp_path / "replay.jsonl"
    export_mod.write_rows(rows, str(out))
    assert json.loads(out.read_text().splitlines()[0])["direction"] == "LONG"
    csv_out = tmp_path / "replay.csv"
    export_mod.write_rows(rows, str(csv_out))
    assert list(csv.DictReader(open(csv_out, encoding="utf-8")))[0]["instrument"] == "BTC"

    heads = load_headlines(str(out))
    res = await Backtester({"BTC": bars_of("BTC", flat(100, 10))},
                           BacktestConfig(signal_mode="recorded", fee_bps=0, slippage_bps=0)).run_async(heads)
    assert len(res.trades) == 1 and res.trades[0].entry_ts > heads[0].ts


def test_export_errors_and_cli(tmp_path, capsys):
    with pytest.raises(DataError):
        export_mod.export_signals(str(tmp_path / "missing.db"))
    assert export_mod.main(["--db", str(tmp_path / "missing.db"), "--out", str(tmp_path / "o.jsonl")]) == 2


# ═══ report / CLI ════════════════════════════════════════════════

def test_cli_end_to_end_on_sample(tmp_path, capsys):
    out = tmp_path / "out"
    rc = cli_main(["--headlines", os.path.join(SAMPLE, "headlines.jsonl"), "--prices-source", "csv",
                   "--prices", os.path.join(SAMPLE, "prices"), "--min-confidence", "0.6", "--out", str(out)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "SYNTHETIC" in text and "win rate" in text and "profit factor" in text
    for name in ("trades.csv", "equity_curve.csv", "metrics.json", "report.html"):
        assert (out / name).exists()
    metrics = json.loads((out / "metrics.json").read_text())
    assert metrics["summary"]["trades"] > 0 and metrics["synthetic"] is True and metrics["by_category"]
    html_text = (out / "report.html").read_text(encoding="utf-8")
    assert "SYNTHETIC SAMPLE DATA" in html_text and "<svg" in html_text
    for forbidden in ("http://", "https://", "<script", "src="):
        assert forbidden not in html_text                          # fully self-contained
    equity = list(csv.DictReader(open(out / "equity_curve.csv", encoding="utf-8")))
    assert equity[0]["equity"].startswith("10000") and len(equity) == metrics["summary"]["trades"] + 1


def test_cli_json_flag_and_errors(tmp_path, capsys):
    base = ["--headlines", os.path.join(SAMPLE, "headlines.jsonl"), "--prices-source", "csv",
            "--prices", os.path.join(SAMPLE, "prices"), "--out", str(tmp_path / "o")]
    assert cli_main(base + ["--json"]) == 0
    assert "summary" in json.loads(capsys.readouterr().out)
    assert cli_main(["--headlines", str(tmp_path / "none.csv"), "--prices-source", "csv", "--prices", "x"]) == 2
    assert cli_main(["--headlines", os.path.join(SAMPLE, "headlines.jsonl"), "--prices-source", "csv"]) == 2


def test_html_report_escapes_untrusted_headlines():
    bars = {"BTC": bars_of("BTC", flat(100, 6))}
    res = run(bars, [head(T0 + 1, title="<script>alert(1)</script> Fed cut")])
    out = render_html(res)
    assert "<script>alert(1)" not in out and "&lt;script&gt;" in out


def test_empty_run_produces_valid_outputs(tmp_path):
    res = run({"BTC": bars_of("BTC", flat(100, 3))}, [])
    assert res.trades == [] and res.ending_equity == res.config.starting_equity
    assert "No trades" in render_html(res)


# ═══ stale entry bars (data gaps) ═════════════════════════════════

def gapped_bars(gap_bars):
    """Five bars, then a hole of `gap_bars` bar-intervals, then more bars at a very different price."""
    first = [(100, 100, 100, 100)] * 5
    t_after = T0 + (5 + gap_bars) * DT
    after = make_bars("BTC", [(T0 + i * DT, *first[i]) for i in range(5)]
                      + [(t_after + i * DT, 150, 150, 150, 150) for i in range(5)], DT)
    return {"BTC": after}


def test_fill_across_a_long_data_gap_is_skipped():
    res = run(gapped_bars(500), [head(T0 + 4 * DT + 5)])
    assert res.trades == [] and res.counters["stale_entry_bar"] == 1


def test_small_gap_still_fills_and_bound_is_configurable():
    ok = run(gapped_bars(1), [head(T0 + 4 * DT + 5)])
    assert len(ok.trades) == 1
    strict = run(gapped_bars(1), [head(T0 + 4 * DT + 5)], max_entry_gap_bars=1.0)
    assert strict.trades == [] and strict.counters["stale_entry_bar"] == 1
    off = run(gapped_bars(500), [head(T0 + 4 * DT + 5)], max_entry_gap_bars=None)
    assert len(off.trades) == 1


def test_first_index_after_respects_max_gap():
    b = bars_of("BTC", flat(100, 3))
    assert b.first_index_after(T0 + 1, max_gap_sec=60) == 1
    assert b.first_index_after(T0 - 1000, max_gap_sec=60) is None
    assert b.first_index_after(T0 - 1000) == 0
