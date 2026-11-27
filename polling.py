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
from dataclasses import dataclass
from typing import Optional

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

    @classmethod
    def from_env(cls) -> "PollSettings":
        return cls(
            fast_enabled=os.getenv("SQUAWK_FAST_TIER", "1").strip().lower() not in ("0", "false", "no", "off"),
            fast_min_interval=_env_float("SQUAWK_FAST_MIN_INTERVAL_SEC", 3.0, 1.0),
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


def base_interval(src, settings: PollSettings) -> float:
    """The poll interval for one poller of `src` before throttle, backoff and jitter."""
    if settings.fast_enabled and getattr(src, "tier", "normal") == "fast" and getattr(src, "fast_interval", None):
        return max(float(src.fast_interval), settings.fast_min_interval)
    return float(src.poll_interval)


def next_delay(src, health, settings: PollSettings, rng: Optional[random.Random] = None) -> float:
    """Seconds this poller should sleep before polling `src` again."""
    rng = rng or random
    interval = base_interval(src, settings)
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
