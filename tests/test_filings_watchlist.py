"""SEC 8-K intelligence and watchlists."""
import json
import os

import httpx
import pytest

import filings
import ingestion
import server
import signal_card as sc
import sources
import subscriber_api as api
import subscribers as subs
import watchlist
from card_service import CardService
from database import TradingDatabase
from filters import analyze_headline_ex
from ingestion import Headline

# Shape captured from https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&output=atom (names trimmed to fit).
FEED = """<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Latest Filings - Fri, 27 Nov 2026 16:07:32 EST</title>
<entry>
<title>8-K - SILVER BOW MINING CORP. (0002067674) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/2067674/000153949726003114/0001539497-26-003114-index.htm"/>
<summary type="html">
 &lt;b&gt;Filed:&lt;/b&gt; 2026-11-27 &lt;b&gt;AccNo:&lt;/b&gt; 0001539497-26-003114 &lt;b&gt;Size:&lt;/b&gt; 203 KB
&lt;br&gt;Item 7.01: Regulation FD Disclosure
&lt;br&gt;Item 9.01: Financial Statements and Exhibits
</summary>
<updated>2026-11-27T16:05:37-05:00</updated>
<category scheme="https://www.sec.gov/" label="form type" term="8-K"/>
<id>urn:tag:sec.gov,2008:accession-number=0001539497-26-003114</id>
</entry><entry>
<title>8-K - Rocky Mountain Chocolate Factory, Inc. (0000718413) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/718413/x-index.htm"/>
<summary type="html">
 &lt;b&gt;Filed:&lt;/b&gt; 2026-11-27 &lt;b&gt;AccNo:&lt;/b&gt; 0001&lt;br&gt;Item 3.01: Notice of Delisting or Failure to Satisfy a Continued Listing Rule or Standard
&lt;br&gt;Item 5.02: Departure of Directors or Certain Officers
&lt;br&gt;Item 9.01: Financial Statements and Exhibits
</summary>
<updated>2026-11-27T16:05:36-05:00</updated>
<id>urn:tag:sec.gov,2008:accession-number=0000718413-26-000001</id>
</entry>
</feed>"""

TICKERS = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
           "1": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
           "2": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet Inc."},
           "3": {"cik_str": 718413, "ticker": "RMCF", "title": "ROCKY MOUNTAIN CHOCOLATE FACTORY, INC."},
           "4": {"cik_str": 2067674, "ticker": "SBMT", "title": "Silver Bow Mining Corp"},
           "5": {"cik_str": "bad", "ticker": "X"}, "6": {"ticker": "NOCIK"}}


@pytest.fixture
def tmap(tmp_path, monkeypatch):
    tm = filings.TickerMap(cache_path=str(tmp_path / "tickers.json"))
    tm._by_cik = TickerMap_parse()
    monkeypatch.setattr(filings, "_ticker_map", tm)
    return tm


def TickerMap_parse():
    return filings.TickerMap.parse(TICKERS)


def entry(title, *codes):
    body = "&lt;b&gt;Filed:&lt;/b&gt; 2026-11-27 " + "".join(f"&lt;br&gt;Item {c}: x\n" for c in codes)
    return title, body


# ─── parsing and classification ───────────────────────────────────────

def test_item_table_is_consistent_and_covers_the_requested_items():
    table = filings.item_table()
    for code, rule in table.rules.items():
        assert rule.label and rule.why and 0 <= rule.severity <= 3 and rule.lean in ("adverse", "unknown", "neutral")
        assert rule.horizon in sc.HORIZONS and 0.0 <= rule.confidence <= 1.0
    for code in ("1.01", "2.02", "5.02", "1.03", "4.02", "8.01"):
        assert code in table.rules
    assert [table.rules[c].lean for c in ("1.03", "4.02", "3.01", "2.04", "2.06")] == ["adverse"] * 5
    assert table.rules["2.02"].lean == "unknown" and table.rules["5.02"].lean == "unknown"
    assert table.rules["9.01"].severity == 0 and table.rules["1.03"].severity == 3


def test_parse_the_real_feed_shape_through_the_ingestion_parser():
    items, failed = ingestion.parse_feed(FEED.encode("iso-8859-1"))
    assert not failed and len(items) == 2 and "Item 7.01" in items[0].summary           # summary now reaches the pipeline
    f = filings.parse_entry(items[1].title, items[1].summary)
    assert (f.form, f.company, f.cik, f.role, f.amendment) == ("8-K", "Rocky Mountain Chocolate Factory, Inc.", 718413, "Filer", False)
    assert [i["code"] for i in f.items] == ["3.01", "5.02", "9.01"]
    assert f.severity == 3 and f.lean == "adverse" and f.deciding == "3.01"
    quiet = filings.parse_entry(items[0].title, items[0].summary)
    assert quiet.severity == 0 and quiet.lean == "neutral" and quiet.deciding is None


def test_classification_picks_the_most_serious_item_and_prefers_adverse_on_ties():
    f = filings.parse_entry(*entry("8-K - ACME CORP (0000000001) (Filer)", "2.02", "9.01"))
    assert (f.severity, f.lean, f.deciding) == (2, "unknown", "2.02")
    f = filings.parse_entry(*entry("8-K - ACME CORP (0000000001) (Filer)", "5.02", "2.06"))
    assert f.deciding == "2.06" and f.lean == "adverse"                       # same severity: adverse wins
    f = filings.parse_entry(*entry("8-K - ACME CORP (0000000001) (Filer)", "1.03", "4.02", "2.02"))
    assert f.severity == 3 and f.deciding == "1.03"                           # tie among adverse: the lowest code
    f = filings.parse_entry(*entry("8-K - ACME CORP (0000000001) (Filer)", "9.99"))
    assert f.items[0]["known"] is False and f.severity == 1                   # an unknown code is minor, never ignored


def test_amendments_odd_titles_and_missing_summaries():
    f = filings.parse_entry(*entry("8-K/A - ACME CORP (0000000001) (Filer)", "4.02"))
    assert f.amendment and f.form == "8-K/A"
    assert filings.parse_entry("10-Q - ACME CORP (0000000001) (Filer)", "") is None
    assert filings.parse_entry("not a filing", "") is None
    bare = filings.parse_entry("8-K - ACME CORP (0000000001) (Filer)", "")
    assert bare.items == [] and bare.severity == 0
    assert filings.parse_entry(*entry("8-K - A &amp; B HOLDINGS (0000000002) (Subject)", "1.01")).company == "A & B HOLDINGS"


# ─── ticker map ───────────────────────────────────────────────────────

def test_ticker_map_parse_keeps_the_first_ticker_and_skips_bad_rows():
    m = filings.TickerMap.parse(TICKERS)
    assert m[1652044] == ("GOOGL", "Alphabet Inc.") and m[320193][0] == "AAPL" and len(m) == 4


async def test_ticker_map_downloads_caches_and_survives_failures(tmp_path):
    clock = {"t": 1_000_000.0}
    calls = []

    async def fetcher():
        calls.append(1)
        return json.dumps(TICKERS).encode()

    path = str(tmp_path / "sub" / "t.json")
    tm = filings.TickerMap(cache_path=path, fetcher=fetcher, clock=lambda: clock["t"], max_age_sec=3600)
    assert tm.stale() and await tm.refresh() is True and tm.source == "network" and len(tm) == 4
    assert os.path.exists(path) and not tm.stale()
    await tm.refresh()
    assert len(calls) == 1                                                       # fresh: not downloaded again
    fresh = filings.TickerMap(cache_path=path, fetcher=fetcher, clock=lambda: clock["t"], max_age_sec=3600)
    assert fresh.load_cache() and fresh.source == "cache" and fresh.lookup(320193)[0] == "AAPL"
    clock["t"] += 7200
    assert tm.stale()

    async def broken():
        raise RuntimeError("HTTP 503")

    tm._fetcher = broken
    assert await tm.refresh() is False and "503" in tm.last_error and len(tm) == 4   # keeps what it has
    corrupt = tmp_path / "bad.json"
    corrupt.write_text("not json")
    assert filings.TickerMap(cache_path=str(corrupt)).load_cache() is False


async def test_ticker_map_download_identifies_us_per_the_sec_policy(monkeypatch, tmp_path):
    seen = {}

    class Resp:
        status = 200

        async def read(self):
            return json.dumps(TICKERS).encode()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        def __init__(self, **kw):
            seen["headers"] = kw.get("headers")

        def get(self, url):
            seen["url"] = url
            return Resp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    import aiohttp
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setenv("SQUAWK_CONTACT", "ops@myfund.example")
    tm = filings.TickerMap(cache_path=str(tmp_path / "t.json"))
    assert await tm.refresh() and seen["url"] == filings.TICKERS_URL
    assert "ops@myfund.example" in seen["headers"]["User-Agent"] and seen["headers"]["User-Agent"].startswith("SquawkBox")


def test_enrich_and_headline_title(tmap):
    f = filings.enrich(*entry("8-K - ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (0000718413) (Filer)", "3.01", "5.02", "9.01"))
    assert f.ticker == "RMCF"
    title = filings.headline_title(f)
    assert title.startswith("8-K ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (RMCF): Item 3.01 Notice of Delisting")
    assert "Item 5.02" in title and "9.01" not in title                         # administrative items are not listed
    unknown = filings.enrich(*entry("8-K - NOBODY INC (0000009999) (Filer)", "1.03"))
    assert unknown.ticker is None and "(None)" not in filings.headline_title(unknown)


def build(src, title, summary):
    return ingestion.build_headline(src, title, "https://sec.example/x", None, analyze_headline_ex, 1_800_000_000_000.0, summary)


def test_edgar_source_builds_an_enriched_headline(tmap):
    src = sources.get_registry()["sec_edgar_8k"]
    assert src.filings is True and src.group == "SEC_EDGAR"
    h = build(src, *entry("8-K - ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (0000718413) (Filer)", "3.01", "9.01"))
    assert h.category == "SEC_FILING" and h.priority == 3 and h.ticker == "RMCF" and h.impact >= 75
    assert h.title.startswith("SEC 8-K ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (RMCF): Item 3.01")
    assert h.filing["severity"] == 3 and h.filing["lean"] == "adverse" and h.filing["ticker"] == "RMCF"
    quiet = build(src, *entry("8-K - SILVER BOW MINING CORP. (0002067674) (Filer)", "7.01", "9.01"))
    assert quiet.priority == 1 and quiet.filing["severity"] == 0                 # routine stays routine


def test_filings_switch_off_leaves_the_plain_headline(tmap, monkeypatch):
    monkeypatch.setenv("SQUAWK_FILINGS", "0")
    h = build(sources.get_registry()["sec_edgar_8k"], *entry("8-K - ROCKY MOUNTAIN (0000718413) (Filer)", "3.01"))
    assert h.filing is None and h.ticker is None and h.title.startswith("SEC 8-K - ROCKY MOUNTAIN")


# ─── watchlist ────────────────────────────────────────────────────────

WL = {"tickers": ["AAPL", "F", "nvda"],
      "companies": [{"name": "Rocky Mountain Chocolate", "ticker": "RMCF", "aliases": ["Rocky Mountain Chocolate Factory"]}],
      "themes": [{"name": "AI chips", "keywords": ["semiconductor", "HBM memory"]}]}


def names(hits):
    return sorted(h.name for h in hits)


def test_ticker_matching_is_conservative_about_short_symbols():
    wl = watchlist.Watchlist.from_dict(WL)
    assert names(wl.match("AAPL shares jump after results")) == ["AAPL"]                  # bare upper-case, 4 letters
    assert names(wl.match("Apple Inc (AAPL) beats")) == ["AAPL"]
    assert names(wl.match("Shares of $aapl rally")) == ["AAPL"]
    assert names(wl.match("NASDAQ: NVDA hits a record")) == ["NVDA"]
    assert wl.match("Ford (F) recalls trucks")[0].name == "F" and wl.match("$F climbs")
    assert wl.match("Fed official says F is for fiscal") == [] and wl.match("The F-150 maker reports") == []
    assert wl.match("aapl in lower case is not a ticker mention") == []
    assert wl.match("PAAPLX fund report") == []                                            # inside another word


def test_company_and_theme_matching_and_known_ticker():
    wl = watchlist.Watchlist.from_dict(WL)
    hit = wl.match("Rocky Mountain Chocolate Factory reports lower sales")
    assert names(hit) == ["Rocky Mountain Chocolate"] and hit[0].ticker == "RMCF"
    assert names(wl.match("rocky mountain chocolate factory CEO resigns")) == ["Rocky Mountain Chocolate"]
    assert names(wl.match("Semiconductor tariffs weigh")) == ["AI chips"] and wl.match("hbm memory shortage")[0].kind == "theme"
    assert wl.match("Mountain resorts report snow") == []
    assert names(wl.match("Annual meeting notice", ticker="rmcf")) == ["Rocky Mountain Chocolate"]   # an 8-K resolved by CIK
    assert wl.tickers_of(wl.match("AAPL and $NVDA and semiconductor")) == ["AAPL", "NVDA"]


def test_watchlist_validation_roundtrip(tmp_path):
    wl = watchlist.Watchlist.from_dict(WL)
    path = str(tmp_path / "deep" / "watchlist.json")
    wl.save(path)
    again = watchlist.Watchlist.load(path)
    assert again.to_dict() == wl.to_dict() == {"tickers": ["AAPL", "F", "NVDA"], "companies": wl.companies, "themes": wl.themes}
    assert watchlist.Watchlist.load(str(tmp_path / "missing.json")).to_dict() == {"tickers": [], "companies": [], "themes": []}
    (tmp_path / "broken.json").write_text("{nope")
    assert not watchlist.Watchlist.load(str(tmp_path / "broken.json"))
    for bad in ({"tickers": ["TOOLONGTICKER"]}, {"tickers": "AAPL"}, {"companies": [{"ticker": "AAPL"}]},
                {"themes": [{"name": "x", "keywords": ["a"]}]}, {"themes": [{"name": "x"}]}, [], {"tickers": ["1BAD"]}):
        with pytest.raises(ValueError):
            watchlist.Watchlist.from_dict(bad)
    assert not hasattr(wl, "set_extra_terms")                                           # subscriber terms never enter the matcher


def test_apply_flags_and_raises_priority(monkeypatch):
    monkeypatch.setattr(watchlist, "current", watchlist.Watchlist.from_dict(WL))
    h = Headline(id="a", timestamp="t", source="WEB/RSS", category="BREAKING", sentiment="NEUTRAL", title="AAPL unveils new phone",
                 priority=1, impact=10)
    assert watchlist.apply(h)
    assert h.priority == watchlist.WATCHLIST_PRIORITY and h.impact >= 55 and h.watchlist_hits[0]["name"] == "AAPL"
    other = Headline(id="b", timestamp="t", source="WEB/RSS", category="BREAKING", sentiment="NEUTRAL", title="Nothing here", priority=1)
    assert not watchlist.apply(other) and other.priority == 1 and other.watchlist_hits == []


def test_uncategorised_watchlist_headline_gets_through_but_noise_does_not(monkeypatch):
    monkeypatch.setattr(watchlist, "current", watchlist.Watchlist.from_dict(WL))
    src = sources.get_registry()["cnbc_top"]
    h = build(src, "Apple unveils a new colour of AAPL charger", "")
    assert h is not None and h.category == "BREAKING" and h.priority == 3 and h.watchlist_hits
    assert build(src, "5 stocks to buy now: AAPL, NVDA and more", "") is None            # listicle noise never matches
    assert build(src, "Regional museum opens a new wing", "") is None
    monkeypatch.setattr(watchlist, "current", watchlist.Watchlist())
    assert build(src, "Apple unveils a new colour of AAPL charger", "") is None            # no watchlist: as before


# ─── cards ────────────────────────────────────────────────────────────

T0 = 1_800_000_000_000.0
CFG = sc.CardConfig(filings_min_severity=3)


def filing_headline(tmap, code_list, title="8-K - ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (0000718413) (Filer)", hits=None):
    src = sources.get_registry()["sec_edgar_8k"]
    h = build(src, *entry(title, *code_list))
    if hits:
        h.watchlist_hits = hits
    return h


def test_adverse_8k_makes_a_down_card_with_the_item_explained(tmap):
    card = sc.entity_card(filing_headline(tmap, ["3.01", "5.02", "9.01"]), CFG)
    assert card.origin == "filing" and card.category == "SEC_FILING" and card.signal_source == "sec_edgar"
    assert [(l["asset"], l["direction"], l["conviction"], l["priced"]) for l in card.assets] == [("TICKER:RMCF", "DOWN", "core", True)]
    assert "Item 3.01" in card.thesis and "delisting" in card.thesis.lower() and "Item 5.02" in card.thesis
    assert card.confidence == 0.75 and card.horizon == "immediate"
    assert "8-K/A" in card.invalidation["text"] and "30 min" in card.invalidation["text"]
    assert card.extra["filing"]["deciding"] == "3.01"


def test_8k_card_rules_severity_ticker_amendment_and_watchlist(tmap):
    assert sc.entity_card(filing_headline(tmap, ["2.02", "9.01"]), CFG) is None                   # sev 2, not watchlisted
    watched = [{"kind": "ticker", "name": "RMCF", "ticker": "RMCF"}]
    card = sc.entity_card(filing_headline(tmap, ["2.02", "9.01"], hits=watched), CFG)
    assert card.assets[0]["direction"] == "WATCH" and card.assets[0]["conviction"] == "model"      # results: direction unknown
    assert sc.entity_card(filing_headline(tmap, ["2.02"]), sc.CardConfig(filings_min_severity=2)) is not None
    assert sc.entity_card(filing_headline(tmap, ["7.01", "9.01"], hits=watched), CFG) is None      # administrative only
    assert sc.entity_card(filing_headline(tmap, ["1.03"], title="8-K - NOBODY INC (0000009999) (Filer)"), CFG) is None   # no ticker
    assert sc.entity_card(filing_headline(tmap, ["4.02"], title="8-K/A - ROCKY MOUNTAIN CHOCOLATE FACTORY, INC. (0000718413) (Filer)"), CFG) is None
    restate = sc.entity_card(filing_headline(tmap, ["4.02"]), CFG)
    assert restate.assets[0]["direction"] == "DOWN" and restate.confidence == 0.8


def test_watchlist_card_takes_direction_from_the_headline_tone():
    base = dict(timestamp="t", source="WEB/RSS", category="BREAKING", sentiment="NEUTRAL", priority=3, source_id="s", source_label="S",
                reliability=0.8, first_seen_ms=T0)
    hit = [{"kind": "ticker", "name": "AAPL", "ticker": "AAPL"}]
    down = Headline(id="1", title="AAPL plunges after weak guidance", watchlist_hits=hit, **base)
    card = sc.entity_card(down, CFG)
    assert card.origin == "watchlist" and card.assets[0]["asset"] == "TICKER:AAPL" and card.assets[0]["direction"] == "DOWN"
    assert "watchlist" in card.thesis and "negative" in card.thesis
    flat = sc.entity_card(Headline(id="2", title="AAPL to hold its annual event on Tuesday", watchlist_hits=hit, **base), CFG)
    assert flat.assets[0]["direction"] == "WATCH"
    theme_only = Headline(id="3", title="Semiconductor tariffs weigh", watchlist_hits=[{"kind": "theme", "name": "AI chips", "ticker": None}], **base)
    assert sc.entity_card(theme_only, CFG) is None
    denial = Headline(id="4", title="Apple denies AAPL layoffs report", watchlist_hits=hit, **base)
    assert sc.entity_card(denial, CFG) is None


async def test_card_service_publishes_entity_cards_and_the_track_record_ignores_watch_legs(tmap, tmp_path):
    import track_record as tr
    db = TradingDatabase(str(tmp_path / "e.db"))
    await db.connect()

    async def getter():
        return db

    svc = CardService(getter, CFG)
    rec = tr.TrackRecorder(getter, object(), clock=lambda: T0 / 1000.0)
    svc.add_listener(rec.on_card_event)
    events = await svc.on_headline(filing_headline(tmap, ["3.01"]))
    assert [e["type"] for e in events] == ["card"] and events[0]["card"]["origin"] == "filing"
    watched = [{"kind": "ticker", "name": "RMCF", "ticker": "RMCF"}]
    second = filing_headline(tmap, ["2.02"], hits=watched)
    second.id = "another-filing"
    await svc.on_headline(second)
    cur = await db._db.execute("SELECT card_id, direction, status FROM track_legs ORDER BY status")
    rows = [tuple(r) for r in await cur.fetchall()]
    assert sorted(r[2] for r in rows) == ["pending", "untracked"] and {r[1] for r in rows} == {"DOWN", "WATCH"}
    await db.close()


def test_same_company_watch_cards_are_merged_not_repeated():
    eng = sc.CardEngine(CFG)

    def watch_card(hid, title, source):
        h = Headline(id=hid, timestamp="t", source="WEB/RSS", category="BREAKING", sentiment="NEUTRAL", title=title, priority=3,
                     source_id=source, source_label=source, reliability=0.8, first_seen_ms=T0,
                     watchlist_hits=[{"kind": "ticker", "name": "AAPL", "ticker": "AAPL"}])
        return sc.entity_card(h, CFG)

    a = watch_card("1", "AAPL to hold annual product event on Tuesday in Cupertino", "A")
    b = watch_card("2", "AAPL to hold annual product event Tuesday Cupertino report says", "B")
    assert [t for t, _ in eng.add(a)] == ["card"] and [(t, c.id) for t, c in eng.add(b)] == [("card_update", a.id)]
    assert a.confirmations == 2


# ─── API ──────────────────────────────────────────────────────────────

@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUAWK_WATCHLIST_FILE", str(tmp_path / "wl.json"))
    monkeypatch.delenv("SQUAWK_API_KEY", raising=False)
    monkeypatch.setattr(watchlist, "current", watchlist.Watchlist())
    path = str(tmp_path / "api.db")
    store = subs.KeyStore(path)
    api.state.store = store
    api.state.limits = subs.RateLimits()
    api.state.failures = api.FailureLimiter()
    api.state.on_watchlist_change = getattr(server, "_refresh_subscriber_watchlists", None)
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, client=("127.0.0.1", 5000)), base_url="http://t",
                              headers={"X-Requested-With": "squawkbox"})
    remote = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, client=("203.0.113.9", 5000)), base_url="http://t")
    yield local, remote, store
    await local.aclose()
    await remote.aclose()
    store.close()
    api.state.store = None
    api.state.on_watchlist_change = None


async def test_operator_watchlist_api_persists_and_applies(client, tmp_path):
    local, remote, _ = client
    assert (await remote.get("/api/watchlist")).json()["tickers"] == []
    r = await remote.put("/api/watchlist", json=WL)
    assert r.status_code in (401, 403)                                                       # writes need local access and the CSRF header
    r = await local.put("/api/watchlist", json=WL)
    assert r.status_code == 200 and r.json()["tickers"] == ["AAPL", "F", "NVDA"]
    assert json.loads((tmp_path / "wl.json").read_text())["companies"][0]["ticker"] == "RMCF"
    assert watchlist.current.match("AAPL jumps")
    assert (await remote.get("/api/watchlist")).json()["themes"][0]["name"] == "AI chips"
    for bad in ({"tickers": ["WAYTOOLONG"]}, {"companies": "x"}):
        assert (await local.put("/api/watchlist", json=bad)).status_code == 422
    assert (await local.put("/api/watchlist", content=b"[")).status_code == 422
    assert watchlist.current.match("AAPL jumps")                                              # a rejected write changes nothing


async def test_subscriber_watchlist_is_a_private_delivery_filter_only(client):
    _, remote, store = client
    key, sub = store.create("w", "pro")
    h = {"Authorization": f"Bearer {key}"}
    assert (await remote.get("/api/v1/watchlist", headers=h)).json() == {"terms": []}
    r = await remote.put("/api/v1/watchlist", headers=h, json={"terms": ["tsla", "TSLA", "Federal Reserve", "$AMD"]})
    assert r.status_code == 200
    got = r.json()["terms"]
    assert "Federal Reserve" in got and "AMD" not in got and "$AMD" in got                    # normalised, not upper-cased wholesale
    assert not watchlist.current.match("TSLA recalls cars") and not watchlist.current.match("Federal Reserve minutes")   # global matcher untouched
    assert store.get(sub.key_id).filters["watchlist"] == got
    assert subs.card_matches_filters({"confidence": 0.7, "category": "X", "assets": [], "headline": "Federal Reserve minutes"},
                                     store.get(sub.key_id).filters)
    assert (await remote.put("/api/v1/watchlist", headers=h, json={"terms": "x"})).status_code == 422
    assert (await remote.put("/api/v1/watchlist", headers=h, json={"terms": []})).json() == {"terms": []}
    assert (await remote.get("/api/v1/watchlist")).status_code == 401


async def test_junk_subscriber_terms_are_rejected(client):
    _, remote, store = client
    key, _ = store.create("w", "pro")
    h = {"Authorization": f"Bearer {key}"}
    for bad in (["the"], ["AND"], ["of"], ["x"], ["ab"], ["$a"], ["new"], [f"T{i}" for i in range(101)]):
        assert (await remote.put("/api/v1/watchlist", headers=h, json={"terms": bad})).status_code == 422, bad
    ok = await remote.put("/api/v1/watchlist", headers=h, json={"terms": ["GS", "AAPL", "oil"]})
    assert ok.status_code == 200 and len(ok.json()["terms"]) == 3


async def test_one_subscribers_term_does_not_leak_into_priority_or_other_subscribers(client):
    _, remote, store = client
    ka, sub_a = store.create("a", "pro")
    _, sub_b = store.create("b", "pro")
    # a junk term gets in however it can (validation, a legacy row, a CLI edit): it must stay A's private filter
    await remote.put("/api/v1/watchlist", headers={"Authorization": f"Bearer {ka}"}, json={"terms": ["the"]})
    store.set_filters(sub_a.key_id, {"watchlist": ["the"]})
    if api.state.on_watchlist_change is not None:
        await api.state.on_watchlist_change()
    h = Headline(id="x", timestamp="t", source="WEB/RSS", category="BREAKING", sentiment="NEUTRAL",
                 title="The Fed will hold the meeting", priority=1, impact=10)
    assert not watchlist.apply(h) and h.priority == 1 and h.watchlist_hits == []
    card = {"id": "c", "confidence": 0.7, "category": "FED_SPEAK", "assets": [], "headline": "Fed holds", "thesis": "t"}
    assert subs.card_matches_filters(card, store.get(sub_b.key_id).filters)                 # B is unaffected by A's filter


def test_cards_for_other_subscribers_carry_no_operator_watchlist_details():
    card = {"id": "c", "category": "BREAKING", "assets": [{"asset": "TICKER:AAPL", "direction": "UP"}],
            "thesis": "On your watchlist (Apple). The headline's own tone is positive.", "headline": "AAPL up",
            "extra": {"watchlist_hits": [{"kind": "ticker", "name": "AAPL", "ticker": "AAPL"}], "release": {"x": 1}}}
    view = subs.Subscriber("k", "n", "pro", 1, None, None).entitled(card)
    assert "watchlist_hits" not in view["extra"] and view["extra"]["release"] == {"x": 1}
    assert "your watchlist" not in view["thesis"].lower()
    assert "watchlist_hits" in card["extra"] and "your watchlist" in card["thesis"].lower()      # original untouched


async def test_filings_status_endpoint(client, tmap):
    _, remote, _ = client
    body = (await remote.get("/api/filings/status")).json()
    assert body["enabled"] is True and body["ticker_map"]["companies"] == 4


async def test_watchlist_compile_runs_off_the_event_loop_and_repeats_are_debounced(client, monkeypatch):
    import threading
    local, _, _ = client
    seen = []
    real = watchlist.Watchlist.from_dict.__func__

    def spy(cls, d):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(cls, d)

    monkeypatch.setattr(watchlist.Watchlist, "from_dict", classmethod(spy))
    assert (await local.put("/api/watchlist", json=WL)).status_code == 200
    assert (await local.put("/api/watchlist", json=WL)).status_code == 200            # identical body: not rebuilt
    assert seen == [False]                                                           # one build, in a worker thread


async def test_key_store_opens_in_a_worker_thread(tmp_path, monkeypatch):
    import threading
    import trading_config
    where = []
    real = subs.KeyStore

    class Spy(real):
        def __init__(self, *a, **k):
            where.append(threading.current_thread() is threading.main_thread())
            super().__init__(*a, **k)

    monkeypatch.setattr(subs, "KeyStore", Spy)
    monkeypatch.setattr(trading_config, "DB_PATH", str(tmp_path / "k.db"))
    state = api.ApiState()
    store = await state.ensure_store()
    assert where == [False] and state.store is store
    store.close()
