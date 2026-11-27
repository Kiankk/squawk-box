# polling.py
"""
Adaptive poll scheduling.

Pure functions (no I/O, injectable random source) that decide how long a source's poller sleeps:

* a source in the `fast` tier polls at its `fast_interval` instead of `poll_interval`
  (SQUAWK_FAST_TIER=0 turns the whole tier off);
* a `stagger` of N runs N pollers per source, offset by interval/N, that share one set of
  conditional-GET validators, so a new item is noticed after roughly interval/N instead of interval
  (the request rate to that host is N/interval; a 304 is cheap, a 200 is not);
* no poller ever goes below SQUAWK_FAST_MIN_INTERVAL_SEC;
* HTTP 429 raises a per-source throttle level that multiplies the interval (never below the normal
  `poll_interval`) and decays after a run of successful polls;
* consecutive failures back off exponentially and a server's Retry-After is always honoured;
* every delay carries +/-10% jitter so pollers do not synchronise.

None of the built-in intervals has been verified against a publisher's terms of service. They are
conservative starting points: check each host's policy and use SQUAWK_FAST_TIER=0 or
SQUAWK_DISABLED_SOURCES if in doubt.
"""

import os
import random
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

MAX_BACKOFF_SEC = 900.0
MAX_THROTTLE_LEVEL = 4
OK_STREAK_TO_RELAX = 10
JITTER = 0.10


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except ValueError:
        return default


@dataclass(frozen=True)
class PollSettings:
    fast_enabled: bool = True
    fast_min_interval: float = 3.0       # floor for any fast-tier poller
    burst_interval: float = 2.0          # interval while a scheduled release is imminent (see BurstPlan)

    @classmethod
    def from_env(cls) -> "PollSettings":
        return cls(
            fast_enabled=os.getenv("SQUAWK_FAST_TIER", "1").strip().lower() not in ("0", "false", "no", "off"),
            fast_min_interval=_env_float("SQUAWK_FAST_MIN_INTERVAL_SEC", 3.0, 1.0),
            burst_interval=_env_float("SQUAWK_BURST_INTERVAL_SEC", 2.0, 1.0),
        )


def fast_lane_min_reliability() -> float:
    """Headlines from sources at or above this reliability are alerted before the LLM runs."""
    return _env_float("SQUAWK_FAST_LANE_MIN_RELIABILITY", 0.95, 0.0)


def is_fast_lane(reliability: float) -> bool:
    return reliability >= fast_lane_min_reliability()


def compute_backoff(poll_interval: float, consecutive_failures: int,
                    max_backoff: float = MAX_BACKOFF_SEC) -> float:
    """Delay before the next poll: the interval, doubled per consecutive failure, capped."""
    if consecutive_failures <= 0:
        return float(poll_interval)
    return float(min(max_backoff, poll_interval * (2 ** min(consecutive_failures, 16))))


def base_interval(src, settings: PollSettings, bursting: bool = False) -> float:
    """The poll interval for one poller of `src` before throttle, backoff and jitter."""
    if bursting:
        return max(settings.burst_interval, 1.0)
    if settings.fast_enabled and getattr(src, "tier", "normal") == "fast" and getattr(src, "fast_interval", None):
        return max(float(src.fast_interval), settings.fast_min_interval)
    return float(src.poll_interval)


def next_delay(src, health, settings: PollSettings, rng: Optional[random.Random] = None,
               bursting: bool = False) -> float:
    """
    Seconds this poller should sleep before polling `src` again. `bursting` swaps in the burst interval
    (a scheduled release is imminent); 429 throttling, failure backoff, jitter and Retry-After still apply.
    """
    rng = rng or random
    interval = base_interval(src, settings, bursting)
    level = min(getattr(health, "throttle_level", 0), MAX_THROTTLE_LEVEL)
    if level:
        interval = max(interval * (2 ** level), float(src.poll_interval))   # throttled: never faster than normal
    delay = compute_backoff(interval, health.consecutive_failures)
    delay *= rng.uniform(1.0 - JITTER, 1.0 + JITTER)
    return max(delay, float(getattr(health, "retry_after", 0.0) or 0.0))


def pollers_for(src, settings: PollSettings) -> int:
    """Number of staggered pollers to run for `src` (1 unless it is in the fast tier and the tier is on)."""
    if settings.fast_enabled and getattr(src, "tier", "normal") == "fast":
        return max(1, int(getattr(src, "stagger", 1)))
    return 1


def effective_interval(src, settings: PollSettings) -> float:
    """Average seconds between polls of `src` across all its staggered pollers (no throttle)."""
    return base_interval(src, settings) / pollers_for(src, settings)


def start_offset(src, worker: int, settings: PollSettings, rng: Optional[random.Random] = None) -> float:
    """Initial sleep for poller `worker` (0-based): its stagger phase plus a little start-up spread."""
    rng = rng or random
    interval = base_interval(src, settings)
    stagger = pollers_for(src, settings)
    phase = worker * interval / stagger
    return phase + rng.uniform(0.0, min(2.0, interval / (4 * stagger)))


# ═══════════════════════════════════════════════════════════════
#  Burst polling around scheduled releases
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class BurstTarget:
    """A source to poll fast for one event. `terms` (lower-case) must appear in a new item's title for it to
    count as the release; an empty tuple means any new item from this source counts."""
    source_id: str
    terms: Tuple[str, ...] = ()


@dataclass
class BurstWindow:
    event_id: str
    label: str
    start: float                       # epoch seconds: scheduled time minus the lead
    end: float                         # epoch seconds: scheduled time plus the timeout
    targets: Tuple[BurstTarget, ...]
    scheduled: float = 0.0             # epoch seconds of the release itself; earlier items cannot be it
    released_at: Optional[float] = None
    released_by: Optional[str] = None  # source id whose item ended the burst
    activated: bool = False

    def is_active(self, now: float) -> bool:
        return self.released_at is None and self.start <= now < self.end

    def to_dict(self, now: float) -> dict:
        state = ("released" if self.released_at is not None else
                 "active" if self.is_active(now) else "pending" if now < self.start else "timed_out")
        return {"event_id": self.event_id, "label": self.label, "state": state,
                "sources": [t.source_id for t in self.targets], "released_by": self.released_by,
                "start": self.start, "end": self.end}


class BurstPlan:
    """
    Which sources should be polled at the burst interval right now.

    A window opens `lead` seconds before a scheduled release and closes when a matching new item is seen
    on one of its target sources ("release seen") or `timeout` seconds after the scheduled time, whichever
    comes first. Pure state machine over an injectable wall clock; the calendar feeds it windows.
    """

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self.windows: Dict[str, BurstWindow] = {}

    def set_windows(self, windows: List[BurstWindow]):
        """Replace the schedule, keeping released/activated state of windows that are still scheduled."""
        now = self._clock()
        merged: Dict[str, BurstWindow] = {}
        for w in windows:
            old = self.windows.get(w.event_id)
            if old is not None:
                w.released_at, w.released_by, w.activated = old.released_at, old.released_by, old.activated
            if w.end >= now - 3600:                      # forget windows that ended over an hour ago
                merged[w.event_id] = w
        self.windows = merged

    def active_for(self, source_id: str, now: Optional[float] = None) -> Optional[BurstWindow]:
        now = self._clock() if now is None else now
        for w in self.windows.values():
            if w.is_active(now) and any(t.source_id == source_id for t in w.targets):
                return w
        return None

    def active_sources(self, now: Optional[float] = None) -> set:
        now = self._clock() if now is None else now
        return {t.source_id for w in self.windows.values() if w.is_active(now) for t in w.targets}

    def activate_due(self, now: Optional[float] = None) -> List[str]:
        """Source ids whose window opened since the last call (so their pollers can be woken)."""
        now = self._clock() if now is None else now
        out: List[str] = []
        for w in self.windows.values():
            if w.is_active(now) and not w.activated:
                w.activated = True
                out.extend(t.source_id for t in w.targets)
        return out

    def mark_item(self, source_id: str, title: str, now: Optional[float] = None) -> List[BurstWindow]:
        """A new item arrived on `source_id`. Ends every active window it satisfies and returns them."""
        now = self._clock() if now is None else now
        low = (title or "").lower()
        released = []
        for w in self.windows.values():
            if not w.is_active(now) or now < w.scheduled - 2.0:
                continue
            for t in w.targets:
                if t.source_id == source_id and (not t.terms or any(term in low for term in t.terms)):
                    w.released_at, w.released_by = now, source_id
                    released.append(w)
                    break
        return released

    def next_change(self, now: Optional[float] = None) -> Optional[float]:
        """Epoch seconds of the next window start or end, or None when nothing is scheduled."""
        now = self._clock() if now is None else now
        times = []
        for w in self.windows.values():
            if w.released_at is not None:
                continue
            if w.start > now:
                times.append(w.start)
            elif w.end > now:
                times.append(w.end)
        return min(times) if times else None


burst_plan = BurstPlan()
