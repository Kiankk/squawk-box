# Backtesting

`backtest/` replays historical headlines through the same code that runs live, then simulates fills
on historical bars. It answers "what would these rules have done on this data", under explicit and
conservative fill assumptions.

```
headline file ──> filters ──> signal ──> SignalManager ──> fill at NEXT bar open ──> bar-by-bar exits ──> metrics
 (CSV/JSONL)      (live)     rules or     (live risk        (fees + slippage)        stop first on ties     + HTML
                              recorded     gates, on
                                           simulated time)
```

## Quick start (synthetic demo)

```
python -m backtest --headlines backtest/sample/headlines.jsonl \
    --prices-source csv --prices backtest/sample/prices --min-confidence 0.6
```

`backtest/sample/` is **synthetic**: a seeded random walk with price moves planted after some
headlines and 30 fictional headlines (see `backtest/sample/README.md`). The console and the HTML report
carry a SYNTHETIC banner. Real output of the command above:

```
*** SYNTHETIC SAMPLE DATA - not real market history ***
trades            20   (wins 14, losses 6)
win rate          70.0%
profit factor     3.14
expectancy        $5.44 per trade (+0.901%)
total P&L         $108.86  (+1.09% of $10,000)
max drawdown      $18.51 (0.18%)
sharpe (daily)    22.64 over 4 day(s)  [too few days to be meaningful]   per-trade 0.52
fees paid         $11.00
avg hold          42.8 min
```

Those numbers demonstrate the harness. They say nothing about profitability; the dataset was built so
that roughly half the headlines "work".

Outputs (directory `--out`, default `backtest_out/`): `report.html` (self-contained, no external
assets), `trades.csv`, `equity_curve.csv`, `metrics.json`.

## Inputs

### Headlines: `.csv` or `.jsonl`

| Field | Required | Meaning |
|---|---|---|
| `timestamp` | yes | When the headline became known. ISO-8601 (`Z`/offset; naive means UTC), `YYYY-MM-DD HH:MM:SS` (UTC) or epoch seconds/milliseconds. |
| `title` (or `headline_text`, `headline`, `text`) | yes | The headline. |
| `source` | no | Source id or channel; used for the per-source breakdown. |
| `id` (or `headline_id`) | no | Key for `--signals-file`. Defaults to the row number. |
| `category`, `priority`, `impact`, `confirmations`, `reliability` | no | Override what the filters would compute. |
| `direction`, `instrument`, `confidence`, `urgency`, `magnitude`, `reasoning`, `signal_source` | no | A recorded signal (see "Recorded signals"). |
| `synthetic` | no | `true` marks demo rows; when every row is synthetic the report is bannered. |

### Prices

* `--prices-source csv --prices DIR`: one `<INSTRUMENT>.csv` per instrument (`BTC.csv`, `ES.csv`, ...)
  or a single CSV with an `instrument` column. Columns: `timestamp` (or `time`, `date`, `open_time`),
  `open`, `high`, `low`, `close`; `volume` is optional and ignored. Timestamps are bar **open** times.
  Rows are sorted and de-duplicated; unparseable or inconsistent bars (high below low, non-positive
  prices) are dropped. The bar length is the median spacing (override with `--bar-sec`).
* `--prices-source ccxt --exchange binance --timeframe 1m`: public OHLCV for BTC and ETH, fetched for
  the headline range plus one hour of margin and `MAX_TRADE_DURATION_SEC`. No keys are used. Other
  instruments have no ccxt data and are counted as `no_price_data`.

### Signals

* `--signals rules` (default): `rules_signal.py` computes direction, instrument and confidence from the
  filter output. Deterministic and free.
* `--signals recorded`: use LLM signals stored in the headline file (`direction` column) or in
  `--signals-file` (`.jsonl`/`.csv`, one row per `headline_id`). Headlines without a recorded signal are
  counted as `no_recorded_signal`. Recorded signals let you replay what the LLM actually said without
  paying for the model again.

The live rules fallback caps confidence at 0.70, below the 0.75 trading threshold, so it never trades by
default. A backtest of the rules would produce nothing, so the backtest raises the cap to
`--rules-cap` (default 0.95) and reports it. To explore how the threshold changes results use
`--min-confidence`; it overrides `MIN_CONFIDENCE` for the run only.

## Fill model and the no-lookahead rules

Each rule below has a test in `tests/test_backtest.py`.

1. **Next-bar-open entry.** A signal fills at the open of the first bar whose open time is *strictly
   after* `headline time + --latency-sec`. A headline inside bar *t*, or exactly at its open, never
   fills at bar *t*'s price. If that bar opens more than `--max-entry-gap-bars` bar-intervals (default 3)
   after `headline time + latency` - a hole in the price data - the fill is skipped and counted as
   `stale_entry_bar` instead of trading at a price from hours later (`0` disables the bound).
2. **Exits are visible at the bar's end.** If a stop or target is hit inside a bar, the position
   counts as open for the risk gates until that bar ends. A headline arriving mid-bar cannot use a
   slot that the same bar frees later.
3. **Stop first.** If one bar touches both the stop and the target, the stop fills. Stops that the
   market gaps through fill at the worse open, not at the stop price. Targets fill at the target price
   (no price improvement is assumed).
4. **Trailing stops apply from the next bar.** The best price of a bar is added to the high watermark
   only after that bar is evaluated, because the order of its high and low is unknowable.
5. **Costs.** Entries, stops, maximum-duration exits and end-of-data exits are market fills and pay
   `--slippage-bps` against you; targets are limit fills with none. Every fill pays `--fee-bps` of its
   notional. Defaults: 4 bps fee, 2 bps slippage.
6. **Same risk gates as live.** The real `SignalManager` runs on a simulated clock, so cooldowns, the
   signal throttle, the conflict window, the open-position cap, the daily trade cap and the daily loss
   circuit breaker (USD and percent) behave exactly as in production. Sizing, stops and targets come
   from the same code (`compute_sl_tp`, `ratchet_trailing_stop`).
7. **Position lifetime.** Positions close at the stop, the target, after `MAX_TRADE_DURATION_SEC`, or
   at the last bar (`END_OF_DATA`).

What it does not model: partial fills, order-book depth, funding rates, exchange downtime, borrowing
costs, and the real LLM's latency (use `--latency-sec` to approximate it).

## Metrics

| Metric | Definition |
|---|---|
| `trades`, `win_rate_pct` | Closed trades; share with net P&L above zero. |
| `profit_factor` | Gross profit / gross loss. `null` (printed `n/a`) when there are no losing trades. |
| `expectancy` | Mean net P&L per trade in dollars (`expectancy_pct`: mean P&L as % of position size). |
| `max_drawdown`, `max_drawdown_pct` | Largest peak-to-trough fall of the *realised* equity curve, sampled at each close only. Open-position (mark-to-market) losses between closes are **not** included, so intra-trade drawdown is understated and the figure should be read as a lower bound. |
| `sharpe_daily` | Mean over standard deviation of daily returns x sqrt(365), zero risk-free rate, UTC days from the first to the last close including idle days. `sharpe_days` is the sample size; below about 30 days it is not meaningful and the CLI says so. |
| `sharpe_per_trade` | Mean over standard deviation of per-trade % returns (not annualised). |
| `fees_paid`, `avg_hold_min`, `return_pct`, `total_pnl` | As named. |
| `by_category`, `by_source`, `by_instrument` | Trades, win rate, total P&L, expectancy and profit factor per group, best first. |
| `counters` | Why headlines did not become trades: `filtered_out`, `below_priority`, `no_recorded_signal`, `non_tradeable`, `rejected_by_risk`, `no_price_data`, `no_entry_bar`, `stale_entry_bar`. |
| `rejections` | The risk gate that rejected each signal (`SIGNAL_THROTTLE_...`, `MAX_POSITIONS_REACHED`, `DAILY_LOSS_LIMIT_HIT`, ...). |

## Backtesting your own live history

The engine records every signal that reaches the risk manager in `trading.db`. Export it:

```
python -m backtest.export --db trading.db --out replay.jsonl --since 2026-02-01 --until 2026-03-01
python -m backtest --headlines replay.jsonl --signals recorded --prices-source ccxt --exchange binance --timeframe 1m
```

Notes on the export:

* The timestamp is the row's `created_at` (UTC, when the signal was stored), never earlier than the
  headline itself, so replaying it cannot create lookahead.
* Only signals that cleared the tradeability pre-filter (direction, confidence, urgency) are stored, so
  the replay covers those signals, not every headline the LLM saw. Compare thresholds by lowering
  `--min-confidence`, not by expecting rejected headlines to appear.
* `signal_source` is exported, so `rules_fallback` rows stay distinguishable from LLM rows.
* `.csv` output is chosen by the file extension or `--format csv`.

Recorded replays still go through the current filters' priority gate and the current risk rules, so a
change in `trading_config.py` shows up in the result.

## Extending

* A new signal source: add a branch to `Backtester._make_signal` that returns an `LLMSignal`.
* A different fill model: only `Backtester._simulate_trade` knows about bars. Keep rule 1 (strictly
  later bar) and rule 3 (stop first) when you change it; the tests will tell you if you do not.
* Programmatic use:

```python
from backtest.data import load_headlines, load_price_dir
from backtest.engine import Backtester, BacktestConfig
from backtest.metrics import full_report

result = Backtester(load_price_dir("prices/"), BacktestConfig(fee_bps=5, min_confidence=0.7)).run(
    load_headlines("replay.jsonl"))
print(full_report(result)["summary"])
```
