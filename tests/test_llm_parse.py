"""LLMEngine._parse_response: strict handling of confidence and instrument."""
import json

import pytest

from llm_engine import LLMEngine


def parse(**fields):
    body = {"direction": "LONG", "instrument": "BTC", "confidence": 0.8, "urgency": "IMMEDIATE",
            "magnitude": "LARGE", "reasoning": "x"}
    body.update(fields)
    raw = json.dumps(body, allow_nan=True)
    return LLMEngine(provider=object())._parse_response(raw, "headline", "id1", "src", "cat")


def test_normal_signal_parses():
    sig = parse()
    assert (sig.direction, sig.instrument, sig.confidence) == ("LONG", "BTC", 0.8)


def test_percent_confidence_is_scaled():
    sig = parse(confidence=85)
    assert sig.confidence == pytest.approx(0.85) and sig.direction == "LONG"


@pytest.mark.parametrize("conf", [float("nan"), float("inf"), float("-inf"), -0.2, 101, 1000, "abc", None, True])
def test_invalid_confidence_never_trades(conf):
    sig = parse(confidence=conf)
    assert sig is not None
    assert sig.direction == "NO_TRADE" and sig.confidence == 0.0 and not sig.is_tradeable


@pytest.mark.parametrize("inst", ["SILVER", "N/A", "", "   ", None, "BTCUSD-PERP", "B"])
def test_unknown_or_empty_instrument_is_no_trade(inst):
    sig = parse(instrument=inst)
    assert sig is not None
    assert sig.direction == "NO_TRADE" and not sig.is_tradeable
    assert sig.instrument != "BTC" or inst in ("BTC",)


def test_missing_instrument_is_no_trade_not_btc():
    raw = json.dumps({"direction": "LONG", "confidence": 0.9})
    sig = LLMEngine(provider=object())._parse_response(raw, "h", "i", "s", "c")
    assert sig.direction == "NO_TRADE"


def test_instrument_is_case_and_space_insensitive():
    assert parse(instrument=" gold ").instrument == "GOLD"
