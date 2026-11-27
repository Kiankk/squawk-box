"""
Loading of replay inputs: headlines (CSV / JSONL), recorded signals and OHLCV bars
(CSV files or ccxt public data). All timestamps are normalised to UTC epoch seconds.
"""

import csv
import json
import math
import os
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from llm_engine import LLMSignal

SIGNAL_SOURCE_RECORDED = "recorded"


class DataError(ValueError):
    """Bad or unusable input data (message is meant for the CLI user)."""


# ═══════════════════════════════════════════════════════════════
#  Timestamps
# ═══════════════════════════════════════════════════════════════

_NUMERIC = re.compile(r"^-?\d+(\.\d+)?$")


def parse_ts(value) -> float:
    """
    ISO-8601 (with Z / offset; naive values are taken as UTC), 'YYYY-MM-DD HH:MM:SS' (sqlite)
    or epoch seconds / milliseconds -> UTC epoch seconds.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DataError("empty timestamp")
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        text = str(value).strip()
        if _NUMERIC.match(text):
            v = float(text)
        else:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            except ValueError as e:
                raise DataError(f"unparseable timestamp {value!r}") from e
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    return v / 1000.0 if v > 1e11 else v      # milliseconds -> seconds


def iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ═══════════════════════════════════════════════════════════════
#  Headlines
# ═══════════════════════════════════════════════════════════════

@dataclass
class ReplayHeadline:
    ts: float                         # when the headline (or its recorded signal) became known, UTC epoch
    title: str
    source: str = ""
    id: str = ""
    category: Optional[str] = None
    priority: Optional[int] = None
    impact: Optional[int] = None
    confirmations: int = 1
    reliability: Optional[float] = None
    synthetic: bool = False
    recorded: Optional[dict] = None   # recorded signal fields (direction, instrument, confidence, ...)


_TITLE_KEYS = ("title", "headline_text", "headline", "text")
_SIGNAL_KEYS = ("direction", "instrument", "confidence", "urgency", "magnitude", "reasoning", "signal_source")


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "t")


def _opt(row: dict, key: str):
    v = row.get(key)
    return None if v is None or (isinstance(v, str) and v.strip() == "") else v


def _row_to_headline(row: dict, lineno: int) -> ReplayHeadline:
    title = next((str(row[k]).strip() for k in _TITLE_KEYS if _opt(row, k) is not None), "")
    if not title:
        raise DataError(f"row {lineno}: missing headline text (one of {', '.join(_TITLE_KEYS)})")
    ts_raw = _opt(row, "timestamp") or _opt(row, "published") or _opt(row, "timestamp_utc") or _opt(row, "created_at")
    if ts_raw is None:
        raise DataError(f"row {lineno}: missing timestamp")
    try:
        ts = parse_ts(ts_raw)
    except DataError as e:
        raise DataError(f"row {lineno}: {e}") from e

    recorded = None
    if _opt(row, "direction") is not None:
        recorded = {k: row[k] for k in _SIGNAL_KEYS if _opt(row, k) is not None}

    def num(key, cast):
        v = _opt(row, key)
        if v is None:
            return None
        try:
            return cast(float(v)) if cast is int else cast(v)
        except (TypeError, ValueError) as e:
            raise DataError(f"row {lineno}: bad {key} {v!r}") from e

    return ReplayHeadline(
        ts=ts, title=title,
        source=str(_opt(row, "source") or ""),
        id=str(_opt(row, "id") or _opt(row, "headline_id") or f"row{lineno}"),
        category=_opt(row, "category"),
        priority=num("priority", int), impact=num("impact", int),
        confirmations=num("confirmations", int) or 1,
        reliability=num("reliability", float),
        synthetic=_truthy(row.get("synthetic", "")),
        recorded=recorded,
    )


def load_headlines(path: str) -> List[ReplayHeadline]:
    """Load a .csv or .jsonl replay file, sorted by time (stable)."""
    if not os.path.isfile(path):
        raise DataError(f"headlines file not found: {path}")
    rows: List[dict] = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        if path.lower().endswith((".jsonl", ".ndjson")):
            for n, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise DataError(f"{path}:{n}: invalid JSON ({e.msg})") from e
        elif path.lower().endswith(".csv"):
            rows = list(csv.DictReader(fh))
        else:
            raise DataError("headlines file must be .csv or .jsonl")
    out = [_row_to_headline(r, i + 1) for i, r in enumerate(rows)]
    out.sort(key=lambda h: h.ts)
    return out


def load_recorded_signals(path: str) -> Dict[str, dict]:
    """Recorded signals file (.jsonl/.csv) keyed by headline id."""
    if not os.path.isfile(path):
        raise DataError(f"signals file not found: {path}")
    with open(path, encoding="utf-8-sig", newline="") as fh:
        if path.lower().endswith((".jsonl", ".ndjson")):
            rows = [json.loads(line) for line in fh if line.strip()]
        else:
            rows = list(csv.DictReader(fh))
    out = {}
    for r in rows:
        hid = _opt(r, "headline_id") or _opt(r, "id")
        if hid is None or _opt(r, "direction") is None:
            raise DataError("signals file rows need headline_id (or id) and direction")
        out[str(hid)] = {k: r[k] for k in _SIGNAL_KEYS if _opt(r, k) is not None}
    return out


def recorded_to_llm_signal(h: ReplayHeadline, rec: dict) -> Optional[LLMSignal]:
    """Build an LLMSignal from recorded fields; None if the record is unusable."""
    direction = str(rec.get("direction", "")).upper()
    if direction not in ("LONG", "SHORT", "NO_TRADE"):
        return None
    try:
        conf = float(rec.get("confidence", 0.0))
    except (TypeError, ValueError):
        return None
    return LLMSignal(
        direction=direction, instrument=str(rec.get("instrument", "")).upper(),
        confidence=max(0.0, min(1.0, conf)),
        urgency=str(rec.get("urgency", "IMMEDIATE")).upper(),
        magnitude=str(rec.get("magnitude", "MEDIUM")).upper(),
        reasoning=str(rec.get("reasoning", ""))[:300],
        headline_text=h.title, headline_id=h.id, source=h.source,
        category=h.category or "", timestamp=iso_utc(h.ts),
        signal_source=str(rec.get("signal_source") or SIGNAL_SOURCE_RECORDED),
    )


# ═══════════════════════════════════════════════════════════════
#  OHLCV bars
# ═══════════════════════════════════════════════════════════════

@dataclass
class Bars:
    """Chronological OHLCV bars for one instrument; `ts` are bar OPEN times."""
    instrument: str
    ts: List[float] = field(default_factory=list)
    open: List[float] = field(default_factory=list)
    high: List[float] = field(default_factory=list)
    low: List[float] = field(default_factory=list)
    close: List[float] = field(default_factory=list)
    bar_sec: float = 60.0

    def __len__(self):
        return len(self.ts)

    def end(self, i: int) -> float:
        return self.ts[i] + self.bar_sec

    def first_index_after(self, t: float, max_gap_sec: Optional[float] = None) -> Optional[int]:
        """Index of the first bar whose OPEN time is strictly after t (None if there is none).
        With `max_gap_sec`, a bar opening more than that many seconds after t is treated as stale
        (a hole in the data) and None is returned instead of filling at a price from far in the future."""
        lo, hi = 0, len(self.ts)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.ts[mid] > t:
                hi = mid
            else:
                lo = mid + 1
        if lo >= len(self.ts):
            return None
        if max_gap_sec is not None and self.ts[lo] - t > max_gap_sec:
            return None
        return lo


def make_bars(instrument: str, rows: Iterable[tuple], bar_sec: Optional[float] = None) -> Bars:
    """rows: (ts, open, high, low, close). Sorts, dedupes, drops invalid bars; infers the bar size."""
    clean: Dict[float, tuple] = {}
    for ts, o, h, l, c in rows:
        vals = (o, h, l, c)
        if any(v is None or not math.isfinite(v) or v <= 0 for v in vals):
            continue
        if h < max(o, c, l) - 1e-12 or l > min(o, c, h) + 1e-12:
            continue
        clean[ts] = (o, h, l, c)
    if not clean:
        raise DataError(f"{instrument}: no valid OHLCV bars")
    ts_sorted = sorted(clean)
    bars = Bars(instrument)
    for t in ts_sorted:
        o, h, l, c = clean[t]
        bars.ts.append(t); bars.open.append(o); bars.high.append(h); bars.low.append(l); bars.close.append(c)  # noqa: E702
    if bar_sec:
        bars.bar_sec = float(bar_sec)
    elif len(ts_sorted) > 1:
        bars.bar_sec = float(statistics.median(b - a for a, b in zip(ts_sorted, ts_sorted[1:])))
    return bars


_COLS = {
    "ts": ("timestamp", "time", "date", "datetime", "open_time", "t"),
    "open": ("open", "o"), "high": ("high", "h"), "low": ("low", "l"), "close": ("close", "c"),
}


def _col(header: List[str], key: str) -> Optional[int]:
    low = [h.strip().lower() for h in header]
    for name in _COLS[key]:
        if name in low:
            return low.index(name)
    return None


def load_csv_bars(path: str, instrument: str, bar_sec: Optional[float] = None) -> Bars:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            raise DataError(f"{path}: empty file")
        idx = {k: _col(header, k) for k in _COLS}
        missing = [k for k, v in idx.items() if v is None]
        if missing:
            raise DataError(f"{path}: missing column(s) {missing}; need timestamp,open,high,low,close")
        rows = []
        for rec in reader:
            if not rec or all(not c.strip() for c in rec):
                continue
            try:
                rows.append((parse_ts(rec[idx["ts"]]), float(rec[idx["open"]]), float(rec[idx["high"]]),
                             float(rec[idx["low"]]), float(rec[idx["close"]])))
            except (ValueError, IndexError, DataError):
                continue                      # unparseable row: skipped (make_bars rejects an all-bad file)
    return make_bars(instrument, rows, bar_sec)


def load_price_dir(path: str, bar_sec: Optional[float] = None) -> Dict[str, Bars]:
    """A directory with one CSV per instrument (BTC.csv, ES.csv, ...) or a single CSV with an `instrument` column."""
    if os.path.isdir(path):
        out = {}
        for name in sorted(os.listdir(path)):
            if name.lower().endswith(".csv"):
                inst = os.path.splitext(name)[0].upper()
                out[inst] = load_csv_bars(os.path.join(path, name), inst, bar_sec)
        if not out:
            raise DataError(f"no *.csv price files in {path}")
        return out
    if os.path.isfile(path):
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames or "instrument" not in [f.lower() for f in reader.fieldnames]:
                raise DataError(f"{path}: a single prices file needs an 'instrument' column "
                                "(or pass a directory of <INSTRUMENT>.csv files)")
            fields = {f.lower(): f for f in reader.fieldnames}
            grouped: Dict[str, list] = {}
            for rec in reader:
                try:
                    ts = parse_ts(rec[next(fields[n] for n in _COLS["ts"] if n in fields)])
                    o, h, l, c = (float(rec[next(fields[n] for n in _COLS[k] if n in fields)])
                                  for k in ("open", "high", "low", "close"))
                except (ValueError, KeyError, StopIteration, DataError):
                    continue
                grouped.setdefault(rec[fields["instrument"]].strip().upper(), []).append((ts, o, h, l, c))
        return {inst: make_bars(inst, rows, bar_sec) for inst, rows in grouped.items()}
    raise DataError(f"prices path not found: {path}")


# --- ccxt public OHLCV (crypto only) --------------------------------------

CCXT_SYMBOLS = {"BTC": "BTC/USDT", "ETH": "ETH/USDT"}


def fetch_ccxt_bars(exchange, instrument: str, timeframe: str, since_ms: int, until_ms: int,
                    limit: int = 1000) -> Bars:
    """
    Page through `exchange.fetch_ohlcv` (a synchronous ccxt exchange; public endpoint, no keys)
    for [since_ms, until_ms]. The exchange object is injected so tests never touch the network.
    """
    symbol = CCXT_SYMBOLS.get(instrument)
    if symbol is None:
        raise DataError(f"ccxt prices are only supported for {sorted(CCXT_SYMBOLS)}; got {instrument}")
    tf_ms = int(exchange.parse_timeframe(timeframe) * 1000)
    rows, cursor = [], since_ms
    while cursor < until_ms:
        batch = exchange.fetch_ohlcv(symbol, timeframe, cursor, limit)
        if not batch:
            break
        for ts, o, h, l, c, *_ in batch:
            if ts <= until_ms:
                rows.append((ts / 1000.0, float(o), float(h), float(l), float(c)))
        nxt = batch[-1][0] + tf_ms
        if nxt <= cursor:
            break
        cursor = nxt
    return make_bars(instrument, rows, tf_ms / 1000.0)
