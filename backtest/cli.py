"""Command line interface: python -m backtest ..."""

import argparse
import json
import sys
from typing import List, Optional

import trading_config as cfg
from backtest.data import (
    CCXT_SYMBOLS, DataError, fetch_ccxt_bars, iso_utc, load_headlines, load_price_dir, load_recorded_signals,
)
from backtest.engine import Backtester, BacktestConfig
from backtest.metrics import full_report
from backtest.report import write_outputs


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m backtest",
        description="Replay historical headlines through the Squawk Box filters, signals, risk rules and a "
                    "bar-by-bar fill simulator (next-bar-open fills, stop-first on ambiguous bars).",
    )
    p.add_argument("--headlines", required=True, help="Replay file: .csv or .jsonl (see docs/BACKTESTING.md)")
    p.add_argument("--prices-source", choices=("csv", "ccxt"), default="csv")
    p.add_argument("--prices", help="csv source: directory of <INSTRUMENT>.csv files, or one CSV with an "
                                    "'instrument' column")
    p.add_argument("--bar-sec", type=float, help="Override the bar length in seconds (default: inferred)")
    p.add_argument("--exchange", default="binance", help="ccxt source: exchange id for PUBLIC data (no keys)")
    p.add_argument("--timeframe", default="1m", help="ccxt source: candle timeframe")
    p.add_argument("--signals", choices=("rules", "recorded"), default="rules",
                   help="rules: deterministic signals from the filters; recorded: LLM signals stored in the "
                        "replay file (or --signals-file)")
    p.add_argument("--signals-file", help="Recorded signals (.jsonl/.csv) keyed by headline_id; implies --signals recorded")
    p.add_argument("--rules-cap", type=float, default=0.95,
                   help="Confidence cap for rules signals in the backtest (live fallback uses a lower cap)")
    p.add_argument("--min-priority", type=int, default=cfg.MIN_PRIORITY_FOR_TRADING)
    p.add_argument("--min-confidence", type=float, default=None,
                   help=f"Override MIN_CONFIDENCE ({cfg.MIN_CONFIDENCE}) for this run, e.g. to sweep thresholds")
    p.add_argument("--fee-bps", type=float, default=4.0, help="Fee per side in basis points of notional")
    p.add_argument("--slippage-bps", type=float, default=2.0, help="Adverse slippage on market fills, bps")
    p.add_argument("--latency-sec", type=float, default=0.0, help="Delay before the earliest possible fill")
    p.add_argument("--max-entry-gap-bars", type=float, default=3.0,
                   help="Skip a fill when the next bar opens more than this many bar-intervals after "
                        "headline + latency (data gap); 0 disables the bound")
    p.add_argument("--starting-equity", type=float, default=cfg.PAPER_STARTING_EQUITY)
    p.add_argument("--out", default="backtest_out", help="Output directory")
    p.add_argument("--json", action="store_true", help="Print the full metrics JSON instead of the text summary")
    return p


def _fmt_pf(v) -> str:
    return "n/a" if v is None else f"{v:.2f}"


def format_summary(result) -> str:
    rep = full_report(result)
    s = rep["summary"]
    lines = []
    if result.synthetic:
        lines.append("*** SYNTHETIC SAMPLE DATA - not real market history ***")
    lines += [
        f"trades            {s['trades']}   (wins {s['wins']}, losses {s['losses']})",
        f"win rate          {s['win_rate_pct']:.1f}%",
        f"profit factor     {_fmt_pf(s['profit_factor'])}",
        f"expectancy        ${s['expectancy']:,.2f} per trade ({s['expectancy_pct']:+.3f}%)",
        f"total P&L         ${s['total_pnl']:,.2f}  ({s['return_pct']:+.2f}% of ${s['starting_equity']:,.0f})",
        f"max drawdown      ${s['max_drawdown']:,.2f} ({s['max_drawdown_pct']:.2f}%)",
        f"sharpe (daily)    {_fmt_pf(s['sharpe_daily'])} over {s['sharpe_days']} day(s)"
        + ("  [too few days to be meaningful]" if s['sharpe_days'] < 30 else "")
        + f"   per-trade {_fmt_pf(s['sharpe_per_trade'])}",
        f"fees paid         ${s['fees_paid']:,.2f}",
        f"avg hold          {s['avg_hold_min']:.1f} min",
    ]
    for title, key, col in (("by category", "by_category", "category"), ("by source", "by_source", "source")):
        lines.append(f"\n{title}:")
        for r in rep[key]:
            lines.append(f"  {str(r[col]):<22} n={r['trades']:<3} win={r['win_rate_pct']:>5.1f}%  "
                         f"pnl=${r['total_pnl']:>9,.2f}  exp=${r['expectancy']:>8,.2f}  pf={_fmt_pf(r['profit_factor'])}")
    lines.append("\npipeline: " + ", ".join(f"{k}={v}" for k, v in result.counters.items()))
    if result.rejections:
        lines.append("risk rejections: " + ", ".join(f"{k}={v}" for k, v in sorted(result.rejections.items())))
    return "\n".join(lines)


def _load_bars(args, headlines):
    if args.prices_source == "csv":
        if not args.prices:
            raise DataError("--prices is required with --prices-source csv")
        return load_price_dir(args.prices, args.bar_sec)
    import ccxt
    try:
        exchange = getattr(ccxt, args.exchange)({"enableRateLimit": True})
    except AttributeError as e:
        raise DataError(f"unknown ccxt exchange '{args.exchange}'") from e
    if not headlines:
        raise DataError("no headlines to replay")
    since = int((headlines[0].ts - 3600) * 1000)
    until = int((headlines[-1].ts + cfg.MAX_TRADE_DURATION_SEC + 3600) * 1000)
    bars = {}
    for inst in sorted(CCXT_SYMBOLS):
        bars[inst] = fetch_ccxt_bars(exchange, inst, args.timeframe, since, until)
        print(f"fetched {len(bars[inst])} {args.timeframe} bars for {inst} "
              f"({iso_utc(bars[inst].ts[0])} .. {iso_utc(bars[inst].ts[-1])})", file=sys.stderr)
    print("note: ccxt supplies crypto only; signals on other instruments are counted as no_price_data",
          file=sys.stderr)
    return bars


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        headlines = load_headlines(args.headlines)
        recorded = load_recorded_signals(args.signals_file) if args.signals_file else None
        mode = "recorded" if (args.signals_file or args.signals == "recorded") else "rules"
        bars = _load_bars(args, headlines)
    except DataError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    config = BacktestConfig(
        starting_equity=args.starting_equity, fee_bps=args.fee_bps, slippage_bps=args.slippage_bps,
        latency_sec=args.latency_sec,
        max_entry_gap_bars=args.max_entry_gap_bars or None, signal_mode=mode, rules_confidence_cap=args.rules_cap,
        min_priority=args.min_priority, min_confidence=args.min_confidence,
    )
    result = Backtester(bars, config).run(headlines, recorded)
    params = {"headlines": args.headlines, "prices": args.prices or args.exchange, "signals": mode,
              "fee_bps": args.fee_bps, "slippage_bps": args.slippage_bps,
              "min_confidence": args.min_confidence if args.min_confidence is not None else cfg.MIN_CONFIDENCE}
    paths = write_outputs(result, args.out, params)
    if args.json:
        print(json.dumps(full_report(result), indent=2))
    else:
        print(format_summary(result))
        print("\nwrote: " + ", ".join(paths.values()))
    return 0
