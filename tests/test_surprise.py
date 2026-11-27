"""
Surprise engine tests.

Headline strings come in three groups, labelled where they are used:
  * REAL    - copied from live feeds (bls.gov RSS, investinglive RSS) on 2026-11-27;
  * SHAPE   - constructed in the common "ACTUAL vs FORECAST exp" shapes squawk feeds use (the
              FinancialJuice feed refused our requests, so its exact wording could not be sampled);
  * EDGE    - adversarial inputs written to probe the parser.
"""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import econ_calendar as ec
import ingestion
import latency
import notifier as notifier_mod
import server
import surprise as sp
from database import TradingDatabase
from ingestion import Headline
from notifier import Notifier, NotifierConfig, format_message

IND = {i.key: i for i in sp.INDICATORS}


def one(text, calendar=None, now=None):
    rels = sp.analyze(text, calendar, now)
    assert len(rels) == 1, f"{text!r} -> {[r.line for r in rels]}"
    return rels[0]


def none(text, calendar=None):
    assert sp.analyze(text, calendar) == [], text


class FakeCal:
    def __init__(self, forecast="", previous=""):
        self.forecast, self.previous, self.calls = forecast, previous, []

    def find_event(self, key, country, period, now=None):
        self.calls.append((key, country, period))
        return SimpleNamespace(forecast=self.forecast, previous=self.previous) if self.forecast else None


# --- quantity parsing ---------------------------------------------------

@pytest.mark.parametrize("ind,text,value,kind", [
    ("CPI", "3.4%", 3.4, "pct"),
    ("CPI", "3.4", 3.4, "pct"),
    ("CPI", "-0.2%", -0.2, "pct"),
    ("CPI", "−0.2%", -0.2, "pct"),                  # unicode minus
    ("CPI", "(0.3%)", -0.3, "pct"),                      # accounting negative
    ("CPI", "+0.3%", 0.3, "pct"),
    ("CPI", ".3%", 0.3, "pct"),
    ("NFP", "225K", 225, "K"),
    ("NFP", "-33K", -33, "K"),
    ("NFP", "1.2M", 1200, "K"),
    ("NFP", "1,234K", 1234, "K"),
    ("NFP", "225,000", 225, "K"),                        # raw count -> thousands
    ("NFP", "-92,000", -92, "K"),
    ("NFP", "150", 150, "K"),                            # already in thousands
    ("NFP", "+0.25 million", 250, "K"),
    ("CRUDE", "-2.3M", -2.3, "M"),
    ("CRUDE", "4.2M", 4.2, "M"),
    ("CRUDE", "-4,200K", -4.2, "M"),
    ("CRUDE", "-4,200,000", -4.2, "M"),                  # barrels
    ("CRUDE", "-4200", -4.2, "M"),                       # thousand barrels
    ("ISM_MFG", "48.7", 48.7, "pts"),
    ("RATE", "4.25%", 4.25, "level"),
    ("RATE", "-25bp", -25, "bps"),
    ("RATE", "+50 bps", 50, "bps"),
    ("RATE", "0bp", 0, "bps"),
])
def test_parse_quantity_valid(ind, text, value, kind):
    q = sp.parse_quantity(IND[ind], text)
    assert q is not None and q.value == pytest.approx(value) and q.kind == kind


@pytest.mark.parametrize("ind,text", [
    ("CPI", ""), ("CPI", "n/a"), ("CPI", "abc%"), ("CPI", "340%"),        # implausible for a CPI print
    ("CPI", "3.4K"), ("CPI", "3.4bp"), ("CPI", "2025"),                    # wrong unit / a year
    ("NFP", "3.4%"), ("NFP", "5B"), ("NFP", "2000K"),
    ("UNEMPLOYMENT", "44%"), ("CRUDE", "99M"), ("ISM_MFG", "48.7%"), ("CLAIMS", "1,900K"),
    ("RATE", "25bp"),                      # unsigned: cut or hike? refuse
    ("RATE", "4.25"),                      # a rate level needs its percent sign
])
def test_parse_quantity_rejects(ind, text):
    assert sp.parse_quantity(IND[ind], text) is None


def test_parse_quantity_ranges_use_the_midpoint():
    q = sp.parse_quantity(IND["CPI"], "3.1%-3.3%")
    assert (q.value, q.low, q.high) == (pytest.approx(3.2), 3.1, 3.3)
    assert sp.parse_quantity(IND["CPI"], "3.1-3.3%").value == pytest.approx(3.2)
    assert sp.parse_quantity(IND["CPI"], "3.1% to 3.3%").value == pytest.approx(3.2)
    assert sp.parse_quantity(IND["CPI"], "-0.2% to 0.2%").value == pytest.approx(0.0)
    assert sp.parse_quantity(IND["NFP"], "100K-150K").value == pytest.approx(125)
    assert sp.parse_quantity(IND["CPI"], "3.3%-3.1%") is None             # reversed range
    assert sp.parse_quantity(IND["CPI"], "3.1%-3.3%", allow_range=False) is None


# --- indicator / country / period detection ----------------------------------

@pytest.mark.parametrize("text,key", [
    ("US core CPI", "CORE_CPI"), ("US CPI ex food and energy", "CORE_CPI"), ("consumer prices", "CPI"),
    ("US CPI", "CPI"), ("Core PCE price index", "CORE_PCE"), ("PCE deflator", "PCE"),
    ("US PPI", "PPI"), ("core PPI", "CORE_PPI"), ("Nonfarm Payrolls", "NFP"), ("Unemployment Rate", "UNEMPLOYMENT"),
    ("Initial Jobless Claims", "CLAIMS"), ("Continuing jobless claims", "CONT_CLAIMS"), ("GDP", "GDP"),
    ("Retail Sales", "RETAIL"), ("Core Retail Sales", "CORE_RETAIL"), ("ISM Manufacturing PMI", "ISM_MFG"),
    ("ISM Services PMI", "ISM_SERVICES"), ("Crude Oil Inventories", "CRUDE"), ("Federal Funds Rate", "RATE"),
    ("Main Refinancing Rate", "RATE"), ("Official Bank Rate", "RATE"),
])
def test_indicator_detection(text, key):
    assert sp.detect_indicator(text).key == key


def test_calendar_titles_classify_with_period():
    assert (sp.classify_title("Core CPI m/m")[0].key, sp.classify_title("Core CPI m/m")[1]) == ("CORE_CPI", "m/m")
    assert sp.classify_title("CPI y/y")[1] == "y/y" and sp.classify_title("Prelim GDP q/q")[1] == "q/q"
    assert sp.classify_title("Non-Farm Employment Change")[1] is None
    assert sp.classify_title("ADP Non-Farm Employment Change") is None
    assert sp.classify_title("Trade Balance") is None


# --- the math and the polarity table -------------------------------------------

@pytest.mark.parametrize("key,actual,forecast,bias", [
    # inflation: hot = hawkish
    ("CPI", 3.4, 3.1, "HAWKISH"), ("CPI", 2.8, 3.1, "DOVISH"),
    ("CORE_CPI", 0.5, 0.3, "HAWKISH"), ("PPI", 0.6, 0.2, "HAWKISH"), ("CORE_PCE", 0.1, 0.3, "DOVISH"),
    # labour: strong payrolls hawkish, high unemployment dovish, high claims dovish
    ("NFP", 250, 100, "HAWKISH"), ("NFP", -20, 100, "DOVISH"),
    ("UNEMPLOYMENT", 4.6, 4.3, "DOVISH"), ("UNEMPLOYMENT", 4.0, 4.3, "HAWKISH"),
    ("CLAIMS", 260, 225, "DOVISH"), ("CLAIMS", 200, 225, "HAWKISH"), ("CONT_CLAIMS", 2100, 1900, "DOVISH"),
    # growth
    ("GDP", 3.5, 2.5, "HAWKISH"), ("RETAIL", -0.5, 0.3, "DOVISH"), ("ISM_MFG", 52.0, 49.0, "HAWKISH"),
    # energy: a build is bearish for oil
    ("CRUDE", 5.0, -1.0, "BEARISH_OIL"), ("CRUDE", -6.0, -1.0, "BULLISH_OIL"),
])
def test_polarity_table(key, actual, forecast, bias):
    r = sp.compute_release(IND[key], "USD", None, actual, forecast)
    assert r.bias == bias and r.magnitude in ("MEDIUM", "LARGE", "SMALL") and r.actionable


def test_math_and_buckets_for_a_cpi_print():
    r = sp.compute_release(IND["CPI"], "USD", "y/y", 3.4, 3.1, 3.2)
    assert r.surprise == pytest.approx(0.3) and r.relative == pytest.approx(0.0968, abs=1e-4)
    assert r.z == pytest.approx(3.0) and r.magnitude == "LARGE" and r.tag == "HOT" and r.bias == "HAWKISH"
    assert r.line == "CPI y/y 3.4% vs 3.1% exp (prev 3.2%): HOT +0.3pp -> hawkish"
    assert sp.compute_release(IND["CPI"], "USD", "y/y", 3.2, 3.1).magnitude == "SMALL"        # z 1.0
    assert sp.compute_release(IND["CPI"], "USD", "y/y", 3.3, 3.1).magnitude == "MEDIUM"       # z 2.0
    inline = sp.compute_release(IND["CPI"], "USD", "y/y", 3.1, 3.1)
    assert inline.magnitude == "NONE" and inline.bias == "NEUTRAL" and not inline.actionable and inline.impact == []
    assert inline.tag == "IN LINE"
    assert sp.compute_release(IND["CPI"], "USD", None, 0.2, 0.0).relative is None             # zero forecast: no ratio
    assert sp.compute_release(IND["NFP"], "USD", None, 12, 113).line.startswith("Nonfarm payrolls 12K vs 113K exp")


def test_float_noise_does_not_create_a_surprise():
    r = sp.compute_release(IND["CPI"], "USD", None, 0.1 + 0.2, 0.3)       # 0.30000000000000004 vs 0.3
    assert r.surprise == 0 and r.magnitude == "NONE"


def test_rate_decision_in_bps_and_level_vs_change_mismatch():
    cut = sp.compute_release(IND["RATE"], "GBP", None, 4.00, 4.25, actual_kind="level", forecast_kind="level")
    assert cut.surprise == pytest.approx(-25) and cut.bias == "DOVISH" and cut.magnitude == "MEDIUM"
    assert cut.line == "GBP Policy rate 4.00% vs 4.25% exp: LOWER -25bps -> dovish"
    assert sp.compute_release(IND["RATE"], "GBP", None, 4.0, -25, actual_kind="level", forecast_kind="bps") is None


# --- impact maps ------------------------------------------------------------------

def legs(rel):
    return {i["instrument"]: i["direction"] for i in rel.impact}


def test_hot_cpi_impact_map_matches_the_stated_convention():
    hot = sp.compute_release(IND["CPI"], "USD", "y/y", 3.4, 3.1)
    assert legs(hot) == {"USD/DXY": "UP", "US 2y yield": "UP", "US 10y yield": "UP", "ES": "DOWN", "NQ": "DOWN",
                         "GOLD": "DOWN", "BTC": "DOWN"}
    cool = sp.compute_release(IND["CPI"], "USD", "y/y", 2.8, 3.1)
    assert legs(cool) == {k: ("DOWN" if v == "UP" else "UP") for k, v in legs(hot).items()}
    assert {i["conviction"] for i in hot.impact if i["instrument"] in ("USD/DXY", "US 2y yield")} == {"core"}
    assert next(i for i in hot.impact if i["instrument"] == "ES")["conviction"] == "regime-dependent"


def test_high_unemployment_is_the_opposite_of_hot_cpi():
    r = sp.compute_release(IND["UNEMPLOYMENT"], "USD", None, 4.6, 4.3)
    assert r.bias == "DOVISH" and legs(r)["USD/DXY"] == "DOWN" and legs(r)["ES"] == "UP" and legs(r)["BTC"] == "UP"


def test_growth_data_makes_no_equity_or_btc_call():
    r = sp.compute_release(IND["NFP"], "USD", None, 250, 100)
    assert set(legs(r)) == {"USD/DXY", "US 2y yield", "US 10y yield", "GOLD"}


def test_non_usd_release_maps_to_that_currency_not_to_us_assets():
    r = sp.compute_release(IND["CPI"], "EUR", "y/y", 2.4, 2.1)
    assert legs(r) == {"EUR vs USD": "UP", "EUR 2y yield": "UP", "EUR 10y yield": "UP"}


def test_crude_maps_to_oil_only_and_only_for_us_data():
    assert legs(sp.compute_release(IND["CRUDE"], "USD", None, 5.0, -1.0)) == {"OIL": "DOWN"}
    assert sp.compute_release(IND["CRUDE"], "CAD", None, 5.0, -1.0).impact == []


# --- headlines: REAL (bls.gov) ----------------------------------------------------------

def test_real_bls_cpi_headline_uses_the_calendar_forecast():
    cal = FakeCal(forecast="0.3%", previous="0.6%")
    r = one("CPI for all items increases 0.4% in October; shelter rises", cal)
    assert (r.indicator, r.country, r.period, r.forecast_source) == ("CPI", "USD", "m/m", "calendar")
    assert r.actual == 0.4 and r.forecast == 0.3 and r.previous == 0.6 and r.bias == "HAWKISH"
    assert cal.calls == [("CPI", "USD", "m/m")]
    assert r.line == "CPI m/m 0.4% vs 0.3% exp (prev 0.6%): HOT +0.1pp -> hawkish [forecast from calendar]"


def test_real_bls_cpi_falls_and_core_variants():
    r = one("CPI for all items falls 0.4% in June; gasoline down", FakeCal("0.1%"))
    assert r.actual == -0.4 and r.bias == "DOVISH"
    r = one("CPI for all items less food and energy rises 0.3% in October", FakeCal("0.3%"))
    assert r.indicator == "CORE_CPI" and r.magnitude == "NONE"
    assert one("CPI for all items unchanged in October", FakeCal("0.1%")).actual == 0.0


def test_real_bls_cpi_without_calendar_forecast_gives_no_signal():
    none("CPI for all items increases 0.4% in October; shelter rises")                  # no calendar at all
    none("CPI for all items increases 0.4% in October; shelter rises", FakeCal(""))     # calendar has no forecast


def test_real_bls_employment_headlines_yield_nfp_and_unemployment():
    class Cal:
        def find_event(self, key, country, period, now=None):
            return {"NFP": SimpleNamespace(forecast="110K", previous="119K"),
                    "UNEMPLOYMENT": SimpleNamespace(forecast="4.2%", previous="4.1%")}.get(key)

    rels = sp.analyze("Payroll employment rises by 165,000 in October; unemployment rate changes little at 4.1%", Cal())
    by = {r.indicator: r for r in rels}
    assert by["NFP"].actual == 165 and by["NFP"].forecast == 110 and by["NFP"].bias == "HAWKISH"
    assert by["UNEMPLOYMENT"].actual == 4.1 and by["UNEMPLOYMENT"].bias == "HAWKISH"      # lower than 4.2% expected

    rels = sp.analyze("Both payroll employment (+29,000) and unemployment rate (4.2%) change little in September", Cal())
    assert {r.indicator: r.actual for r in rels} == {"NFP": 29, "UNEMPLOYMENT": 4.2}
    rels = sp.analyze("Payroll employment edges down 92,000 in February; unemployment rate changes little at 4.4%", Cal())
    assert {r.indicator: r.actual for r in rels}["NFP"] == -92
    rels = sp.analyze("Both payroll employment (-23,000) and unemployment rate (4.1%) change little in July", Cal())
    assert {r.indicator: r.actual for r in rels}["NFP"] == -23


# --- headlines: REAL (investinglive) ------------------------------------------------------

def test_real_investinglive_trade_balance_has_no_polarity_so_no_signal():
    none("October US advance goods trade balance -149.5B vs -133.0B expected")


# --- headlines: SHAPE ------------------------------------------------------------------------

def test_shape_cpi_with_period_prev_and_exp_markers():
    r = one("US CPI (YoY) (Oct) ACTUAL 3.4% VS 3.1% EXP; PREV 3.2%")
    assert r.line == "CPI y/y 3.4% vs 3.1% exp (prev 3.2%): HOT +0.3pp -> hawkish"
    assert one("US CPI y/y 3.4% vs 3.1% EXP (PREV 3.2%)").previous == 3.2
    assert one("US CPI y/y 3.4% vs 3.1% exp, prior 3.2%").previous == 3.2


def test_shape_two_metrics_in_one_headline_become_two_releases():
    rels = sp.analyze("US September CPI +0.2% m/m vs +0.3% expected, +2.4% y/y vs +2.3% expected")
    assert [(r.indicator, r.period, r.actual, r.forecast) for r in rels] == [
        ("CPI", "m/m", 0.2, 0.3), ("CPI", "y/y", 2.4, 2.3)]
    assert [r.bias for r in rels] == ["DOVISH", "HAWKISH"]


def test_shape_core_and_headline_cpi_in_one_line():
    rels = sp.analyze("US CPI 0.3% m/m vs 0.3% exp; US core CPI 0.4% m/m vs 0.3% exp")
    assert [(r.indicator, r.actual) for r in rels] == [("CPI", 0.3), ("CORE_CPI", 0.4)]


def test_shape_nfp_k_suffix_and_negative_numbers():
    r = one("US NFP (OCT) ACTUAL 12K VS 113K EXP, PREV 223K")
    assert (r.actual, r.forecast, r.previous, r.unit) == (12, 113, 223, "K") and r.bias == "DOVISH"
    assert one("US NFP −33K vs 75K exp").actual == -33                                   # unicode minus
    assert one("US NFP (-33K) vs 75K expected").actual == -33
    assert one("US nonfarm payrolls 150,000 vs 130,000 expected").actual == 150
    assert one("US nonfarm payrolls 1.2M vs 1.1M expected").actual == 1200


def test_shape_jobless_claims_and_unemployment_rate():
    r = one("US initial jobless claims 218K vs 225K expected")
    assert r.bias == "HAWKISH" and r.surprise == -7                                     # fewer claims: hawkish
    assert one("US initial claims 225000 vs 220000 expected").actual == 225
    r = one("US unemployment rate 4.4% vs 4.3% expected")
    assert r.bias == "DOVISH" and r.tag == "HIGH"


def test_shape_crude_inventories_with_signed_m():
    r = one("US crude oil inventories -2.3M vs -1.1M expected")
    assert r.bias == "BULLISH_OIL" and r.tag == "DRAW" and r.surprise == pytest.approx(-1.2)
    assert one("US crude inventories -4,200K vs -1,000K expected").actual == pytest.approx(-4.2)
    assert one("US crude oil inventories +5.1M vs +1.0M expected").bias == "BEARISH_OIL"


def test_shape_gdp_retail_ism_pce_ppi():
    assert one("US Q3 GDP (QoQ) ACTUAL: 2.8% (FORECAST: 2.9%, PREVIOUS: 3.0%)").previous == 3.0
    assert one("US GDP q/q annualized 3.5% vs 2.5% expected").bias == "HAWKISH"
    assert one("US retail sales m/m -0.5% vs 0.3% expected").bias == "DOVISH"
    assert one("US ISM manufacturing PMI 48.7 vs 47.6 expected").unit == "pts"
    assert one("US ISM services PMI 52.0 vs 53.5 expected").bias == "DOVISH"
    assert one("US core PCE m/m 0.3% vs 0.2% exp").indicator == "CORE_PCE"
    assert one("US PPI m/m 0.1% vs 0.2% expected").bias == "DOVISH"
    assert one("Core PCE price index 2.8% y/y vs 2.9% expected").period == "y/y"


def test_shape_rate_decisions():
    r = one("BoE cuts rates to 4.00% vs 4.25% expected")
    assert (r.country, r.surprise, r.bias, r.unit) == ("GBP", -25, "DOVISH", "bps")
    assert one("BoE cuts rates to 4.25% vs 4.25% expected").magnitude == "NONE"
    r = one("Fed holds rates at 4.25%-4.50% vs 4.25%-4.50% expected")
    assert r.magnitude == "NONE" and r.country == "USD"
    r = one("Fed cuts rates to 4.00-4.25% vs 4.25%-4.50% expected")
    assert r.surprise == pytest.approx(-25) and r.bias == "DOVISH" and legs(r)["USD/DXY"] == "DOWN"
    r = one("RBA cash rate decision +25bp vs -25bp expected")
    assert r.surprise == 50 and r.bias == "HAWKISH" and r.country == "AUD"
    none("ECB rate decision 25bp vs 25bp expected")            # unsigned bps: cut or hike? refuse
    none("RBA cash rate decision 25bp vs hold expected")


def test_shape_non_us_countries():
    assert one("Eurozone CPI y/y 2.2% vs 2.1% expected").country == "EUR"
    assert one("Japan CPI y/y 3.0% vs 2.9% expected").country == "JPY"
    assert one("UK unemployment rate 4.7% vs 4.6% expected").country == "GBP"
    assert one("Canada retail sales m/m 0.4% vs 0.2% expected").country == "CAD"


# --- edge cases -----------------------------------------------------------------------------

def test_missing_forecast_gives_no_signal():
    none("US CPI y/y 3.4% (prev 3.2%)")
    none("US CPI y/y 3.4% vs 3.2% prior")                    # the second figure is the previous value, not a consensus
    none("US CPI 0.3% m/m vs 0.2% last")
    none("US CPI y/y 3.4% vs")
    none("US CPI y/y 3.4% vs 3.1%")                          # no consensus marker: could be anything, so no signal
    none("US NFP 150K")


def test_missing_forecast_is_filled_from_the_calendar_but_period_must_agree():
    cal = FakeCal(forecast="3.1%", previous="3.2%")
    r = one("US CPI y/y ACTUAL 3.4% (prev 3.2%)", cal)
    assert r.forecast_source == "calendar" and r.forecast == 3.1
    # a headline forecast always wins over the calendar
    cal2 = FakeCal(forecast="9.9%")
    assert one("US CPI y/y 3.4% vs 3.1% exp", cal2).forecast == 3.1 and cal2.calls == []
    # unparseable calendar forecast: nothing
    none("US CPI y/y ACTUAL 3.4% (prev 3.2%)", FakeCal(forecast="n/a"))
    # unit mismatch between calendar and indicator: nothing
    none("US NFP ACTUAL 150K", FakeCal(forecast="3.1%"))


def test_a_failing_calendar_never_breaks_parsing():
    class Boom:
        def find_event(self, *a, **k):
            raise RuntimeError("db gone")

    none("US CPI y/y ACTUAL 3.4% (prev 3.2%)", Boom())
    assert one("US CPI y/y 3.4% vs 3.1% exp", Boom()).bias == "HAWKISH"


def test_revisions_are_handled_safely():
    r = one("US retail sales m/m 0.4% vs 0.3% exp, prev revised to 0.2% from 0.1%")
    assert r.previous == 0.2 and r.previous_revised_from == 0.1 and r.actual == 0.4
    assert "prev 0.2%, revised from 0.1%" in r.line
    r = one("US NFP 150K vs 130K exp; prior revised from 110K to 120K")
    assert r.previous == 120 and r.previous_revised_from == 110
    none("US NFP revised to 120K from 110K")                         # a revision of an old release is not a new print
    none("US retail sales prior revised to 0.2% from 0.1%")
    none("Revised US GDP q/q 3.0% vs 2.8% expected")                 # revised figure: refuse to compare with a consensus


def test_ranges_in_the_forecast():
    r = one("US CPI y/y 3.4% vs 3.1% to 3.3% expected")
    assert r.forecast == pytest.approx(3.2) and r.forecast_range == (3.1, 3.3)
    assert "[consensus range 3.1-3.3]" in r.line
    assert one("Eurozone CPI y/y 2.2% vs 2.1-2.3% expected").forecast == pytest.approx(2.2)
    none("US CPI y/y 3.1%-3.3% vs 3.0% expected")                     # a range as the ACTUAL is not a print
    none("US CPI y/y 3.4% vs 3.3%-3.1% expected")                     # reversed range


def test_things_that_must_not_produce_a_signal():
    none("ADP nonfarm employment 150K vs 100K expected")                   # ADP is not NFP
    none("UK CPI y/y 3.0% vs 3.1% expected, US CPI hotter")                # two countries: ambiguous
    none("CPI y/y 3.4% vs 3.1% expected")                                  # CPI needs an explicit country
    none("S&P 500 up 1% vs 2% expected")                                   # no indicator
    none("Bitcoin 105K vs 100K expected")                                  # 'K' that is not an indicator
    none("US CPI y/y 340% vs 3.1% expected")                               # implausible actual
    none("US CPI y/y 3.4K vs 3.1% expected")                               # unit mismatch
    none("US NFP 3.4% vs 3.1% expected")
    none("US jobless claims 1,900K vs 1,950K expected")                    # that is the continuing-claims scale
    none("Trump says US CPI will fall")
    none("")
    none("   ")


def test_period_markers_and_country_defaults():
    assert one("US CPI m/m 0.3% vs 0.2% exp").period == "m/m"
    assert one("US CPI YoY 3.4% vs 3.1% exp").period == "y/y"
    assert one("US CPI (MoM) 0.3% vs 0.2% exp").period == "m/m"
    assert one("US CPI 3.4% vs 3.1% exp").period is None
    assert one("NFP 150K vs 130K exp").country == "USD"                        # implicit US
    assert one("Initial jobless claims 218K vs 225K expected").country == "USD"
    assert one("let us see: US CPI y/y 3.4% vs 3.1% exp").country == "USD"       # lowercase 'us' is not a country token


@pytest.mark.parametrize("garbage", [
    "\x00\x01", "vs vs vs", "% % %", "ACTUAL VS EXP PREV", "US CPI actual vs exp", "US CPI y/y -- vs ++ exp",
    "1" * 500, "US CPI y/y " + "9" * 300 + "% vs 3.1% exp", "US CPI (((((", "−−−1 vs 2 exp",
])
def test_garbage_never_raises(garbage):
    assert isinstance(sp.analyze(garbage), list)


# --- calendar integration ----------------------------------------------------------------------

def make_calendar(rows, now):
    clock = lambda: now  # noqa: E731
    svc = ec.CalendarService(refresh_sec=900, clock=clock)
    svc.events = ec.parse_calendar(rows)
    return svc


def test_calendar_find_event_matches_indicator_country_period_and_window():
    t = datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc).timestamp()
    rows = [
        {"title": "CPI m/m", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High", "forecast": "0.3%", "previous": "0.2%"},
        {"title": "CPI y/y", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High", "forecast": "3.1%", "previous": "3.0%"},
        {"title": "Core CPI m/m", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High", "forecast": "0.3%", "previous": "0.3%"},
        {"title": "CPI y/y", "country": "EUR", "date": "2026-12-11T05:00:00-05:00", "impact": "High", "forecast": "2.1%", "previous": "2.0%"},
        {"title": "Non-Farm Employment Change", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High", "forecast": "110K", "previous": "119K"},
        {"title": "Unemployment Rate", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High", "forecast": "4.2%", "previous": "4.1%"},
    ]
    svc = make_calendar(rows, t + 5)
    assert svc.find_event("CPI", "USD", "y/y").forecast == "3.1%"
    assert svc.find_event("CPI", "USD", "m/m").forecast == "0.3%"
    assert svc.find_event("CPI", "EUR", "y/y").forecast == "2.1%"
    assert svc.find_event("CORE_CPI", "USD", "m/m").title == "Core CPI m/m"
    assert svc.find_event("CPI", "USD", None) is None                    # headline has no period, calendar has two: ambiguous
    assert svc.find_event("NFP", "USD", None).forecast == "110K"
    assert svc.find_event("CPI", "GBP", "y/y") is None
    assert make_calendar(rows, t + 3 * 3600).find_event("NFP", "USD", None).forecast == "110K"      # 3 h after: still the print
    assert make_calendar(rows, t + 12 * 3600).find_event("NFP", "USD", None) is None                # too old
    assert make_calendar(rows, t - 2 * 3600).find_event("NFP", "USD", None) is None                 # not yet


def test_end_to_end_bls_headline_with_a_real_calendar_service():
    t = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp()
    rows = [{"title": "Non-Farm Employment Change", "country": "USD", "date": "2026-12-04T08:30:00-05:00",
             "impact": "High", "forecast": "75K", "previous": "119K"},
            {"title": "Unemployment Rate", "country": "USD", "date": "2026-12-04T08:30:00-05:00",
             "impact": "High", "forecast": "4.4%", "previous": "4.4%"}]
    svc = make_calendar(rows, t + 10)
    rels = sp.analyze("Payroll employment rises by 165,000 in October; unemployment rate changes little at 4.1%", svc)
    by = {r.indicator: r for r in rels}
    assert by["NFP"].surprise == 90 and by["NFP"].bias == "HAWKISH" and by["NFP"].previous == 119
    assert by["UNEMPLOYMENT"].surprise == pytest.approx(-0.3) and by["UNEMPLOYMENT"].bias == "HAWKISH"


def test_release_from_event_with_an_actual():
    ev = ec.parse_calendar([{"title": "Core CPI m/m", "country": "USD", "date": "2026-12-11T08:30:00-05:00",
                             "impact": "High", "forecast": "0.3%", "previous": "0.3%", "actual": "0.5%"}])[0]
    r = sp.release_from_event(ev)
    assert r.line.startswith("Core CPI m/m 0.5% vs 0.3% exp (prev 0.3%): HOT +0.2pp") and r.forecast_source == "calendar"
    no_actual = ec.parse_calendar([{"title": "CPI m/m", "country": "USD", "date": "2026-12-11T08:30:00-05:00",
                                    "impact": "High", "forecast": "0.3%", "previous": "0.3%"}])[0]
    assert sp.release_from_event(no_actual) is None
    unknown = ec.parse_calendar([{"title": "Trade Balance", "country": "USD", "date": "2026-12-11T08:30:00-05:00",
                                  "impact": "High", "forecast": "-60B", "previous": "-59B", "actual": "-70B"}])[0]
    assert sp.release_from_event(unknown) is None


def test_calendar_service_announces_a_newly_published_actual_once():
    t = datetime(2026, 12, 11, 13, 31, tzinfo=timezone.utc).timestamp()
    base = {"title": "Core CPI m/m", "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High",
            "forecast": "0.3%", "previous": "0.3%"}
    svc = ec.CalendarService(refresh_sec=900, clock=lambda: t)
    seen = []
    svc.on_release = lambda rel, ev: seen.append(rel.line)
    assert svc._apply(json.dumps([base]).encode())                      # first load: nothing to announce
    assert svc._apply(json.dumps([dict(base, actual="0.5%")]).encode())
    assert svc._apply(json.dumps([dict(base, actual="0.5%")]).encode())  # unchanged: not announced again
    assert len(seen) == 1 and "HOT" in seen[0]


def test_release_deduper_suppresses_the_same_figure_from_another_source():
    clock = [0.0]
    d = sp.ReleaseDeduper(window_sec=100, clock=lambda: clock[0])
    a = one("US CPI y/y 3.4% vs 3.1% exp")
    b = one("US CPI (YoY) ACTUAL 3.4% VS 3.1% EXP; PREV 3.2%")
    c = one("US CPI y/y 3.5% vs 3.1% exp")
    assert d.is_new(a) and not d.is_new(b) and d.is_new(c)
    clock[0] = 500
    assert d.is_new(a)                                                  # window passed


# --- server wiring: fast path ---------------------------------------------------------------------

class FakeWS:
    def __init__(self):
        self.messages = []

    async def send_text(self, text):
        self.messages.append(json.loads(text))

    def types(self):
        return [m["type"] for m in self.messages]


@pytest.fixture
def wired(monkeypatch, tmp_path):
    clock = [1_800_000_000_000.0]
    previous = latency.set_clock(lambda: clock[0])
    latency.tracker.clear()
    server.recent_headlines.clear()
    server.connected_clients.clear()
    server.release_deduper._seen.clear()
    notifier_mod.reset_notifier()
    notifier_mod._notifier = Notifier(NotifierConfig(discord_url="https://discord.example/hook"))

    async def no_tts(text):
        raise RuntimeError("off")

    monkeypatch.setattr(server, "synthesize_headline", no_tts)
    ws = FakeWS()
    server.connected_clients.add(ws)
    yield ws, clock, tmp_path
    server.connected_clients.clear()
    server.recent_headlines.clear()
    notifier_mod.reset_notifier()
    latency.set_clock(previous)
    latency.tracker.clear()


def hl(title, hid="h1", source="finjuice"):
    return Headline(id=hid, timestamp="14:00:00", source="FIN_JUICE", category="MACRO_DATA", sentiment="NEUTRAL",
                    title=title, priority=3, source_id=source, source_label=source, reliability=0.8,
                    first_seen_ms=1_800_000_000_000.0)


async def test_release_headline_is_signalled_broadcast_and_alerted_with_no_llm(wired, monkeypatch):
    ws, clock, tmp_path = wired
    db = TradingDatabase(str(tmp_path / "r.db"))
    await db.connect()

    async def get_db():
        return db

    monkeypatch.setattr(server, "get_db", get_db)
    h = hl("US CPI (YoY) ACTUAL 3.4% VS 3.1% EXP; PREV 3.2%")
    clock[0] += 3
    await server.publish_headline(h)
    assert ws.types() == ["headline", "data_release"]
    sent = ws.messages[0]["data"]
    assert sent["releases"][0]["bias"] == "HAWKISH" and sent["releases"][0]["duplicate"] is False
    assert "signalled" in h.stamps and h.stamps["signalled"] <= h.stamps["broadcast"]       # signalled before any LLM
    assert latency.tracker.records[h.id].signal_ms == 3
    assert ws.messages[1]["data"]["release"]["line"] == "CPI y/y 3.4% vs 3.1% exp (prev 3.2%): HOT +0.3pp -> hawkish"
    queue = list(server_notifier()._queue)
    assert [e["kind"] for e in queue] == ["release"] and "Impact: USD/DXY UP" in format_message(queue[0], "discord")

    await asyncio.gather(*list(server._bg_tasks))                                      # persistence task
    rows = await db.get_recent_releases()
    assert rows[0]["indicator"] == "CPI" and rows[0]["release"]["z"] == 3.0 and rows[0]["headline_id"] == "h1"
    body = json.loads((await server.get_releases(limit=5)).body)
    assert body[0]["indicator"] == "CPI" and body[0]["release"]["bias"] == "HAWKISH"
    await db.close()


def server_notifier():
    return notifier_mod.get_notifier()


async def test_same_figure_from_a_second_source_is_marked_duplicate_and_not_re_alerted(wired, monkeypatch):
    ws, clock, tmp_path = wired

    async def get_db():
        raise RuntimeError("no db in this test")

    monkeypatch.setattr(server, "get_db", get_db)
    await server.publish_headline(hl("US CPI y/y 3.4% vs 3.1% exp", "a", "finjuice"))
    await server.publish_headline(hl("US CPI (YoY) ACTUAL 3.4% VS 3.1% EXP", "b", "investinglive"))
    heads = [m["data"] for m in ws.messages if m["type"] == "headline"]
    assert [h["releases"][0]["duplicate"] for h in heads] == [False, True]
    assert ws.types().count("data_release") == 1 and len(server_notifier()._queue) == 1
    await asyncio.gather(*list(server._bg_tasks), return_exceptions=True)


async def test_in_line_and_unknown_releases_are_shown_but_not_alerted(wired, monkeypatch):
    ws, clock, tmp_path = wired

    async def get_db():
        raise RuntimeError("no db")

    monkeypatch.setattr(server, "get_db", get_db)
    await server.publish_headline(hl("US CPI y/y 3.1% vs 3.1% exp", "a"))
    await server.publish_headline(hl("October US advance goods trade balance -149.5B vs -133.0B expected", "b"))
    assert [m["data"]["releases"] for m in ws.messages if m["type"] == "headline"][1] == []
    assert len(server_notifier()._queue) == 0                    # in-line: published, not alerted
    await asyncio.gather(*list(server._bg_tasks), return_exceptions=True)


async def test_non_release_headline_is_untouched(wired):
    ws, clock, _ = wired
    h = hl("Fed's Powell says rates will stay higher for longer")
    await server.publish_headline(h)
    assert ws.messages[0]["data"]["releases"] == [] and "signalled" not in h.stamps
    await asyncio.gather(*list(server._bg_tasks), return_exceptions=True)


async def test_release_pipeline_does_not_wait_for_a_blocked_llm(wired, monkeypatch):
    ws, clock, _ = wired

    async def get_db():
        raise RuntimeError("no db")

    monkeypatch.setattr(server, "get_db", get_db)

    class HungLLM:
        def __init__(self):
            self.release = asyncio.Event()

        async def analyze_headline(self, **kw):
            await self.release.wait()
            return None

    llm = HungLLM()
    h = hl("US NFP (OCT) ACTUAL 12K VS 113K EXP, PREV 223K")
    task = asyncio.create_task(server.analyze_for_signal(h, llm, SimpleNamespace()))
    await asyncio.sleep(0)
    await asyncio.wait_for(server.publish_headline(h), 1.0)
    assert ws.types()[:2] == ["headline", "data_release"] and not task.done()
    llm.release.set()
    await task
    await asyncio.gather(*list(server._bg_tasks), return_exceptions=True)


def test_ingestion_headline_roundtrip_json():
    h = hl("US CPI y/y 3.4% vs 3.1% exp")
    h.releases.append(one(h.title).to_dict())
    json.dumps(h.to_dict())
    assert ingestion.Headline.__dataclass_fields__["releases"]


# --- regressions from the independent review ----------------------------------------------------------

def test_unknown_sub_metrics_do_not_inherit_the_previous_indicator():
    rels = sp.analyze("US CPI m/m 0.4% vs 0.3% exp, core m/m 0.2% vs 0.3% exp")
    assert [r.indicator for r in rels] == ["CPI", "CORE_CPI"]
    assert [r.indicator for r in sp.analyze("US core CPI 0.2% vs 0.3% exp; headline 0.4% vs 0.3% exp")] == ["CORE_CPI", "CPI"]
    assert [r.indicator for r in sp.analyze("US PCE y/y 2.5% vs 2.4% exp; personal spending 0.6% vs 0.4% exp")] == ["PCE"]
    none("US ISM manufacturing prices paid 62.5 vs 57.0 exp")


def test_actual_is_the_figure_next_to_vs_not_any_earlier_number():
    r = one("US CPI m/m 0.4%, y/y 3.4% vs 3.2% exp")
    assert (r.actual, r.period) == (3.4, "y/y")
    assert one("US CPI 12-month 3.4% vs 3.2% exp").actual == 3.4


def test_forecaster_previews_and_initial_revisions_are_not_releases():
    none("Goldman expects US core CPI 0.4% vs 0.3% consensus")
    none("US NFP next week: Citi forecasts 254K vs 150K consensus")
    none("US August payrolls 159K vs 142K initially reported", FakeCal("150K"))
    none("US CPI y/y 3.4% vs 3.1%", FakeCal("3.0%"))               # unmarked second figure: never swap in the calendar


def test_fed_target_range_vs_single_level_compares_the_upper_bound():
    r = one("Fed holds rates at 4.25-4.50% vs 4.50% exp")
    assert r.surprise == 0 and r.magnitude == "NONE"


def test_same_figure_with_and_without_a_period_is_one_release():
    d = sp.ReleaseDeduper(clock=lambda: 0.0)
    assert d.is_new(one("US CPI 0.4% m/m vs 0.3% exp")) and not d.is_new(one("US CPI 0.4% vs 0.3% exp"))


def test_calendar_ties_between_sibling_series_are_ambiguous():
    t = datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc).timestamp()
    rows = [{"title": t_, "country": "USD", "date": "2026-12-11T08:30:00-05:00", "impact": "High",
             "forecast": f, "previous": "1"} for t_, f in
            (("Advance GDP q/q", "2.0%"), ("Advance GDP Price Index q/q", "2.5%"),
             ("ISM Manufacturing PMI", "49.5"), ("ISM Manufacturing Prices", "57.0"))]
    svc = make_calendar(rows, t + 5)
    assert svc.find_event("GDP", "USD", "q/q").forecast == "2.0%"
    assert svc.find_event("ISM_MFG", "USD", None).forecast == "49.5"
    ecb = [{"title": "Main Refinancing Rate", "country": "EUR", "date": "2026-12-11T08:30:00-05:00", "impact": "High",
            "forecast": "2.15%", "previous": "2.15%"},
           {"title": "Deposit Facility Rate", "country": "EUR", "date": "2026-12-11T08:30:00-05:00", "impact": "High",
            "forecast": "2.00%", "previous": "2.00%"}]
    assert make_calendar(ecb, t + 5).find_event("RATE", "EUR", None) is None


def test_burst_is_not_ended_by_items_published_before_the_release_time():
    from polling import BurstPlan, BurstTarget, BurstWindow
    T0 = 1_800_000_000.0
    clock = [T0 - 30]
    plan = BurstPlan(lambda: clock[0])
    plan.set_windows([BurstWindow("e", "USD CPI m/m", T0 - 60, T0 + 120, (BurstTarget("finjuice", ("cpi",)),),
                                  scheduled=T0)])
    assert plan.mark_item("finjuice", "CPI preview: what to expect") == []
    clock[0] = T0 + 1
    assert plan.mark_item("finjuice", "US CPI y/y 3.4% vs 3.1% exp")
