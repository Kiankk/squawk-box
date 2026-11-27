# rules_signal.py
"""
Deterministic, rules-based signal generator.

Turns the keyword filters' output (category, signed sentiment score, impact score,
confirmations, source reliability) into an LLMSignal without any model call. It is:

  * the live fallback when the LLM is unreachable (signal_source="rules_fallback"),
  * the default signal generator of the backtest harness.

It is pure: same input -> same output, no clock, no network.
"""

import re
from datetime import datetime
from typing import Optional

import trading_config as cfg
from filters import analyze_headline_ex, sentiment_score
from llm_engine import LLMSignal

SIGNAL_SOURCE_RULES = "rules_fallback"

# category -> (instrument, invert). invert=True flips the sentiment sign (risk-off news is
# bearish for stocks but bullish for the safe-haven instrument).
CATEGORY_INSTRUMENT = {
    "FED_SPEAK": ("ES", False),
    "MACRO_DATA": ("ES", False),
    "TRUMP_POLICY": ("ES", False),
    "BANKING_CRISIS": ("ES", False),
    "GEO_RISK": ("GOLD", True),
    "CENTRAL_BANKS": ("ES", False),
    "COMMODITIES": ("OIL", False),
    "MARKET_FLOW": ("ES", False),
    "CRYPTO": ("BTC", False),
    "TECH_AI": ("NQ", False),
    "EARNINGS": ("SPY", False),
    "ELECTION": ("ES", False),
    "SEC_FILING": ("SPY", False),
    "BREAKING": ("ES", False),
}

# An explicit mention of an instrument overrides the category default (never inverted).
_INSTRUMENT_HINTS = [
    (re.compile(r"\b(?:bitcoin|btc)\b", re.I), "BTC"),
    (re.compile(r"\b(?:ethereum|ether|eth)\b", re.I), "ETH"),
    (re.compile(r"\b(?:gold|bullion)\b", re.I), "GOLD"),
    (re.compile(r"\b(?:crude|oil|opec|brent|wti)\b", re.I), "OIL"),
    (re.compile(r"\b(?:nasdaq|nq)\b", re.I), "NQ"),
    (re.compile(r"\b(?:dollar index|dxy)\b", re.I), "DXY"),
]

MIN_ABS_SENTIMENT = 0.75   # below this the tone is considered neutral -> NO_TRADE


def _instrument_for(text: str, category: str, score: float):
    for rx, inst in _INSTRUMENT_HINTS:
        if rx.search(text):
            return inst, score
    inst, invert = CATEGORY_INSTRUMENT.get(category, ("ES", False))
    return inst, (-score if invert else score)


def rules_confidence(score: float, impact: int, confirmations: int = 1,
                     reliability: Optional[float] = None, cap: Optional[float] = None) -> float:
    """0..1 confidence from tone strength, impact score, confirmations and source reliability."""
    conf = 0.40
    conf += 0.20 * min(1.0, abs(score) / 3.0)
    conf += 0.25 * max(0, min(100, impact)) / 100.0
    conf += 0.05 * (min(max(confirmations, 1), 3) - 1)
    if reliability is not None:
        conf += 0.05 * max(0.0, min(1.0, reliability))
    limit = cfg.RULES_FALLBACK_MAX_CONFIDENCE if cap is None else cap
    return round(max(0.0, min(conf, limit, 1.0)), 4)


def rules_signal(
    headline_text: str,
    headline_id: str = "",
    source: str = "",
    category: Optional[str] = None,
    priority: Optional[int] = None,
    impact: Optional[int] = None,
    confirmations: int = 1,
    reliability: Optional[float] = None,
    timestamp: Optional[str] = None,
    confidence_cap: Optional[float] = None,
) -> LLMSignal:
    """
    Build a signal from the keyword filters. category/priority/impact are taken from the
    caller when known (live pipeline) and recomputed from the text otherwise.
    """
    analysis = analyze_headline_ex(headline_text, source)
    category = category or analysis.category or "BREAKING"
    priority = analysis.priority if priority is None else priority
    impact = analysis.impact if impact is None else impact
    score = sentiment_score(headline_text)
    instrument, signed = _instrument_for(headline_text, category, score)
    ts = timestamp or datetime.now().isoformat()

    def make(direction: str, confidence: float, reasoning: str) -> LLMSignal:
        urgency = "IMMEDIATE" if impact >= 70 else "WATCH"
        magnitude = "LARGE" if impact >= 75 else "MEDIUM" if impact >= 50 else "SMALL"
        return LLMSignal(
            direction=direction, instrument=instrument, confidence=confidence, urgency=urgency,
            magnitude=magnitude, reasoning=f"[rules] {reasoning}"[:300], headline_text=headline_text,
            headline_id=headline_id, source=source, category=category, timestamp=ts,
            signal_source=SIGNAL_SOURCE_RULES,
        )

    if analysis.noisy or abs(score) < MIN_ABS_SENTIMENT:
        return make("NO_TRADE", 0.0, f"neutral or noisy tone (score {score:+.2f}, impact {impact})")
    if priority < 1:
        return make("NO_TRADE", 0.0, f"priority {priority} too low")

    direction = "LONG" if signed > 0 else "SHORT"
    conf = rules_confidence(score, impact, confirmations, reliability, confidence_cap)
    return make(direction, conf,
                f"{category} tone {score:+.2f}, impact {impact}, confirmations {confirmations} -> "
                f"{direction} {instrument}")
