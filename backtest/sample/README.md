# SYNTHETIC sample data

Everything in this directory is **invented**. It is not market data and it says nothing about real
profitability.

* `prices/*.csv` - 5-minute OHLCV bars for BTC, ES, GOLD and OIL over four days (from 2026-01-05, an
  arbitrary date). A seeded random walk with price moves *planted* after some of the headlines, roughly
  half of them in the signalled direction and half against it.
* `headlines.jsonl` - 30 fictional headlines (every row carries `"synthetic": true`), including two that
  the filters must drop (a listicle and an irrelevant story).
* `generate_sample.py` - deterministic generator (fixed seed); rerun it to regenerate identical files.

Run the demo from the repository root:

```
python -m backtest --headlines backtest/sample/headlines.jsonl --prices-source csv --prices backtest/sample/prices --min-confidence 0.6
```

The HTML report and console output carry a "SYNTHETIC SAMPLE DATA" banner whenever every replayed row is
marked synthetic.
