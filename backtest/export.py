"""
Export the signals recorded in trading.db to the backtest replay format.

    python -m backtest.export --db trading.db --out replay.jsonl [--since 2026-01-01] [--until 2026-02-01] [--format csv]

What is in the database: every signal the risk manager received, with the LLM (or rules) verdict.
Only signals that passed the tradeability pre-filter reach the database, so the export is a replay of
*those* signals; it cannot reproduce headlines the LLM rejected. The timestamp column is the row's
created_at (UTC, when the signal was recorded), which is never earlier than the headline itself, so
replaying it cannot introduce lookahead.
"""

import argparse
import csv
import json
import os
import sqlite3
import sys
from typing import List, Optional

from backtest.data import DataError, iso_utc, parse_ts
from filters import CATEGORY_PRIORITY

FIELDS = [
    "timestamp", "id", "title", "source", "category", "priority", "direction", "instrument", "confidence",
    "urgency", "magnitude", "reasoning", "signal_source",
]


def export_signals(db_path: str, since: Optional[str] = None, until: Optional[str] = None) -> List[dict]:
    if not os.path.isfile(db_path):
        raise DataError(f"database not found: {db_path}")
    uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as e:
        raise DataError(f"cannot open {db_path}: {e}") from e
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
        if not cols:
            raise DataError(f"{db_path} has no signals table")
        src_expr = "signal_source" if "signal_source" in cols else "'llm' AS signal_source"
        rows = conn.execute(
            f"SELECT id, headline_id, created_at, timestamp, headline_text, source, category, direction, "
            f"instrument, confidence, urgency, magnitude, reasoning, {src_expr} FROM signals "
            f"ORDER BY created_at, rowid"
        ).fetchall()
    except sqlite3.Error as e:
        raise DataError(f"cannot read signals from {db_path}: {e}") from e
    finally:
        conn.close()

    lo = parse_ts(since) if since else None
    hi = parse_ts(until) if until else None
    out = []
    for r in rows:
        ts = parse_ts(r["created_at"])             # sqlite datetime('now') is UTC
        if (lo is not None and ts < lo) or (hi is not None and ts >= hi):
            continue
        out.append({
            "timestamp": iso_utc(ts),
            "id": r["headline_id"] or r["id"],
            "title": r["headline_text"] or "",
            "source": r["source"] or "",
            "category": r["category"] or "",
            "priority": CATEGORY_PRIORITY.get(r["category"] or "", ""),
            "direction": r["direction"],
            "instrument": r["instrument"],
            "confidence": r["confidence"],
            "urgency": r["urgency"] or "",
            "magnitude": r["magnitude"] or "",
            "reasoning": r["reasoning"] or "",
            "signal_source": r["signal_source"] or "llm",
        })
    return out


def write_rows(rows: List[dict], path: str, fmt: Optional[str] = None):
    fmt = fmt or ("csv" if path.lower().endswith(".csv") else "jsonl")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        if fmt == "csv":
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        else:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backtest.export", description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=None, help="SQLite file (default: trading_config.DB_PATH)")
    ap.add_argument("--out", required=True, help="Output file (.jsonl or .csv)")
    ap.add_argument("--since", help="Only signals recorded at/after this UTC time")
    ap.add_argument("--until", help="Only signals recorded before this UTC time")
    ap.add_argument("--format", choices=("jsonl", "csv"))
    args = ap.parse_args(argv)
    try:
        if args.db is None:
            import trading_config as cfg
            args.db = cfg.DB_PATH
        rows = export_signals(args.db, args.since, args.until)
    except DataError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    write_rows(rows, args.out, args.format)
    print(f"exported {len(rows)} signals to {args.out}")
    if not rows:
        print("note: no signals matched; the database only holds signals once the engine has run", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
