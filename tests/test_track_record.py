"""Track record: no lookahead, no guessed prices, honest aggregation."""
import pytest
from fastapi.testclient import TestClient

import price_feed
import server
import signal_card as sc
import track_record as tr
from database import TradingDatabase
from price_feed import Bar

T0 = 1_800_000_000_000          # a whole minute boundary (ms)
MIN = 60_000


def bar(minute, close):
    """The 1-minute bar that opens `minute` minutes after T0."""
    return Bar(T0 + minute * MIN, close)


def series(closes, start=-10):
    return [bar(start + i, c) for i, c in enumerate(closes)]


# ─── price_at: the no-lookahead rule ──────────────────────────────────

def test_price_at_uses_only_bars_completed_by_the_timestamp():
    bars = [bar(-2, 100.0), bar(-1, 101.0), bar(0, 999.0)]         # bar(0) is still forming at T0 and ends at T0+60s
    assert tr.price_at(bars, T0, 180_000) == (101.0, T0)           # bar(-1) ended exactly at T0: known at T0
    assert tr.price_at(bars, T0 - 1, 180_000) == (100.0, T0 - MIN)
    assert tr.price_at(bars, T0 + MIN, 180_000) == (999.0, T0 + MIN)
    assert tr.price_at([bar(0, 5.0)], T0, 180_000) is None         # nothing completed yet


def test_price_at_is_unchanged_by_anything_that_happens_after_the_timestamp():
    base = series([100.0, 100.5, 101.0, 101.5], start=-4)          # last bar ends at T0
    crash = base + [bar(0, 1.0), bar(1, 1.0), bar(2, 1.0)]
    boom = base + [bar(0, 1e9)]
    assert tr.price_at(base, T0, 180_000) == tr.price_at(crash, T0, 180_000) == tr.price_at(boom, T0, 180_000)


def test_price_at_refuses_a_stale_bar_instead_of_carrying_it_forward():
    bars = [bar(-60, 50.0)]
    assert tr.price_at(bars, T0, 180_000) is None
    assert tr.price_at(bars, T0 - 59 * MIN, 180_000) == (50.0, T0 - 59 * MIN)


def test_directional_return_signs():
    assert tr.directional_return_pct("UP", 100.0, 101.0) == pytest.approx(1.0)
    assert tr.directional_return_pct("DOWN", 100.0, 101.0) == pytest.approx(-1.0)
    assert tr.directional_return_pct("DOWN", 100.0, 99.0) == pytest.approx(1.0)


# ─── statistics ───────────────────────────────────────────────────────

def test_summarize_counts_hits_flats_and_flags_small_samples():
    s = tr.summarize([1.0, -1.0, 0.0, 2.0], ["a", "a", "b", "c"])      # card a: mean 0 (flat), b flat, c a hit
    assert (s["n"], s["hits"], s["misses"], s["flat"], s["n_cards"], s["n_legs"]) == (3, 1, 0, 2, 3, 4)
    assert s["legs"]["n"] == 4 and s["legs"]["hit_rate"] == 0.5 and s["legs"]["independent"] is False
    assert s["hit_rate"] == pytest.approx(1 / 3, abs=1e-4) and s["median_return_pct"] == 0.0 and s["mean_return_pct"] == pytest.approx(0.6667, abs=1e-3)
    assert s["insufficient"] is True and s["flag"] == "insufficient data (<30)"
    thirty = tr.summarize([1.0] * 30)
    assert thirty["insufficient"] is False and thirty["flag"] is None
    assert tr.summarize([29 * 1.0][:0] + [1.0] * 29)["flag"] == "insufficient data (<30)"
    empty = tr.summarize([])
    assert empty["n"] == 0 and empty["hit_rate"] is None and empty["hit_rate_ci95"] is None and empty["insufficient"]


def test_many_legs_of_few_cards_never_clear_the_insufficient_flag():
    ids = [f"c{i % 4}" for i in range(40)]                                # 40 legs, 4 cards
    s = tr.summarize([0.1] * 40, ids)
    assert s["n_legs"] == 40 and s["n"] == s["n_cards"] == 4
    assert s["insufficient"] is True and s["flag"] == "insufficient data (<30)"
    lo, hi = s["hit_rate_ci95"]
    assert (lo, hi) == tuple(round(x, 4) for x in tr.wilson_interval(4, 4))          # interval from 4 trials, not 40
    assert hi - lo > 0.3
    many = tr.summarize([0.1] * 30, [f"c{i}" for i in range(30)])
    assert many["insufficient"] is False


def test_card_is_a_hit_when_its_legs_net_positive():
    s = tr.summarize([1.0, 1.0, -0.5, -2.0], ["a", "a", "a", "b"])                  # a: mean +0.5 hit, b: -2 miss
    assert (s["hits"], s["misses"], s["n"]) == (1, 1, 2)
    assert s["legs"]["hit_rate"] == 0.5


def test_wilson_interval_is_wide_for_small_n_and_contains_the_rate():
    lo, hi = tr.wilson_interval(6, 10)
    assert 0.30 < lo < 0.33 and 0.81 < hi < 0.85
    lo, hi = tr.wilson_interval(600, 1000)
    assert 0.56 < lo < 0.60 and 0.60 < hi < 0.64
    assert tr.wilson_interval(0, 0) == (None, None)
    assert tr.wilson_interval(0, 5)[0] == 0.0 and tr.wilson_interval(5, 5)[1] == 1.0


def test_confidence_buckets():
    assert [tr.confidence_bucket(c) for c in (None, 0.59, 0.6, 0.79, 0.8, 1.0)] == [
        "<0.60", "<0.60", "0.60-0.70", "0.70-0.80", ">=0.80", ">=0.80"]


def test_report_groups_every_horizon_and_never_selects():
    rows = []
    for i in range(35):
        rows.append({"card_id": f"c{i}", "asset": "DXY", "horizon_min": 5, "ret_pct": 0.1 if i % 3 else -0.1,
                     "category": "FED_SPEAK", "source": "Fed", "origin": "rules", "confidence": 0.65})
    rows.append({"card_id": "x", "asset": "GOLD", "horizon_min": 1, "ret_pct": 0.2, "category": "GEO_RISK",
                 "source": "Reuters", "origin": "llm", "confidence": 0.85})
    rep = tr.build_report(rows, {"cards": 36, "legs": {}}, now_ms=1.0)
    assert set(rep["overall"]) == {"1", "5", "15", "60"}
    assert rep["overall"]["5"]["n"] == 35 and rep["overall"]["5"]["insufficient"] is False
    assert rep["overall"]["1"]["n"] == 1 and rep["overall"]["1"]["insufficient"] is True
    assert rep["overall"]["15"]["n"] == 0
    assert rep["by_category"]["FED_SPEAK"]["5"]["hits"] == 23 and rep["by_category"]["GEO_RISK"]["5"]["n"] == 0
    assert set(rep["by_confidence"]) == {"0.60-0.70", ">=0.80"} and set(rep["by_asset"]) == {"DXY", "GOLD"}
    assert "best" not in str(rep.keys()) and rep["min_samples"] == 30
    assert any("trial is the card" in m for m in rep["method"])


# ─── parsers (shapes verified against the live endpoints) ─────────────

def test_parse_yahoo_bars_skips_gaps_and_can_invert():
    payload = {"chart": {"result": [{"timestamp": [1795812300, 1795812360, 1795812420],
                                     "indicators": {"quote": [{"close": [1.0938, None, 1.0941]}]}}]}}
    bars = price_feed.parse_yahoo_bars(payload)
    assert [(b.open_ms, b.close) for b in bars] == [(1795812300 // 60 * 60_000, 1.0938), (1795812420 // 60 * 60_000, 1.0941)]
    inv = price_feed.parse_yahoo_bars({"chart": {"result": [{"timestamp": [60], "indicators": {"quote": [{"close": [160.0]}]}}]}}, invert=True)
    assert inv[0].close == pytest.approx(1 / 160.0)
    assert price_feed.parse_yahoo_bars({"chart": {"result": None}}) == []
    assert price_feed.parse_yahoo_bars({"chart": {"result": [{"meta": {}}]}}) == []        # market closed: no timestamps


def test_parse_binance_klines():
    rows = [[1795811880000, "59747.93", "59758.39", "59747.92", "59758.38", "0.8", 1795811939999, "x", 1, "a", "b", "0"],
            ["bad"], [1795811940000, "1", "1", "1", "0", "0"]]
    assert [(b.open_ms, b.close) for b in price_feed.parse_binance_klines(rows)] == [(1795811880000, 59758.38)]


def test_asset_feed_map_is_honest_about_what_is_unpriced():
    assert price_feed.bars_source("US2Y") is None and price_feed.bars_source("EUR10Y") is None
    assert price_feed.bars_source("US10Y").symbol == "^TNX"
    assert price_feed.bars_source("JPY").invert is True and price_feed.bars_source("EUR").invert is False
    assert price_feed.bars_source("SECTOR:BANKS").symbol == "XLF" and price_feed.bars_source("SECTOR:NOPE") is None
    assert price_feed.bars_source("TICKER:BRK.B").symbol == "BRK-B"


# ─── recorder against a real temporary database ───────────────────────

class FakeProvider:
    def __init__(self, bars_by_asset=None):
        self.bars_by_asset = bars_by_asset or {}
        self.calls = []
        self.fail = False

    async def bars(self, asset, start_ms, end_ms):
        self.calls.append((asset, start_ms, end_ms))
        if self.fail:
            return None
        return list(self.bars_by_asset.get(asset, []))


class Clock:
    def __init__(self, ms):
        self.ms = ms

    def __call__(self):
        return self.ms / 1000.0


@pytest.fixture
async def rec(tmp_path):
    db = TradingDatabase(str(tmp_path / "t.db"))
    await db.connect()
    clock = Clock(T0)
    provider = FakeProvider()

    async def getter():
        return db

    r = tr.TrackRecorder(getter, provider, clock=clock, stale_ms=180_000)
    r.db, r.clock, r.provider = db, clock, provider
    yield r
    await db.close()


def card_event(cid="c1", assets=(("DXY", "UP"),), created=T0, category="FED_SPEAK", conf=0.7, source="Fed", published=None):
    legs = [sc.make_leg(a, d) for a, d in assets]
    card = sc.SignalCard(id=cid, created_ms=created, headline="h", category=category, origin="rules", assets=legs,
                         thesis="t", horizon="immediate", confidence=conf,
                         invalidation={"text": "x", "window_min": 30, "expires_ms": created + 1}, source_label=source)
    return {"seq": 1, "type": "card", "ts_ms": created if published is None else published, "card": card.to_dict()}


async def legs_of(rec):
    cur = await rec.db._db.execute("SELECT card_id, asset, status, reason, ref_price FROM track_legs ORDER BY asset")
    return [dict(r) for r in await cur.fetchall()]


async def returns_of(rec, asset="DXY"):
    cur = await rec.db._db.execute(
        "SELECT horizon_min, status, price, ret_pct FROM track_returns WHERE asset = ? ORDER BY horizon_min", (asset,))
    return [tuple(r) for r in await cur.fetchall()]


async def test_registration_marks_unpriced_and_untracked_legs_and_is_idempotent(rec):
    ev = card_event(assets=(("DXY", "UP"), ("US2Y", "UP"), ("EUR2Y", "DOWN"), ("SECTOR:BANKS", "WATCH"), ("BTC", "DOWN")))
    await rec.on_card_event(ev)
    await rec.on_card_event(ev)                                                    # replay: no duplicates
    await rec.on_card_event({**ev, "type": "card_update"})                         # updates never register
    got = {l["asset"]: (l["status"], l["reason"]) for l in await legs_of(rec)}
    assert got["DXY"][0] == "pending" and got["BTC"][0] == "pending"
    assert got["US2Y"] == ("unpriced", "no free price feed") and got["EUR2Y"][0] == "unpriced"
    assert got["SECTOR:BANKS"] == ("untracked", "no direction")
    assert len(await returns_of(rec)) == 4 and await returns_of(rec, "US2Y") == []   # horizons only for priced legs


async def test_nothing_resolves_before_the_horizon_and_horizons_resolve_independently(rec):
    await rec.on_card_event(card_event())
    # bars: reference bar closes 100.0 at T0; +1m bar 101.0; +5m bar 102.0
    rec.provider.bars_by_asset["DXY"] = series([99.0, 100.0], start=-2) + [bar(0, 101.0), bar(1, 101.2), bar(2, 101.3),
                                                                           bar(3, 101.4), bar(4, 102.0)]
    rec.clock.ms = T0 + 30_000
    assert await rec.tick() == 0 and rec.provider.calls == []                        # +1m not due yet
    rec.clock.ms = T0 + MIN + 25_000
    assert await rec.tick() == 1                                                     # only the +1m horizon
    r = await returns_of(rec)
    assert r[0][:2] == (1, "ok") and r[0][2] == 101.0 and r[0][3] == pytest.approx(1.0)
    assert [x[1] for x in r[1:]] == ["pending"] * 3
    assert (await legs_of(rec))[0]["status"] == "pending" and (await legs_of(rec))[0]["ref_price"] == 100.0
    rec.clock.ms = T0 + 5 * MIN + 25_000
    assert await rec.tick() == 1
    assert (await returns_of(rec))[1][3] == pytest.approx(2.0)                       # 100 -> 102, UP
    rec.clock.ms = T0 + 61 * MIN
    await rec.tick()                                                                 # 15m and 60m: no fresh bar -> stale
    r = await returns_of(rec)
    assert [x[1] for x in r] == ["ok", "ok", "stale", "stale"]
    assert (await legs_of(rec))[0]["status"] == "done"


async def test_prices_are_measured_from_publish_time_and_first_seen_is_kept(rec):
    pub = T0 + 3 * MIN                                                               # the story was first seen 3 min before publishing
    await rec.on_card_event(card_event(published=pub))
    cur = await rec.db._db.execute("SELECT signal_ms, first_seen_ms FROM track_legs")
    row = dict(await cur.fetchone())
    assert row == {"signal_ms": pub, "first_seen_ms": T0}
    cur = await rec.db._db.execute("SELECT horizon_min, target_ms FROM track_returns ORDER BY horizon_min")
    assert [(h, t) for h, t in await cur.fetchall()][0] == (1, pub + MIN)           # horizons run from publish, not from first sight
    rec.provider.bars_by_asset["DXY"] = series([100.0, 100.0], start=-2) + [bar(0, 150.0), bar(2, 120.0), bar(3, 121.2)]
    rec.clock.ms = pub + 2 * MIN
    await rec.tick()
    assert (await legs_of(rec))[0]["ref_price"] == 120.0 and (await returns_of(rec))[0][3] == pytest.approx(1.0)
    rep = await rec.report()
    assert rep["timing"]["median_publish_delay_sec"] == 180.0 and rep["timing"]["n_cards"] == 1


async def test_reference_price_cannot_see_the_future_even_when_resolved_late(rec):
    await rec.on_card_event(card_event(assets=(("GOLD", "DOWN"),)))
    future_crash = series([2000.0, 2001.0], start=-2) + [bar(0, 1.0), bar(1, 1.0)]    # prices after T0 collapse
    rec.provider.bars_by_asset["GOLD"] = future_crash
    rec.clock.ms = T0 + 3 * MIN                                                       # resolved 2 minutes late
    await rec.tick()
    leg = (await legs_of(rec))[0]
    assert leg["ref_price"] == 2001.0                                                 # the last bar completed at T0, not a later one
    r = await returns_of(rec, "GOLD")
    assert r[0][3] == pytest.approx(directional(2001.0, 1.0, "DOWN"))                 # +1m: bar(0) completed at T0+60s


def directional(ref, p, d):
    return tr.directional_return_pct(d, ref, p)


async def test_no_reference_price_fails_the_leg_and_excludes_it(rec):
    await rec.on_card_event(card_event(assets=(("ES", "UP"),)))
    rec.provider.bars_by_asset["ES"] = [bar(-120, 7000.0), bar(1, 7001.0)]            # last completed bar at T0 is 2 h old
    rec.clock.ms = T0 + 2 * MIN
    await rec.tick()
    leg = (await legs_of(rec))[0]
    assert leg["status"] == "failed" and "no reference price" in leg["reason"]
    assert {x[1] for x in await returns_of(rec, "ES")} == {"unavailable"}
    assert await rec.db.track_sample_rows() == []


async def test_closed_market_with_no_bars_is_not_guessed(rec):
    await rec.on_card_event(card_event(assets=(("OIL", "UP"),)))
    rec.provider.bars_by_asset["OIL"] = []
    rec.clock.ms = T0 + 2 * MIN
    await rec.tick()
    assert (await legs_of(rec))[0]["status"] == "failed" and await rec.db.track_sample_rows() == []


async def test_fetch_failures_are_retried_then_given_up(rec):
    await rec.on_card_event(card_event(assets=(("BTC", "UP"),)))
    rec.provider.fail = True
    rec.clock.ms = T0 + 2 * MIN
    await rec.tick()
    assert (await legs_of(rec))[0]["status"] == "pending" and rec.stats["fetch_errors"] == 1
    rec.provider.fail = False
    rec.provider.bars_by_asset["BTC"] = series([100.0, 100.0], start=-2) + [bar(0, 100.0), bar(1, 100.5)]
    await rec.tick()
    assert (await returns_of(rec, "BTC"))[0][:2] == (1, "ok")                         # resolved late, from timestamps
    rec.provider.fail = True
    rec.clock.ms = T0 + 60 * MIN + 3 * 3_600_000
    await rec.tick()
    assert (await legs_of(rec))[0]["status"] == "failed"


async def test_report_excludes_unpriced_and_filters_invalidated_cards(rec):
    for i in range(2):
        cid = f"c{i}"
        ev = card_event(cid, assets=(("DXY", "UP"), ("US2Y", "UP")), created=T0 + i * 10 * MIN, source="Fed")
        await rec.db.save_card_event(ev["card"], "card", ev["ts_ms"])
        await rec.on_card_event(ev)
        rec.provider.bars_by_asset.setdefault("DXY", [])
        base = i * 10
        rec.provider.bars_by_asset["DXY"] += series([100.0, 100.0], start=base - 2) + [bar(base, 100.0 + (1 if i == 0 else -1))]
    rec.provider.bars_by_asset["DXY"].sort(key=lambda b: b.open_ms)
    rec.clock.ms = T0 + 12 * MIN
    await rec.tick()
    rep = await rec.report()
    one = rep["overall"]["1"]
    assert one["n"] == 2 and one["hits"] == 1 and one["misses"] == 1 and one["hit_rate"] == 0.5 and one["insufficient"]
    assert rep["coverage"]["legs"]["unpriced"] == 2 and "US2Y" in rep["coverage"]["unpriced_assets"]
    assert set(rep["by_asset"]) == {"DXY"} and "US2Y" not in rep["by_asset"]            # never estimated
    assert rep["by_source"]["Fed"]["1"]["n"] == 2
    await rec.db._db.execute("UPDATE cards SET status = 'invalidated' WHERE id = 'c1'")
    await rec.db._db.commit()
    assert (await rec.report())["overall"]["1"]["n"] == 2
    assert (await rec.report(include_invalidated=False))["overall"]["1"]["n"] == 1
    assert (await rec.report(since_ms=T0 + 5 * MIN))["overall"]["1"]["n"] == 1


async def test_short_direction_wins_when_the_price_falls(rec):
    await rec.on_card_event(card_event(assets=(("OIL", "DOWN"),)))
    rec.provider.bars_by_asset["OIL"] = series([80.0, 80.0], start=-2) + [bar(0, 79.2)]
    rec.clock.ms = T0 + 2 * MIN
    await rec.tick()
    assert (await returns_of(rec, "OIL"))[0][3] == pytest.approx(1.0)


# ─── API ──────────────────────────────────────────────────────────────

def test_api_track_record_and_dashboard_tab(monkeypatch):
    seen = {}

    class FakeRecorder:
        async def report(self, include_invalidated=True, since_ms=None):
            seen.update(include_invalidated=include_invalidated, since_ms=since_ms)
            return tr.build_report([], {"cards": 0, "legs": {}, "unpriced_assets": {}}, include_invalidated, since_ms, 1.0)

    monkeypatch.setattr(server, "track_recorder", FakeRecorder())
    client = TestClient(server.app, client=("203.0.113.9", 1))
    body = client.get("/api/track-record?include_invalidated=false&since_ms=5").json()
    assert seen == {"include_invalidated": False, "since_ms": 5.0}
    assert body["min_samples"] == 30 and body["horizons_min"] == [1, 5, 15, 60] and body["overall"]["5"]["n"] == 0
    import pathlib
    static = pathlib.Path(server.STATIC_DIR)
    assert 'id="track-view"' in (static / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in (static / "track.js").read_text(encoding="utf-8")
