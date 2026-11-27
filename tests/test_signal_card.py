"""Signal cards: playbook rules path, LLM path, release path, conflicts, invalidation, service and API."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

import card_service
import price_feed
import server
import signal_card as sc
import surprise
from database import TradingDatabase
from ingestion import Headline
from llm_engine import LLMEngine, LLMSignal
from llm_providers import LLMProvider

T0 = 1_800_000_000_000.0
CFG = sc.CardConfig(enabled=True, min_confidence=0.6, invalidation_window_min=30, conflict_window_min=60)


def hl(title, hid="h1", category="FED_SPEAK", reliability=0.9, confirmations=1, ms=T0, **kw):
    base = dict(id=hid, timestamp="14:00:00", source="WEB/RSS", category=category, sentiment="NEUTRAL", title=title,
                priority=3, source_id="src", source_label="Src", reliability=reliability, first_seen_ms=ms,
                confirmations=confirmations)
    base.update(kw)
    return Headline(**base)


def legs(card):
    return {l["asset"]: l["direction"] for l in card.assets}


# ─── playbook / assets ────────────────────────────────────────────────

def test_playbook_loads_and_every_leg_and_sector_is_valid():
    pb = sc.Playbook.load()
    assert len(pb.themes) >= 8 and len(pb.triggers) >= 15
    for theme in pb.themes.values():
        assert theme.invalidation and theme.pos_why and theme.neg_why
        for leg in theme.legs:
            assert sc.canon_asset(leg["asset"]) == leg["asset"]
    for s in pb.sectors:
        assert price_feed.SECTOR_ETF[s.name] == s.etf


def test_playbook_monetary_legs_match_the_surprise_engines_hawkish_map():
    pb = sc.get_playbook()
    mine = {(l["asset"], l["direction"]) for l in pb.legs_for("monetary_policy", "pos")}
    ind = surprise.detect_indicator("US CPI y/y 3.4% vs 3.1% exp")
    theirs = {(sc.canon_asset(i["instrument"]), i["direction"]) for i in surprise.impact_map(ind, "USD", True)}
    assert mine == theirs


def test_canon_asset_aliases_and_rejections():
    assert sc.canon_asset("USD/DXY") == "DXY" and sc.canon_asset("US 10y yield") == "US10Y"
    assert sc.canon_asset("EUR vs USD") == "EUR" and sc.canon_asset("EUR 2y yield") == "EUR2Y"
    assert sc.canon_asset("ticker:aapl") == "TICKER:AAPL" and sc.canon_asset("sector:banks") == "SECTOR:BANKS"
    for bad in (None, "", "DOGE", "TICKER:toolongsym", "TICKER:", 5):
        assert sc.canon_asset(bad) is None


def test_priced_flag_follows_the_free_feed_map():
    assert sc.make_leg("US10Y", "UP")["priced"] is True
    assert sc.make_leg("US2Y", "UP")["priced"] is False          # no free 2y feed: never guessed
    assert sc.make_leg("EUR2Y", "UP")["priced"] is False
    assert sc.make_leg("TICKER:AAPL", "UP")["priced"] is True
    assert sc.make_leg("DXY", "SIDEWAYS") is None


# ─── rules path ───────────────────────────────────────────────────────

def test_hawkish_headline_gives_usd_up_yields_up_equities_gold_down():
    card = sc.rules_card(hl("Fed's Waller signals further tightening, says more rate hikes possible"), CFG)
    assert card.origin == "rules" and card.playbook["theme"] == "monetary_policy" and card.playbook["pole"] == "pos"
    assert legs(card) == {"DXY": "UP", "US2Y": "UP", "US10Y": "UP", "ES": "DOWN", "NQ": "DOWN", "GOLD": "DOWN", "BTC": "DOWN"}
    assert card.horizon == "immediate" and 0.3 <= card.confidence <= 0.8
    assert card.thesis and "{window}" not in card.invalidation["text"] and "30 min" in card.invalidation["text"]
    assert card.invalidation["expires_ms"] == T0 + 30 * 60_000
    core = {l["asset"] for l in card.assets if l["conviction"] == "core"}
    assert core == {"DXY", "US2Y", "US10Y"}


def test_dovish_flips_every_leg_and_supply_shock_is_oil_up():
    dove = sc.rules_card(hl("Fed's Waller says rate cuts could start soon"), CFG)
    assert legs(dove)["DXY"] == "DOWN" and legs(dove)["GOLD"] == "UP" and legs(dove)["ES"] == "UP"
    oil = sc.rules_card(hl("OPEC+ agrees to deeper output cuts", category="COMMODITIES"), CFG)
    assert legs(oil) == {"OIL": "UP", "ES": "DOWN"}
    glut = sc.rules_card(hl("OPEC+ agrees to raise output from August", category="COMMODITIES"), CFG)
    assert legs(glut)["OIL"] == "DOWN"


def test_negated_forms_are_claimed_before_the_plain_phrase():
    card = sc.rules_card(hl("Fed's Powell rules out a rate cut this year"), CFG)
    assert card.playbook["pole"] == "pos" and legs(card)["DXY"] == "UP"      # not read as dovish "rate cut"
    card = sc.rules_card(hl("Fed's Waller rules out further rate hikes"), CFG)
    assert card.playbook["pole"] == "neg"
    # a trigger preceded by a negator is skipped, so a double negative gets no card rather than a wrong one
    assert sc.rules_card(hl("Fed's Powell will not rule out rate cuts"), CFG) is None


def test_rules_card_is_deterministic():
    a = sc.rules_card(hl("Bank run at regional lender as FDIC seizes bank", category="BANKING_CRISIS"), CFG)
    b = sc.rules_card(hl("Bank run at regional lender as FDIC seizes bank", category="BANKING_CRISIS"), CFG)
    assert a.to_dict() == b.to_dict()
    assert legs(a)["SECTOR:BANKS"] == "DOWN" and legs(a)["GOLD"] == "UP" and legs(a)["US10Y"] == "DOWN"


def test_ambiguous_retraction_and_irrelevant_headlines_give_no_card():
    assert sc.rules_card(hl("Trump denies plans for new tariffs on EU", category="TRUMP_POLICY"), CFG) is None
    assert sc.rules_card(hl("Fed official gives a speech on community banking"), CFG) is None
    both = hl("Fed hikes rates but signals rate cuts later this year")
    assert sc.rules_card(both, CFG) is None                                  # both poles of one theme: no call


def test_named_sector_and_ticker_get_tone_based_legs():
    card = sc.rules_card(hl("New tariffs on chips hit Nvidia, semiconductors tumble; $NVDA plunges", category="TRUMP_POLICY"), CFG)
    assert legs(card)["SECTOR:SEMIS"] == "DOWN" and legs(card)["TICKER:NVDA"] == "DOWN"
    neutral = sc.entity_legs("Banks to report earnings on Friday", [], sc.get_playbook())
    assert neutral and all(l["direction"] == "WATCH" for l in neutral)          # no tone, no direction


def test_confidence_rises_with_confirmations_and_reliability_and_is_capped():
    base = sc.rules_confidence_card(0.62, 1, 0.5)
    assert sc.rules_confidence_card(0.62, 3, 0.5) > base
    assert sc.rules_confidence_card(0.62, 1, 1.0) > base
    assert sc.rules_confidence_card(0.9, 3, 1.0) == 0.8 and sc.rules_confidence_card(0.1, 1, 0.0) == 0.3


# ─── LLM path ─────────────────────────────────────────────────────────

class Sig:
    def __init__(self, **kw):
        self.direction, self.instrument, self.confidence = "SHORT", "ES", 0.82
        self.urgency, self.signal_source = "IMMEDIATE", "llm"
        self.reasoning = "r"
        self.assets = [{"asset": "DXY", "direction": "UP"}, {"asset": "US10Y", "direction": "up"}]
        self.thesis, self.horizon, self.invalidation = "Hot print lifts rate expectations.", "intraday", "A revision within 10 min."
        self.__dict__.update(kw)


def test_llm_card_uses_model_fields_and_validates_assets():
    h = hl("Sources: Fed to signal faster tapering; $AAPL falls")
    card = sc.llm_card(h, Sig(assets=[{"asset": "DXY", "direction": "UP"}, {"asset": "bogus", "direction": "UP"},
                                       {"asset": "TICKER:AAPL", "direction": "DOWN"},
                                       {"asset": "TICKER:TSLA", "direction": "DOWN"},          # not in the headline
                                       {"asset": "DXY", "direction": "DOWN"}]), CFG)
    assert legs(card) == {"DXY": "UP", "TICKER:AAPL": "DOWN"}
    assert card.origin == "llm" and card.horizon == "intraday" and card.confidence == 0.82
    assert card.thesis == "Hot print lifts rate expectations." and "revision" in card.invalidation["text"]


def test_llm_card_defaults_and_refusals():
    h = hl("Fed to signal faster tapering")
    card = sc.llm_card(h, Sig(horizon="forever", invalidation="", thesis=""), CFG)
    assert card.horizon == "intraday" and "30 min" in card.invalidation["text"] and card.thesis
    assert sc.llm_card(h, Sig(confidence=0.4), CFG) is None
    assert sc.llm_card(h, Sig(signal_source="rules_fallback"), CFG) is None
    assert sc.llm_card(h, Sig(urgency="IGNORE"), CFG) is None
    assert sc.llm_card(h, Sig(assets=[]), CFG) is None
    assert sc.llm_card(h, Sig(assets=[{"asset": "ES", "direction": "WATCH"}]), CFG) is None   # nothing trackable


class _P(LLMProvider):
    name, model = "t", "t"


def test_llm_prompt_asks_for_the_card_fields_and_parser_reads_them():
    from llm_engine import SYSTEM_PROMPT
    for field in ('"assets"', '"thesis"', '"horizon"', '"invalidation"'):
        assert field in SYSTEM_PROMPT
    eng = LLMEngine.__new__(LLMEngine)
    raw = json.dumps({"direction": "SHORT", "instrument": "ES", "confidence": 0.8, "urgency": "IMMEDIATE",
                      "magnitude": "LARGE", "reasoning": "r", "horizon": "Swing", "thesis": "because",
                      "invalidation": "a denial", "assets": [{"asset": "DXY", "direction": "up"}, "junk", {"asset": 5}]})
    sig = LLMEngine._parse_response(eng, raw, "h", "id", "src", "FED_SPEAK")
    assert sig.assets == [{"asset": "DXY", "direction": "UP"}] and sig.horizon == "swing"
    assert sig.thesis == "because" and sig.invalidation == "a denial"
    old = LLMEngine._parse_response(eng, '{"direction":"LONG","instrument":"BTC","confidence":0.9}', "h", "id", "s", "C")
    assert old.assets == [] and old.horizon == "" and isinstance(old, LLMSignal)


# ─── release path ─────────────────────────────────────────────────────

def release_dict(title="US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)"):
    return surprise.analyze(title)[0].to_dict()


def test_release_card_legs_are_the_impact_map():
    h = hl("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)", category="MACRO_DATA")
    card = sc.release_card(release_dict(), h, CFG)
    assert card.category == "DATA_RELEASE" and card.headline_category == "MACRO_DATA" and card.origin == "data_release"
    assert legs(card)["DXY"] == "UP" and legs(card)["US2Y"] == "UP" and legs(card)["ES"] == "DOWN"
    assert card.horizon == "immediate" and card.confidence == 0.82
    assert card.extra["release"]["indicator"] and "HOT" in card.headline
    oil = sc.release_card(release_dict("US CRUDE OIL INVENTORIES +4.2M VS +0.5M EXP"), None, CFG, created_ms=T0)
    assert legs(oil) == {"OIL": "DOWN"}


def test_release_card_refuses_in_line_prints():
    rel = release_dict()
    rel["actionable"] = False
    assert sc.release_card(rel, None, CFG) is None


# ─── engine: conflicts and invalidation ───────────────────────────────

def make(title, hid, ms, direction_assets, reliability=0.9):
    return sc.SignalCard(
        id=f"c-{hid}", created_ms=ms, headline=title, category="FED_SPEAK", origin="rules",
        assets=[sc.make_leg(a, d) for a, d in direction_assets], thesis="t", horizon="immediate", confidence=0.7,
        invalidation={"text": "x", "window_min": 30, "expires_ms": ms + 30 * 60_000}, headline_id=hid,
        source_reliability=reliability)


def test_conflicts_are_recorded_on_both_cards_inside_the_window_only():
    eng = sc.CardEngine(CFG)
    a = make("Fed hikes", "a", T0, [("DXY", "UP"), ("GOLD", "DOWN")])
    assert [t for t, _ in eng.add(a)] == ["card"]
    b = make("Tariff relief", "b", T0 + 5 * 60_000, [("DXY", "DOWN"), ("ES", "UP")])
    events = eng.add(b)
    assert [(t, c.id) for t, c in events] == [("card", "c-b"), ("card_update", "c-a")]
    assert b.conflicts[0]["card_id"] == "c-a" and b.conflicts[0]["asset"] == "DXY" and b.conflicts[0]["direction"] == "UP"
    assert a.conflicts[0]["card_id"] == "c-b" and a.revision == 2
    far = make("Later", "c", T0 + 3 * 3_600_000, [("DXY", "DOWN")])
    eng.add(far)
    assert far.conflicts == []                                                  # outside the 60 minute window
    same = make("Same way", "d", T0 + 6 * 60_000, [("DXY", "DOWN")])
    assert [t for t, _ in eng.add(same)].count("card_update") == 1             # only a conflicts with it (b agrees)
    assert all(c["card_id"] != "c-b" for c in same.conflicts)


def test_invalidated_cards_do_not_create_conflicts():
    eng = sc.CardEngine(CFG)
    a = make("Fed hikes", "a", T0, [("DXY", "UP")])
    a.status = "invalidated"
    eng.add(a)
    b = make("Cut", "b", T0 + 1000, [("DXY", "DOWN")])
    eng.add(b)
    assert b.conflicts == []


def test_denial_from_a_reliable_source_invalidates_the_card():
    eng = sc.CardEngine(CFG)
    a = make("Trump to impose 25% tariffs on EU imports from Monday", "a", T0, [("ES", "DOWN")], reliability=0.6)
    eng.add(a)
    ev = eng.process_headline("White House denies Trump to impose 25% tariffs on EU imports", "x", "White House", 0.95,
                              now_ms=T0 + 4 * 60_000)
    assert [(t, c.id) for t, c in ev] == [("card_update", "c-a")]
    assert a.status == "invalidated" and a.invalidated_by["kind"] == "retraction"
    assert a.invalidated_by["source"] == "White House" and a.invalidated_at == T0 + 4 * 60_000
    assert eng.process_headline("White House denies Trump to impose 25% tariffs on EU imports", "x", "WH", 0.95) == []   # once


def test_denial_after_the_window_or_about_another_story_changes_nothing():
    eng = sc.CardEngine(CFG)
    a = make("Trump to impose 25% tariffs on EU imports from Monday", "a", T0, [("ES", "DOWN")])
    eng.add(a)
    assert eng.process_headline("Trump denies plan to impose 25% tariffs on EU imports", "x", "S", 0.95,
                                now_ms=T0 + 31 * 60_000) == []
    assert eng.process_headline("Fed's Waller denies he said rates are too high", "y", "S", 0.95, now_ms=T0 + 60_000) == []
    assert a.status == "active"


def test_generic_words_alone_never_link_a_denial_to_a_card():
    eng = sc.CardEngine(CFG)
    a = make("Fed raises rates by 25bp", "a", T0, [("DXY", "UP")])
    eng.add(a)
    assert eng.process_headline("Fed denies rates data leak", "x", "S", 0.95, now_ms=T0 + 1000) == []


def test_contradiction_needs_an_equally_reliable_source_else_it_is_only_a_challenge():
    eng = sc.CardEngine(CFG)
    a = make("Iran agrees to nuclear deal with US officials", "a", T0, [("GOLD", "DOWN")], reliability=0.9)
    eng.add(a)
    weak = eng.process_headline("Iran rejects nuclear deal with US officials", "w", "Blog", 0.4, now_ms=T0 + 1000)
    assert [t for t, _ in weak] == ["card_update"] and a.status == "active" and a.challenges[0]["source"] == "Blog"
    strong = eng.process_headline("Iran rejects nuclear deal with US officials", "s", "Reuters", 0.95, now_ms=T0 + 2000)
    assert a.status == "invalidated" and a.invalidated_by["kind"] == "contradiction" and strong


def test_a_headline_never_invalidates_its_own_card():
    eng = sc.CardEngine(CFG)
    a = make("White House denies tariffs on EU imports", "a", T0, [("ES", "UP")])
    eng.add(a)
    assert eng.process_headline(a.headline, "a", "S", 0.99, now_ms=T0 + 10) == []


# ─── service with a real (temporary) database ─────────────────────────

@pytest.fixture
async def svc(tmp_path):
    db = TradingDatabase(str(tmp_path / "cards.db"))
    await db.connect()

    async def getter():
        return db

    service = card_service.CardService(getter, CFG)
    seen = []

    async def listener(event):
        seen.append(event)

    service.add_listener(listener)
    service.seen = seen
    service.db = db
    yield service
    await db.close()


async def test_fast_path_publishes_a_release_card_and_persists_the_event(svc):
    h = hl("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)", category="MACRO_DATA")
    h.releases.append({**release_dict(), "duplicate": False})
    events = await svc.on_headline(h)
    assert [e["type"] for e in events] == ["card"] and events[0]["seq"] >= 1
    assert svc.seen[0]["card"]["category"] == "DATA_RELEASE"
    stored = await svc.db.get_card(events[0]["card"]["id"])
    assert stored["thesis"] and stored["assets"]
    # a duplicate release (same figure from another source) makes no second card
    h2 = hl("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)", hid="h2", category="MACRO_DATA")
    h2.releases.append({**release_dict(), "duplicate": True})
    assert await svc.on_headline(h2) == []
    # the slow path does not add a second card for the same headline
    assert await svc.on_signal(h, Sig()) == []


async def test_slow_path_llm_then_rules_then_routine(svc):
    h = hl("Fed's Powell: rates to stay higher for longer")
    out = await svc.on_signal(h, Sig())
    assert out[0]["card"]["origin"] == "llm"
    # LLM down: the rules signal arrives, the playbook still produces the card
    h2 = hl("OPEC+ agrees to deeper output cuts", hid="h2", category="COMMODITIES")
    out = await svc.on_signal(h2, Sig(signal_source="rules_fallback", assets=[]))
    assert out[0]["card"]["origin"] == "rules" and out[0]["card"]["playbook"]["theme"] == "supply_shock"
    # the model judged it routine: no card, and no rules second-guessing
    h3 = hl("Fed's Powell: rates to stay higher for longer", hid="h3")
    assert await svc.on_signal(h3, Sig(direction="NO_TRADE", assets=[], confidence=0.3)) == []
    # LLM unavailable and fallback disabled -> signal None -> playbook
    h4 = hl("Ceasefire agreed after weeks of fighting", hid="h4", category="GEO_RISK")
    assert (await svc.on_signal(h4, None))[0]["card"]["playbook"]["theme"] == "geopolitical"


async def test_denial_marks_the_card_invalidated_and_never_becomes_a_card(svc):
    h = hl("Trump to impose 25% tariffs on EU imports from Monday", category="TRUMP_POLICY")
    await svc.on_signal(h, Sig(assets=[{"asset": "ES", "direction": "DOWN"}], direction="SHORT"))
    denial = hl("White House denies Trump to impose 25% tariffs on EU imports", hid="h9", category="TRUMP_POLICY",
                ms=T0 + 120_000, reliability=0.97)
    events = await svc.on_headline(denial)
    assert [e["type"] for e in events] == ["card_update"] and events[0]["card"]["status"] == "invalidated"
    assert svc.engine.get(events[0]["card"]["id"]).invalidated_by["headline_id"] == "h9"
    assert await svc.on_signal(denial, Sig(direction="LONG", assets=[{"asset": "ES", "direction": "UP"}])) == []
    stored = await svc.db.get_card(events[0]["card"]["id"])
    assert stored["status"] == "invalidated"
    log = await svc.db.get_card_events(0)
    assert [e["type"] for e in log] == ["card", "card_update"] and log[0]["card"]["status"] == "active"
    assert [e["seq"] for e in log] == sorted(e["seq"] for e in log)
    assert await svc.db.get_card_events(log[0]["seq"]) == [log[1]]               # cursor semantics


async def test_restart_reloads_recent_cards_for_conflict_tracking(svc, monkeypatch):
    h = hl("Fed's Powell: rates to stay higher for longer")
    out = await svc.on_signal(h, Sig())
    fresh = card_service.CardService(lambda: _const(svc.db), CFG, clock=lambda: (T0 + 60_000) / 1000.0)
    assert await fresh.start() == 1 and fresh.engine.get(out[0]["card"]["id"]) is not None


async def _const(x):
    return x


async def test_service_disabled_does_nothing(svc):
    svc.cfg.enabled = False
    assert await svc.on_headline(hl("x")) == [] and await svc.on_signal(hl("Fed hikes rates"), Sig()) == []
    svc.cfg.enabled = True


# ─── API and WebSocket ────────────────────────────────────────────────

class CardsDB:
    def __init__(self, rows):
        self.rows = rows

    async def get_cards(self, limit=100, since_ms=None, before_ms=None):
        return [r for r in self.rows if since_ms is None or r["created_ms"] >= since_ms][:limit]


def test_api_cards_filters(monkeypatch):
    rows = [
        make("Fed hikes", "a", T0 + 3, [("DXY", "UP")]).to_dict(),
        {**make("Cut", "b", T0 + 2, [("GOLD", "UP")]).to_dict(), "status": "invalidated", "confidence": 0.5},
        {**make("Data", "c", T0 + 1, [("OIL", "DOWN")]).to_dict(), "category": "DATA_RELEASE"},
    ]

    async def _db():
        return CardsDB(rows)

    monkeypatch.setattr(server, "get_db", _db)
    client = TestClient(server.app, client=("203.0.113.9", 1))
    assert [c["headline_id"] for c in client.get("/api/cards").json()] == ["a", "b", "c"]
    assert [c["headline_id"] for c in client.get("/api/cards?status=invalidated").json()] == ["b"]
    assert [c["headline_id"] for c in client.get("/api/cards?category=data_release").json()] == ["c"]
    assert [c["headline_id"] for c in client.get("/api/cards?asset=gold").json()] == ["b"]
    assert [c["headline_id"] for c in client.get("/api/cards?min_confidence=0.6").json()] == ["a", "c"]
    assert [c["headline_id"] for c in client.get("/api/cards?limit=1").json()] == ["a"]
    assert client.get("/api/cards?status=nope").status_code == 422
    assert client.get("/api/cards?asset=zzz").status_code == 422


class FakeWS:
    def __init__(self):
        self.messages = []

    async def send_text(self, text):
        self.messages.append(json.loads(text))


async def test_card_events_are_pushed_over_the_websocket(monkeypatch):
    ws = FakeWS()
    server.connected_clients.add(ws)
    try:
        card = make("Fed hikes", "a", T0, [("DXY", "UP")]).to_dict()
        await server._card_listener({"seq": 1, "type": "card", "ts_ms": T0, "card": card})
        card["status"] = "invalidated"
        await server._card_listener({"seq": 2, "type": "card_update", "ts_ms": T0, "card": card})
    finally:
        server.connected_clients.clear()
    assert [m["type"] for m in ws.messages] == ["card", "card_update"]
    assert ws.messages[1]["data"]["status"] == "invalidated"


def test_dashboard_has_the_signals_view_and_never_uses_innerhtml_for_cards():
    import pathlib
    static = pathlib.Path(server.STATIC_DIR)
    html = (static / "index.html").read_text(encoding="utf-8")
    assert 'id="signals-view"' in html and "signals.js" in html
    assert "innerHTML" not in (static / "signals.js").read_text(encoding="utf-8")


# ─── precision guards found by running against live feeds ─────────────

def test_non_us_central_bank_and_currency_headlines_get_no_us_legs():
    for title in ("Canadian dollar holds on to weekly gain as investors bet on December rate hike",
                  "ECB's Lagarde signals further tightening", "BoE's Bailey says more rate hikes possible"):
        assert sc.rules_card(hl(title, category="CENTRAL_BANKS"), CFG) is None
    assert sc.rules_card(hl("Fed signals further tightening while ECB holds", category="CENTRAL_BANKS"), CFG) is not None
    assert sc.rules_card(hl("OPEC+ agrees to output cuts", category="COMMODITIES"), CFG) is not None   # not a us_only theme


def test_negators_in_front_of_a_trigger_suppress_it():
    geo = hl("Kushner: Putin has shown restraint by agreeing not to use nuclear weapons", category="GEO_RISK")
    assert sc.rules_card(geo, CFG) is None
    assert sc.rules_card(hl("Ondo CP declares war on political thugs", category="GEO_RISK"), CFG) is None
    assert sc.rules_card(hl("Iran declares war on Israel after missile strike", category="GEO_RISK"), CFG) is not None


def test_rules_cards_need_a_reliable_or_confirmed_source():
    weak = hl("Fed's Waller signals further tightening", reliability=0.5)
    assert sc.rules_card(weak, CFG) is None
    assert sc.rules_card(hl("Fed's Waller signals further tightening", reliability=0.5, confirmations=2,
                            combined_reliability=0.75), CFG) is not None
    assert sc.rules_card(weak, sc.CardConfig(rules_min_reliability=0.4)) is not None


def test_same_story_from_another_outlet_is_a_confirmation_not_a_second_card():
    eng = sc.CardEngine(CFG)
    a = sc.rules_card(hl("US military disables tanker trying to breach Iran naval blockade", hid="a", category="GEO_RISK",
                         reliability=0.7, ms=T0), CFG)
    b = sc.rules_card(hl("US military disables another ship trying to breach Iran blockade", hid="b", category="GEO_RISK",
                         reliability=0.7, ms=T0 + 60_000, source_label="Other Outlet", source_id="other"), CFG)
    c = sc.rules_card(hl("Gold jumps as Iran blockade tension rises, Fed's Waller signals tightening", hid="c",
                         category="GEO_RISK", reliability=0.7, ms=T0 + 90_000), CFG)
    assert [t for t, _ in eng.add(a)] == ["card"]
    events = eng.add(b)
    assert [(t, card.id) for t, card in events] == [("card_update", a.id)]          # no new card
    assert a.confirmations == 2 and "Other Outlet" in a.confirmation_sources and a.revision == 2
    assert a.source_reliability > 0.7 and a.confidence > b.confidence - 1e-9
    assert a.extra["merged_headline_ids"] == ["b"] and eng.for_headline("b") is a
    assert len(eng) == 1
    if c is not None:
        assert eng.find_same_story(c) is None or eng.find_same_story(c) is a      # a different story may still be matched or not


def test_same_words_with_a_different_direction_are_never_merged():
    eng = sc.CardEngine(CFG)
    a = make("Fed's Waller signals more rate hikes this year", "a", T0, [("DXY", "UP"), ("US10Y", "UP")])
    b = make("Fed's Waller signals more rate cuts this year", "b", T0 + 1000, [("DXY", "DOWN"), ("US10Y", "DOWN")])
    eng.add(a)
    assert [t for t, _ in eng.add(b)][0] == "card" and len(eng) == 2


async def test_service_does_not_count_a_merged_headline_twice(svc):
    h1 = hl("Fed's Waller signals further tightening this year", hid="h1")
    h2 = hl("Waller signals further tightening this year, Fed official says", hid="h2", source_id="o", source_label="Other")
    first = await svc.on_signal(h1, None)
    second = await svc.on_signal(h2, None)
    assert [e["type"] for e in first] == ["card"] and [e["type"] for e in second] == ["card_update"]
    assert second[0]["card"]["confirmations"] == 2
    assert await svc.on_signal(h2, None) == []                                     # already merged: no double count


async def test_second_release_neither_invalidates_nor_is_suppressed(svc):
    first = hl("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)", hid="cpi", category="MACRO_DATA")
    first.releases.append({**release_dict("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)"), "duplicate": False})
    second_title = "US CORE CPI y/y 3.1% vs 3.4% exp (prev 3.2%) below forecast"
    second = hl(second_title, hid="core", category="MACRO_DATA", ms=T0 + 1000)
    second.releases.append({**release_dict(second_title), "duplicate": False})
    e1 = await svc.on_headline(first)
    e2 = await svc.on_headline(second)
    assert [e["type"] for e in e1] == ["card"]
    assert e2[0]["type"] == "card"
    assert all(c.status == "active" for c in svc.engine.cards())
    assert len(svc.engine.cards()) == 2
    assert not any(e["card"]["status"] == "invalidated" for e in svc.seen)


def test_release_card_only_withdrawn_by_explicit_revision():
    eng = sc.CardEngine(CFG, clock=lambda: T0 / 1000.0)
    card = sc.release_card(release_dict(), hl("US CPI y/y 3.4% vs 3.1% exp (prev 3.2%)", category="MACRO_DATA"), CFG)
    eng.add(card)
    assert eng.process_headline("US CORE CPI y/y 3.1% vs 3.4% exp (prev 3.2%) below forecast", "x", "S", 0.99, now_ms=T0 + 10) == []
    assert eng.process_headline("US CORE CPI y/y corrected to 3.0%", "y", "S", 0.99, now_ms=T0 + 20) == []
    ev = eng.process_headline("US CPI y/y revised to 3.2% from 3.4% in correction", "z", "S", 0.99, now_ms=T0 + 30)
    assert [c.status for _, c in ev] == ["invalidated"]


async def test_concurrent_publishes_reach_listeners_in_seq_order(tmp_path):
    import random
    db = TradingDatabase(str(tmp_path / "order.db"))
    await db.connect()

    async def getter():
        return db

    service = card_service.CardService(getter, CFG)
    seen = []

    async def slow_listener(event):
        await asyncio.sleep(random.random() * 0.02)       # a slow listener must not let a later event overtake an earlier one
        seen.append(event["seq"])

    service.add_listener(slow_listener)
    cards = [sc.release_card(release_dict(f"US CPI y/y 3.{i}% vs 3.1% exp (prev 3.2%)"), hl(f"CPI {i}", hid=f"h{i}"), CFG) for i in range(10)]
    await asyncio.gather(*(service.publish_card(c) for c in cards))
    await db.close()
    assert len(seen) >= 10 and seen == sorted(seen) and len(seen) == len(set(seen))


def test_retraction_marker_ignores_market_corrections_and_loose_words():
    for text in ("S&P 500 slide into correction territory as yields rise",
                 "Nasdaq enters correction after a 10% drop from its high",
                 "Stocks correction deepens as Treasury yields climb",
                 "Fed official seeks clarification on bank capital rules",
                 "Court rules the false advertising case can proceed",
                 "Oil bears say a correction is overdue",
                 "Fake news detector startup raises funding"):
        assert not sc.has_retraction_marker(text), text
    assert not sc.has_retraction_marker("Trump calls the report fake news")                     # anyone can call it fake
    assert sc.has_retraction_marker("White House says report is fake news", official=True)


def test_real_retractions_still_retract():
    for text in ("White House denies Trump to impose 25% tariffs on EU imports",
                 "Reuters issues correction to earlier report on OPEC output",
                 "Correction: Fed's Waller did not say rates are too high",
                 "Treasury corrects its report on Japan holdings",
                 "Trump walks back tariff threat",
                 "Fed spokesman: report of an emergency cut is not true",
                 "Ministry says reports of a rate hike are false",
                 "Company retracts earnings warning",
                 "The report was corrected after a typo"):
        assert sc.has_retraction_marker(text), text


def test_market_correction_headline_does_not_invalidate_a_card():
    eng = sc.CardEngine(CFG)
    a = make("S&P 500 futures slide as Treasury yields rise", "a", T0, [("ES", "DOWN")], reliability=0.6)
    eng.add(a)
    assert eng.process_headline("S&P 500 slide into correction territory as Treasury yields rise", "x", "Reuters", 0.95,
                                now_ms=T0 + 60_000) == []
    assert a.status == "active"


# ─── playbook precision: foreign actors, banks, Trump on rates, tariff relief ───

def test_foreign_central_bank_headlines_get_no_us_legs_when_the_us_is_only_a_yardstick():
    for title in ("Bank of Japan raises rates; yen jumps against U.S. dollar",
                  "ECB hikes interest rates, says it will not follow the Fed"):
        card = sc.rules_card(hl(title, category="CENTRAL_BANKS"), CFG)
        assert card is None, (title, card and legs(card))
    sectors = sc.get_playbook().named_sectors("Bank of Japan raises rates; the central bank says Reserve Bank of Australia may follow")
    assert not any(s.name == "BANKS" for s in sectors)
    assert any(s.name == "BANKS" for s in sc.get_playbook().named_sectors("Bank of America and JPMorgan shares fall as banks slump"))
    # the Fed as the actor still counts, even with a foreign bank in the headline
    card = sc.rules_card(hl("Fed signals further tightening while ECB holds", category="CENTRAL_BANKS"), CFG)
    assert card is not None and legs(card)["DXY"] == "UP"


def test_trump_demanding_rate_cuts_is_not_a_policy_action():
    assert sc.rules_card(hl("Trump calls for rate cuts, attacks Powell", category="TRUMP_POLICY"), CFG) is None
    assert sc.rules_card(hl("Powell signals rate cuts are coming", category="FED_SPEAK"), CFG) is not None


def test_tariff_suspension_is_relief_not_ambiguity():
    card = sc.rules_card(hl("Trump suspends tariffs on Mexican imports", category="TRUMP_POLICY"), CFG)
    assert card is not None and card.playbook["pole"] == "neg" and card.playbook["theme"] == "trade_policy"
    assert legs(card)["ES"] == "UP" and legs(card)["DXY"] == "DOWN"
    escalate = sc.rules_card(hl("Trump imposes tariffs on Mexican imports", category="TRUMP_POLICY"), CFG)
    assert escalate is not None and escalate.playbook["pole"] == "pos"
