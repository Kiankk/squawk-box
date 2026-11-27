"""Performance metrics for a finished backtest (pure functions over the trade list)."""

import math
import statistics
from collections import defaultdict
from typing import Dict, List, Optional

from signal_manager import utc_today

TRADING_DAYS_PER_YEAR = 365          # news + crypto trade every calendar day


def _profit_factor(pnls: List[float]) -> Optional[float]:
    gp = sum(p for p in pnls if p > 0)
    gl = -sum(p for p in pnls if p < 0)
    if gl == 0:
        return None                  # undefined (no losing trade); JSON-safe
    return gp / gl


def max_drawdown(curve: List[tuple]) -> tuple:
    """(max drawdown in $, max drawdown as % of the running peak) over the equity curve."""
    peak, worst_abs, worst_pct = None, 0.0, 0.0
    for _, eq in curve:
        peak = eq if peak is None else max(peak, eq)
        dd = peak - eq
        if dd > worst_abs:
            worst_abs = dd
        if peak > 0 and dd / peak * 100 > worst_pct:
            worst_pct = dd / peak * 100
    return worst_abs, worst_pct


def _daily_returns(trades, starting_equity: float) -> List[float]:
    by_day: Dict[str, float] = defaultdict(float)
    for t in trades:
        by_day[utc_today(t.exit_ts)] += t.pnl
    if not by_day:
        return []
    days = sorted(by_day)
    from datetime import date, timedelta
    d0, d1 = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    returns, equity, d = [], starting_equity, d0
    while d <= d1:
        pnl = by_day.get(d.isoformat(), 0.0)
        returns.append(pnl / equity if equity else 0.0)
        equity += pnl
        d += timedelta(days=1)
    return returns


def daily_sharpe(trades, starting_equity: float) -> Optional[float]:
    """
    Annualised Sharpe of DAILY returns (risk-free = 0). Days are UTC calendar days from the first to
    the last exit, with zero-return days included. None when fewer than 2 days or zero variance.
    """
    returns = _daily_returns(trades, starting_equity)
    if len(returns) < 2:
        return None
    sd = statistics.stdev(returns)
    if sd == 0:
        return None
    return statistics.mean(returns) / sd * math.sqrt(TRADING_DAYS_PER_YEAR)


def summarize(trades, starting_equity: float, curve: Optional[List[tuple]] = None) -> dict:
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    n = len(trades)
    curve = curve or [(0.0, starting_equity)]
    dd_abs, dd_pct = max_drawdown(curve)
    total = sum(pnls)
    per_trade_sharpe = None
    if n >= 2:
        sd = statistics.stdev(t.pnl_pct for t in trades)
        per_trade_sharpe = (statistics.mean(t.pnl_pct for t in trades) / sd) if sd else None
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / n * 100, 2) if n else 0.0,
        "profit_factor": _round(_profit_factor(pnls)),
        "expectancy": round(total / n, 4) if n else 0.0,                       # avg net P&L per trade ($)
        "expectancy_pct": round(sum(t.pnl_pct for t in trades) / n, 4) if n else 0.0,
        "avg_win": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "total_pnl": round(total, 4),
        "return_pct": round(total / starting_equity * 100, 4) if starting_equity else 0.0,
        "fees_paid": round(sum(t.fees for t in trades), 4),
        "max_drawdown": round(dd_abs, 4),
        "max_drawdown_pct": round(dd_pct, 4),
        "sharpe_daily": _round(daily_sharpe(trades, starting_equity)),
        "sharpe_days": len(_daily_returns(trades, starting_equity)),
        "sharpe_per_trade": _round(per_trade_sharpe),
        "avg_hold_min": round(sum(t.exit_ts - t.entry_ts for t in trades) / n / 60, 2) if n else 0.0,
        "starting_equity": starting_equity,
        "ending_equity": round(starting_equity + total, 4),
    }


def _round(v: Optional[float]) -> Optional[float]:
    return None if v is None or not math.isfinite(v) else round(v, 4)


def breakdown(trades, key: str) -> List[dict]:
    """Per-category / per-source / per-instrument table, best total P&L first."""
    groups: Dict[str, list] = defaultdict(list)
    for t in trades:
        groups[getattr(t, key) or "(none)"].append(t)
    rows = []
    for name, ts in groups.items():
        pnls = [t.pnl for t in ts]
        rows.append({
            key: name,
            "trades": len(ts),
            "win_rate_pct": round(sum(1 for p in pnls if p > 0) / len(ts) * 100, 2),
            "total_pnl": round(sum(pnls), 4),
            "expectancy": round(sum(pnls) / len(ts), 4),
            "profit_factor": _round(_profit_factor(pnls)),
        })
    rows.sort(key=lambda r: -r["total_pnl"])
    return rows


def full_report(result) -> dict:
    """Everything the CLI/HTML report prints, as plain JSON-serialisable data."""
    start = result.config.starting_equity
    return {
        "summary": summarize(result.trades, start, result.equity_curve),
        "by_category": breakdown(result.trades, "category"),
        "by_source": breakdown(result.trades, "source"),
        "by_instrument": breakdown(result.trades, "instrument"),
        "counters": result.counters,
        "rejections": result.rejections,
        "synthetic": result.synthetic,
    }
