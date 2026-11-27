import pytest

from filters import (
    analyze_headline, analyze_headline_ex, analyze_text, extract_tickers,
    is_noise, match_categories, score_sentiment, sentiment_score,
)


@pytest.mark.parametrize("text,expected", [
    ("Fed's Powell says rates will stay higher for longer", "FED_SPEAK"),
    ("Fed Governor Cook says inflation risks remain", "FED_SPEAK"),
    ("NY Fed's Williams signals patience on rate cuts", "FED_SPEAK"),
    ("Fed's Collins: inflation still too high", "FED_SPEAK"),
    ("US CPI rises 0.4% in October, core inflation 0.3%", "MACRO_DATA"),
    ("Nonfarm payrolls beat forecasts as unemployment rate holds", "MACRO_DATA"),
    ("Trump threatens 25% tariffs on Mexico and Canada", "TRUMP_POLICY"),
    ("White House says new tariffs on steel take effect Monday", "TRUMP_POLICY"),
    ("Oil jumps 4% after attack on tanker in Strait of Hormuz", "GEO_RISK"),
    ("Brent crude falls to $62 per barrel", "COMMODITIES"),
    ("Bitcoin ETF sees record inflows as SEC delays decision", "CRYPTO"),
    ("Crypto exchange hacked, $200 million stolen", "CRYPTO"),
    ("Bank of Japan intervenes to support yen", "CENTRAL_BANKS"),
    ("US tightens chip export controls on China", "TECH_AI"),
    ("Regional bank run fears grow as FDIC seizes lender", "BANKING_CRISIS"),
    ("Snap election called as coalition collapses", "ELECTION"),
    ("Dow futures rally 600 points as benchmark heads for best week", "MARKET_FLOW"),
    ("Company files 8-K disclosing material weakness", "SEC_FILING"),
])
def test_categories(text, expected):
    assert analyze_headline_ex(text).category == expected


@pytest.mark.parametrize("text", [
    "Cook County sheriff announces new patrol program",
    "Williams Companies reports quarterly pipeline results",
    "Collins Aerospace wins new contract",
    "My 10 year old son loves baseball",
    "Heart rate hike during exercise linked to fitness",
    "Hydropower generation in the Southwest fell to record lows this summer",
    "Trump attends charity gala, wears blue tie, signs a deal with chef for dinner menu in Florida",
])
def test_false_positives_rejected(text):
    assert analyze_headline_ex(text).category is None


def test_multiple_categories_collected_with_priority_order():
    res = analyze_headline_ex("Oil jumps 4% after attack on tanker in Strait of Hormuz")
    assert "GEO_RISK" in res.categories and "COMMODITIES" in res.categories
    assert res.category == res.categories[0]


@pytest.mark.parametrize("text", [
    "5 stocks to buy before the year ends",
    "How to invest your first $1,000",
    "Opinion: Why the Fed should cut rates now",
    "Top 10 dividend stocks for 2027",
    "Should you buy Nvidia now?",
])
def test_noise_filtered(text):
    assert is_noise(text)
    assert analyze_headline(text) == (None, 'NEUTRAL', 0)


def test_noise_not_applied_to_curated_finjuice():
    cat, _, prio = analyze_headline("How to trade the open, says desk", source='FIN_JUICE')
    assert cat == 'BREAKING' and prio == 2


@pytest.mark.parametrize("text,expected", [
    ("No ceasefire reached in talks", "BEARISH"),
    ("Israel and Hamas agree to ceasefire", "BULLISH"),
    ("Fed cuts rates, stocks rally", "BULLISH"),
    ("Fed fails to cut rates", "BEARISH"),
    ("Rate cut hopes fade as inflation heats up", "BEARISH"),
    ("Tariffs lifted on Chinese goods, stocks surge", "BULLISH"),
    ("Trump imposes new tariffs on EU", "BEARISH"),
    ("Inflation cools more than expected, CPI below forecasts", "BULLISH"),
    ("Hotter-than-expected CPI sends yields higher", "BEARISH"),
    ("US and China fail to reach trade deal", "BEARISH"),
    ("Trade deal collapses", "BEARISH"),
    ("Committee meets on Tuesday", "NEUTRAL"),
])
def test_sentiment(text, expected):
    assert score_sentiment(text) == expected


def test_sentiment_score_sign():
    assert sentiment_score("stocks surge") > 0
    assert sentiment_score("stocks plunge") < 0
    assert sentiment_score("") == 0.0


def test_analyze_headline_backward_compatible_tuple():
    cat, sent, prio = analyze_headline("Fed's Powell speaks", "WEB/RSS")
    assert (cat, prio) == ("FED_SPEAK", 3) and sent in ("BULLISH", "BEARISH", "NEUTRAL")
    assert analyze_headline("random unrelated news", "WEB/RSS") == (None, 'NEUTRAL', 0)
    assert analyze_headline("random unrelated news", "FIN_JUICE")[0] == 'BREAKING'
    assert analyze_headline("") == (None, 'NEUTRAL', 0)


def test_impact_score_bounds_and_ordering():
    big = analyze_headline_ex("BREAKING: Fed cuts rates by 50 bps in surprise emergency move")
    small = analyze_headline_ex("Company files 8-K")
    assert 0 <= small.impact <= 100 and 0 <= big.impact <= 100
    assert big.impact > small.impact
    assert analyze_headline_ex("nothing here").impact < 20


def test_analyze_text_and_helpers():
    assert analyze_text("Powell speaks today") == "FED_SPEAK"
    assert analyze_text("nothing") is None
    assert match_categories("") == []
    assert extract_tickers("Buy $NVDA and $TSLA now") == ["NVDA", "TSLA"]


# ═══ commodity / crypto price moves are not "inflation" ════════════

import pytest as _pytest

from rules_signal import rules_signal as _rules_signal


@_pytest.mark.parametrize("headline,inst,direction", [
    ("Oil prices surge", "OIL", "LONG"),
    ("Gold prices surge", "GOLD", "LONG"),
    ("Bitcoin price surges as ETF inflows grow", "BTC", "LONG"),
    ("Oil prices plunge", "OIL", "SHORT"),
    ("Gold prices fall", "GOLD", "SHORT"),
    ("Crude prices jump 5% as OPEC cuts output", "OIL", "LONG"),
])
def test_price_moves_follow_the_instrument_not_the_inflation_lexicon(headline, inst, direction):
    sig = _rules_signal(headline)
    assert (sig.instrument, sig.direction) == (inst, direction)


def test_inflation_surge_is_still_bearish():
    from filters import sentiment_score
    assert sentiment_score("Inflation surges to 4%") < 0
    assert sentiment_score("Consumer prices accelerate in May") < 0
    assert sentiment_score("Inflation cools more than expected") > 0
