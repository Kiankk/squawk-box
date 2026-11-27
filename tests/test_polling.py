import asyncio
import random

import pytest

import ingestion
import polling
from filters import analyze_headline_ex
from ingestion import SourceHealth, poll_source_once, sources_snapshot
from polling import PollSettings, effective_interval, next_delay, pollers_for, start_offset
from sources import Source, SourceValidationError, load_registry, validate_source


def src(**kw):
    base = dict(id="t1", label="T", url="https://example.com/f", poll_interval=30, reliability=0.9)
    base.update(kw)
    return Source(**base)


FAST = src(tier="fast", fast_interval=6, stagger=2)
ON = PollSettings(fast_enabled=True, fast_min_interval=3.0)
OFF = PollSettings(fast_enabled=False, fast_min_interval=3.0)


class FixedRng:
    """uniform(a, b) returns a + (b - a) * factor: 0 -> lower bound, 1 -> upper bound, 0.5 -> midpoint."""

    def __init__(self, factor=1.0):
        self.factor = factor

    def uniform(self, a, b):
        return a + (b - a) * self.factor


def test_fast_tier_uses_fast_interval_and_floor():
    assert polling.base_interval(FAST, ON) == 6
    assert polling.base_interval(src(tier="fast", fast_interval=1.5), ON) == 3.0       # floored
    assert polling.base_interval(FAST, OFF) == 30                                        # kill switch
    assert polling.base_interval(src(), ON) == 30                                        # normal tier


def test_stagger_divides_effective_interval_and_offsets_workers():
    assert pollers_for(FAST, ON) == 2 and pollers_for(FAST, OFF) == 1
    assert effective_interval(FAST, ON) == 3.0 and effective_interval(FAST, OFF) == 30
    rng = FixedRng(0.0)
    assert start_offset(FAST, 0, ON, rng) == 0.0
    assert start_offset(FAST, 1, ON, rng) == 3.0                                         # half an interval later
    assert pollers_for(src(stagger=3), ON) == 1                                          # normal tier never staggers


def test_jitter_bounds_and_retry_after_wins():
    h = SourceHealth("t1")
    lo = next_delay(FAST, h, ON, FixedRng(0.0))
    hi = next_delay(FAST, h, ON, FixedRng(1.0))
    assert lo == pytest.approx(6 * 0.9) and hi == pytest.approx(6 * 1.1)
    h.retry_after = 45.0
    assert next_delay(FAST, h, ON, FixedRng(1.0)) == 45.0                                # Retry-After beats the interval


def test_failures_back_off_from_the_fast_interval():
    h = SourceHealth("t1")
    h.record_failure("boom", 500)
    assert next_delay(FAST, h, ON, FixedRng(0.5)) == pytest.approx(12)                   # 6 doubled once
    for _ in range(20):
        h.record_failure("boom", 500)
    assert next_delay(FAST, h, ON, FixedRng(0.5)) == pytest.approx(polling.MAX_BACKOFF_SEC)


def test_429_throttles_then_relaxes_after_a_streak_of_successes():
    h = SourceHealth("t1")
    h.record_failure("HTTP 429", 429)
    assert h.throttle_level == 1
    h.record_ok()                                        # failure streak cleared, throttle remains
    # throttled: 6 * 2 = 12 is below the normal 30 s interval, so the normal interval wins
    assert next_delay(FAST, h, ON, FixedRng(0.5)) == pytest.approx(30)
    h.record_failure("HTTP 429", 429)
    h.record_failure("HTTP 429", 429)
    assert h.throttle_level == 3
    h.record_ok()
    assert next_delay(FAST, h, ON, FixedRng(0.5)) == pytest.approx(48)                   # 6 * 2**3
    for _ in range(polling.OK_STREAK_TO_RELAX):
        h.record_ok()
    assert h.throttle_level == 2
    h.record_failure("HTTP 500", 500)                    # a non-429 failure resets the streak but not the level
    assert h.throttle_level == 2 and h.ok_streak == 0
    for _ in range(100):
        h.record_failure("HTTP 429", 429)
    assert h.throttle_level == polling.MAX_THROTTLE_LEVEL


def test_validation_of_tier_fields():
    for bad in ({"tier": "turbo"}, {"tier": "fast"}, {"fast_interval": 5}, {"tier": "fast", "fast_interval": 0.5},
                {"stagger": 0}, {"stagger": 9}):
        with pytest.raises(SourceValidationError):
            validate_source(src(**bad))
    validate_source(src(tier="fast", fast_interval=5, stagger=2))


def test_builtin_fast_tier_sources():
    reg = load_registry()
    fast = {s.id for s in reg.values() if s.tier == "fast"}
    assert {"finjuice", "investinglive", "fed_monetary", "fed_press", "bls_cpi", "bls_empsit", "ecb_press"} <= fast
    for s in reg.values():
        if s.tier == "fast":
            assert s.fast_interval / s.stagger <= s.poll_interval      # never slower than the normal tier


def test_sources_snapshot_exposes_tier_and_effective_interval(monkeypatch):
    monkeypatch.setenv("SQUAWK_FAST_TIER", "1")
    rows = {r["id"]: r for r in sources_snapshot()}
    assert rows["finjuice"]["tier"] == "fast" and rows["finjuice"]["effective_interval"] == 3.0
    assert rows["cnbc_top"]["effective_interval"] == 30
    monkeypatch.setenv("SQUAWK_FAST_TIER", "0")
    assert {r["id"]: r for r in sources_snapshot()}["finjuice"]["effective_interval"] == 5


# --- staggered pollers share validators and run offset in time ---------------

class FakeResp:
    def __init__(self, status=200, headers=None, body=b""):
        self.status, self.headers, self._body = status, headers or {}, body

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(dict(headers or {}))
        return self.responses.pop(0)


FEED = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
        b"<item><title>Fed holds rates</title><link>http://x/1</link></item></channel></rss>")


async def test_staggered_workers_share_conditional_get_validators():
    ingestion.source_health.clear()
    s = src(id="stag", tier="fast", fast_interval=6, stagger=2)
    session = FakeSession([FakeResp(200, {"ETag": '"v1"'}, FEED), FakeResp(304)])
    await poll_source_once(session, s, analyze_headline_ex, first_poll=True)      # worker 0
    await poll_source_once(session, s, analyze_headline_ex, first_poll=True)      # worker 1, half an interval later
    assert "If-None-Match" not in session.calls[0]
    assert session.calls[1]["If-None-Match"] == '"v1"'                           # worker 1 reused worker 0's ETag
    assert ingestion.get_health("stag").last_status == 304


async def test_429_response_sets_throttle_and_retry_after():
    ingestion.source_health.clear()
    s = src(id="rl", tier="fast", fast_interval=6)
    session = FakeSession([FakeResp(429, {"Retry-After": "24"})])
    h = await poll_source_once(session, s, analyze_headline_ex, first_poll=False)
    assert h.throttle_level == 1 and h.retry_after == 24.0
    assert next_delay(s, h, ON, FixedRng(0.5)) >= 24.0


async def test_source_loop_sleeps_per_next_delay_with_fake_sleep(monkeypatch):
    """The loop honours polling.next_delay and the stagger start offset (fake sleep, no real waiting)."""
    ingestion.source_health.clear()
    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    async def fake_poll(session, s, analyze_fn, first_poll):
        return ingestion.get_health(s.id)

    monkeypatch.setattr(ingestion.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(ingestion, "poll_source_once", fake_poll)
    monkeypatch.setattr(random, "uniform", lambda a, b: (a + b) / 2)
    s = src(id="loop", tier="fast", fast_interval=6, stagger=2)
    with pytest.raises(asyncio.CancelledError):
        await ingestion._source_loop(None, s, None, worker=1, settings=ON)
    assert sleeps[0] == pytest.approx(3.0 + 0.375)             # phase 3 s + midpoint of the start spread
    assert sleeps[1] == pytest.approx(6.0) and sleeps[2] == pytest.approx(6.0)
