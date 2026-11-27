from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import ingestion
import latency
import server
from database import TradingDatabase
from filters import analyze_headline
from ingestion import FeedItem, Headline, SourceHealth, process_items
from latency import LatencyTracker, compute_detect_lag, percentile
from sources import Source

T0 = datetime(2026, 11, 27, 14, 0, 0, tzinfo=timezone.utc)
T0_MS = T0.timestamp() * 1000.0


class FakeClock:
    def __init__(self, ms=T0_MS):
        self.ms = ms

    def __call__(self):
        return self.ms

    def advance(self, ms):
        self.ms += ms


@pytest.fixture(autouse=True)
def clean_state():
    ingestion.seen_ids.clear()
    ingestion.source_health.clear()
    ingestion.deduper._entries.clear()
    for q in (ingestion.headline_queue, ingestion.trading_queue, ingestion.confirmation_queue):
        while not q.empty():
            q.get_nowait()
    latency.tracker.clear()
    clock = FakeClock()
    previous = latency.set_clock(clock)
    yield clock
    latency.set_clock(previous)
    latency.tracker.clear()


def make_source(**kw):
    base = dict(id="s1", label="S1", url="https://example.com/rss", poll_interval=10, reliability=0.9)
    base.update(kw)
    return Source(**base)


def mk(source_id="a", title="Fed holds rates", published=None, lag=None, first_seen=T0_MS, hid=None):
    h = Headline(id=hid or f"{source_id}-{abs(hash(title)) % 999}", timestamp="12:00:00", source="WEB/RSS",
                 category="FED_SPEAK", sentiment="NEUTRAL", title=title, source_id=source_id,
                 first_seen_ms=first_seen, published=published, detect_lag_ms=lag)
    return h


# --- pure helpers -----------------------------------------------------

def test_detect_lag_trust_rules():
    seen = T0_MS
    assert compute_detect_lag(seen - 4_500, seen) == 4_500
    assert compute_detect_lag(None, seen) is None
    assert compute_detect_lag(seen + 1_000, seen) == 0                 # tiny clock skew clamps to 0
    assert compute_detect_lag(seen + 600_000, seen) is None            # published 10 min in the future: bogus
    assert compute_detect_lag(seen - 2 * 3_600_000, seen) is None      # 2 h old: backlog, not detection
    midnight = datetime(2026, 11, 27, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000
    assert compute_detect_lag(midnight, midnight + 30_000) is None     # date-only value


def test_percentile_interpolates():
    assert percentile([], 50) is None
    assert percentile([5.0], 90) == 5.0
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([0, 10], 90) == 9.0


# --- stamps and lag through the real ingestion path ------------------

async def test_stamps_lag_and_pipeline(clean_state):
    clock = clean_state
    src = make_source()
    published = datetime.fromtimestamp((T0_MS - 7_000) / 1000, tz=timezone.utc)
    items = [FeedItem("Fed's Powell speaks on policy", "http://x/1", published)]
    # the response arrived at T0; building the headline takes 3 ms of fake time
    await process_items(src, items, lambda t, source=None: _slow_analyze(clock, t), SourceHealth("s1"),
                        first_poll=False, now=T0, fetched_ms=T0_MS)
    h = ingestion.headline_queue.get_nowait()
    assert h.first_seen_ms == T0_MS
    assert h.detect_lag_ms == 7_000
    assert set(h.stamps) == {"ingested", "classified", "deduped"}
    assert h.stamps["classified"] - h.stamps["ingested"] == 3
    assert h.pipeline_ms is None                               # not broadcast yet
    clock.advance(12)
    h.stamp("broadcast")
    assert h.pipeline_ms == 15
    h.stamp("broadcast", ms=clock() + 500)                     # a second stamp never overwrites the first
    assert h.pipeline_ms == 15
    clock.advance(800)
    h.stamp("signalled")
    rec = latency.tracker.note_headline(h)
    assert rec.pipeline_ms == 15 and rec.signal_ms == 815 and rec.detect_lag_ms == 7_000
    assert rec.to_dict()["stamps_ms_after_first_seen"]["signalled"] == 815


def _slow_analyze(clock, text):
    clock.advance(3)
    return analyze_headline(text)


async def test_untrusted_published_gives_no_lag_and_first_poll_backlog_is_not_tracked():
    src = make_source()
    old = datetime.fromtimestamp((T0_MS - 3 * 3_600_000) / 1000, tz=timezone.utc)   # 3 h old
    recent = datetime.fromtimestamp((T0_MS - 20_000) / 1000, tz=timezone.utc)
    items = [FeedItem("Fed's Powell speaks on old policy", "http://x/old", old),
             FeedItem("Fed's Waller speaks on fresh policy", "http://x/new", recent)]
    await process_items(src, items, analyze_headline, SourceHealth("s1"), first_poll=True, now=T0,
                        fetched_ms=T0_MS)
    heads = [ingestion.headline_queue.get_nowait() for _ in range(ingestion.headline_queue.qsize())]
    by_url = {h.url: h for h in heads}
    assert by_url["http://x/old"].detect_lag_ms is None
    assert by_url["http://x/new"].detect_lag_ms == 20_000
    tracked = {sid for story in latency.tracker.stories.values() for sid in story}
    assert len(latency.tracker.stories) == 1 and tracked == {"s1"}   # only the fresh item is a detection


# --- per-source statistics ------------------------------------------

def test_stats_median_p90_and_first_to_report():
    t = LatencyTracker()
    # source "fast" is 1 s behind its own publication time, "slow" 30 s; five stories each reported by both
    for i in range(5):
        pub_ms = T0_MS + i * 100_000
        iso = datetime.fromtimestamp(pub_ms / 1000, tz=timezone.utc).isoformat()
        fast = mk("fast", f"Story {i} Fed holds rates", published=iso, lag=1_000, first_seen=pub_ms + 1_000,
                  hid=f"f{i}")
        slow = mk("slow", f"Story {i} Fed holds rates", published=iso, lag=30_000 + i * 1_000,
                  first_seen=pub_ms + 30_000 + i * 1_000, hid=f"s{i}")
        t.note_report(fast.id, fast)
        t.note_report(fast.id, slow)
    st = t.stats(window_sec=3600, now=T0_MS + 600_000)
    by = {s["source_id"]: s for s in st["sources"]}
    assert by["fast"]["median_detect_lag_ms"] == 1_000
    assert by["slow"]["median_detect_lag_ms"] == 32_000
    assert by["slow"]["p90_detect_lag_ms"] == 33_600            # rank 3.6 between 33k and 34k
    assert by["fast"]["contested_stories"] == 5 and by["fast"]["first_to_report"] == 5
    assert by["fast"]["first_to_report_rate"] == 1.0 and by["slow"]["first_to_report_rate"] == 0.0
    assert by["fast"]["low_sample"] is True                     # fewer than 10 samples are flagged
    assert [s["source_id"] for s in st["sources"]] == ["fast", "slow"]   # sorted by median lag


def test_single_source_stories_do_not_count_as_first():
    t = LatencyTracker()
    h = mk("only", published=None, lag=None)
    t.note_report(h.id, h)
    row = t.stats(3600, now=T0_MS + 1000)["sources"][0]
    assert row["stories"] == 1 and row["contested_stories"] == 0 and row["first_to_report_rate"] is None
    assert row["median_detect_lag_ms"] is None


def test_published_time_beats_arrival_order_for_first_to_report():
    """B was published first but we polled it later: B is first to report, A is first seen."""
    t = LatencyTracker()
    a = mk("a", published=datetime.fromtimestamp((T0_MS - 1_000) / 1000, tz=timezone.utc).isoformat(),
           lag=1_000, first_seen=T0_MS, hid="a1")
    b = mk("b", published=datetime.fromtimestamp((T0_MS - 20_000) / 1000, tz=timezone.utc).isoformat(),
           lag=21_000, first_seen=T0_MS + 1_000, hid="b1")
    t.note_report("a1", a)
    t.note_report("a1", b)
    by = {s["source_id"]: s for s in t.stats(3600, now=T0_MS + 5_000)["sources"]}
    assert by["b"]["first_to_report"] == 1 and by["a"]["first_to_report"] == 0
    assert by["a"]["first_seen_first_rate"] == 1.0 and by["b"]["first_seen_first_rate"] == 0.0


def test_window_excludes_old_reports():
    t = LatencyTracker()
    old = mk("a", first_seen=T0_MS - 10 * 3_600_000, hid="o1", lag=1000)
    t.note_report("o1", old)
    assert t.stats(window_sec=3600, now=T0_MS)["sources"] == []
    assert len(t.stats(window_sec=24 * 3600, now=T0_MS)["sources"]) == 1


async def test_duplicate_reports_flow_through_emit():
    """A duplicate from a second source is merged but still counted as that source's report of the story."""
    title = "Fed's Powell says rates will stay higher for longer"
    a, b = make_source(id="a"), make_source(id="b", reliability=0.6)
    pub = datetime.fromtimestamp((T0_MS - 5_000) / 1000, tz=timezone.utc)
    await process_items(a, [FeedItem(title, "http://a/1", pub)], analyze_headline, SourceHealth("a"), False, T0,
                        fetched_ms=T0_MS)
    await process_items(b, [FeedItem(title + " - Reuters", "http://b/1", pub)], analyze_headline,
                        SourceHealth("b"), False, T0, fetched_ms=T0_MS + 4_000)
    assert ingestion.trading_queue.qsize() == 1
    assert len(latency.tracker.stories) == 1
    by = {s["source_id"]: s for s in latency.tracker.stats(3600, now=T0_MS + 10_000)["sources"]}
    assert by["a"]["median_detect_lag_ms"] == 5_000 and by["b"]["median_detect_lag_ms"] == 9_000
    assert by["a"]["first_seen_first_rate"] == 1.0


# --- persistence ------------------------------------------------------

async def test_persistence_roundtrip_survives_restart(tmp_path):
    path = str(tmp_path / "lat.db")
    db = TradingDatabase(path)
    await db.connect()
    t = LatencyTracker()
    pub = datetime.fromtimestamp((T0_MS - 2_000) / 1000, tz=timezone.utc).isoformat()
    a = mk("a", published=pub, lag=2_000, first_seen=T0_MS, hid="h1")
    b = mk("b", published=pub, lag=3_000, first_seen=T0_MS + 1_000, hid="h2")
    a.stamp("broadcast", ms=T0_MS + 9)
    a.stamp("signalled", ms=T0_MS + 400)
    t.note_report("h1", a)
    t.note_report("h1", b)
    t.note_headline(a)
    assert await latency.flush(db, t) == 3
    assert await latency.flush(db, t) == 0                      # nothing dirty any more
    await db.close()

    db2 = TradingDatabase(path)                                 # "restart"
    await db2.connect()
    t2 = LatencyTracker()
    assert await latency.load(db2, t2, window_sec=3600 * 24 * 365 * 10) == 3
    st = t2.stats(window_sec=3600 * 24 * 365 * 10, now=T0_MS + 5_000)
    by = {s["source_id"]: s for s in st["sources"]}
    assert by["a"]["median_detect_lag_ms"] == 2_000 and by["b"]["median_detect_lag_ms"] == 3_000
    assert st["overall"]["pipeline"]["median_ms"] == 9 and st["overall"]["signal"]["median_ms"] == 400
    await db2.close()


async def test_flush_failure_keeps_rows_dirty():
    class Boom:
        async def upsert_latency(self, *a):
            raise RuntimeError("disk full")

    t = LatencyTracker()
    h = mk("a", hid="h1")
    t.note_report("h1", h)
    assert await latency.flush(Boom(), t) == 0
    recs, reps = t.drain_dirty()
    assert len(reps) == 1                                       # retried on the next flush


# --- API --------------------------------------------------------------

def test_api_latency_endpoint():
    h = mk("a", published=datetime.fromtimestamp((T0_MS - 2_000) / 1000, tz=timezone.utc).isoformat(), lag=2_000,
           first_seen=latency.now_ms(), hid="api1")
    h.stamp("broadcast", ms=h.first_seen_ms + 5)
    latency.tracker.note_report("api1", h)
    latency.tracker.note_headline(h)
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    body = client.get("/api/latency").json()
    assert body["overall"]["pipeline"]["median_ms"] == 5
    assert body["sources"][0]["source_id"] == "a" and body["sources"][0]["median_detect_lag_ms"] == 2_000
    assert body["recent"][0]["headline_id"] == "api1" and body["notes"]
    assert client.get("/api/latency?window_min=0.0001").status_code == 200
