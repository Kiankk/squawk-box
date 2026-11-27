"""
Generates the SYNTHETIC demo dataset in this directory (prices/*.csv and headlines.jsonl).

EVERYTHING HERE IS INVENTED. Prices are a seeded random walk with price moves planted after some
headlines, headlines are fictional, dates are arbitrary. It exists to demonstrate and test the
backtest harness; it says nothing about real markets or about profitability.

    python backtest/sample/generate_sample.py

The output is deterministic (fixed seed), so regenerating it yields identical files.
"""

import csv
import json
import os
import random
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SEED = 20260105
START = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
DAYS = 4
BAR_SEC = 300                                  # 5-minute bars

# instrument: (start price, per-bar volatility, stop-loss % used by the risk rules)
INSTRUMENTS = {
    "BTC": (42000.0, 0.0012, 2.0),
    "ES": (4800.0, 0.0004, 0.8),
    "GOLD": (2050.0, 0.0004, 1.5),
    "OIL": (74.0, 0.0008, 2.0),
}

# (minutes after START, source id, title, intended instrument, intended direction)
HEADLINES = [
    (190, "fed_press", "Fed announces surprise emergency rate cut, stocks surge", "ES", "LONG"),
    (410, "coindesk", "Bitcoin surges after SEC approves spot ETF", "BTC", "LONG"),
    (545, "reuters_biz", "War escalates as missile strike hits capital, markets plunge", "GOLD", "LONG"),
    (700, "cnbc_top", "5 stocks to buy now before the market rallies", None, None),            # noise: filtered
    (815, "coindesk", "Major crypto exchange hacked, bitcoin plunges", "BTC", "SHORT"),
    (960, "reuters_biz", "OPEC announces surprise production cut, oil jumps", "OIL", "LONG"),
    (1120, "fed_press", "Fed signals more rate hikes ahead, markets tumble", "ES", "SHORT"),
    (1290, "marketwatch_top", "Local bakery wins regional award", None, None),                # no category: filtered
    (1450, "coindesk", "Bitcoin rallies as institutional inflows surge", "BTC", "LONG"),
    (1600, "reuters_biz", "Ceasefire collapses as troops invade, oil plunges", "OIL", "SHORT"),
    (1770, "fed_press", "Fed holds rates steady, stocks rally on dovish tone", "ES", "LONG"),
    (1930, "reuters_biz", "Gold soars to record high as safe-haven demand surges", "GOLD", "LONG"),
    (2110, "coindesk", "Bitcoin plunges as regulators ban crypto exchange", "BTC", "SHORT"),
    (2290, "cnbc_top", "Fed cuts rates in emergency move, stocks soar", "ES", "LONG"),
    (2455, "reuters_biz", "OPEC agrees surprise output hike, oil tumbles", "OIL", "SHORT"),
    (2620, "fed_press", "Fed raises rates unexpectedly, stocks plunge", "ES", "SHORT"),
    (2790, "coindesk", "Bitcoin jumps as ETF inflows hit record", "BTC", "LONG"),
    (2950, "reuters_biz", "Gold tumbles as Fed signals rate hikes", "GOLD", "SHORT"),
    (3120, "fed_press", "Fed approves surprise rate cut, equities surge", "ES", "LONG"),
    (3300, "coindesk", "Bitcoin tumbles as crypto exchange halts withdrawals", "BTC", "SHORT"),
    (3480, "reuters_biz", "Oil surges as OPEC announces production cut", "OIL", "LONG"),
    (3650, "fed_press", "Fed signals aggressive rate hikes, stocks tumble", "ES", "SHORT"),
    (3820, "coindesk", "Bitcoin soars after surprise ETF approval", "BTC", "LONG"),
    (4000, "reuters_biz", "War erupts: airstrikes hit capital, markets plunge", "GOLD", "LONG"),
    (4170, "fed_press", "Fed delivers emergency rate cut, stocks rally", "ES", "LONG"),
    (4350, "coindesk", "Crypto crackdown: bitcoin falls as ban announced", "BTC", "SHORT"),
    (4520, "reuters_biz", "OPEC announces production cut, oil jumps", "OIL", "LONG"),
    (4700, "fed_press", "Fed raises rates unexpectedly, stocks tumble", "ES", "SHORT"),
    (4880, "reuters_biz", "Gold slides as risk appetite returns", "GOLD", "SHORT"),
    (5050, "coindesk", "Bitcoin plunges as exchange hack drains reserves", "BTC", "SHORT"),
]


def main():
    rng = random.Random(SEED)
    n_bars = DAYS * 24 * 3600 // BAR_SEC
    bar_ts = [START + timedelta(seconds=i * BAR_SEC) for i in range(n_bars)]

    # Planted post-headline drift: ~half of the headlines "work", the rest reverse against the signal.
    drift = {inst: [0.0] * n_bars for inst in INSTRUMENTS}
    rows = []
    for minute, source, title, inst, direction in HEADLINES:
        ts = START + timedelta(minutes=minute, seconds=rng.choice((0, 0, 17, 41)))   # some land exactly on a bar open
        row = {"timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "id": f"syn{len(rows) + 1:03d}", "source": source,
               "title": title, "synthetic": True}
        if inst:
            works = rng.random() < 0.5
            sl = INSTRUMENTS[inst][2]
            sign = 1 if direction == "LONG" else -1
            start_i = int((ts - START).total_seconds() // BAR_SEC) + 1
            span, total = (8, 1.7 * sl) if works else (5, -1.3 * sl)
            for k in range(span):
                if start_i + k < n_bars:
                    drift[inst][start_i + k] += sign * total / 100.0 / span
        rows.append(row)

    os.makedirs(os.path.join(HERE, "prices"), exist_ok=True)
    for inst, (p0, vol, _) in INSTRUMENTS.items():
        price = p0
        with open(os.path.join(HERE, "prices", f"{inst}.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
            for i, ts in enumerate(bar_ts):
                o = price
                c = o * (1 + rng.gauss(0, vol) + drift[inst][i])
                hi = max(o, c) * (1 + abs(rng.gauss(0, vol / 2)))
                lo = min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
                w.writerow([ts.strftime("%Y-%m-%dT%H:%M:%SZ"), f"{o:.4f}", f"{hi:.4f}", f"{lo:.4f}", f"{c:.4f}",
                            rng.randint(100, 5000)])
                price = c

    with open(os.path.join(HERE, "headlines.jsonl"), "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    print(f"wrote {len(rows)} headlines and {len(INSTRUMENTS)} price files (SYNTHETIC) to {HERE}")


if __name__ == "__main__":
    main()
