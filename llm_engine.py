# llm_engine.py
"""
LLM engine for real-time headline analysis.
Sends breaking financial news to a pluggable LLM provider (local Ollama by default,
or any OpenAI-compatible endpoint, see llm_providers.py) and generates structured
trade signals. Degrades to a deterministic rules-based signal when the LLM is down.

Key design decisions:
- Uses structured JSON output with strict schema enforcement
- Two-tier priority: critical headlines get immediate analysis, others are batched
- Semaphore limits concurrent LLM calls to prevent GPU overload
- Strips <think>...</think> reasoning tags from DeepSeek R1 output
"""

import asyncio
import aiohttp
import json
import math
import re
import time
import hashlib
import logging
from typing import Optional, Dict
from dataclasses import dataclass, asdict, field

import trading_config as cfg
from llm_providers import LLMProvider, ProviderError, create_provider

logger = logging.getLogger("squawkbox.llm")


# ═══════════════════════════════════════════════════════════════
#  LLM Signal Data Model
# ═══════════════════════════════════════════════════════════════

@dataclass
class LLMSignal:
    """Structured output from the LLM analysis."""
    direction: str          # LONG, SHORT, NO_TRADE
    instrument: str         # BTC, NQ, ES, GOLD, OIL, etc.
    confidence: float       # 0.0 – 1.0
    urgency: str            # IMMEDIATE, WATCH, IGNORE
    magnitude: str          # SMALL, MEDIUM, LARGE
    reasoning: str          # Brief chain-of-thought
    headline_text: str      # Original headline
    headline_id: str        # Dedup ID
    source: str             # Where the headline came from
    category: str           # Filter category
    timestamp: str          # When analyzed
    signal_source: str = "llm"  # "llm" | "rules_fallback" | "recorded" (where the signal itself came from)
    # Fundamental card fields (signal_card.py). Empty when the model names no assets.
    assets: list = field(default_factory=list)   # [{"asset": "DXY", "direction": "UP"}, ...]
    thesis: str = ""                              # one line: why those assets move
    horizon: str = ""                             # immediate | intraday | swing
    invalidation: str = ""                        # what would make the call wrong

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def is_tradeable(self) -> bool:
        return (
            self.direction in ('LONG', 'SHORT')
            and self.confidence >= cfg.MIN_CONFIDENCE
            and self.urgency != 'IGNORE'
        )


# ═══════════════════════════════════════════════════════════════
#  System Prompt — The Brain
# ═══════════════════════════════════════════════════════════════

SYSTEM_PROMPT = """You are an elite NEWS SCALP TRADER at a top quantitative hedge fund.
You trade the INITIAL MARKET REACTION to breaking headlines — holding for 5 to 60 minutes MAX.

YOUR JOB: Determine if this headline will cause an IMMEDIATE, tradeable price move.
You ONLY trade genuinely surprising, market-moving news — NOT routine commentary or old news.

INSTRUMENTS YOU CAN TRADE:
- BTC (Bitcoin) — risk-on/off, crypto regulation, macro surprises
- ETH (Ethereum) — same as BTC, higher beta
- NQ (Nasdaq futures) — tech, Fed policy, AI/semiconductor news
- ES (S&P 500 futures) — broad market, macro data, major policy
- GOLD (Gold) — safe haven, geopolitics, USD weakness, rate surprises
- OIL (Crude Oil) — OPEC, supply disruption, geopolitical conflict
- SPY (S&P 500 ETF) — same as ES
- DXY (US Dollar Index) — Fed hawkish/dovish, rate differentials

SCALPING RULES:
1. We ONLY trade news that will create a 0.3%+ move in the NEXT 5-60 MINUTES
2. We trade the INITIAL REACTION — the first impulse move, not the long-term trend
3. SURPRISE FACTOR is everything — expected/priced-in news = NO_TRADE
4. If the headline is vague, old, opinion-based, or routine → NO_TRADE
5. Pick the SINGLE instrument with the HIGHEST expected immediate move
6. Be EXTREMELY SELECTIVE — most headlines should be NO_TRADE

WHAT ACTUALLY MOVES MARKETS (trade these):
- Surprise Fed rate decisions or emergency statements
- Unexpected tariff/trade war announcements
- Wars, military strikes, geopolitical escalations
- Major economic data MISSES (CPI, NFP, GDP far from consensus)
- Surprise presidential executive orders on markets/trade
- Emergency central bank interventions
- Major company earnings surprises (if relevant to an index)

WHAT DOES NOT (skip these):
- Routine speeches, scheduled data releases in-line with expectations
- General market commentary, analyst opinions
- News that's hours/days old, or already priced in
- Vague policy discussions without concrete action

CONFIDENCE CALIBRATION (be strict):
- 0.50-0.74: Possible move but uncertain → NO_TRADE (below our threshold)
- 0.75-0.84: Likely short-term move → small position scalp
- 0.85-0.92: High conviction immediate impact → medium position
- 0.93-1.00: Extreme (war, surprise rate cut, black swan) → full position

FUNDAMENTAL CARD (a second, independent output for discretionary traders who do not trade technicals):
- "assets": every asset the headline moves, with the direction of the PRICE (or YIELD for US2Y/US10Y).
  Allowed asset ids: ES, NQ, SPY, US2Y, US10Y, DXY, GOLD, OIL, BTC, ETH, a currency code for that currency
  against USD (EUR, GBP, JPY, CAD, AUD, NZD, CHF; UP = that currency stronger), SECTOR:<NAME> for a sector the
  headline names (BANKS, ENERGY, AIRLINES, SEMIS, TECH, HEALTHCARE, DEFENSE, HOMEBUILDERS) and TICKER:<SYM> only for a
  US ticker that appears in the headline. Direction is "UP" or "DOWN" (or "WATCH" if a company or sector is
  affected but the direction is unknown). Use [] when the headline is routine, old or already priced in.
- "thesis": one sentence on WHY (the mechanism: rates, supply, growth, risk appetite), not a restatement.
- "horizon": "immediate" (minutes), "intraday" (hours) or "swing" (days).
- "invalidation": one sentence on what would prove the call wrong (a denial or correction from an official
  source, a contradicting headline, a revision) and how fast.
Standard first-order reactions: hawkish central bank -> USD up, yields up, equities/gold/crypto down; hot
inflation or strong jobs -> same rates channel; supply shock -> oil up; escalation -> gold up, equities down,
10y yield down; tariffs -> equities down, USD up. These are rules of thumb: skip a leg when the regime makes it unclear.

You MUST respond with ONLY a valid JSON object, no other text:
{
    "direction": "LONG" | "SHORT" | "NO_TRADE",
    "instrument": "BTC" | "ETH" | "NQ" | "ES" | "GOLD" | "OIL" | "SPY" | "DXY",
    "confidence": 0.0 to 1.0,
    "urgency": "IMMEDIATE" | "WATCH" | "IGNORE",
    "magnitude": "SMALL" | "MEDIUM" | "LARGE",
    "reasoning": "One sentence: what moves, how much, and why — in next 5-60 minutes",
    "assets": [{"asset": "DXY", "direction": "UP"}, {"asset": "US10Y", "direction": "UP"}],
    "thesis": "One sentence: why these assets move",
    "horizon": "immediate" | "intraday" | "swing",
    "invalidation": "One sentence: what would make this call wrong"
}"""


# ═══════════════════════════════════════════════════════════════
#  LLM Engine
# ═══════════════════════════════════════════════════════════════

def build_user_prompt(
    headline_text: str,
    source: str,
    category: str,
    sentiment: str,
    confirmations: int = 1,
    confirming_sources: Optional[list] = None,
    reliability: Optional[float] = None,
    priority: Optional[int] = None,
) -> str:
    """User-side prompt: the headline plus every piece of evidence the pipeline has on it."""
    evidence = ""
    if confirmations > 1:
        names = f" ({', '.join(confirming_sources)})" if confirming_sources else ""
        evidence += f"Confirmed by {confirmations} independent sources{names}.\n"
    if reliability is not None:
        evidence += f"Source reliability score: {reliability:.2f} (0-1).\n"
    if priority is not None:
        evidence += f"Filter priority: {priority} (0-3).\n"
    return (
        f"BREAKING HEADLINE:\n"
        f"\"{headline_text}\"\n\n"
        f"Source: {source}\n"
        f"Category: {category}\n"
        f"Initial Sentiment: {sentiment}\n"
        f"{evidence}\n"
        f"Analyze this headline and respond with the JSON trade signal."
    )


def _normalise_confidence(value) -> Optional[float]:
    """Return a confidence in [0, 1], or None if it is unusable (NaN/inf, negative, > 100, not a number).
    Values in (1, 100] are read as percentages."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(conf) or conf < 0 or conf > 100:
        return None
    return conf / 100.0 if conf > 1 else conf


class LLMEngine:
    """
    Async engine that analyses headlines through a pluggable LLM provider
    (Ollama by default, or any OpenAI-compatible endpoint). When the LLM is
    unreachable it degrades to the deterministic rules-based signal
    (signal_source="rules_fallback") instead of going silent.
    """

    def __init__(self, provider: Optional[LLMProvider] = None):
        self.provider: LLMProvider = provider or create_provider()
        self._semaphore = asyncio.Semaphore(cfg.OLLAMA_MAX_CONCURRENT)
        self._session: Optional[aiohttp.ClientSession] = None
        self._cache: Dict[str, LLMSignal] = {}  # headline_hash → signal
        self._stats = {
            "total_calls": 0,
            "cache_hits": 0,
            "errors": 0,
            "fallbacks": 0,
            "avg_latency_ms": 0,
            "total_latency_ms": 0,
        }
        self._healthy = False
        self._last_probe = 0.0
        self._health_detail = ""

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=cfg.OLLAMA_TIMEOUT))
        return self._session

    async def start(self):
        """Initialize the HTTP session and probe the provider."""
        self._ensure_session()
        await self._health_check()

    async def stop(self):
        if self._session:
            await self._session.close()

    async def _health_check(self):
        """Probe the provider; remember the verdict and why."""
        self._last_probe = time.monotonic()
        result = await self.provider.health(self._ensure_session())
        self._healthy = result.ok
        self._health_detail = result.detail
        label = f"{self.provider.name} ({self.provider.model})"
        if result.ok:
            logger.info(f"✓ LLM connected - {label}: {result.detail}")
        else:
            logger.warning(f"⚠ LLM unavailable - {label}: {result.detail}")

    async def check_health(self) -> bool:
        """Re-probe the provider and return whether it is usable."""
        await self._health_check()
        return self._healthy

    @property
    def is_healthy(self) -> bool:
        return self._healthy

    @property
    def health_detail(self) -> str:
        return self._health_detail

    @property
    def stats(self) -> dict:
        return {**self._stats, "provider": self.provider.name, "model": self.provider.model}

    def _make_cache_key(self, text: str) -> str:
        """Generate a cache key from headline text."""
        normalized = re.sub(r'\s+', ' ', text.lower().strip())
        return hashlib.blake2b(normalized.encode(), digest_size=8).hexdigest()

    def _fallback(
        self, headline_text, headline_id, source, category, priority, impact, confirmations, reliability, why: str
    ) -> Optional[LLMSignal]:
        """Deterministic rules signal used while the LLM is unreachable."""
        if not cfg.LLM_FALLBACK_ENABLED:
            return None
        from rules_signal import rules_signal
        self._stats["fallbacks"] += 1
        sig = rules_signal(
            headline_text, headline_id=headline_id, source=source, category=category,
            priority=priority, impact=impact, confirmations=confirmations, reliability=reliability,
        )
        logger.info(f"↩ rules fallback ({why}): {sig.direction} {sig.instrument} conf={sig.confidence:.2f} "
                    f"| {headline_text[:60]}")
        return sig

    async def analyze_headline(
        self,
        headline_text: str,
        headline_id: str,
        source: str,
        category: str,
        sentiment: str,
        priority: int,
        confirmations: int = 1,
        confirming_sources: Optional[list] = None,
        reliability: Optional[float] = None,
        impact: Optional[int] = None,
    ) -> Optional[LLMSignal]:
        """
        Analyse a headline and return a structured signal.

        Returns an LLM signal when the provider answers, a rules-based signal
        (signal_source="rules_fallback") when the provider is unreachable or
        errors out, and None only when the provider answered with something
        unparseable or the fallback is disabled.
        """
        fb_args = (headline_text, headline_id, source, category, priority, impact, confirmations, reliability)

        if not self._healthy:
            # Don't hammer a dead endpoint: re-probe at most every LLM_REPROBE_SEC.
            if time.monotonic() - self._last_probe >= cfg.LLM_REPROBE_SEC:
                await self._health_check()
            if not self._healthy:
                return self._fallback(*fb_args, why="LLM unreachable")

        # Check cache
        cache_key = self._make_cache_key(headline_text)
        if cache_key in self._cache:
            self._stats["cache_hits"] += 1
            logger.debug(f"Cache hit for: {headline_text[:60]}")
            return self._cache[cache_key]

        # Acquire semaphore to limit concurrent calls
        async with self._semaphore:
            signal, reachable = await self._call_llm(
                headline_text, headline_id, source, category, sentiment, cache_key,
                confirmations=confirmations,
                confirming_sources=confirming_sources,
                reliability=reliability,
                priority=priority,
            )
        if signal is None and not reachable:
            self._healthy = False          # force a re-probe before the next real call
            return self._fallback(*fb_args, why="LLM call failed")
        return signal

    async def _call_llm(
        self,
        headline_text: str,
        headline_id: str,
        source: str,
        category: str,
        sentiment: str,
        cache_key: str,
        confirmations: int = 1,
        confirming_sources: Optional[list] = None,
        reliability: Optional[float] = None,
        priority: Optional[int] = None,
    ):
        """
        One provider round trip. Returns (signal_or_None, reachable). reachable=False means a
        transport/HTTP failure (fallback territory); reachable=True with None means the model
        answered but the answer could not be parsed.
        """
        user_prompt = build_user_prompt(
            headline_text, source, category, sentiment,
            confirmations=confirmations, confirming_sources=confirming_sources,
            reliability=reliability, priority=priority,
        )
        start_time = time.perf_counter()
        try:
            raw_content = await self.provider.complete(self._ensure_session(), SYSTEM_PROMPT, user_prompt)
        except (ProviderError, asyncio.TimeoutError) as e:
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.error(f"LLM call failed after {elapsed_ms:.0f}ms: {e or 'timeout'}")
            self._stats["errors"] += 1
            return None, False
        except Exception as e:
            logger.error(f"LLM call failed: {type(e).__name__}: {e}")
            self._stats["errors"] += 1
            return None, False

        elapsed_ms = (time.perf_counter() - start_time) * 1000
        self._stats["total_calls"] += 1
        self._stats["total_latency_ms"] += elapsed_ms
        self._stats["avg_latency_ms"] = self._stats["total_latency_ms"] / self._stats["total_calls"]

        signal = self._parse_response(raw_content, headline_text, headline_id, source, category)
        if signal:
            self._cache[cache_key] = signal
            # Keep cache bounded
            if len(self._cache) > 500:
                for k in list(self._cache.keys())[:100]:
                    del self._cache[k]
            logger.info(
                f"🧠 LLM [{elapsed_ms:.0f}ms] {signal.direction} {signal.instrument} "
                f"conf={signal.confidence:.2f} | {headline_text[:60]}"
            )
        else:
            logger.warning(f"LLM parse failed [{elapsed_ms:.0f}ms]: {raw_content[:200]}")
            self._stats["errors"] += 1
        return signal, True

    def _parse_response(
        self,
        raw_content: str,
        headline_text: str,
        headline_id: str,
        source: str,
        category: str
    ) -> Optional[LLMSignal]:
        """
        Parse the LLM response into a structured LLMSignal.
        Handles DeepSeek R1's <think>...</think> reasoning blocks.
        """
        # Strip DeepSeek R1 thinking tags
        content = re.sub(r'<think>.*?</think>', '', raw_content, flags=re.DOTALL).strip()

        # Extract JSON from the response (handle markdown code blocks)
        # We capture from the first { to the last } natively
        json_match = re.search(r'(\{.*\})', content, re.DOTALL)
        if not json_match:
            return None
        else:
            json_str = json_match.group(1)

        try:
            parsed = json.loads(json_str)
        except json.JSONDecodeError:
            # Try to fix common JSON issues
            json_str = json_str.replace("'", '"')
            try:
                parsed = json.loads(json_str)
            except json.JSONDecodeError:
                return None

        # Validate and normalize fields
        direction = str(parsed.get('direction', 'NO_TRADE')).upper()
        if direction not in ('LONG', 'SHORT', 'NO_TRADE'):
            direction = 'NO_TRADE'

        # Instrument must be an exact, configured symbol. No default-to-BTC, no fuzzy/substring matching
        # (an empty string is a substring of everything): anything else is a NO_TRADE.
        raw_instrument = parsed.get('instrument')
        instrument = raw_instrument.strip().upper() if isinstance(raw_instrument, str) else ''
        if instrument not in cfg.INSTRUMENT_CONFIG:
            logger.warning(f"LLM returned unknown instrument {raw_instrument!r}; treating as NO_TRADE")
            instrument = 'NONE'
            direction = 'NO_TRADE'

        confidence = _normalise_confidence(parsed.get('confidence', 0))
        if confidence is None:
            logger.warning(f"LLM returned invalid confidence {parsed.get('confidence')!r}; treating as NO_TRADE")
            confidence = 0.0
            direction = 'NO_TRADE'

        urgency = str(parsed.get('urgency', 'WATCH')).upper()
        if urgency not in ('IMMEDIATE', 'WATCH', 'IGNORE'):
            urgency = 'WATCH'

        magnitude = str(parsed.get('magnitude', 'SMALL')).upper()
        if magnitude not in ('SMALL', 'MEDIUM', 'LARGE'):
            magnitude = 'SMALL'

        reasoning = str(parsed.get('reasoning', 'No reasoning provided'))[:300]

        assets = []
        raw_assets = parsed.get('assets')
        if isinstance(raw_assets, list):
            for item in raw_assets[:8]:
                if isinstance(item, dict) and isinstance(item.get('asset'), str):
                    assets.append({'asset': item['asset'].strip()[:24],
                                   'direction': str(item.get('direction', '')).strip().upper()[:5]})
        horizon = str(parsed.get('horizon') or '').strip().lower()
        if horizon not in ('immediate', 'intraday', 'swing'):
            horizon = ''
        thesis = str(parsed.get('thesis') or '')[:420]
        invalidation = str(parsed.get('invalidation') or '')[:300]

        return LLMSignal(
            direction=direction,
            instrument=instrument,
            confidence=confidence,
            urgency=urgency,
            magnitude=magnitude,
            reasoning=reasoning,
            headline_text=headline_text,
            headline_id=headline_id,
            source=source,
            category=category,
            timestamp=__import__('datetime').datetime.now().isoformat(),
            assets=assets, thesis=thesis, horizon=horizon, invalidation=invalidation,
        )


# ═══════════════════════════════════════════════════════════════
#  Singleton
# ═══════════════════════════════════════════════════════════════

_engine_instance: Optional[LLMEngine] = None


async def get_llm_engine() -> LLMEngine:
    global _engine_instance
    if _engine_instance is None:
        _engine_instance = LLMEngine()
        await _engine_instance.start()
    return _engine_instance
