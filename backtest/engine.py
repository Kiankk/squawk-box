"""
Replay engine.

Pipeline per headline (chronological):

    headline -> filters (category / priority gate) -> signal (rules or recorded)
             -> SignalManager risk gates (the production class, on simulated time)
             -> fill at the NEXT bar open -> bar-by-bar stop/target evaluation

No-lookahead guarantees (each one is covered by tests/test_backtest.py):

  * A signal may only fill at the open of the first bar whose open time is STRICTLY
    after (headline time + latency). A headline inside or at the start of bar t never
    trades at bar t's price.
  * Exits found in a bar become visible to the risk gates only at the END of that bar.
  * Within one bar, if both the stop and the target are touched the STOP fills first.
  * A trailing stop is ratcheted only after a bar is evaluated, so it applies from the
    next bar (intra-bar order of highs and lows is unknowable).
  * Stops that the market gaps through fill at the (worse) open, never at the stop level.
    Targets are limit fills at the target price (no price improvement is assumed).
  * Market fills (entry, stop, max-duration, end-of-data) pay slippage against you;
    every fill pays the fee.
"""

import heapq
import itertools
import logging
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

import trading_config as cfg
from backtest.data import Bars, ReplayHeadline, iso_utc, recorded_to_llm_signal
from executor import Position, compute_sl_tp, ratchet_trailing_stop
from filters import CATEGORY_PRIORITY, analyze_headline_ex
from rules_signal import rules_signal
from signal_manager import SignalManager

logger = logging.getLogger("squawkbox.backtest")


@dataclass
class BacktestConfig:
    starting_equity: float = cfg.PAPER_STARTING_EQUITY
    fee_bps: float = 4.0                 # per side, on notional (taker-like)
    slippage_bps: float = 2.0            # adverse, on market fills
    latency_sec: float = 0.0             # delay between the headline and the earliest possible fill
    signal_mode: str = "rules"           # "rules" | "recorded"
    # Live rules fallback is capped below the trading threshold; a backtest of the rules needs
    # them allowed to trade, so the cap is raised here (and reported in the output).
    rules_confidence_cap: float = 0.95
    min_priority: int = field(default_factory=lambda: cfg.MIN_PRIORITY_FOR_TRADING)
    # A fill is skipped when the next bar opens more than this many bar-intervals after headline + latency
    # (a gap in the price data). None disables the bound.
    max_entry_gap_bars: Optional[float] = 3.0
    min_confidence: Optional[float] = None   # override trading_config.MIN_CONFIDENCE for this run (threshold sweeps)


@dataclass
class Trade:
    id: str
    headline_id: str
    headline: str
    source: str
    category: str
    instrument: str
    direction: str
    confidence: float
    signal_source: str
    signal_ts: float
    entry_ts: float
    exit_ts: float
    entry_price: float
    exit_price: float
    quantity: float
    position_usd: float
    stop_loss: float
    take_profit: float
    reason: str
    gross_pnl: float
    fees: float
    pnl: float
    pnl_pct: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BacktestResult:
    config: BacktestConfig
    trades: List[Trade]
    equity_curve: List[tuple]            # (epoch, equity) at start and after every close
    ending_equity: float
    counters: Dict[str, int]
    rejections: Dict[str, int]
    synthetic: bool = False


class Backtester:
    def __init__(self, bars: Dict[str, Bars], config: Optional[BacktestConfig] = None):
        self.bars = bars
        self.config = config or BacktestConfig()

    # ─── public API ───────────────────────────────────────────

    def run(self, headlines: List[ReplayHeadline], recorded: Optional[Dict[str, dict]] = None) -> BacktestResult:
        import asyncio
        return asyncio.run(self.run_async(headlines, recorded))

    async def run_async(self, headlines: List[ReplayHeadline],
                        recorded: Optional[Dict[str, dict]] = None) -> BacktestResult:
        original = cfg.MIN_CONFIDENCE
        if self.config.min_confidence is not None:
            cfg.MIN_CONFIDENCE = self.config.min_confidence
        try:
            return await self._run(headlines, recorded)
        finally:
            cfg.MIN_CONFIDENCE = original

    async def _run(self, headlines: List[ReplayHeadline], recorded: Optional[Dict[str, dict]]) -> BacktestResult:
        c = self.config
        now = [0.0]
        mgr = SignalManager(clock=lambda: now[0], persist=False, starting_equity=c.starting_equity)
        equity = c.starting_equity
        mgr.note_equity(equity)
        counters = {k: 0 for k in (
            "headlines", "filtered_out", "below_priority", "no_recorded_signal", "non_tradeable",
            "rejected_by_risk", "no_price_data", "no_entry_bar", "stale_entry_bar", "trades")}
        trades: List[Trade] = []
        pending: list = []                 # heap of (exit_ts, seq, Trade)
        seq = itertools.count()
        ordered = sorted(headlines, key=lambda h: h.ts)

        first_ts = ordered[0].ts if ordered else 0.0
        curve = [(first_ts, equity)]

        def settle(up_to: Optional[float]):
            nonlocal equity
            while pending and (up_to is None or pending[0][0] <= up_to):
                exit_ts, _, tr = heapq.heappop(pending)
                now[0] = exit_ts
                equity += tr.pnl
                mgr.on_trade_closed(tr.instrument, tr.pnl)
                mgr.note_equity(equity)
                curve.append((exit_ts, equity))

        for h in ordered:
            counters["headlines"] += 1
            settle(h.ts)                    # only exits that were already visible at headline time
            now[0] = h.ts

            sig = self._make_signal(h, recorded, counters)
            if sig is None:
                continue
            if not sig.is_tradeable:        # same pre-filter as the live trading dispatcher
                counters["non_tradeable"] += 1
                continue
            trade_signal = await mgr.process_signal(sig)
            while not mgr.signal_queue.empty():
                mgr.signal_queue.get_nowait()
            if trade_signal is None:
                counters["rejected_by_risk"] += 1
                continue

            bars = self.bars.get(sig.instrument)
            if bars is None:
                counters["no_price_data"] += 1
                continue
            fill_after = h.ts + c.latency_sec
            i0 = bars.first_index_after(fill_after)
            if i0 is None:
                counters["no_entry_bar"] += 1
                continue
            if c.max_entry_gap_bars is not None and bars.ts[i0] - fill_after > c.max_entry_gap_bars * bars.bar_sec:
                counters["stale_entry_bar"] += 1         # data hole: the next bar's price is not a fair fill
                continue

            trade = self._simulate_trade(trade_signal, sig, h, bars, i0)
            trades.append(trade)
            counters["trades"] += 1
            mgr.on_trade_opened(sig.instrument)          # live opens the moment the signal is approved
            heapq.heappush(pending, (trade.exit_ts, next(seq), trade))

        settle(None)
        return BacktestResult(
            config=c, trades=sorted(trades, key=lambda t: t.entry_ts), equity_curve=curve,
            ending_equity=equity, counters=counters,
            rejections=dict(mgr.stats["rejection_reasons"]),
            synthetic=bool(ordered) and all(h.synthetic for h in ordered),
        )

    # ─── signals ──────────────────────────────────────────────

    def _make_signal(self, h: ReplayHeadline, recorded: Optional[Dict[str, dict]], counters: dict):
        c = self.config
        analysis = analyze_headline_ex(h.title, h.source)
        category = h.category or analysis.category
        if c.signal_mode == "rules":
            if category is None:
                counters["filtered_out"] += 1       # no category matched / noise: never reaches the LLM live
                return None
            priority = h.priority
            if priority is None:
                priority = CATEGORY_PRIORITY.get(category, 1) if h.category else analysis.priority
        else:
            priority = h.priority
            if priority is None and category:
                priority = CATEGORY_PRIORITY.get(category, 1)
        # Same gate as the live trading dispatcher (unknown priority in recorded mode is let through).
        if priority is not None and priority < c.min_priority:
            counters["below_priority"] += 1
            return None

        if c.signal_mode == "recorded":
            rec = h.recorded or (recorded or {}).get(h.id)
            if rec is None:
                counters["no_recorded_signal"] += 1
                return None
            h_cat = category or ""
            hh = ReplayHeadline(**{**h.__dict__, "category": h_cat})
            sig = recorded_to_llm_signal(hh, rec)
            if sig is None:
                counters["no_recorded_signal"] += 1
            return sig

        return rules_signal(
            h.title, headline_id=h.id, source=h.source, category=category, priority=priority,
            impact=h.impact if h.impact is not None else analysis.impact,
            confirmations=h.confirmations, reliability=h.reliability,
            timestamp=iso_utc(h.ts), confidence_cap=c.rules_confidence_cap,
        )

    # ─── fills ────────────────────────────────────────────────

    def _simulate_trade(self, ts, sig, h: ReplayHeadline, bars: Bars, i0: int) -> Trade:
        c = self.config
        slip = c.slippage_bps / 1e4
        fee = c.fee_bps / 1e4
        long = ts.direction == "LONG"

        entry_ts = bars.ts[i0]
        fill = bars.open[i0] * (1 + slip if long else 1 - slip)
        stop, target = compute_sl_tp(ts.direction, fill, ts.stop_loss_pct, ts.take_profit_pct)
        qty = ts.position_size_usd / fill
        pos = Position(
            id=f"bt_{h.id}", signal_id=ts.signal_id, instrument=ts.instrument, symbol=ts.symbol,
            direction=ts.direction, entry_price=fill, quantity=qty, position_usd=ts.position_size_usd,
            stop_loss=stop, take_profit=target, high_watermark=fill,
        )

        exit_price, reason, exit_ts = None, None, None
        for i in range(i0, len(bars)):
            o, hi, lo, cl = bars.open[i], bars.high[i], bars.low[i], bars.close[i]
            # The stop in force is the one set BEFORE this bar (trailing moves only after evaluation).
            stop_hit = lo <= pos.stop_loss if long else hi >= pos.stop_loss
            tp_hit = hi >= pos.take_profit if long else lo <= pos.take_profit
            if stop_hit:                                   # stop wins when both are touched in one bar
                gap_fill = min(pos.stop_loss, o) if long else max(pos.stop_loss, o)
                exit_price = gap_fill * (1 - slip if long else 1 + slip)
                reason = "STOP_LOSS"
            elif tp_hit:
                exit_price, reason = pos.take_profit, "TAKE_PROFIT"
            else:
                pos.update_pnl(hi if long else lo)         # advance the high watermark with this bar's extreme
                ratchet_trailing_stop(pos)
                if bars.end(i) - entry_ts >= cfg.MAX_TRADE_DURATION_SEC:
                    exit_price = cl * (1 - slip if long else 1 + slip)
                    reason = "MAX_DURATION"
            if reason:
                exit_ts = bars.end(i)
                break
        if reason is None:
            exit_price = bars.close[-1] * (1 - slip if long else 1 + slip)
            reason, exit_ts = "END_OF_DATA", bars.end(len(bars) - 1)

        gross = (exit_price - fill) * qty if long else (fill - exit_price) * qty
        fees = fee * (fill * qty + exit_price * qty)
        pnl = gross - fees
        return Trade(
            id=pos.id, headline_id=h.id, headline=h.title, source=h.source or sig.source,
            category=sig.category, instrument=ts.instrument, direction=ts.direction,
            confidence=ts.confidence, signal_source=sig.signal_source, signal_ts=h.ts,
            entry_ts=entry_ts, exit_ts=exit_ts, entry_price=fill, exit_price=exit_price, quantity=qty,
            position_usd=ts.position_size_usd, stop_loss=stop, take_profit=target, reason=reason,
            gross_pnl=gross, fees=fees, pnl=pnl,
            pnl_pct=(pnl / ts.position_size_usd * 100.0) if ts.position_size_usd else 0.0,
        )
