import json
from datetime import datetime, timedelta, timezone

import pytest

import ingestion
from filters import analyze_headline, analyze_headline_ex
from ingestion import (
    FeedItem, Headline, LRUSet, SourceHealth, build_headline, clean_title, compute_backoff,
    parse_feed, process_items, sources_snapshot,
)
from sources import (
    Source, SourceValidationError, enabled_sources, get_registry, load_registry,
    validate_registry, validate_source,
)

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Fed holds rates steady</title><link>http://x/1</link><pubDate>Fri, 27 Nov 2026 13:30:00 GMT</pubDate></item>
<item><title>Undated item about CPI</title><link>http://x/2</link></item>
</channel></rss>"""


@pytest.fixture(autouse=True)
def clean_state():
    ingestion.seen_ids.clear()
    ingestion.source_health.clear()
    ingestion.deduper._entries.clear()
    for q in (ingestion.headline_queue, ingestion.trading_queue, ingestion.confirmation_queue):
        while not q.empty():
            q.get_nowait()
    yield


def make_source(**kw):
    base = dict(id="t1", label="Test", url="https://example.com/rss", poll_interval=10, reliability=0.9)
    base.update(kw)
    return Source(**base)


# --- registry ---------------------------------------------------

def test_builtin_registry_is_valid_and_unique():
    reg = load_registry()
    validate_registry(reg.values())
    assert len(reg) >= 30
    assert reg["fed_press"].reliability >= 0.95           # official
    assert reg["gn_trump"].reliability <= 0.6             # aggregator
    for s in reg.values():
        assert s.url.startswith("http")


@pytest.mark.parametrize("kw", [
    {"id": "Bad Id"}, {"reliability": 1.5}, {"reliability": -0.1}, {"url": "ftp://x"},
    {"poll_interval": 0}, {"group": "NOPE"}, {"user_agent": "curl"}, {"label": " "},
    {"passthrough_priority": 9},
])
def test_source_validation_rejects(kw):
    with pytest.raises(SourceValidationError):
        validate_source(make_source(**kw))


def test_duplicate_ids_rejected():
    with pytest.raises(SourceValidationError):
        validate_registry([make_source(), make_source()])


def test_env_disables_sources(monkeypatch):
    monkeypatch.setenv("SQUAWK_DISABLED_SOURCES", "fed_press, cnbc_top")
    load_registry()
    try:
        ids = {s.id for s in enabled_sources()}
        assert "fed_press" not in ids and "cnbc_top" not in ids and "fed_monetary" in ids
        assert get_registry()["fed_press"].enabled is False
    finally:
        monkeypatch.delenv("SQUAWK_DISABLED_SOURCES")
        load_registry()


# --- helpers ----------------------------------------------------

def test_backoff_exponential_and_capped():
    assert compute_backoff(10, 0) == 10
    assert compute_backoff(10, 1) == 20
    assert compute_backoff(10, 3) == 80
    assert compute_backoff(10, 50) == ingestion.MAX_BACKOFF_SEC


def test_lru_set_bounded():
    s = LRUSet(3)
    assert s.add("a") and s.add("b") and s.add("c")
    assert not s.add("a")          # refresh a
    assert s.add("d")              # evicts b (least recently used)
    assert "b" not in s and "a" in s and len(s) == 3


def test_source_health_status_transitions():
    h = SourceHealth("x")
    assert h.status == "pending"
    h.record_ok()
    assert h.status == "ok" and h.last_ok
    h.record_failure("boom", 500)
    assert h.status == "degraded" and h.consecutive_failures == 1
    for _ in range(5):
        h.record_failure("boom")
    assert h.status == "down"
    h.record_ok()
    assert h.status == "ok" and h.consecutive_failures == 0 and h.total_failures == 6
    assert "etag" not in h.to_dict()


def test_clean_title():
    assert clean_title("FinancialJuice: Fed &amp; ECB <b>talk</b>", ("FinancialJuice: ",)) == "Fed & ECB talk"


def test_parse_feed_dates_and_failure():
    items, failed = parse_feed(RSS)
    assert not failed and len(items) == 2
    assert items[0].published == datetime(2026, 11, 27, 13, 30, tzinfo=timezone.utc)
    assert items[1].published is None
    items, failed = parse_feed(b"<html><body>not a feed</body></html>")
    assert items == [] and failed


# --- Headline ---------------------------------------------------

def test_headline_serialization_backward_compatible():
    h = Headline(id="1", timestamp="12:00:00", source="WEB/RSS", category="FED_SPEAK",
                 sentiment="BULLISH", title="t", priority=3, source_id="fed_press", reliability=0.98)
    d = h.to_dict()
    json.dumps(d)  # serialisable
    for key in ("id", "timestamp", "source", "category", "sentiment", "title", "url", "ticker", "audio_url", "priority"):
        assert key in d
    assert d["confirmations"] == 1 and d["confirmation_sources"] == ["fed_press"]
    assert d["timestamp_utc"].endswith("+00:00")
    assert d["combined_reliability"] == 0.98


# --- build_headline / process_items -----------------------------

def test_build_headline_filtering_and_passthrough():
    strict = make_source()
    assert build_headline(strict, "Local bakery wins award", "", None, analyze_headline) is None
    h = build_headline(strict, "Fed's Powell speaks", "http://x", None, analyze_headline)
    assert h.category == "FED_SPEAK" and h.reliability == 0.9 and h.url == "http://x"

    curated = make_source(passthrough_priority=1, category_hint="MACRO_DATA")
    h = build_headline(curated, "Quarterly something", "", None, analyze_headline)
    assert h.category == "MACRO_DATA" and h.priority == 1

    forced = make_source(force_category=True, category_hint="SEC_FILING", passthrough_priority=1,
                         title_prefix="SEC 8-K: ")
    h = build_headline(forced, "Skydance Corp (Filer)", "", None, analyze_headline)
    assert h.category == "SEC_FILING" and h.title.startswith("SEC 8-K: ")


def test_build_headline_accepts_rich_analysis():
    h = build_headline(make_source(), "Fed's Powell speaks", "", None, analyze_headline_ex)
    assert h.impact > 0


async def test_process_items_age_dedup_and_first_poll():
    src = make_source()
    now = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)
    items = [
        FeedItem("Fed's Powell speaks on policy", "http://x/new", now - timedelta(minutes=5)),
        FeedItem("Fed's Waller speaks on stale news", "http://x/old", now - timedelta(days=2)),
        FeedItem("Fed's Bowman undated remark", "http://x/undated", None),
    ]
    health = SourceHealth("t1")
    n = await process_items(src, items, analyze_headline, health, first_poll=True, now=now)
    assert n == 1                       # stale + (first poll) undated skipped
    assert health.items_seen == 3
    hl = ingestion.headline_queue.get_nowait()
    assert hl.published == "2026-11-27T13:55:00+00:00"
    # same items again: already seen, nothing new
    assert await process_items(src, items, analyze_headline, health, first_poll=False, now=now) == 0


async def test_undated_items_emitted_after_first_poll():
    src = make_source()
    now = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)
    items = [FeedItem("Fed's Bowman undated remark", "http://x/undated", None)]
    health = SourceHealth("t1")
    assert await process_items(src, items, analyze_headline, health, first_poll=False, now=now) == 1


async def test_each_story_reaches_trading_queue_once():
    now = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)
    a = make_source(id="a", reliability=0.9)
    b = make_source(id="b", reliability=0.6)
    title = "Fed's Powell says rates will stay higher for longer"
    ha, hb = SourceHealth("a"), SourceHealth("b")
    await process_items(a, [FeedItem(title, "http://a/1", now)], analyze_headline, ha, False, now)
    await process_items(b, [FeedItem(title + " - Reuters", "http://b/1", now)], analyze_headline, hb, False, now)
    assert ingestion.trading_queue.qsize() == 1
    assert ingestion.headline_queue.qsize() == 1
    first = ingestion.trading_queue.get_nowait()
    assert first.confirmations == 2 and first.confirmation_sources == ["a", "b"]
    assert ingestion.confirmation_queue.qsize() == 1
    assert hb.items_emitted == 0 and ha.items_emitted == 1


def test_sources_snapshot_shape():
    load_registry()
    snap = sources_snapshot()
    assert len(snap) >= 30
    row = next(s for s in snap if s["id"] == "fed_press")
    assert row["health"]["status"] == "pending" and "last_ok" in row["health"]
    assert "strip_prefixes" not in row
