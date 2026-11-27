"""LLM providers, engine fallback and rules-based signals. No network: sessions and providers are fakes."""
import json

import pytest

import trading_config as cfg
from llm_engine import LLMEngine, LLMSignal, build_user_prompt
from llm_providers import (
    LLMProvider, OllamaProvider, OpenAICompatibleProvider, ProviderError, ProviderHealth, create_provider,
)
from rules_signal import rules_confidence, rules_signal


# --- fake aiohttp session -------------------------------------------------

class FakeResp:
    def __init__(self, status=200, body=None, text=""):
        self.status, self._body, self._text = status, body, text

    async def json(self):
        return self._body

    async def text(self):
        return self._text or json.dumps(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    """Records requests and replays queued responses (or raises queued exceptions)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self, method, url, kw):
        self.calls.append((method, url, kw))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kw):
        return self._next("GET", url, kw)

    def post(self, url, **kw):
        return self._next("POST", url, kw)


LLM_JSON = json.dumps({"direction": "LONG", "instrument": "BTC", "confidence": 0.9,
                       "urgency": "IMMEDIATE", "magnitude": "LARGE", "reasoning": "etf approved"})


# --- provider selection --------------------------------------------------

def test_default_provider_is_ollama(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    p = create_provider()
    assert isinstance(p, OllamaProvider) and p.base_url == cfg.OLLAMA_BASE_URL.rstrip("/")


def test_openai_compatible_provider_from_env(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "https://llm.example/v1/")
    monkeypatch.setattr(cfg, "LLM_API_KEY", "k")
    monkeypatch.setattr(cfg, "LLM_MODEL", "m1")
    p = create_provider()
    assert isinstance(p, OpenAICompatibleProvider)
    assert (p.base_url, p.model, p.api_key) == ("https://llm.example/v1", "m1", "k")


def test_unknown_provider_falls_back_to_ollama(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "wat")
    assert isinstance(create_provider(), OllamaProvider)


# --- OpenAI-compatible wire format ---------------------------------------

async def test_openai_complete_request_and_response():
    p = OpenAICompatibleProvider("https://x/v1", "m1", "sekret")
    sess = FakeSession(FakeResp(200, {"choices": [{"message": {"content": "hello"}}]}))
    assert await p.complete(sess, "SYS", "USR") == "hello"
    method, url, kw = sess.calls[0]
    assert (method, url) == ("POST", "https://x/v1/chat/completions")
    assert kw["headers"]["Authorization"] == "Bearer sekret"
    assert kw["json"]["model"] == "m1" and kw["json"]["temperature"] == 0.0
    assert kw["json"]["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USR"}]


async def test_openai_no_auth_header_without_key():
    p = OpenAICompatibleProvider("http://localhost:1234/v1", "m", "")
    sess = FakeSession(FakeResp(200, {"choices": [{"message": {"content": "x"}}]}))
    await p.complete(sess, "s", "u")
    assert "Authorization" not in sess.calls[0][2]["headers"]


@pytest.mark.parametrize("resp", [FakeResp(500, text="boom"), FakeResp(200, {"oops": 1}), OSError("refused")])
async def test_openai_errors_raise_provider_error(resp):
    p = OpenAICompatibleProvider("https://x/v1", "m")
    with pytest.raises(ProviderError):
        await p.complete(FakeSession(resp), "s", "u")


async def test_openai_health_variants():
    p = OpenAICompatibleProvider("https://x/v1", "m1", "k")
    ok = await p.health(FakeSession(FakeResp(200, {"data": [{"id": "m1"}]})))
    assert ok.ok and "ready" in ok.detail
    unlisted = await p.health(FakeSession(FakeResp(200, {"data": [{"id": "other"}]})))
    assert unlisted.ok and "not listed" in unlisted.detail
    assert "LLM_API_KEY" in (await p.health(FakeSession(FakeResp(401, {})))).detail
    assert not (await p.health(FakeSession(OSError("down")))).ok
    assert not (await OpenAICompatibleProvider("", "m").health(FakeSession())).ok


async def test_ollama_health_and_complete():
    p = OllamaProvider("http://o:11434", "deepseek-r1:14b")
    assert (await p.health(FakeSession(FakeResp(200, {"models": [{"name": "deepseek-r1:14b"}]})))).ok
    missing = await p.health(FakeSession(FakeResp(200, {"models": [{"name": "llama3:8b"}]})))
    assert not missing.ok and "ollama pull deepseek-r1:14b" in missing.detail
    sess = FakeSession(FakeResp(200, {"message": {"content": "hi"}}))
    assert await p.complete(sess, "s", "u") == "hi"
    assert sess.calls[0][1] == "http://o:11434/api/chat" and sess.calls[0][2]["json"]["stream"] is False
    with pytest.raises(ProviderError):
        await p.complete(FakeSession(FakeResp(503, text="busy")), "s", "u")


# --- engine with a fake provider -----------------------------------------

class FakeProvider(LLMProvider):
    name = "fake"

    def __init__(self, reply=LLM_JSON, healthy=True, fail=False):
        super().__init__("http://fake", "fake-model")
        self.reply, self.healthy, self.fail = reply, healthy, fail
        self.prompts, self.health_calls = [], 0

    async def health(self, session):
        self.health_calls += 1
        return ProviderHealth(self.healthy, "ok" if self.healthy else "fake is down")

    async def complete(self, session, system, user):
        self.prompts.append(user)
        if self.fail:
            raise ProviderError("connection refused")
        return self.reply


def args(text="Fed announces emergency rate cut, stocks surge", **kw):
    base = dict(headline_text=text, headline_id="h1", source="WEB/RSS", category="FED_SPEAK",
                sentiment="BULLISH", priority=3)
    base.update(kw)
    return base


async def make_engine(provider):
    eng = LLMEngine(provider)
    await eng.start()
    return eng


async def test_engine_uses_provider_and_marks_llm_source():
    prov = FakeProvider()
    eng = await make_engine(prov)
    sig = await eng.analyze_headline(**args())
    assert sig.signal_source == "llm" and sig.direction == "LONG" and sig.instrument == "BTC"
    assert eng.stats["provider"] == "fake" and eng.stats["model"] == "fake-model"
    await eng.analyze_headline(**args())            # second call is a cache hit
    assert len(prov.prompts) == 1 and eng.stats["cache_hits"] == 1
    await eng.stop()


async def test_prompt_includes_confirmations_and_reliability():
    prov = FakeProvider()
    eng = await make_engine(prov)
    await eng.analyze_headline(**args(confirmations=3, confirming_sources=["fed_press", "reuters_biz"],
                                      reliability=0.93, priority=3))
    prompt = prov.prompts[0]
    assert "Confirmed by 3 independent sources (fed_press, reuters_biz)" in prompt
    assert "Source reliability score: 0.93" in prompt
    assert "Filter priority: 3" in prompt
    assert "Initial Sentiment: BULLISH" in prompt
    await eng.stop()


def test_prompt_omits_evidence_for_single_unrated_source():
    p = build_user_prompt("h", "WEB/RSS", "FED_SPEAK", "NEUTRAL")
    assert "Confirmed by" not in p and "reliability" not in p


async def test_unreachable_llm_degrades_to_rules_fallback():
    eng = await make_engine(FakeProvider(healthy=False))
    assert not eng.is_healthy
    sig = await eng.analyze_headline(**args())
    assert sig is not None
    assert sig.signal_source == "rules_fallback"
    assert sig.confidence < cfg.MIN_CONFIDENCE
    assert not sig.is_tradeable
    assert eng.stats["fallbacks"] == 1
    await eng.stop()


async def test_call_failure_falls_back_and_forces_reprobe():
    prov = FakeProvider(fail=True)
    eng = await make_engine(prov)
    sig = await eng.analyze_headline(**args())
    assert sig.signal_source == "rules_fallback"
    assert not eng.is_healthy and eng.stats["errors"] == 1
    await eng.stop()


async def test_fallback_not_cached_so_llm_takes_over_after_recovery(monkeypatch):
    prov = FakeProvider(healthy=False)
    eng = await make_engine(prov)
    assert (await eng.analyze_headline(**args())).signal_source == "rules_fallback"
    prov.healthy = True
    monkeypatch.setattr(cfg, "LLM_REPROBE_SEC", 0)
    assert (await eng.analyze_headline(**args())).signal_source == "llm"
    await eng.stop()


async def test_reprobe_is_throttled_while_down(monkeypatch):
    prov = FakeProvider(healthy=False)
    eng = await make_engine(prov)
    monkeypatch.setattr(cfg, "LLM_REPROBE_SEC", 3600)
    for _ in range(3):
        await eng.analyze_headline(**args())
    assert prov.health_calls == 1                     # only the startup probe


async def test_fallback_can_be_disabled(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_FALLBACK_ENABLED", False)
    eng = await make_engine(FakeProvider(healthy=False))
    assert await eng.analyze_headline(**args()) is None
    await eng.stop()


async def test_unparseable_answer_returns_none_not_fallback():
    eng = await make_engine(FakeProvider(reply="I cannot comply"))
    assert await eng.analyze_headline(**args()) is None
    assert eng.is_healthy and eng.stats["errors"] == 1
    await eng.stop()


# --- rules signal ---------------------------------------------------------

def test_rules_signal_is_deterministic_and_flagged():
    a = rules_signal("Fed announces emergency rate cut, stocks surge", "h", "WEB/RSS", timestamp="t")
    b = rules_signal("Fed announces emergency rate cut, stocks surge", "h", "WEB/RSS", timestamp="t")
    assert a == b
    assert a.signal_source == "rules_fallback" and a.reasoning.startswith("[rules]")
    assert a.direction in ("LONG", "SHORT") and a.instrument in cfg.INSTRUMENT_CONFIG


def test_rules_confidence_capped_below_trading_threshold_by_default():
    assert rules_confidence(10.0, 100, confirmations=5, reliability=1.0) <= cfg.RULES_FALLBACK_MAX_CONFIDENCE
    assert cfg.RULES_FALLBACK_MAX_CONFIDENCE < cfg.MIN_CONFIDENCE
    s = rules_signal("Fed announces emergency rate cut, stocks surge", confirmations=3, reliability=0.95)
    assert not s.is_tradeable


def test_rules_cap_is_configurable_and_can_trade(monkeypatch):
    monkeypatch.setattr(cfg, "RULES_FALLBACK_MAX_CONFIDENCE", 0.99)
    s = rules_signal("BREAKING: Fed announces unexpected emergency rate cut, stocks surge 5%",
                     confirmations=3, reliability=0.95)
    assert s.direction == "LONG" and s.confidence >= cfg.MIN_CONFIDENCE and s.is_tradeable


def test_rules_neutral_or_noise_is_no_trade():
    assert rules_signal("Weather is nice today").direction == "NO_TRADE"
    assert rules_signal("Weather is nice today").confidence == 0.0


def test_rules_instrument_hint_and_geo_inversion():
    assert rules_signal("Bitcoin surges as ETF approved").instrument == "BTC"
    geo = rules_signal("War escalates: missile strike hits oil facility", category="GEO_RISK")
    assert geo.instrument == "OIL"                                   # explicit mention beats the category default
    geo2 = rules_signal("Troops invade, war escalates, markets plunge", category="GEO_RISK")
    assert geo2.instrument == "GOLD" and geo2.direction == "LONG"    # risk-off -> safe haven up


def test_llmsignal_default_source_is_llm():
    s = LLMSignal("LONG", "BTC", 0.9, "IMMEDIATE", "SMALL", "r", "h", "i", "s", "c", "t")
    assert s.signal_source == "llm"


async def test_signal_source_persisted_and_old_db_migrated(tmp_path):
    import aiosqlite
    from database import TradingDatabase
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as raw:               # a pre-upgrade schema without signal_source
        await raw.execute("CREATE TABLE signals (id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, headline_id TEXT, "
                          "headline_text TEXT, source TEXT, category TEXT, direction TEXT NOT NULL, "
                          "instrument TEXT NOT NULL, confidence REAL NOT NULL, urgency TEXT, magnitude TEXT, "
                          "reasoning TEXT, was_traded INTEGER DEFAULT 0, created_at TEXT DEFAULT (datetime('now')))")
        await raw.commit()
    db = TradingDatabase(path)
    await db.connect()
    base = {"timestamp": "t", "direction": "LONG", "instrument": "BTC", "confidence": 0.5}
    await db.insert_signal({**base, "id": "a", "signal_source": "rules_fallback"})
    await db.insert_signal({**base, "id": "b"})
    rows = {r["id"]: r["signal_source"] for r in await db.get_recent_signals(10)}
    assert rows == {"a": "rules_fallback", "b": "llm"}
    await db.close()
