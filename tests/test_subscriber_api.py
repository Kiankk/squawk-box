"""Subscriber API: keys, auth, rate limits, entitlements, polling, SSE, webhooks, CLI."""
import asyncio
import json
import logging
import sqlite3

import httpx
import pytest

import server
import signal_card as sc
import subscriber_api as api
import subscribers as subs
import webhooks
from database import TradingDatabase
from squawkbox import keys_cli

T0 = 1_800_000_000_000.0


def card(cid, category="FED_SPEAK", assets=(("DXY", "UP"), ("GOLD", "DOWN")), conf=0.7, headline="Fed's Waller signals tightening",
         status="active"):
    c = sc.SignalCard(
        id=cid, created_ms=T0, headline=headline, category=category, origin="rules",
        assets=[sc.make_leg(a, d) for a, d in assets], thesis="Hawkish.", horizon="immediate", confidence=conf,
        invalidation={"text": "x", "window_min": 30, "expires_ms": T0 + 1}, source_label="Fed", source_reliability=0.9)
    c.status = status
    return c.to_dict()


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
async def env(tmp_path):
    path = str(tmp_path / "api.db")
    db = TradingDatabase(path)
    await db.connect()
    store = subs.KeyStore(path)
    api.state.store = store
    api.state.db_getter = lambda: _const(db)
    api.state.limits = subs.RateLimits()
    api.state.failures = api.FailureLimiter()
    api.state.hub = api.CardHub()
    api.state.streams = {}
    transport = httpx.ASGITransport(app=server.app, client=("203.0.113.5", 4000))
    client = httpx.AsyncClient(transport=transport, base_url="http://t")

    class E:
        pass

    e = E()
    e.db, e.store, e.client, e.path = db, store, client, path
    yield e
    await client.aclose()
    store.close()
    await db.close()
    api.state.store = None


async def _const(x):
    return x


async def emit(env, c, typ="card", ts=T0):
    return await env.db.save_card_event(c, typ, ts)


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


# ─── keys ─────────────────────────────────────────────────────────────

async def test_key_is_shown_once_stored_hashed_and_never_logged(env, caplog):
    caplog.set_level(logging.DEBUG)
    key, sub = env.store.create("Acme Fund", "pro")
    assert key.startswith("sqb_") and sub.key_id in key and sub.plan == "pro" and sub.rate_per_min == 120
    secret = key.split("_", 2)[2]
    raw = sqlite3.connect(env.path).execute("SELECT * FROM api_keys").fetchall()
    assert raw and not any(secret in str(v) for row in raw for v in row)
    assert any(len(str(v)) == 64 for v in raw[0])                                  # a sha256 hex digest is what is stored
    env.store.authenticate(key)
    env.store.authenticate("sqb_00000000_" + "x" * 40)
    assert secret not in caplog.text and key not in caplog.text
    assert secret not in json.dumps([s.public() for s in env.store.list()])


def test_create_validates_name_plan_and_rate(tmp_path):
    store = subs.KeyStore(str(tmp_path / "k.db"))
    with pytest.raises(ValueError):
        store.create("  ", "pro")
    with pytest.raises(ValueError):
        store.create("x", "platinum")
    with pytest.raises(ValueError):
        store.create("x", "pro", rate_per_min=0)
    key, sub = store.create("x", "basic", categories="macro_data, fed_speak", assets=["dxy"])
    assert sub.categories == ("MACRO_DATA", "FED_SPEAK") and sub.assets == ("DXY",) and sub.rate_per_min == 30


def test_authenticate_rejects_everything_but_the_exact_active_key(tmp_path):
    store = subs.KeyStore(str(tmp_path / "k.db"))
    key, sub = store.create("x", "pro")
    kid, secret = key.split("_")[1], key.split("_", 2)[2]
    assert store.authenticate(key).key_id == sub.key_id
    assert store.authenticate(f"sqb_{kid}_{secret[:-1]}X") is None                    # wrong secret
    assert store.authenticate(f"sqb_{'0' * 8}_{secret}") is None                      # unknown id
    for bad in (None, "", "garbage", "sqb_zz_" + secret, key.upper(), key[:-5]):
        assert store.authenticate(bad) is None
    assert store.revoke(sub.key_id) is True and store.revoke(sub.key_id) is False
    assert store.authenticate(key) is None


def test_comparison_is_constant_time_even_for_unknown_ids(tmp_path, monkeypatch):
    store = subs.KeyStore(str(tmp_path / "k.db"))
    key, _ = store.create("x", "pro")
    calls = []
    real = subs.hmac.compare_digest
    monkeypatch.setattr(subs.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    store.authenticate(key)
    store.authenticate("sqb_00000000_" + "y" * 43)                                    # unknown id: still compared (dummy hash)
    store.authenticate("not even a key")
    assert len(calls) == 3


# ─── HTTP auth and rate limits ────────────────────────────────────────

async def test_auth_failures(env, caplog):
    caplog.set_level(logging.DEBUG)
    r = await env.client.get("/api/v1/cards")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    bad = "sqb_deadbeef_" + "z" * 43
    r = await env.client.get("/api/v1/me", headers=bearer(bad))
    assert r.status_code == 401 and bad not in r.text and bad not in caplog.text
    key, sub = env.store.create("x", "pro")
    assert (await env.client.get("/api/v1/me", headers={"X-API-Key": key})).status_code == 200      # either header works
    assert (await env.client.get("/api/v1/me", headers=bearer(key))).json()["key_id"] == sub.key_id
    env.store.revoke(sub.key_id)
    assert (await env.client.get("/api/v1/me", headers=bearer(key))).status_code == 401
    assert (await env.client.get("/api/v1/me", headers={"Authorization": "Basic abc"})).status_code == 401
    assert (await env.client.get("/api/v1/stream")).status_code == 401
    assert (await env.client.put("/api/v1/webhook", json={"url": "https://x.example/h"})).status_code == 401


async def test_key_guessing_is_throttled_per_address(env):
    api.state.failures = api.FailureLimiter(max_failures=3)
    for _ in range(3):
        assert (await env.client.get("/api/v1/me", headers=bearer("sqb_deadbeef_" + "a" * 43))).status_code == 401
    r = await env.client.get("/api/v1/me", headers=bearer("sqb_deadbeef_" + "a" * 43))
    assert r.status_code == 429 and r.headers["retry-after"] == "60"
    key, _ = env.store.create("x", "pro")
    assert (await env.client.get("/api/v1/me", headers=bearer(key))).status_code == 200   # a valid key is not locked out by bad guesses
    assert (await env.client.get("/api/v1/me")).status_code == 429                          # a missing key from the blocked address is


def test_failure_limiter_evicts_least_recently_used_instead_of_clearing():
    clock = Clock()
    lim = api.FailureLimiter(max_failures=2, clock=clock)
    lim.max_addresses = 3
    for _ in range(2):
        lim.record("attacker")
    assert lim.blocked("attacker")
    for ip in ("a", "b", "attacker", "c"):                           # attacker keeps failing, so it is the most recent but one
        lim.record(ip)
    lim.record("d")                                                  # over capacity: the oldest ("a") goes, not the table
    assert lim.blocked("attacker") and len(lim._hits) == 3 and "a" not in lim._hits


async def test_per_key_rate_limit_with_headers_and_independent_buckets(env):
    clock = Clock()
    api.state.limits = subs.RateLimits(clock)
    k1, _ = env.store.create("a", "pro", rate_per_min=3)
    k2, _ = env.store.create("b", "pro", rate_per_min=3)
    seen = []
    for _ in range(3):
        r = await env.client.get("/api/v1/me", headers=bearer(k1))
        seen.append((r.status_code, r.headers["x-ratelimit-limit"], r.headers["x-ratelimit-remaining"]))
    assert seen == [(200, "3", "2"), (200, "3", "1"), (200, "3", "0")]
    r = await env.client.get("/api/v1/me", headers=bearer(k1))
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1 and r.headers["x-ratelimit-remaining"] == "0"
    assert (await env.client.get("/api/v1/me", headers=bearer(k2))).status_code == 200      # another key is unaffected
    clock.t += 21                                                                          # 3/min -> one token per 20 s
    assert (await env.client.get("/api/v1/me", headers=bearer(k1))).status_code == 200


# ─── entitlements ─────────────────────────────────────────────────────

def test_entitlement_trims_assets_and_blocks_categories():
    sub = subs.Subscriber("k", "n", "basic", 30, ("FED_SPEAK",), ("DXY", "GOLD"))
    c = card("c1", assets=(("DXY", "UP"), ("BTC", "DOWN"), ("GOLD", "DOWN")))
    view = sub.entitled(c)
    assert [l["asset"] for l in view["assets"]] == ["DXY", "GOLD"] and len(c["assets"]) == 3       # original untouched
    assert sub.entitled(card("c2", category="CRYPTO")) is None
    assert sub.entitled(card("c3", assets=(("BTC", "UP"),))) is None                                  # nothing entitled left
    assert subs.Subscriber("k", "n", "pro", 1, None, None).entitled(c) == c


async def test_plan_defaults_and_key_overrides(env):
    _, basic = env.store.create("b", "basic")
    assert basic.categories == subs.PLANS["basic"].categories and "BTC" not in basic.assets
    _, custom = env.store.create("c", "basic", categories="CRYPTO", assets="BTC,ETH")
    assert custom.categories == ("CRYPTO",) and custom.assets == ("BTC", "ETH")
    _, pro = env.store.create("p", "pro")
    assert pro.categories is None and pro.assets is None and pro.webhooks_allowed and not basic.webhooks_allowed


# ─── polling ──────────────────────────────────────────────────────────

async def seed(env):
    seqs = [await emit(env, card("c1")),                                                             # FED_SPEAK DXY/GOLD
            await emit(env, card("c2", category="CRYPTO", assets=(("BTC", "UP"),), conf=0.9, headline="Bitcoin ETF approved")),
            await emit(env, card("c3", category="MACRO_DATA", assets=(("DXY", "UP"), ("BTC", "DOWN"), ("US2Y", "UP")), conf=0.55, headline="US CPI hotter than expected")),
            await emit(env, {**card("c1", status="invalidated")}, "card_update")]
    return seqs


async def test_cards_polling_with_cursor_and_entitlements(env):
    seqs = await seed(env)
    pro, _ = env.store.create("p", "pro")
    body = (await env.client.get("/api/v1/cards?since=0", headers=bearer(pro))).json()
    assert [e["seq"] for e in body["events"]] == seqs and body["cursor"] == seqs[-1] and body["has_more"] is False
    assert [e["type"] for e in body["events"]] == ["card", "card", "card", "card_update"]
    # paging
    page = (await env.client.get("/api/v1/cards?since=0&limit=2", headers=bearer(pro))).json()
    assert [e["seq"] for e in page["events"]] == seqs[:2] and page["has_more"] is True
    nxt = (await env.client.get(f"/api/v1/cards?since={page['cursor']}", headers=bearer(pro))).json()
    assert [e["seq"] for e in nxt["events"]] == seqs[2:] and nxt["has_more"] is False
    # nothing new: the cursor stays put
    again = (await env.client.get(f"/api/v1/cards?since={nxt['cursor']}", headers=bearer(pro))).json()
    assert again["events"] == [] and again["cursor"] == nxt["cursor"]
    # a basic key never sees CRYPTO and sees only entitled legs; the cursor still moves past hidden events
    basic, _ = env.store.create("b", "basic")
    b = (await env.client.get("/api/v1/cards?since=0", headers=bearer(basic))).json()
    assert [e["card"]["id"] for e in b["events"]] == ["c1", "c3", "c1"] and b["cursor"] == seqs[-1]
    c3 = b["events"][1]["card"]
    assert [l["asset"] for l in c3["assets"]] == ["DXY", "US2Y"]                                     # BTC leg trimmed
    assert all("BTC" not in json.dumps(e["card"]["assets"]) for e in b["events"])


async def test_cards_query_filters_latest_and_tail(env):
    seqs = await seed(env)
    pro, _ = env.store.create("p", "pro")
    h = bearer(pro)
    ids = lambda r: [e["card"]["id"] for e in r.json()["events"]]  # noqa: E731
    assert ids(await env.client.get("/api/v1/cards?since=0&min_confidence=0.6", headers=h)) == ["c1", "c2", "c1"]
    assert ids(await env.client.get("/api/v1/cards?since=0&categories=crypto", headers=h)) == ["c2"]
    assert ids(await env.client.get("/api/v1/cards?since=0&assets=us2y", headers=h)) == ["c3"]
    assert ids(await env.client.get("/api/v1/cards?since=0&watchlist=waller", headers=h)) == ["c1", "c1"]
    latest = (await env.client.get("/api/v1/cards?since=latest", headers=h)).json()
    assert latest == {"cursor": seqs[-1], "events": [], "has_more": False}
    tail = (await env.client.get("/api/v1/cards?limit=2", headers=h)).json()
    assert [e["seq"] for e in tail["events"]] == seqs[-2:] and tail["cursor"] == seqs[-1]
    for bad in ("since=abc", "since=-1", "since=0&min_confidence=2"):
        assert (await env.client.get(f"/api/v1/cards?{bad}", headers=h)).status_code == 422


# ─── SSE ──────────────────────────────────────────────────────────────

async def collect(gen, n, timeout=2.0):
    out = []

    async def run():
        async for chunk in gen:
            out.append(chunk)
            if len(out) >= n:
                break

    await asyncio.wait_for(run(), timeout)
    await gen.aclose()
    return out


def parse_frames(chunks):
    frames = []
    for c in chunks:
        if c.startswith("id:"):
            lines = dict(l.split(": ", 1) for l in c.strip().split("\n"))
            frames.append((int(lines["id"]), lines["event"], json.loads(lines["data"])))
    return frames


async def never():
    return False


async def always():
    return True


async def test_sse_replays_from_last_event_id_then_streams_live(env):
    seqs = await seed(env)
    key, sub = env.store.create("p", "pro")
    hub = api.CardHub()
    gen = api.stream_events(sub, hub, env.db, seqs[0], {}, 5.0, 1000, always, never)
    first = await collect(gen, 4)                                    # retry hint + 3 replayed events
    assert first[0] == "retry: 3000\n\n"
    frames = parse_frames(first)
    assert [f[0] for f in frames] == seqs[1:] and [f[1] for f in frames] == ["card", "card", "card_update"]
    assert frames[0][2]["card"]["id"] == "c2" and frames[0][2]["seq"] == seqs[1]


async def test_sse_live_events_follow_replay_without_duplicates(env):
    seqs = await seed(env)
    _, sub = env.store.create("p", "pro")
    hub = api.CardHub()
    gen = api.stream_events(sub, hub, env.db, seqs[-1], {}, 5.0, 1000, always, never)
    task = asyncio.create_task(collect(gen, 2))
    await asyncio.sleep(0.05)                                        # subscribed, nothing to replay
    new = card("c9", assets=(("OIL", "UP"),))
    seq = await emit(env, new)
    ev = {"seq": seq, "type": "card", "ts_ms": T0, "card": new}
    await hub.on_card_event(ev)
    await hub.on_card_event(ev)                                      # a duplicate of the same event is ignored
    chunks = await task
    frames = parse_frames(chunks)
    assert len(frames) == 1 and frames[0][0] == seq and frames[0][2]["card"]["id"] == "c9"


async def test_sse_applies_entitlements_and_query_filters_but_advances_ids(env):
    seqs = await seed(env)
    _, basic = env.store.create("b", "basic")
    gen = api.stream_events(basic, api.CardHub(), env.db, 0, {"min_confidence": 0.6}, 5.0, 1000, always, never)
    frames = parse_frames(await collect(gen, 3))
    assert [f[2]["card"]["id"] for f in frames] == ["c1", "c1"]      # c2 (crypto) and c3 (confidence 0.55) never reach basic
    assert [f[0] for f in frames] == [seqs[0], seqs[3]]


async def test_sse_keepalive_ends_when_the_key_is_revoked_and_overflow_closes(env):
    _, sub = env.store.create("p", "pro")
    hub = api.CardHub()
    state = {"valid": True}

    async def valid():
        return state["valid"]
    gen = api.stream_events(sub, hub, env.db, 0, {}, 0.05, 1000, valid, never)
    chunks = await collect(gen, 2)                                   # retry + the first keepalive
    assert chunks[1] == ": ping\n\n"
    gen = api.stream_events(sub, hub, env.db, 0, {}, 0.05, 1000, valid, never)
    got = []

    async def drain():
        async for c in gen:
            got.append(c)

    t = asyncio.create_task(drain())
    await asyncio.sleep(0.2)
    state["valid"] = False
    await asyncio.wait_for(t, 2)                                     # the stream ends by itself
    assert api.state.streams.get(sub.key_id, 0) == 0 and hub.size == 0
    small = api.CardHub(queue_size=1)
    q = small.subscribe()
    await small.on_card_event({"seq": 1})
    await small.on_card_event({"seq": 2})
    assert q.get_nowait() is api.OVERFLOW


async def test_sse_reports_a_gap_when_too_much_was_missed(env):
    await seed(env)
    _, sub = env.store.create("p", "pro")
    gen = api.stream_events(sub, api.CardHub(), env.db, 0, {}, 5.0, 2, always, never)
    chunks = await collect(gen, 4)
    assert chunks[1].startswith("event: gap") and json.loads(chunks[1].split("data: ")[1]) == {"from": 0, "to": 2}
    assert [f[0] for f in parse_frames(chunks)] == [3, 4]


async def test_stream_endpoint_auth_and_limits(env):
    assert (await env.client.get("/api/v1/stream")).status_code == 401
    key, sub = env.store.create("b", "basic")                         # basic: one concurrent stream
    api.state.streams[sub.key_id] = 1
    r = await env.client.get("/api/v1/stream", headers=bearer(key))
    assert r.status_code == 429 and "concurrent" in r.json()["detail"]
    assert (await env.client.get("/api/v1/stream?last_event_id=abc", headers=bearer(key))).status_code == 422
    assert api.sse_frame({"seq": 7, "type": "card", "ts_ms": 1, "card": {"id": "x"}}).startswith("id: 7\nevent: card\ndata: {")


# ─── webhooks ─────────────────────────────────────────────────────────

class Sender:
    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    async def __call__(self, url, headers, body):
        self.calls.append((url, headers, body))
        return self.script.pop(0) if self.script else (200, None, "")


def make_dispatcher(env, sender, **kw):
    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    d = webhooks.WebhookDispatcher(env.store, sender=sender, sleep=sleep, clock=lambda: 1_800_000_000.0, **kw)
    d.sleeps = sleeps
    return d


def event(c, seq=1, typ="card"):
    return {"seq": seq, "type": typ, "ts_ms": T0, "card": c}


def hooked(env, plan="pro", url="https://hooks.example.com/squawk", **filters):
    key, sub = env.store.create("w", plan, assets=filters.pop("entitled_assets", None))
    secret = env.store.set_webhook(sub.key_id, url, subs.clean_filters(filters)) if plan != "basic" else None
    return key, sub, secret


def test_signature_roundtrip_tamper_and_replay():
    body = b'{"id":1}'
    sig = subs.sign_payload("whsec_x", 1_800_000_000, body)
    assert sig.startswith("v1=") and len(sig) == 67
    assert subs.verify_signature("whsec_x", 1_800_000_000, body, sig, now=1_800_000_100)
    assert not subs.verify_signature("whsec_x", 1_800_000_000, body + b" ", sig, now=1_800_000_100)       # tampered body
    assert not subs.verify_signature("whsec_y", 1_800_000_000, body, sig, now=1_800_000_100)              # wrong secret
    assert not subs.verify_signature("whsec_x", 1_800_000_000, body, sig, now=1_800_000_000 + 4000)       # replayed later
    assert not subs.verify_signature("whsec_x", 1_800_000_000, body, "", now=1_800_000_000)


async def test_webhook_delivers_signed_payload_with_stable_ids(env):
    _, sub, secret = hooked(env)
    sender = Sender()
    d = make_dispatcher(env, sender)
    await d.on_card_event(event(card("c1"), seq=11))
    await d.wait_idle()
    (url, headers, body), = sender.calls
    assert url == "https://hooks.example.com/squawk"
    ts = int(headers["X-Squawk-Timestamp"])
    assert subs.verify_signature(secret, ts, body, headers["X-Squawk-Signature"], now=ts)
    assert headers["X-Squawk-Event"] == "card" and headers["X-Squawk-Event-Id"] == "11" and headers["X-Squawk-Delivery"]
    payload = json.loads(body)
    assert payload["id"] == 11 and payload["type"] == "card" and payload["card"]["id"] == "c1"
    assert env.store.deliveries(sub.key_id)[0]["ok"] == 1 and secret not in json.dumps(env.store.deliveries(sub.key_id))


async def test_webhook_retries_with_backoff_and_a_fresh_signature_but_one_delivery_id(env):
    _, sub, secret = hooked(env)
    sender = Sender((500, None, ""), (None, None, "ConnectionError"), (429, 7.0, ""), (200, None, ""))
    d = make_dispatcher(env, sender)
    await d.on_card_event(event(card("c1")))
    await d.wait_idle()
    assert len(sender.calls) == 4 and d.stats["retries"] == 3 and d.stats["delivered"] == 1
    assert d.sleeps == [1.0, 2.0, 7.0]                                # exponential, then Retry-After wins
    assert len({c[1]["X-Squawk-Delivery"] for c in sender.calls}) == 1
    assert env.store.deliveries(sub.key_id)[0]["attempts"] == 4


async def test_webhook_gives_up_after_max_attempts_and_does_not_retry_client_errors(env):
    _, sub, _ = hooked(env)
    d = make_dispatcher(env, Sender(*[(503, None, "")] * 10), max_attempts=3)
    await d.on_card_event(event(card("c1")))
    await d.wait_idle()
    assert d.stats["failed"] == 1 and len(d.sleeps) == 2
    row = env.store.deliveries(sub.key_id)[0]
    assert row["ok"] == 0 and row["attempts"] == 3 and row["status_code"] == 503
    d2 = make_dispatcher(env, Sender((400, None, ""), (200, None, "")))
    await d2.on_card_event(event(card("c2"), seq=2))
    await d2.wait_idle()
    assert d2.stats["failed"] == 1 and d2.sleeps == [] and len(d2._sender.calls) == 1


async def test_webhook_filters_confidence_categories_assets_watchlist(env):
    hooked(env, min_confidence=0.7, categories="FED_SPEAK,MACRO_DATA", assets="DXY")
    sender = Sender()
    d = make_dispatcher(env, sender)
    cases = [
        (card("ok1"), True),
        (card("lowconf", conf=0.6), False),
        (card("cat", category="GEO_RISK"), False),
        (card("asset", assets=(("GOLD", "UP"),)), False),
        (card("ok2", category="MACRO_DATA", assets=(("GOLD", "UP"), ("DXY", "DOWN"))), True),
    ]
    for i, (c, _) in enumerate(cases, 1):
        await d.on_card_event(event(c, seq=i))
    await d.wait_idle()
    assert [json.loads(b)["card"]["id"] for _, _, b in sender.calls] == ["ok1", "ok2"]
    assert d.stats["filtered"] == 3


async def test_webhook_watchlist_filter_matches_tickers_and_names(env):
    hooked(env, watchlist="AAPL, Federal Reserve")
    sender = Sender()
    d = make_dispatcher(env, sender)
    await d.on_card_event(event(card("t", assets=(("TICKER:AAPL", "DOWN"),), headline="Apple recalls phones"), 1))
    await d.on_card_event(event(card("n", headline="Federal Reserve minutes due"), 2))
    await d.on_card_event(event(card("x", headline="Waller speaks"), 3))
    await d.wait_idle()
    assert [json.loads(b)["card"]["id"] for _, _, b in sender.calls] == ["t", "n"]


async def test_webhook_respects_key_entitlements_and_trims_legs(env):
    hooked(env, entitled_assets="DXY")
    sender = Sender()
    d = make_dispatcher(env, sender)
    await d.on_card_event(event(card("c1", assets=(("DXY", "UP"), ("GOLD", "DOWN"), ("BTC", "DOWN"))), 1))
    await d.on_card_event(event(card("c2", assets=(("BTC", "UP"),)), 2))
    await d.wait_idle()
    assert len(sender.calls) == 1
    assert [l["asset"] for l in json.loads(sender.calls[0][2])["card"]["assets"]] == ["DXY"]


async def test_webhook_plan_without_webhooks_and_revoked_keys_get_nothing(env):
    key, sub = env.store.create("b", "basic")
    env.store.set_webhook(sub.key_id, "https://hooks.example.com/b", {})                       # forced via the store
    _, pro, _ = hooked(env)
    sender = Sender()
    d = make_dispatcher(env, sender)
    assert [s.key_id for s in env.store.webhook_subscribers()] == [pro.key_id]
    env.store.revoke(pro.key_id)
    await d.on_card_event(event(card("c1")))
    await d.wait_idle()
    assert sender.calls == []


async def test_webhook_events_arrive_in_order_and_a_dead_endpoint_does_not_block_others(env):
    _, a, _ = hooked(env, url="https://a.example.com/h")
    _, b, _ = hooked(env, url="https://b.example.com/h")

    class Split:
        def __init__(self):
            self.calls = []

        async def __call__(self, url, headers, body):
            self.calls.append((url, json.loads(body)["id"]))
            return (500, None, "") if "a.example" in url else (200, None, "")

    s = Split()
    d = make_dispatcher(env, s, max_attempts=2)
    for i in (1, 2, 3):
        await d.on_card_event(event(card(f"c{i}"), seq=i))
    await d.wait_idle()
    assert [i for u, i in s.calls if "b.example" in u] == [1, 2, 3]
    assert [i for u, i in s.calls if "a.example" in u] == [1, 1, 2, 2, 3, 3]
    assert d.stats["delivered"] == 3 and d.stats["failed"] == 3


def test_webhook_url_validation_and_dns_check(monkeypatch):
    ok = subs.validate_webhook_url("https://hooks.example.com/x?a=1")
    assert ok.startswith("https://")
    for bad in ("http://hooks.example.com/x", "https://localhost/x", "https://127.0.0.1/x", "https://192.168.1.4/x",
                "https://[::1]/x", "https://user:pw@hooks.example.com/x", "ftp://x.example.com", "https://", "nonsense",
                "https://printer.local/x"):
        with pytest.raises(ValueError):
            subs.validate_webhook_url(bad)
    assert subs.validate_webhook_url("http://127.0.0.1:9000/x", allow_insecure=True)
    monkeypatch.setattr(subs.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    assert subs.host_resolves_public("hooks.example.com") is True
    monkeypatch.setattr(subs.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.7", 0))])
    assert subs.host_resolves_public("rebind.example.com") is False


async def test_http_sender_refuses_a_host_that_resolves_inward(env, monkeypatch):
    monkeypatch.setattr(subs.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 0))])
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    d = webhooks.WebhookDispatcher(env.store)
    status, _, err = await d._http_send("https://rebind.example.com/h", {}, b"{}")
    assert status is None and "public" in err
    await d.close()


async def test_webhook_self_service_endpoints(env):
    basic, _ = env.store.create("b", "basic")
    r = await env.client.put("/api/v1/webhook", headers=bearer(basic), json={"url": "https://hooks.example.com/x"})
    assert r.status_code == 403
    pro, sub = env.store.create("p", "pro")
    h = bearer(pro)
    assert (await env.client.put("/api/v1/webhook", headers=h, json={"url": "http://hooks.example.com/x"})).status_code == 422
    assert (await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://10.1.1.1/x"})).status_code == 422
    assert (await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "min_confidence": 7})).status_code == 422
    assert (await env.client.put("/api/v1/webhook", headers=h, content=b"[1]")).status_code == 422
    r = await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "min_confidence": 0.7,
                                                                  "categories": ["fed_speak"], "watchlist": ["AAPL"]})
    body = r.json()
    assert r.status_code == 200 and body["secret"].startswith("whsec_") and body["filters"] == {
        "min_confidence": 0.7, "categories": ["FED_SPEAK"], "watchlist": ["AAPL"]}
    again = (await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/y"})).json()
    assert "secret" not in again                                                         # the secret is shown once
    rotated = (await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/y", "rotate_secret": True})).json()
    assert rotated["secret"] != body["secret"]
    got = (await env.client.get("/api/v1/webhook", headers=h)).json()
    assert got["url"] == "https://hooks.example.com/y" and "secret" not in json.dumps(got)
    assert "secret" not in json.dumps((await env.client.get("/api/v1/me", headers=h)).json())
    assert (await env.client.delete("/api/v1/webhook", headers=h)).json() == {"url": None}
    assert env.store.get(sub.key_id).webhook_url == ""


# ─── the dashboard's own protections are untouched ────────────────────

async def test_dashboard_endpoints_keep_their_csrf_and_key_rules(env, monkeypatch):
    local = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, client=("127.0.0.1", 5000)), base_url="http://t")
    key, _ = env.store.create("p", "pro")
    try:
        assert (await local.post("/api/trading/toggle", json={"enabled": False})).status_code == 403          # no CSRF header
        assert (await local.post("/api/trading/toggle", json={"enabled": False}, headers=bearer(key))).status_code == 403
        monkeypatch.setenv("SQUAWK_API_KEY", "dashboard-secret")
        assert (await local.post("/api/trading/toggle", json={"enabled": False}, headers={"X-API-Key": key})).status_code == 401
        assert (await local.get("/api/headlines")).status_code == 401                                             # reads need the key too
        assert (await local.get("/api/headlines", headers={"X-API-Key": "dashboard-secret"})).status_code == 200
    finally:
        await local.aclose()


# ─── CLI ──────────────────────────────────────────────────────────────

def test_cli_create_list_revoke_webhook(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    store = subs.KeyStore(str(tmp_path / "cli.db"))
    lines = []
    assert keys_cli.main(["create", "--name", "Acme Fund", "--plan", "pro", "--rate-limit", "50", "--assets", "dxy,gold"],
                         store, lines.append) == 0
    text = "\n".join(lines)
    key = next(l.split("API key:  ")[1] for l in lines if l.startswith("API key:"))
    assert "cannot be shown again" in text and key.startswith("sqb_")
    sub = store.list()[0]
    assert sub.rate_per_min == 50 and sub.assets == ("DXY", "GOLD")
    listing = []
    assert keys_cli.main(["list"], store, listing.append) == 0
    assert sub.key_id in listing[0] and "Acme Fund" in listing[0] and key not in "\n".join(listing) and "active" in listing[0]
    js = []
    keys_cli.main(["list", "--json"], store, js.append)
    assert key not in js[0] and json.loads(js[0])[0]["key_id"] == sub.key_id
    out = []
    assert keys_cli.main(["webhook", sub.key_id, "--url", "https://hooks.example.com/x", "--min-confidence", "0.8",
                          "--watchlist", "AAPL,NVDA"], store, out.append) == 0
    assert any("signing secret" in l for l in out) and store.get(sub.key_id).filters["watchlist"] == ["AAPL", "NVDA"]
    out2 = []
    keys_cli.main(["webhook", sub.key_id, "--url", "https://hooks.example.com/z"], store, out2.append)
    assert not any("signing secret" in l for l in out2)                                       # kept, not re-shown
    assert keys_cli.main(["webhook", sub.key_id, "--off"], store, lambda s: None) == 0 and store.get(sub.key_id).webhook_url == ""
    assert keys_cli.main(["revoke", sub.key_id], store, lambda s: None) == 0
    assert store.authenticate(key) is None
    assert keys_cli.main(["revoke", sub.key_id], store, lambda s: None) == 1
    capsys.readouterr()
    assert keys_cli.main(["create", "--name", "x", "--plan", "pro", "--rate-limit", "0"], store, lambda s: None) == 2
    assert keys_cli.main(["webhook", "nope", "--off"], store, lambda s: None) == 2
    _, basic = store.create("b", "basic")
    assert keys_cli.main(["webhook", basic.key_id, "--url", "https://hooks.example.com/x"], store, lambda s: None) == 2
    assert keys_cli.main(["webhook", sub.key_id, "--url", "http://hooks.example.com/x"], store, lambda s: None) == 2
    assert keys_cli.main(["bogus"], store, lambda s: None) == 2
    plans = []
    assert keys_cli.main(["plans"], None, plans.append) == 0 and len(plans) == 3


def test_main_cli_routes_keys(tmp_path, monkeypatch, capsys):
    import trading_config as cfg
    monkeypatch.setattr(cfg, "DB_PATH", str(tmp_path / "routed.db"))
    from squawkbox.cli import main
    assert main(["keys", "create", "--name", "Routed", "--plan", "basic"]) == 0
    assert "API key:" in capsys.readouterr().out
    assert main(["keys", "list"]) == 0 and "Routed" in capsys.readouterr().out


async def test_auth_never_blocks_the_event_loop_while_another_writer_holds_the_database(env):
    """Regression: a blocking sqlite write on the loop thread deadlocked against an aiosqlite transaction awaiting its commit."""
    key, _ = env.store.create("p", "pro")
    await env.db._db.execute("INSERT INTO kv_cache (key, value, saved_at) VALUES ('x', 'y', 1)")     # write lock held, uncommitted
    task = asyncio.create_task(env.client.get("/api/v1/me", headers=bearer(key)))                   # needs to write last_used
    await asyncio.sleep(0.3)
    assert not task.done()                                         # waiting on the lock, while the loop stays free
    await env.db._db.commit()                                      # only possible because the loop was not blocked
    assert (await asyncio.wait_for(task, 5)).status_code == 200


# ─── SSRF: public-address policy, pinned resolution, delivery-time re-validation ───

@pytest.mark.parametrize("ip", ["100.64.0.1", "100.127.255.254", "169.254.169.254", "::1", "::ffff:10.0.0.1", "::ffff:127.0.0.1",
                                "::ffff:169.254.169.254", "127.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.0.1", "0.0.0.0",
                                "198.18.0.1", "fe80::1", "fc00::1", "224.0.0.1", "2002:a00:1::", "64:ff9b::a00:1"])
def test_non_public_addresses_are_refused(ip):
    assert subs._is_public_ip(ip) is False
    with pytest.raises(ValueError):
        subs.validate_webhook_url(f"https://[{ip}]/x" if ":" in ip else f"https://{ip}/x")


def test_public_addresses_are_allowed():
    for ip in ("93.184.216.34", "8.8.8.8", "2606:4700::1111"):
        assert subs._is_public_ip(ip) is True


async def test_resolver_resolves_once_and_returns_only_validated_addresses(monkeypatch):
    calls = []

    def fake(host, port, family=0, type=0, *a):
        calls.append(host)
        answer = "93.184.216.34" if len(calls) == 1 else "10.0.0.5"          # a hostile DNS: public first, private afterwards
        return [(2, 1, 6, "", (answer, 0))]

    monkeypatch.setattr(subs.socket, "getaddrinfo", fake)
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    res = await webhooks.PublicOnlyResolver().resolve("rebind.example.com", 443)
    assert [r["host"] for r in res] == ["93.184.216.34"] and len(calls) == 1
    with pytest.raises(subs.NonPublicAddress):                                 # the second answer is private: refused
        await webhooks.PublicOnlyResolver().resolve("rebind.example.com", 443)


async def test_resolver_refuses_a_mixed_answer(monkeypatch):
    monkeypatch.setattr(subs.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0)), (2, 1, 6, "", ("100.64.0.9", 0))])
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    with pytest.raises(subs.NonPublicAddress):
        await webhooks.PublicOnlyResolver().resolve("mixed.example.com", 443)


async def test_http_sender_uses_the_pinned_resolver_and_no_redirects(env):
    d = webhooks.WebhookDispatcher(env.store)
    session = d._new_session()
    try:
        assert isinstance(session.connector._resolver, webhooks.PublicOnlyResolver)
        assert session.connector.use_dns_cache is False
    finally:
        await session.close()


async def test_delivery_revalidates_the_registered_url(env, monkeypatch):
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    d = webhooks.WebhookDispatcher(env.store)
    for url in ("https://100.64.0.1/h", "https://169.254.169.254/latest", "https://[::1]/h", "https://[::ffff:10.0.0.1]/h",
                "http://hooks.example.com/h", "https://localhost/h"):
        status, _, err = await d._http_send(url, {}, b"{}")
        assert status is None and "refused" in err, url
    await d.close()


async def test_sender_returns_public_error_when_name_resolves_inward_via_connector(env, monkeypatch):
    monkeypatch.setattr(subs.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("100.64.0.7", 0))])
    monkeypatch.delenv("SQUAWK_WEBHOOK_ALLOW_INSECURE", raising=False)
    d = webhooks.WebhookDispatcher(env.store)
    status, _, err = await d._http_send("https://cgnat.example.com/h", {}, b"{}")
    assert status is None and "public" in err
    await d.close()


# ─── stream ordering and concurrency ───

async def test_sse_live_gap_is_filled_from_the_database(env):
    _, sub = env.store.create("p", "pro")
    hub = api.CardHub()
    gen = api.stream_events(sub, hub, env.db, 0, {}, 5.0, 1000, always, never)
    task = asyncio.create_task(collect(gen, 4))                      # retry + 3 cards
    await asyncio.sleep(0.05)                                        # subscribed; the database is empty
    seq_list, evs = [], []
    for cid in ("g1", "g2", "g3"):
        c = card(cid)
        seq = await emit(env, c)
        seq_list.append(seq)
        evs.append({"seq": seq, "type": "card", "ts_ms": T0, "card": c})
    await hub.on_card_event(evs[2])                                  # g3 reaches the stream first; g1 and g2 never do
    frames = parse_frames(await task)
    assert [f[0] for f in frames] == seq_list and [f[2]["card"]["id"] for f in frames] == ["g1", "g2", "g3"]


async def test_concurrent_streams_cannot_exceed_max_streams(env):
    from types import SimpleNamespace
    _, sub = env.store.create("p", "basic")             # basic: one concurrent stream
    assert sub.max_streams == 1

    async def never_disc():
        return False
    req = SimpleNamespace(headers={}, is_disconnected=never_disc)

    async def attempt():
        try:
            return await api.stream(req, sub=sub)
        except api.HTTPException as e:
            return e.status_code

    results = await asyncio.gather(attempt(), attempt(), attempt())
    assert sum(1 for r in results if not isinstance(r, int)) == 1
    assert sorted(r for r in results if isinstance(r, int)) == [429, 429]
    assert api.state.streams[sub.key_id] == 1
    ok = next(r for r in results if not isinstance(r, int))
    await ok.background()                                            # cleanup after the response ends frees the slot
    assert api.state.streams[sub.key_id] == 0


async def test_put_webhook_merges_into_existing_filters_and_notifies(env):
    pro, sub = env.store.create("p", "pro")
    h = bearer(pro)
    calls = []

    async def changed():
        calls.append(1)
    api.state.on_watchlist_change = changed
    try:
        assert (await env.client.put("/api/v1/watchlist", headers=h, json={"terms": ["AAPL", "Federal Reserve"]})).status_code == 200
        assert len(calls) == 1
        r = await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "min_confidence": 0.7})
        assert r.json()["filters"] == {"min_confidence": 0.7, "watchlist": ["AAPL", "Federal Reserve"]}      # watchlist kept
        assert env.store.get(sub.key_id).filters == {"min_confidence": 0.7, "watchlist": ["AAPL", "Federal Reserve"]}
        assert len(calls) == 1                                                                              # not mentioned: no notification
        r = await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "categories": ["FED_SPEAK"]})
        assert r.json()["filters"] == {"min_confidence": 0.7, "categories": ["FED_SPEAK"], "watchlist": ["AAPL", "Federal Reserve"]}
        r = await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "watchlist": ["NVDA"]})
        assert r.json()["filters"]["watchlist"] == ["NVDA"] and len(calls) == 2
        r = await env.client.put("/api/v1/webhook", headers=h, json={"url": "https://hooks.example.com/x", "categories": []})
        assert "categories" not in r.json()["filters"] and r.json()["filters"]["min_confidence"] == 0.7
    finally:
        api.state.on_watchlist_change = None


def test_entitled_view_filters_conflicts_and_strips_internals():
    sub = subs.Subscriber("k", "n", "basic", 30, None, ("DXY",))
    c = card("c1", assets=(("DXY", "UP"), ("BTC", "DOWN")))
    c["conflicts"] = [{"card_id": "x", "asset": "DXY", "headline": "ok", "direction": "DOWN", "confidence": 0.6, "created_ms": T0},
                      {"card_id": "y", "asset": "BTC", "headline": "secret crypto story", "direction": "UP", "confidence": 0.6, "created_ms": T0}]
    c["playbook"] = {"theme": "monetary_policy", "pole": "pos", "triggers": ["mp-hawkish"], "rule_of_thumb": True}
    c["extra"] = {"release": {"indicator": "CPI"}, "merged": [1], "merged_headline_ids": ["h"], "watchlist_hits": [1]}
    view = sub.entitled(c)
    assert [x["asset"] for x in view["conflicts"]] == ["DXY"] and "secret crypto story" not in json.dumps(view)
    assert view["playbook"] is None and view["extra"] == {"release": {"indicator": "CPI"}}
    assert len(c["conflicts"]) == 2 and c["playbook"] and "merged" in c["extra"]                  # original untouched
    full = subs.Subscriber("k", "n", "pro", 1, None, None).entitled(c)
    assert full["playbook"] is None and len(full["conflicts"]) == 2


async def test_webhook_close_unregisters_the_listener_and_refuses_new_tasks(env):
    import card_service
    _, _, _ = hooked(env)
    service = card_service.CardService(lambda: _const(env.db), sc.CardConfig())
    d = make_dispatcher(env, Sender())
    service.add_listener(d.on_card_event)
    d.unregister = lambda: service.remove_listener(d.on_card_event)
    assert d.on_card_event in service.listeners
    await d.close()
    assert d.on_card_event not in service.listeners                                   # producers detached first
    await d.on_card_event(event(card("late")))                                         # a late event is ignored
    d._enqueue("anything", {"seq": 1, "type": "card", "ts_ms": T0, "card": card("late"), "delivery": "x"})
    assert d._tasks == {} and d.stats["queued"] == 0 and d._sender.calls == []
