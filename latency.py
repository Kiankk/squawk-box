# latency.py
"""
Latency instrumentation: how fast do we learn about a story, and how long do we take to show it?

Two different things are measured and they must not be confused:

* ``detect_lag_ms``  = first-seen minus the source's own published time. This is how stale a story
  already was when we first received it. It depends on the source's publishing delay, its CDN/cache
  and our polling interval. It is only computed when the published time is trustworthy.
* ``pipeline_ms``    = broadcast minus first-seen. How long our own pipeline (parse, classify, dedup,
  queue, WebSocket push) took. The LLM is deliberately not part of this number.

Per-source statistics (median / p90 detect lag, "first-to-report" rate across dedup clusters) are
computed from an in-memory working set that is persisted to SQLite by a background write-behind
flusher, so the hot path never waits on the database and the numbers survive restarts.

All timestamps are wall-clock epoch milliseconds (``time.time()``). Wall-clock steps (NTP) can
distort a single sample by the size of the step; over thousands of samples medians and p90s are
robust to that. Published times have one-second resolution, so a detect lag carries about +/-1 s of
resolution error on top of any clock offset between the source's clock and ours.
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

logger = logging.getLogger("squawkbox.latency")

# Pipeline stages in the order they happen for one headline. "signalled" is the first signal produced
# for it (DATA_RELEASE, LLM or rules fallback) and normally comes after "broadcast".
STAGES = ("ingested", "classified", "deduped", "broadcast", "signalled")

# A published time later than first-seen by more than this is a clock/timezone error, not news from the future.
FUTURE_TOLERANCE_MS = 120_000
# Below this many contested stories / lag samples a source's numbers are flagged as low-sample.
MIN_SAMPLE = 10
_DAY_MS = 86_400_000


def max_lag_ms() -> float:
    """Detect lags above this are treated as backlog/stale items, not detection latency."""
    return float(os.getenv("SQUAWK_LATENCY_MAX_LAG_SEC", "3600")) * 1000.0


def retention_ms() -> float:
    return float(os.getenv("SQUAWK_LATENCY_RETENTION_HOURS", "168")) * 3_600_000.0


# ─── clock (injectable for tests) ───────────────────────────────

def _wall_ms() -> float:
    return time.time() * 1000.0


_clock: Callable[[], float] = _wall_ms


def now_ms() -> float:
    return _clock()


def set_clock(fn: Optional[Callable[[], float]]) -> Callable[[], float]:
    """Replace the millisecond clock (tests). Returns the previous one; None restores the wall clock."""
    global _clock
    previous = _clock
    _clock = fn or _wall_ms
    return previous


# ─── pure helpers ───────────────────────────────────────────────

def iso_to_ms(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000.0


def ms_to_iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds")


def compute_detect_lag(published_ms: Optional[float], first_seen_ms: float,
                       max_lag: Optional[float] = None) -> Optional[int]:
    """
    Detect lag in ms, or None when the published time cannot be trusted:
      * missing,
      * exactly midnight UTC (a date-only value, not a time),
      * later than first-seen by more than FUTURE_TOLERANCE_MS (clock or timezone error),
      * older than max_lag (a backlog item from a first poll, not a detection delay).
    Small negative values (within tolerance) are clamped to 0.
    """
    if published_ms is None:
        return None
    if published_ms % _DAY_MS == 0:
        return None
    lag = first_seen_ms - published_ms
    if lag < -FUTURE_TOLERANCE_MS:
        return None
    if lag > (max_lag if max_lag is not None else max_lag_ms()):
        return None
    return int(round(max(0.0, lag)))


def percentile(sorted_values: List[float], p: float) -> Optional[float]:
    """Linear-interpolation percentile (p in 0..100) of an already sorted list; None when empty."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (len(sorted_values) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo))


def _summ(values: List[float]) -> dict:
    s = sorted(values)
    med, p90 = percentile(s, 50), percentile(s, 90)
    return {"n": len(s), "median_ms": None if med is None else round(med),
            "p90_ms": None if p90 is None else round(p90)}


# ─── data ───────────────────────────────────────────────────────

@dataclass
class StoryReport:
    """One source's first report of one story (story = a dedup cluster)."""
    story_id: str
    source_id: str
    first_seen_ms: float
    published_ms: Optional[float] = None
    detect_lag_ms: Optional[int] = None      # None = published time missing or not trustworthy

    @property
    def reported_at_ms(self) -> float:
        """When the source reported it: its published time when trustworthy, else when we first saw it."""
        if self.detect_lag_ms is not None and self.published_ms is not None:
            return min(self.published_ms, self.first_seen_ms)
        return self.first_seen_ms


@dataclass
class LatencyRecord:
    headline_id: str
    source_id: str
    category: str = ""
    priority: int = 0
    title: str = ""
    first_seen_ms: float = 0.0
    published_ms: Optional[float] = None
    detect_lag_ms: Optional[int] = None
    stamps: Dict[str, float] = field(default_factory=dict)
    pipeline_ms: Optional[float] = None       # broadcast - first_seen
    signal_ms: Optional[float] = None         # signalled - first_seen

    def to_dict(self) -> dict:
        return {
            "headline_id": self.headline_id, "source_id": self.source_id, "category": self.category,
            "priority": self.priority, "title": self.title,
            "first_seen": ms_to_iso(self.first_seen_ms),
            "published": ms_to_iso(self.published_ms) if self.published_ms is not None else None,
            "detect_lag_ms": self.detect_lag_ms, "pipeline_ms": self.pipeline_ms,
            "signal_ms": self.signal_ms,
            "stamps_ms_after_first_seen": {k: round(v - self.first_seen_ms, 1) for k, v in self.stamps.items()},
        }


class LatencyTracker:
    """Bounded in-memory working set + dirty tracking for write-behind persistence."""

    def __init__(self, max_records: int = 5000, max_stories: int = 5000):
        self.max_records = max_records
        self.max_stories = max_stories
        self.records: "OrderedDict[str, LatencyRecord]" = OrderedDict()
        self.stories: "OrderedDict[str, Dict[str, StoryReport]]" = OrderedDict()
        self._dirty_records: set = set()
        self._dirty_reports: set = set()      # (story_id, source_id)

    # --- recording (hot path: pure in-memory) -----------------

    def note_report(self, story_id: str, headline) -> Optional[StoryReport]:
        """Register `headline` as its source's report of story `story_id`. First report per source wins."""
        first_seen = float(headline.first_seen_ms)
        sid = headline.source_id or headline.source
        story = self.stories.get(story_id)
        if story is None:
            story = self.stories[story_id] = {}
            while len(self.stories) > self.max_stories:
                self.stories.popitem(last=False)
        else:
            self.stories.move_to_end(story_id)
        if sid in story:
            return None
        report = StoryReport(story_id, sid, first_seen, iso_to_ms(headline.published), headline.detect_lag_ms)
        story[sid] = report
        self._dirty_reports.add((story_id, sid))
        return report

    def note_headline(self, headline) -> LatencyRecord:
        """Create or refresh the pipeline record of `headline` from its stamps (idempotent)."""
        first_seen = float(headline.first_seen_ms)
        rec = self.records.get(headline.id)
        if rec is None:
            rec = self.records[headline.id] = LatencyRecord(headline.id, headline.source_id or headline.source)
            while len(self.records) > self.max_records:
                self.records.popitem(last=False)
        rec.category = headline.category
        rec.priority = headline.priority
        rec.title = headline.title[:200]
        rec.first_seen_ms = first_seen
        rec.published_ms = iso_to_ms(headline.published)
        rec.detect_lag_ms = headline.detect_lag_ms
        rec.stamps = dict(headline.stamps)
        b, s = rec.stamps.get("broadcast"), rec.stamps.get("signalled")
        rec.pipeline_ms = round(b - first_seen, 1) if b is not None else None
        rec.signal_ms = round(s - first_seen, 1) if s is not None else None
        self._dirty_records.add(headline.id)
        return rec

    # --- statistics -------------------------------------------

    def stats(self, window_sec: float = 86_400.0, now: Optional[float] = None) -> dict:
        now = now_ms() if now is None else now
        cutoff = now - window_sec * 1000.0

        per_source: Dict[str, dict] = {}

        def bucket(sid: str) -> dict:
            return per_source.setdefault(sid, {"lags": [], "reports": 0, "stories": 0, "contested": 0,
                                               "first": 0, "first_seen_first": 0})

        for story in self.stories.values():
            reports = [r for r in story.values() if r.first_seen_ms >= cutoff]
            for r in reports:
                b = bucket(r.source_id)
                b["reports"] += 1
                b["stories"] += 1
                if r.detect_lag_ms is not None:
                    b["lags"].append(r.detect_lag_ms)
            if len(reports) >= 2:
                for r in reports:
                    bucket(r.source_id)["contested"] += 1
                winner = min(reports, key=lambda r: (r.reported_at_ms, r.first_seen_ms, r.source_id))
                bucket(winner.source_id)["first"] += 1
                seen_first = min(reports, key=lambda r: (r.first_seen_ms, r.source_id))
                bucket(seen_first.source_id)["first_seen_first"] += 1

        sources = []
        for sid, b in per_source.items():
            lag = _summ(b["lags"])
            contested = b["contested"]
            sources.append({
                "source_id": sid,
                "stories": b["stories"],
                "detect_lag": lag,
                "median_detect_lag_ms": lag["median_ms"],
                "p90_detect_lag_ms": lag["p90_ms"],
                "contested_stories": contested,
                "first_to_report": b["first"],
                "first_to_report_rate": round(b["first"] / contested, 3) if contested else None,
                "first_seen_first_rate": round(b["first_seen_first"] / contested, 3) if contested else None,
                "low_sample": lag["n"] < MIN_SAMPLE or contested < MIN_SAMPLE,
            })
        sources.sort(key=lambda s: (s["median_detect_lag_ms"] is None, s["median_detect_lag_ms"] or 0, s["source_id"]))

        in_window = [r for r in self.records.values() if r.first_seen_ms >= cutoff]
        pipe = [r.pipeline_ms for r in in_window if r.pipeline_ms is not None]
        sig = [r.signal_ms for r in in_window if r.signal_ms is not None]
        lags = [r.detect_lag_ms for r in in_window if r.detect_lag_ms is not None]
        recent = sorted(in_window, key=lambda r: r.first_seen_ms, reverse=True)[:20]
        return {
            "window_sec": window_sec,
            "generated_at": ms_to_iso(now),
            "overall": {
                "headlines": len(in_window),
                "pipeline": _summ(pipe),
                "signal": _summ(sig),
                "detect_lag": _summ(lags),
            },
            "sources": sources,
            "recent": [r.to_dict() for r in recent],
            "notes": [
                "detect_lag_ms = first-seen minus the source's published time (only where trustworthy); "
                "it includes the source's own delay, CDN caching and our poll interval.",
                "pipeline_ms = broadcast minus first-seen inside this process; the LLM is not included.",
                "first_to_report_rate counts only stories reported by two or more sources, ranked by "
                "published time where trustworthy, else by first-seen. first_seen_first_rate ranks by "
                "first-seen only.",
            ],
        }

    # --- persistence ------------------------------------------

    def drain_dirty(self):
        """Rows to persist (and clear the dirty sets)."""
        recs = [self.records[i] for i in self._dirty_records if i in self.records]
        reps = [self.stories[s][src] for s, src in self._dirty_reports
                if s in self.stories and src in self.stories[s]]
        self._dirty_records.clear()
        self._dirty_reports.clear()
        return recs, reps

    def restore(self, recs: List[LatencyRecord], reps: List[StoryReport]):
        """Rehydrate from the database at startup (not marked dirty)."""
        for r in sorted(recs, key=lambda x: x.first_seen_ms):
            self.records[r.headline_id] = r
        while len(self.records) > self.max_records:
            self.records.popitem(last=False)
        for rep in sorted(reps, key=lambda x: x.first_seen_ms):
            self.stories.setdefault(rep.story_id, {})[rep.source_id] = rep
        while len(self.stories) > self.max_stories:
            self.stories.popitem(last=False)

    def clear(self):
        self.records.clear()
        self.stories.clear()
        self._dirty_records.clear()
        self._dirty_reports.clear()


tracker = LatencyTracker()


async def flush(db, trk: Optional[LatencyTracker] = None) -> int:
    """Write dirty rows to SQLite. Returns the number of rows written. Never raises."""
    trk = trk or tracker
    recs, reps = trk.drain_dirty()
    if not recs and not reps:
        return 0
    try:
        await db.upsert_latency(recs, reps)
    except Exception as e:
        logger.warning(f"latency persistence failed: {e}")
        for r in recs:
            trk._dirty_records.add(r.headline_id)
        for r in reps:
            trk._dirty_reports.add((r.story_id, r.source_id))
        return 0
    return len(recs) + len(reps)


async def load(db, trk: Optional[LatencyTracker] = None, window_sec: float = 86_400.0) -> int:
    """Rehydrate the tracker from SQLite and prune rows past retention."""
    trk = trk or tracker
    try:
        await db.prune_latency(now_ms() - retention_ms())
        recs, reps = await db.load_latency(now_ms() - window_sec * 1000.0)
    except Exception as e:
        logger.warning(f"latency restore failed: {e}")
        return 0
    trk.restore(recs, reps)
    return len(recs) + len(reps)


async def flusher(db, interval: float = 2.0, trk: Optional[LatencyTracker] = None):
    """Background write-behind loop; does a final flush on cancellation."""
    trk = trk or tracker
    try:
        while True:
            await asyncio.sleep(interval)
            await flush(db, trk)
    finally:
        await flush(db, trk)
