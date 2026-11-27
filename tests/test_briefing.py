"""Daily briefing: schedule, content, rendering, delivery, CLI."""
import json
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

import briefing as bf
import server
import signal_card as sc
from database import TradingDatabase
from notifier import Notifier, NotifierConfig, format_message

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 27, 7, 30, tzinfo=NY)              # Friday, 07:30 New York (12:30 UTC)
NOW_S = NOW.timestamp()


def ms(dt):
    return dt.timestamp() * 1000.0


def card(cid, minutes_ago, conf=0.7, category="FED_SPEAK", headline=None, status="active", confirmations=1, conflicts=()):
    c = sc.SignalCard(
        id=cid, created_ms=NOW_S * 1000 - minutes_ago * 60_000, headline=headline or f"Headline {cid}", category=category,
        origin="rules", assets=[sc.make_leg("DXY", "UP"), sc.make_leg("US10Y", "UP")], thesis=f"Thesis {cid}.", horizon="immediate",
        confidence=conf, invalidation={"text": f"Wrong if {cid}", "window_min": 30, "expires_ms": 0}, source_label="Fed",
        source_reliability=0.95, confirmations=confirmations)
    d = c.to_dict()
    d["status"] = status
    if status == "invalidated":
        d["invalidated_by"] = {"headline": "White House denies it", "source": "WH", "kind": "retraction"}
    d["conflicts"] = list(conflicts)
    return d


@pytest.fixture
async def db(tmp_path):
    d = TradingDatabase(str(tmp_path / "b.db"))
    await d.connect()
    yield d
    await d.close()


class FakeCalendar:
    class status:
        last_fetch = NOW_S - 3600

    def __init__(self, events=()):
        self.events = list(events)

    def upcoming(self, now=None, hours=72.0, min_impact=None, currencies=None, past_minutes=30.0):
        assert min_impact == "high" and past_minutes == 0
        return [e for e in self.events if now <= e.time.timestamp() <= now + hours * 3600]


def cal_event(title, hours_ahead, country="USD", forecast="", previous=""):
    import econ_calendar
    return econ_calendar.CalendarEvent(id=title, title=title, country=country, time=NOW.astimezone(timezone.utc) + timedelta(hours=hours_ahead),
                                       impact="High", forecast=forecast, previous=previous)


async def seed(db):
    await db.save_card_event(card("low", 120, conf=0.62), "card", 1)
    await db.save_card_event(card("high", 60, conf=0.8), "card", 2)
    await db.save_card_event(card("data", 30, conf=0.7, category="DATA_RELEASE"), "card", 3)            # 0.8 with the data bonus
    await db.save_card_event(card("confirmed", 10, conf=0.76, confirmations=4), "card", 4)               # 0.76 + 0.09
    await db.save_card_event(card("withdrawn", 90, status="invalidated"), "card_update", 5)
    await db.save_card_event(card("old", 60 * 20), "card", 6)                                              # outside the 16 h window
    await db.save_card_event(card("conflicted", 200, conf=0.5, conflicts=[{"asset": "DXY", "direction": "DOWN", "headline": "Cut seen"}]), "card", 7)


async def seed_track(db):
    yesterday = datetime(2026, 11, 26, 10, 0, tzinfo=NY)
    legs, ts = [], []
    for i, signal in enumerate((yesterday, yesterday + timedelta(hours=2), NOW - timedelta(hours=1), datetime(2026, 11, 25, 23, 59, tzinfo=NY))):
        legs.append({"card_id": f"t{i}", "asset": "DXY", "direction": "UP", "signal_ms": ms(signal), "category": "FED_SPEAK",
                     "source": "Fed", "origin": "rules", "confidence": 0.7, "conviction": "core", "status": "pending"})
        ts.append(signal)
    await db.track_register(legs, [1, 5, 15, 60])
    for i in range(4):
        for h in (1, 5, 15, 60):
            await db.track_save_return(f"t{i}", "DXY", h, "ok", 100.0, 1.0, 0.1 if i % 2 == 0 else -0.1)
    await db._db.execute("UPDATE track_legs SET status = 'done'")
    await db._db.commit()


def cfg(**kw):
    return bf.BriefingConfig(**kw)


# ─── configuration and schedule ───────────────────────────────────────

def test_parse_time_days_and_zone():
    assert bf.parse_time("07:30") == dtime(7, 30) and bf.parse_time(" 6:05 ") == dtime(6, 5)
    for bad in ("7", "25:00", "07:61", "", "abc"):
        with pytest.raises(ValueError):
            bf.parse_time(bad)
    assert bf.parse_days("mon-fri") == ("mon", "tue", "wed", "thu", "fri")
    assert bf.parse_days("sun, mon-wed") == ("sun", "mon", "tue", "wed") and bf.parse_days("sat-mon") == ("sat", "sun", "mon")
    for bad in ("", "funday", "mon-xyz"):
        with pytest.raises(ValueError):
            bf.parse_days(bad)
    assert bf.get_zone("Europe/London").key == "Europe/London"
    with pytest.raises(ValueError, match="time zone"):
        bf.get_zone("Mars/Olympus")


def test_config_from_env(monkeypatch):
    c = bf.BriefingConfig.from_env()
    assert c.enabled is False and c.at == dtime(7, 30) and c.tz == "America/New_York" and c.top == 10
    monkeypatch.setenv("SQUAWK_BRIEFING", "1")
    monkeypatch.setenv("SQUAWK_BRIEFING_TIME", "06:45")
    monkeypatch.setenv("SQUAWK_BRIEFING_TZ", "Europe/London")
    monkeypatch.setenv("SQUAWK_BRIEFING_DAYS", "mon,wed")
    monkeypatch.setenv("SQUAWK_BRIEFING_TOP", "3")
    c = bf.BriefingConfig.from_env()
    assert c.enabled and c.at == dtime(6, 45) and c.tz == "Europe/London" and c.days == ("mon", "wed") and c.top == 3
    monkeypatch.setenv("SQUAWK_BRIEFING_TZ", "Nowhere/Land")
    with pytest.raises(ValueError):
        bf.BriefingConfig.from_env()


def test_next_run_skips_weekends_and_respects_the_time_zone():
    c = cfg()
    assert bf.next_run(NOW - timedelta(minutes=1), c) == NOW                                          # earlier today
    assert bf.next_run(NOW, c) == datetime(2026, 11, 30, 7, 30, tzinfo=NY)                              # exactly now: next weekday (Mon)
    assert bf.next_run(datetime(2026, 11, 28, 12, 0, tzinfo=NY), c).date().isoformat() == "2026-11-30"  # Saturday
    utc_now = datetime(2026, 11, 27, 13, 0, tzinfo=timezone.utc)                                       # 08:00 in New York: already past
    assert bf.next_run(utc_now, c) == datetime(2026, 11, 30, 7, 30, tzinfo=NY)
    sundays = cfg(days=("sun",), at=dtime(20, 0))
    assert bf.next_run(NOW, sundays) == datetime(2026, 11, 29, 20, 0, tzinfo=NY)


def test_next_run_keeps_the_local_time_across_a_daylight_saving_change():
    c = cfg()
    before = bf.next_run(datetime(2027, 3, 12, 12, 0, tzinfo=NY), c)                                    # Friday before the US change
    assert before == datetime(2027, 3, 15, 7, 30, tzinfo=NY)
    assert before.utcoffset() == timedelta(hours=-4) and datetime(2026, 11, 30, 7, 30, tzinfo=NY).utcoffset() == timedelta(hours=-5)
    assert before.astimezone(timezone.utc).hour == 11                                                    # 07:30 EDT = 11:30 UTC


# ─── content ──────────────────────────────────────────────────────────

def test_rank_score_prefers_confidence_data_releases_and_confirmations():
    base = {"confidence": 0.7, "category": "FED_SPEAK", "confirmations": 1}
    assert bf.rank_score({**base, "category": "DATA_RELEASE"}) == pytest.approx(0.8)
    assert bf.rank_score({**base, "confirmations": 4}) == pytest.approx(0.79)
    assert bf.rank_score({**base, "confirmations": 40}) == pytest.approx(0.79)                        # capped at three extra sources


async def test_build_ranks_cards_lists_withdrawn_and_stays_inside_the_window(db):
    await seed(db)
    b = await bf.build(db, cfg(top=3), NOW_S, FakeCalendar())
    ids = [c["id"] for c in b["cards"]]
    assert ids == ["confirmed", "high", "data"] and "old" not in ids and "withdrawn" not in ids
    assert b["counts"] == {"cards": 6, "shown": 3, "withdrawn": 1}
    assert [c["id"] for c in b["withdrawn"]] == ["withdrawn"] and "White House denies it" in b["withdrawn"][0]["withdrawn_by"]
    full = await bf.build(db, cfg(top=10), NOW_S)
    assert [c["id"] for c in full["cards"]][-1] == "conflicted" and full["cards"][-1]["conflicts"] == ["DXY DOWN: Cut seen"]
    assert full["cards"][0]["time"].startswith("Fri") and full["window"]["hours"] == 16.0
    wide = await bf.build(db, cfg(), NOW_S, lookback_hours=30)
    assert "old" in [c["id"] for c in wide["cards"]]


async def test_build_calendar_section_is_honest_about_missing_data(db):
    none = await bf.build(db, cfg(), NOW_S, None)
    assert none["calendar"]["available"] is False and none["calendar"]["events"] == []
    empty = await bf.build(db, cfg(), NOW_S, FakeCalendar())
    assert empty["calendar"]["available"] is False and "no calendar data" in empty["calendar"]["note"]
    cal = FakeCalendar([cal_event("CPI y/y", 2, forecast="3.1%", previous="3.2%"), cal_event("Fed speaker", 30), cal_event("Past", -3)])
    b = await bf.build(db, cfg(), NOW_S, cal)
    assert [e["title"] for e in b["calendar"]["events"]] == ["CPI y/y"]                                    # only the next 24 h
    assert b["calendar"]["events"][0]["time"] == "Fri 09:30" and b["calendar"]["stale"] is False
    cal.status.last_fetch = NOW_S - 13 * 3600
    assert (await bf.build(db, cfg(), NOW_S, cal))["calendar"]["stale"] is True


async def test_yesterday_means_the_previous_local_calendar_day(db):
    await seed_track(db)
    b = await bf.build(db, cfg(), NOW_S)
    y = b["yesterday"]
    assert y["date"] == "Thu 26 Nov 2026"
    assert y["overall"]["1"]["n"] == 2 and y["overall"]["60"]["n"] == 2                                  # t0 and t1 only: not t2 (today), not t3 (23:59 the day before)
    assert y["overall"]["1"]["hit_rate"] == 0.5 and y["overall"]["1"]["flag"] == "insufficient data (<30)"
    assert y["coverage"]["cards"] == 2
    tokyo = await bf.build(db, cfg(tz="Asia/Tokyo"), NOW_S)             # Friday 21:30 in Tokyo: Thursday there ends at 10:00 in New York
    assert tokyo["yesterday"]["date"] == "Thu 26 Nov 2026" and tokyo["yesterday"]["overall"]["1"]["n"] == 1   # only t3 falls inside


async def test_yesterday_on_monday_is_the_previous_friday(db):
    assert bf.previous_weekday(datetime(2026, 11, 30).date()).isoformat() == "2026-11-27"          # Monday -> Friday
    assert bf.previous_weekday(datetime(2026, 11, 29).date()).isoformat() == "2026-11-27"          # Sunday -> Friday
    assert bf.previous_weekday(datetime(2026, 12, 1).date()).isoformat() == "2026-11-30"           # Tuesday -> Monday
    friday = datetime(2026, 11, 27, 10, 0, tzinfo=NY)
    await db.track_register([{"card_id": "fri", "asset": "DXY", "direction": "UP", "signal_ms": ms(friday), "category": "FED_SPEAK",
                              "source": "Fed", "origin": "rules", "confidence": 0.7, "conviction": "core", "status": "pending"}], [1])
    await db.track_save_return("fri", "DXY", 1, "ok", 100.0, 1.0, 0.1)
    monday = datetime(2026, 11, 30, 7, 30, tzinfo=NY)
    b = await bf.build(db, cfg(), monday.timestamp())
    assert b["yesterday"]["date"] == "Fri 27 Nov 2026" and b["yesterday"]["overall"]["1"]["n"] == 1


# ─── rendering ────────────────────────────────────────────────────────

async def test_markdown_and_html_contain_every_section_and_escape_html(db):
    await db.save_card_event(card("x", 5, headline="<script>alert(1)</script> Fed hikes & more"), "card", 1)
    await db.save_card_event(card("w", 50, status="invalidated"), "card_update", 2)
    await seed_track(db)
    cal = FakeCalendar([cal_event("CPI <b>y/y</b>", 3, forecast="3.1%")])
    b = await bf.build(db, cfg(), NOW_S, cal)
    md = bf.render_markdown(b)
    for needle in ("# Squawk Box briefing - Fri 27 Nov 2026 07:30 EST", "## Top cards", "Assets: US Dollar Index UP", "Wrong if:",
                   "## Withdrawn", "## Upcoming high-impact events", "forecast 3.1%", "## Yesterday's track record (Thu 26 Nov 2026)",
                   "n=2 (2 cards)", "[insufficient data (<30)]", "not predictions or advice"):
        assert needle in md, needle
    page = bf.render_html(b)
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "CPI <b>y/y</b>" not in page and "CPI &lt;b&gt;y/y&lt;/b&gt;" in page
    assert page.startswith("<!doctype html>") and "prefers-color-scheme:dark" in page and "insufficient data" in page


async def test_empty_briefing_renders_without_error(db):
    b = await bf.build(db, cfg(), NOW_S)
    md, page = bf.render_markdown(b), bf.render_html(b)
    assert "No cards in this window." in md and "No cards were priced for yesterday." in md and "No cards" in page
    json.dumps(b)                                                                                         # the JSON form must serialise


# ─── delivery ─────────────────────────────────────────────────────────

def test_notify_briefing_splits_long_text_at_paragraph_breaks_and_defuses_mentions():
    n = Notifier(NotifierConfig(discord_url="https://discord.example/hook", queue_size=50))
    para = "word " * 120                                                                                    # 600 chars
    text = "\n\n".join([f"# Title\n{para}"] + [f"**Card {i}** {para}" for i in range(6)] + ["tail @everyone"])
    count = n.notify_briefing(text)
    msgs = [e["text"] for e in n._queue]
    assert count == len(msgs) >= 3 and all(len(m) <= 1800 for m in msgs)
    assert "\n\n".join(msgs).count("Card") == 6 and all(not m.startswith("\n") for m in msgs)
    rendered = [format_message(e, "discord") for e in n._queue]
    assert "@everyone" not in rendered[-1] and "@​everyone" in rendered[-1]
    assert Notifier(NotifierConfig()).notify_briefing("anything") == 0                                      # no channel configured
    huge = Notifier(NotifierConfig(slack_url="https://hooks.slack.example/x", queue_size=50))
    assert huge.notify_briefing("x" * 5000) == 3 and all(len(e["text"]) <= 1800 for e in huge._queue)


async def test_scheduler_sends_once_per_scheduled_day_and_retries_after_a_failure(db):
    await seed(db)
    sent = []

    async def deliver(md, data):
        sent.append(md)

    async def getter():
        return db

    sched = bf.BriefingScheduler(getter, cfg(), deliver, lambda: FakeCalendar(), clock=lambda: NOW_S)
    assert await sched.run_once(NOW) is True and len(sent) == 1 and "## Top cards" in sent[0]
    assert await sched.run_once(NOW) is False and len(sent) == 1                                          # already sent for that day (restart-safe)
    assert (await sched.run_once(NOW + timedelta(days=3))) is True and len(sent) == 2
    latest = json.loads((await db.kv_get(bf.KV_LATEST))[1])
    assert latest["markdown"].startswith("# Squawk Box briefing") and "<html" in latest["html"]

    async def broken(md, data):
        raise RuntimeError("channel down")

    bad = bf.BriefingScheduler(getter, cfg(), broken, lambda: None, clock=lambda: NOW_S)
    with pytest.raises(RuntimeError):
        await bad.run_once(NOW + timedelta(days=10))
    assert (await db.kv_get(bf.KV_LAST_SENT))[1] != (NOW + timedelta(days=10)).date().isoformat()          # not marked sent


async def test_scheduler_catches_up_after_a_late_start_but_only_once(db):
    await seed(db)
    sent = []

    async def deliver(md, data):
        sent.append(md)

    async def getter():
        return db

    early = datetime(2026, 11, 27, 6, 0, tzinfo=NY)                                       # before the 07:00 briefing
    c = cfg(at=dtime(7, 0))
    assert await bf.BriefingScheduler(getter, c, deliver, lambda: None, clock=lambda: early.timestamp()).catch_up() is False
    assert sent == []
    late = bf.BriefingScheduler(getter, c, deliver, lambda: None, clock=lambda: NOW_S)    # starts at 07:30: missed the slot
    assert await late.catch_up() is True and len(sent) == 1
    assert (await db.kv_get(bf.KV_LAST_SENT))[1] == "2026-11-27"                            # persisted
    restarted = bf.BriefingScheduler(getter, c, deliver, lambda: None, clock=lambda: NOW_S + 60)
    assert await restarted.catch_up() is False and len(sent) == 1                          # no second send after another restart
    weekend = datetime(2026, 11, 28, 9, 0, tzinfo=NY)                                       # Saturday: not a briefing day
    assert await bf.BriefingScheduler(getter, c, deliver, lambda: None, clock=lambda: weekend.timestamp()).catch_up() is False


# ─── CLI and API ──────────────────────────────────────────────────────

def test_cli_prints_markdown_json_html_and_writes_files(tmp_path, capsys):
    path = str(tmp_path / "cli.db")
    import asyncio

    async def prepare():
        d = TradingDatabase(path)
        await d.connect()
        await d.save_card_event(card("c1", 5), "card", 1)
        await d.close()

    asyncio.run(prepare())
    assert bf.main(["--db", path, "--hours", "100000"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Squawk Box briefing") or "Squawk Box briefing" in out
    assert bf.main(["--db", path, "--format", "json", "--hours", "100000"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["cards"] == 1 and data["calendar"]["available"] is False
    target = tmp_path / "b.html"
    assert bf.main(["--db", path, "--format", "html", "--out", str(target)]) == 0
    assert target.read_text(encoding="utf-8").startswith("<!doctype html>")
    assert bf.main(["--db", path, "--tz", "Mars/Olympus"]) == 2


def test_cli_send_without_a_channel_fails_cleanly(tmp_path, monkeypatch, capsys):
    for k in ("DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    assert bf.main(["--db", str(tmp_path / "n.db"), "--send"]) == 1
    assert "no alert channel configured" in capsys.readouterr().err


def test_main_cli_routes_briefing(tmp_path, capsys, monkeypatch):
    import trading_config as tc
    monkeypatch.setattr(tc, "DB_PATH", str(tmp_path / "routed.db"))
    from squawkbox.cli import main
    assert main(["briefing", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["tz"] == "America/New_York"


async def test_api_briefing(db, monkeypatch):
    await seed(db)

    async def _db():
        return db

    monkeypatch.setattr(server, "get_db", _db)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, client=("203.0.113.9", 1)), base_url="http://t")
    try:
        r = await client.get("/api/briefing?hours=100000")
        assert r.status_code == 200 and r.text.startswith("# Squawk Box briefing") and r.headers["content-type"].startswith("text/markdown")
        assert (await client.get("/api/briefing?format=html&hours=100000")).text.startswith("<!doctype html>")
        body = (await client.get("/api/briefing?format=json&top=2&hours=100000")).json()
        assert len(body["cards"]) == 2 and "yesterday" in body
        assert (await client.get("/api/briefing?format=pdf")).status_code == 422
    finally:
        await client.aclose()
