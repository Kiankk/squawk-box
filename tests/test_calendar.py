import asyncio
import json
import random
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import econ_calendar as ec
import ingestion
import polling
import server
from database import TradingDatabase
from filters import analyze_headline_ex
from ingestion import FeedItem, SourceHealth, process_items
from polling import BurstPlan, BurstTarget, BurstWindow, PollSettings
from sources import Source

# Rows copied from the live feed (https://nfs.faireconomy.media/ff_calendar_thisweek.json, 2026-11-27):
# the real schema has exactly title, country, date, impact, forecast, previous.
LIVE_ROWS = [
    {"title": "Core PCE Price Index m/m", "country": "USD", "date": "2026-11-25T08:30:00-05:00", "impact": "High",
     "forecast": "0.3%", "previous": "0.3%"},
    {"title": "Prelim GDP q/q", "country": "USD", "date": "2026-11-25T08:30:00-05:00", "impact": "High",
     "forecast": "3.5%", "previous": "3.4%"},
    {"title": "Flash Manufacturing PMI", "country": "AUD", "date": "2026-11-22T17:00:00-05:00", "impact": "Low",
     "forecast": "", "previous": "49.7"},
    {"title": "Core Retail Sales q/q", "country": "NZD", "date": "2026-11-22T16:45:00-05:00", "impact": "Low",
     "forecast": "0.8%", "previous": "0.7%"},
]


def row(title, country="USD", date="2026-12-04T08:30:00-05:00", impact="High", forecast="", previous=""):
    return {"title": title, "country": country, "date": date, "impact": impact, "forecast": forecast,
            "previous": previous}


T = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp()      # 08:30 -05:00


# --- parsing -------------------------------------------------------

def test_parse_live_rows_converts_to_utc_and_keeps_fields():
    events = ec.parse_calendar(LIVE_ROWS)
    by = {(e.country, e.title): e for e in events}
    pce = by[("USD", "Core PCE Price Index m/m")]
    assert pce.time == datetime(2026, 11, 25, 13, 30, tzinfo=timezone.utc)
    assert (pce.impact, pce.forecast, pce.previous, pce.actual) == ("High", "0.3%", "0.3%", "")
    assert events == sorted(events, key=lambda e: (e.time, e.country, e.title))
    assert len({e.id for e in events}) == len(events)


def test_parse_skips_malformed_entries_and_rejects_non_lists():
    bad = [None, 5, {"title": "", "date": "2026-12-04T08:30:00-05:00"}, {"title": "X", "date": "not a date"},
           {"title": "No date"}, row("CPI m/m")]
    assert [e.title for e in ec.parse_calendar(bad)] == ["CPI m/m"]
    with pytest.raises(ValueError):
        ec.parse_calendar({"error": "rate limited"})
    ev = ec.parse_calendar([{"title": "Naive", "country": "usd", "date": "2026-12-04T08:30:00", "impact": "high"}])[0]
    assert ev.time.tzinfo is not None and ev.country == "USD" and ev.impact == "High"


# --- mapping to sources ---------------------------------------------

def ev(title, country="USD", impact="High"):
    return ec.parse_calendar([row(title, country, impact=impact)])[0]


@pytest.mark.parametrize("title,country,expected", [
    ("CPI m/m", "USD", {"bls_cpi", "bls_latest"}),
    ("Core CPI m/m", "USD", {"bls_cpi", "bls_latest"}),
    ("Core PPI m/m", "USD", {"bls_latest"}),
    ("Non-Farm Employment Change", "USD", {"bls_empsit", "bls_latest"}),
    ("Unemployment Rate", "USD", {"bls_empsit", "bls_latest"}),
    ("Retail Sales m/m", "USD", {"census_indicators"}),
    ("Crude Oil Inventories", "USD", {"eia_press", "eia_today"}),
    ("Federal Funds Rate", "USD", {"fed_monetary", "fed_press"}),
    ("FOMC Meeting Minutes", "USD", {"fed_monetary", "fed_press"}),
    ("Main Refinancing Rate", "EUR", {"ecb_press"}),
    ("Official Bank Rate", "GBP", {"boe_news"}),
    ("BOJ Policy Rate", "JPY", {"boj_whatsnew"}),
    ("Unemployment Claims", "USD", set()),          # no official feed in the registry: news sources only
    ("Prelim GDP q/q", "USD", set()),
])
def test_burst_targets_map_releases_to_official_sources(title, country, expected):
    ids = {t.source_id for t in ec.burst_targets(ev(title, country))}
    assert ids >= {"finjuice", "investinglive"}               # fast news feeds always join a recognised release
    assert ids - {"finjuice", "investinglive"} == expected


def test_unrecognised_events_get_no_burst_and_disabled_sources_are_dropped():
    assert ec.burst_targets(ev("Some Obscure Index")) == []
    assert ec.burst_targets(ev("CPI y/y", "EUR")) == []      # a euro-area CPI is not a BLS release
    enabled = {"bls_cpi", "finjuice"}
    assert {t.source_id for t in ec.burst_targets(ev("CPI m/m"), enabled)} == {"bls_cpi", "finjuice"}


def test_build_windows_filters_by_impact_currency_and_applies_lead_and_timeout():
    events = ec.parse_calendar([
        row("CPI m/m"), row("CPI m/m", impact="Medium", date="2026-12-05T08:30:00-05:00"),
        row("Main Refinancing Rate", "EUR", date="2026-12-04T08:15:00-05:00"),
        row("Official Bank Rate", "GBP", date="2026-12-04T07:00:00-05:00"),
        row("Unemployment Rate", "CAD", date="2026-12-04T08:30:00-05:00"),
    ])
    windows = ec.build_windows(events, lead=60, timeout=120, currencies=("USD", "EUR"))
    assert sorted(w.label for w in windows) == ["EUR Main Refinancing Rate", "USD CPI m/m"]
    cpi = next(w for w in windows if w.label.startswith("USD"))
    assert cpi.start == T - 60 and cpi.end == T + 120


# --- burst plan ------------------------------------------------------

class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def window(**kw):
    base = dict(event_id="e1", label="USD CPI m/m", start=T - 60, end=T + 120,
                targets=(BurstTarget("bls_cpi"), BurstTarget("finjuice", ("cpi", "consumer price"))))
    base.update(kw)
    return BurstWindow(**base)


def test_burst_window_lifecycle_pending_active_timeout():
    clock = Clock(T - 300)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    assert plan.active_for("bls_cpi") is None and plan.next_change() == T - 60
    assert plan.activate_due() == []
    clock.t = T - 60
    assert plan.active_for("bls_cpi") is not None and plan.active_for("fed_press") is None
    assert plan.activate_due() == ["bls_cpi", "finjuice"]
    assert plan.activate_due() == []                       # wake-ups are delivered once
    assert plan.next_change() == T + 120
    clock.t = T + 119.9
    assert plan.active_for("finjuice") is not None
    clock.t = T + 120
    assert plan.active_for("finjuice") is None and plan.next_change() is None   # timed out, back to normal


def test_release_seen_ends_burst_only_for_matching_items():
    clock = Clock(T - 10)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    assert plan.mark_item("finjuice", "Fed's Waller speaks on housing") == []              # unrelated news item
    assert plan.mark_item("fed_press", "Consumer prices up") == []                         # not a target
    assert plan.active_for("bls_cpi") is not None
    released = plan.mark_item("finjuice", "US CPI (OCT) ACTUAL 0.3% VS 0.3% EXP")
    assert len(released) == 1 and released[0].released_by == "finjuice"
    assert plan.active_for("bls_cpi") is None and plan.active_for("finjuice") is None      # both sources return to normal
    assert plan.next_change() is None
    assert plan.mark_item("bls_cpi", "anything") == []                                      # nothing left to release


def test_dedicated_source_any_new_item_ends_burst():
    clock = Clock(T)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    assert plan.mark_item("bls_cpi", "CPI for all items increases 0.4% in November")
    assert plan.active_for("finjuice") is None


def test_set_windows_preserves_released_state_and_drops_old_windows():
    clock = Clock(T)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    plan.mark_item("bls_cpi", "x")
    plan.set_windows([window(), window(event_id="old", start=T - 90000, end=T - 86400)])    # calendar refresh
    assert plan.active_for("bls_cpi") is None and set(plan.windows) == {"e1"}               # stays released


# --- polling integration -----------------------------------------------

def test_burst_interval_replaces_fast_interval_but_429_still_throttles():
    s = Source(id="b", label="B", url="https://e.com/f", poll_interval=30, reliability=0.9, tier="fast", fast_interval=20)
    settings = PollSettings(fast_enabled=True, fast_min_interval=3.0, burst_interval=2.0)

    class Mid:
        def uniform(self, a, b):
            return (a + b) / 2

    h = SourceHealth("b")
    assert polling.next_delay(s, h, settings, Mid(), bursting=True) == pytest.approx(2.0)
    assert polling.next_delay(s, h, settings, Mid(), bursting=False) == pytest.approx(20.0)
    h.record_failure("HTTP 429", 429)
    h.record_ok()
    assert polling.next_delay(s, h, settings, Mid(), bursting=True) == pytest.approx(30.0)   # throttled: not below normal
    h.retry_after = 90
    assert polling.next_delay(s, h, settings, Mid(), bursting=True) == 90                    # Retry-After always wins


async def test_wake_interrupts_a_long_sleep_and_watcher_wakes_sources_when_window_opens():
    clock = Clock(T - 120)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    ingestion._wakers.clear()
    ev_ = ingestion._wakers.setdefault("bls_cpi", asyncio.Event())

    sleeper = asyncio.create_task(ingestion._sleep_or_wake(3600, ev_))
    await asyncio.sleep(0)
    assert not sleeper.done()
    watcher = asyncio.create_task(ingestion.burst_watcher(plan, max_sleep=0.01))
    await asyncio.sleep(0.02)
    assert not sleeper.done()                               # the window opens at T-60, not yet
    clock.t = T - 59.9
    await asyncio.wait_for(sleeper, 1.0)                    # watcher saw the window open and woke the poller
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)
    ingestion._wakers.clear()


async def test_source_loop_uses_burst_interval_while_a_window_is_active(monkeypatch):
    ingestion.source_health.clear()
    clock = Clock(T)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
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
    ingestion._wakers.clear()
    s = Source(id="bls_cpi", label="BLS", url="https://e.com/f", poll_interval=30, reliability=0.99)
    settings = PollSettings(fast_enabled=True, fast_min_interval=3.0, burst_interval=2.0)

    async def never_wakes(delay, wake):
        await ingestion.asyncio.sleep(delay)

    monkeypatch.setattr(ingestion, "_sleep_or_wake", never_wakes)
    with pytest.raises(asyncio.CancelledError):
        await ingestion._source_loop(None, s, None, worker=0, settings=settings, plan=plan)
    assert sleeps[1] == pytest.approx(2.0) and sleeps[2] == pytest.approx(2.0)     # burst
    assert ingestion.get_health("bls_cpi").bursting is True
    sleeps.clear()
    clock.t = T + 500                                                               # window timed out
    with pytest.raises(asyncio.CancelledError):
        await ingestion._source_loop(None, s, None, worker=0, settings=settings, plan=plan)
    assert sleeps[1] == pytest.approx(30.0)                                         # back to normal
    assert ingestion.get_health("bls_cpi").bursting is False
    ingestion._wakers.clear()


async def test_process_items_ends_the_burst_when_the_release_item_arrives(monkeypatch):
    ingestion.seen_ids.clear()
    ingestion.source_health.clear()
    ingestion.deduper._entries.clear()
    clock = Clock(T + 5)
    plan = BurstPlan(clock)
    plan.set_windows([window()])
    monkeypatch.setattr(polling, "burst_plan", plan)
    src = Source(id="bls_cpi", label="BLS", url="https://e.com/f", poll_interval=30, reliability=0.99,
                 passthrough_priority=3, category_hint="MACRO_DATA")
    now = datetime.fromtimestamp(T + 5, tz=timezone.utc)
    items = [FeedItem("CPI for all items increases 0.4% in November; shelter rises", "http://bls/1", now)]
    assert plan.active_for("bls_cpi") is not None
    await process_items(src, items, analyze_headline_ex, SourceHealth("bls_cpi"), first_poll=False, now=now)
    assert plan.active_for("bls_cpi") is None and plan.windows["e1"].released_by == "bls_cpi"


# --- service: fetch, cache, rate limits ---------------------------------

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
        self.calls.append((url, dict(headers or {})))
        return self.responses.pop(0)


BODY = json.dumps(LIVE_ROWS + [row("CPI m/m", forecast="0.3%", previous="0.2%")]).encode()


def service(clock, **kw):
    return ec.CalendarService(refresh_sec=900, clock=clock, plan=BurstPlan(clock), **kw)


async def test_refresh_respects_the_rate_limit_and_uses_etag():
    clock = Clock(1_000_000.0)
    svc = service(clock)
    session = FakeSession([FakeResp(200, {"ETag": 'W/"abc"'}, BODY), FakeResp(304)])
    assert await svc.refresh(session) is True
    assert len(svc.events) == 5 and svc.status.last_fetch == clock.t
    assert svc.url == ec.DEFAULT_URL and session.calls[0][0] == ec.DEFAULT_URL
    clock.t += 60
    assert await svc.refresh(session) is False and len(session.calls) == 1        # too soon: no request
    clock.t += 900
    assert await svc.refresh(session) is True
    assert session.calls[1][1]["If-None-Match"] == 'W/"abc"'
    assert len(svc.events) == 5                                                    # 304 keeps the data


async def test_failures_back_off_honour_retry_after_and_serve_cached_events():
    clock = Clock(1_000_000.0)
    svc = service(clock)
    session = FakeSession([FakeResp(200, {}, BODY), FakeResp(429, {"Retry-After": "3000"}), FakeResp(500),
                           FakeResp(200, {}, b"<html>blocked</html>")])
    await svc.refresh(session)
    clock.t += 900
    assert await svc.refresh(session) is False
    assert svc.status.last_status == 429 and svc.status.next_attempt >= clock.t + 3000
    assert len(svc.events) == 5                                                    # stale copy still served
    clock.t = svc.status.next_attempt
    assert await svc.refresh(session) is False and svc.status.consecutive_failures == 2
    assert svc.status.next_attempt - clock.t >= 900 * 4                            # exponential backoff
    clock.t = svc.status.next_attempt
    assert await svc.refresh(session) is False and "unparseable" in svc.status.last_error
    assert len(svc.events) == 5
    snap = svc.status.to_dict(clock.t + 10_000, 900)
    assert snap["stale"] is True and snap["consecutive_failures"] == 3


async def test_cache_survives_restart_and_skips_the_immediate_request(tmp_path):
    db = TradingDatabase(str(tmp_path / "cal.db"))
    await db.connect()
    clock = Clock(1_000_000.0)
    svc = service(clock)
    await svc.attach_store(db)
    await svc.refresh(FakeSession([FakeResp(200, {}, BODY)]))
    await db.close()

    db2 = TradingDatabase(str(tmp_path / "cal.db"))
    await db2.connect()
    clock.t += 120
    restarted = service(clock)
    assert await restarted.attach_store(db2) is True
    assert len(restarted.events) == 5 and restarted.status.from_cache is True
    session = FakeSession([])
    assert await restarted.refresh(session) is False and session.calls == []         # still inside the refresh window
    await db2.close()


async def test_tick_builds_the_burst_plan_from_cached_events():
    clock = Clock(T - 3600)
    svc = service(clock, enabled_ids=lambda: {"bls_cpi", "bls_latest", "finjuice", "investinglive"})
    body = json.dumps([row("CPI m/m", forecast="0.3%"), row("Unemployment Claims", date="2026-12-04T10:30:00-05:00")]).encode()
    await svc.tick(FakeSession([FakeResp(200, {}, body)]))
    assert len(svc.plan.windows) == 2
    w = next(w for w in svc.plan.windows.values() if "CPI" in w.label)
    assert {t.source_id for t in w.targets} == {"bls_cpi", "bls_latest", "finjuice", "investinglive"}
    clock.t = T - 30
    assert svc.plan.active_for("bls_cpi") is not None


def test_upcoming_filters_and_snapshot_shape():
    clock = Clock(T - 3600)
    svc = service(clock)
    svc.events = ec.parse_calendar([
        row("CPI m/m", forecast="0.3%", previous="0.2%"), row("Housing Starts", impact="Medium"),
        row("Main Refinancing Rate", "EUR", date="2026-12-04T08:15:00-05:00"),
        row("Old Event", date="2026-11-20T08:30:00-05:00"), row("Chinese CPI", "CNY", date="2026-12-04T19:30:00-05:00"),
    ])
    assert [e.title for e in svc.upcoming()] == ["Main Refinancing Rate", "CPI m/m"]            # high impact, tracked ccys
    assert {e.title for e in svc.upcoming(min_impact="medium")} >= {"Housing Starts", "CPI m/m"}
    assert [e.title for e in svc.upcoming(currencies=("EUR",))] == ["Main Refinancing Rate"]
    snap = svc.snapshot()
    cpi = next(e for e in snap["events"] if e["title"] == "CPI m/m")
    assert cpi["seconds_until"] == 3600 and cpi["forecast"] == "0.3%" and "finjuice" in cpi["burst_sources"]
    assert snap["status"]["url"] == ec.DEFAULT_URL and snap["burst"]["lead_sec"] == 60


def test_api_calendar_endpoint(monkeypatch):
    clock = Clock(T - 600)
    svc = service(clock)
    svc.events = ec.parse_calendar([row("CPI m/m", forecast="0.3%", previous="0.2%"),
                                    row("Housing Starts", impact="Medium")])
    svc.update_plan()
    monkeypatch.setattr(ec, "_service", svc)
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    body = client.get("/api/calendar").json()
    assert [e["title"] for e in body["events"]] == ["CPI m/m"]
    assert body["events"][0]["time_utc"] == "2026-12-04T13:30:00+00:00"
    assert body["burst"]["lead_sec"] == 60 and body["burst"]["windows"][0]["state"] == "pending"
    assert body["status"]["url"] == ec.DEFAULT_URL
    assert len(client.get("/api/calendar?impact=medium").json()["events"]) == 2
    assert client.get("/api/calendar?impact=extreme").status_code == 422
