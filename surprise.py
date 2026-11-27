# surprise.py
"""
Surprise engine: turn a numeric data release into an immediate, rules-based DATA_RELEASE signal.

Input is a headline (or a calendar event that carries an actual). The engine finds the release
(CPI, core CPI, PPI, PCE, NFP, unemployment, jobless claims, GDP, retail sales, ISM, EIA crude,
rate decisions), parses actual / forecast / previous with units, computes

    surprise = actual - forecast            (in the indicator's own unit: pp, K, M, pts, bps)
    relative = surprise / |forecast|
    z        = surprise / typical_miss      (a fixed, approximate scale per indicator)

and maps the sign through the indicator's polarity (hot CPI is hawkish, high unemployment is dovish,
a crude build is bearish for oil, ...) onto an explicit macro impact map.

It runs in microseconds and never calls an LLM, so it can sit on the fast path.

Honest limits:
* `typical_miss` values are approximate rule-of-thumb scales chosen by the maintainers, not
  statistically estimated. They only decide how a surprise is bucketed (SMALL / MEDIUM / LARGE).
* The impact map is the conventional first-order reaction (rate-expectations channel). Equities, gold,
  BTC and oil are regime-dependent and are marked as such; growth data (NFP, GDP, retail, ISM,
  claims) deliberately makes no equity/BTC call because "good news is bad news" flips with the regime.
* Nothing is emitted when the polarity or the forecast is unknown, when units disagree, when the
  numbers are implausible for the indicator, or when the figure is a revision of an older release.
* Headline parsing covers the "ACTUAL vs FORECAST" shapes used by squawk feeds and the BLS
  headline shapes. Free-form prose ("prices rose more than economists expected") is not parsed.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("squawkbox.surprise")

# ═══════════════════════════════════════════════════════════════
#  Indicators
# ═══════════════════════════════════════════════════════════════

# Surprise buckets in units of typical_miss
INLINE_Z = 0.5
SMALL_Z = 1.5
MEDIUM_Z = 3.0


@dataclass(frozen=True)
class Indicator:
    key: str
    name: str
    unit: str                      # "pct" (percent / percentage points), "K", "M", "pts", "rate" (policy rate level)
    template: str                  # "inflation" | "unemployment" | "growth" | "claims" | "energy" | "rate"
    hawkish_if_higher: bool        # higher than forecast is hawkish (for energy: bearish for oil)
    typical_miss: float            # approximate scale of a normal consensus miss, in `unit` (bps for "rate")
    up_tag: str
    down_tag: str
    patterns: Tuple[str, ...]
    implicit_us: bool = False      # a bare mention means the US (NFP, claims, PCE, ISM, EIA)
    plausible: Tuple[float, float] = (-1e9, 1e9)   # actual / forecast outside this range is a parse error


def _p(*pats: str) -> Tuple[str, ...]:
    return pats


INDICATORS: Tuple[Indicator, ...] = (
    # order matters: specific before generic (core CPI before CPI, continuing claims before claims)
    Indicator("CORE_CPI", "Core CPI", "pct", "inflation", True, 0.1, "HOT", "COOL",
              _p(r"\bcore\s+(?:cpi|consumer price)", r"\bcpi\b[^;|]{0,25}?\b(?:ex|excl|excluding|less)\b[^;|]{0,12}?food",
                 r"cpi\s+less\s+food\s+and\s+energy"), plausible=(-5, 30)),
    Indicator("CPI", "CPI", "pct", "inflation", True, 0.1, "HOT", "COOL",
              _p(r"\bcpi\b", r"consumer price(?:s| index)?"), plausible=(-5, 30)),
    Indicator("CORE_PCE", "Core PCE", "pct", "inflation", True, 0.1, "HOT", "COOL",
              _p(r"\bcore\s+pce", r"\bpce\s+core", r"core\s+personal consumption"), implicit_us=True, plausible=(-5, 20)),
    Indicator("PCE", "PCE", "pct", "inflation", True, 0.1, "HOT", "COOL",
              _p(r"\bpce\b", r"personal consumption expenditures? price"), implicit_us=True, plausible=(-5, 20)),
    Indicator("CORE_PPI", "Core PPI", "pct", "inflation", True, 0.2, "HOT", "COOL",
              _p(r"\bcore\s+ppi", r"\bppi\b[^;|]{0,20}?\b(?:ex|excl|excluding|less|core)\b",
                 r"producer price[^;|]{0,20}?\b(?:ex|excl|excluding|less)\b"), plausible=(-10, 40)),
    Indicator("PPI", "PPI", "pct", "inflation", True, 0.2, "HOT", "COOL",
              _p(r"\bppi\b", r"producer price(?:s| index)?"), plausible=(-10, 40)),
    Indicator("NFP", "Nonfarm payrolls", "K", "growth", True, 75.0, "STRONG", "WEAK",
              _p(r"non-?farm", r"\bnfp\b", r"payroll employment", r"\bpayrolls?\b"), implicit_us=True,
              plausible=(-1500, 1500)),
    Indicator("UNEMPLOYMENT", "Unemployment rate", "pct", "unemployment", False, 0.1, "HIGH", "LOW",
              _p(r"unemployment rate", r"jobless rate"), plausible=(0, 40)),
    Indicator("CONT_CLAIMS", "Continuing claims", "K", "claims", False, 30.0, "HIGH", "LOW",
              _p(r"continu(?:ing|ed) (?:jobless |unemployment )?claims"), implicit_us=True, plausible=(500, 10000)),
    Indicator("CLAIMS", "Initial jobless claims", "K", "claims", False, 12.0, "HIGH", "LOW",
              _p(r"initial (?:jobless |unemployment )?claims", r"(?:jobless|unemployment) claims"), implicit_us=True,
              plausible=(100, 1500)),
    Indicator("GDP", "GDP", "pct", "growth", True, 0.4, "STRONG", "WEAK",
              _p(r"\bgdp\b", r"gross domestic product"), plausible=(-40, 40)),
    Indicator("CORE_RETAIL", "Retail sales ex-autos/control", "pct", "growth", True, 0.4, "STRONG", "WEAK",
              _p(r"(?:core|control group)\s+retail", r"retail sales[^;|]{0,12}?(?:ex|excl|excluding)[^;|]{0,6}?autos?",
                 r"\bcontrol group\b"), plausible=(-15, 15)),
    Indicator("RETAIL", "Retail sales", "pct", "growth", True, 0.4, "STRONG", "WEAK",
              _p(r"retail sales"), plausible=(-15, 15)),
    Indicator("ISM_SERVICES", "ISM Services PMI", "pts", "growth", True, 1.5, "STRONG", "WEAK",
              _p(r"\bism\b[^;|]{0,12}?(?:services|non-?manufacturing)", r"services ism"), implicit_us=True,
              plausible=(20, 80)),
    Indicator("ISM_MFG", "ISM Manufacturing PMI", "pts", "growth", True, 1.5, "STRONG", "WEAK",
              _p(r"\bism\b[^;|]{0,12}?manufacturing", r"manufacturing ism", r"\bism mfg"), implicit_us=True,
              plausible=(20, 80)),
    Indicator("CRUDE", "EIA crude inventories", "M", "energy", True, 2.0, "BUILD", "DRAW",
              _p(r"crude(?: oil)? (?:inventories|stocks|stockpiles)", r"eia crude", r"crude inventories"),
              implicit_us=True, plausible=(-40, 40)),
    Indicator("RATE", "Policy rate", "rate", "rate", True, 10.0, "HIGHER", "LOWER",
              _p(r"\b(?:fed|fomc|ecb|boe|boj|rba|boc|snb|rbnz)\b[^;|]{0,25}?\b(?:holds?|cuts?|raises?|hikes?|lowers?|keeps?|leaves?|maintains?|slashes)\b[^;|]{0,20}?\brates?\b",
                 r"rate decision", r"policy rate", r"(?:official )?bank rate", r"refinancing rate", r"deposit facility rate",
                 r"(?:federal )?funds rate", r"cash rate", r"overnight rate", r"target rate", r"interest rate decision"),
              plausible=(-1, 30)),
)
_BY_KEY = {i.key: i for i in INDICATORS}
_COMPILED = [(ind, [re.compile(p, re.I) for p in ind.patterns]) for ind in INDICATORS]


def detect_indicator(text: str, last: bool = True) -> Optional[Indicator]:
    """
    The indicator mentioned in `text`. With several mentions the one closest to the end wins; where two
    indicators match overlapping text ("core CPI" also matches "CPI") the one listed first (the more
    specific) wins.
    """
    spans = []                                    # (table index, start, end) of each indicator's chosen mention
    for idx, (ind, regs) in enumerate(_COMPILED):
        found = [(m.start(), m.end()) for rx in regs for m in rx.finditer(text)]
        if found:
            start, end = max(found, key=lambda t: t[1]) if last else min(found, key=lambda t: t[1])
            spans.append((idx, start, end))
    if not spans:
        return None
    idx, start, end = max(spans, key=lambda t: (t[2], -t[0]))
    for other, o_start, o_end in sorted(spans):
        if other < idx and o_start < end and start < o_end:          # overlapping and more specific
            idx = other
            break
    return _COMPILED[idx][0]


# ═══════════════════════════════════════════════════════════════
#  Country and period
# ═══════════════════════════════════════════════════════════════

_COUNTRY_TOKENS: Tuple[Tuple[str, "re.Pattern"], ...] = (
    ("USD", re.compile(r"(?-i:\bUS\b|\bU\.S\.|\bUSA\b|\bFOMC\b|\bFed\b|\bFED\b|\bBLS\b|\bEIA\b)|united states|federal reserve|\bamerican\b", re.I)),
    ("EUR", re.compile(r"euro ?zone|euro area|\bEZ\b|\bECB\b|\bEMU\b", re.I)),
    ("GBP", re.compile(r"(?-i:\bUK\b|\bU\.K\.|\bBoE\b|\bBOE\b)|\bbritish\b|\bbritain\b|bank of england", re.I)),
    ("JPY", re.compile(r"\bjapan(?:ese)?\b|\bBoJ\b|bank of japan|\btokyo\b", re.I)),
    ("CAD", re.compile(r"\bcanad(?:a|ian)\b|\bBoC\b|bank of canada", re.I)),
    ("AUD", re.compile(r"\baustralia(?:n)?\b|\bRBA\b|reserve bank of australia", re.I)),
    ("NZD", re.compile(r"new zealand|(?-i:\bRBNZ\b|\bNZ\b)", re.I)),
    ("CHF", re.compile(r"\bswiss\b|switzerland|\bSNB\b", re.I)),
)


def detect_country(text: str, indicator: Indicator) -> Optional[str]:
    """Currency of the release, or None when it is absent or ambiguous (two countries mentioned)."""
    found = [ccy for ccy, rx in _COUNTRY_TOKENS if rx.search(text)]
    if len(found) == 1:
        return found[0]
    if not found and indicator.implicit_us:
        return "USD"
    return None


_PERIODS = (
    ("y/y", re.compile(r"\by/y\b|\byoy\b|\(yoy\)|year[- ]over[- ]year|\bannual(?:ly)?\b|\byear on year\b", re.I)),
    ("m/m", re.compile(r"\bm/m\b|\bmom\b|\(mom\)|month[- ]over[- ]month|\bmonthly\b", re.I)),
    ("q/q", re.compile(r"\bq/q\b|\bqoq\b|\(qoq\)|quarter[- ]over[- ]quarter|\bquarterly\b|annuali[sz]ed", re.I)),
)


def detect_period(text: str) -> Optional[str]:
    """The last period marker in `text` (y/y, m/m, q/q) or None."""
    best, best_end = None, -1
    for name, rx in _PERIODS:
        for m in rx.finditer(text):
            if m.end() > best_end:
                best, best_end = name, m.end()
    return best


def classify_title(title: str) -> Optional[Tuple[Indicator, Optional[str]]]:
    """(indicator, period) for a calendar-style title such as 'Core CPI m/m' or 'Unemployment Claims'."""
    ind = detect_indicator(title)
    if ind is None or re.search(r"\badp\b|deflator|median|trimmed|common|supercore", title, re.I) \
            or (ind.template != "inflation" and re.search(r"price index|prices", title, re.I)):
        return None
    return ind, detect_period(title)


# ═══════════════════════════════════════════════════════════════
#  Quantities
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Quantity:
    value: float                   # in the indicator's base unit (pp, K, M, pts, bps change, or % rate level)
    kind: str                      # "pct" | "K" | "M" | "pts" | "level" | "bps"
    low: Optional[float] = None    # set for ranges; value is then the midpoint
    high: Optional[float] = None


_NUM_BODY = (r"(?P<{n}sign>[+\-−–(]?)\s?\$?(?P<{n}num>\d[\d,]*(?:\.\d+)?|\.\d+)\)?\s?"
             r"(?P<{n}unit>%|bps|bp|basis points|thousand|million|billion|bn|mm|k|m|b)?\)?(?![\w/])")


def _num(n: str) -> str:
    return _NUM_BODY.format(n=n)


_RANGE_SEP = r"\s*(?:-|–|—|to)\s*"
_MARKER_EXP = r"(?:exp\w*|est\w*|consensus|forecast\w*|f'?cast|eyed|seen|polled|poll|median|survey\w*)"
_MARKER_PREV = r"(?:prev\w*|prior|last|from|revised|rev|initially|originally)"

_NEG_SIGNS = {"-", "−", "–", "("}
_UNIT_NORMAL = {"%": "%", "bps": "bps", "bp": "bps", "basis points": "bps", "k": "K", "thousand": "K", "m": "M",
                "mm": "M", "million": "M", "b": "B", "bn": "B", "billion": "B", "": ""}


def _to_float(num: str) -> Optional[float]:
    try:
        return float(num.replace(",", ""))
    except ValueError:
        return None


def _normalise(ind: Indicator, number: float, unit: str, had_comma_thousands: bool) -> Optional[Tuple[float, str]]:
    """Convert (number, written unit) to the indicator's base unit. None when the unit does not fit."""
    if ind.unit == "pct":
        return (number, "pct") if unit in ("%", "") else None
    if ind.unit == "pts":
        return (number, "pts") if unit == "" else None
    if ind.unit == "K":
        if unit == "K":
            return number, "K"
        if unit == "M":
            return number * 1000.0, "K"
        if unit == "B":
            return number * 1_000_000.0, "K"
        if unit == "":
            return (number / 1000.0 if abs(number) >= 5000 else number), "K"
        return None
    if ind.unit == "M":
        if unit == "M":
            return number, "M"
        if unit == "K":
            return number / 1000.0, "M"
        if unit == "B":
            return number * 1000.0, "M"
        if unit == "":
            if abs(number) >= 100_000:
                return number / 1_000_000.0, "M"
            if abs(number) >= 100:
                return number / 1000.0, "M"       # thousand barrels
            return number, "M"
        return None
    if ind.unit == "rate":
        if unit == "%":
            return number, "level"
        if unit == "bps":
            return number, "bps"
        return None
    return None


def _quantity(ind: Indicator, m: "re.Match", n: str, force_sign: Optional[int] = None) -> Optional[Quantity]:
    raw = _to_float(m.group(f"{n}num"))
    if raw is None:
        return None
    sign = m.group(f"{n}sign") or ""
    neg = sign in _NEG_SIGNS
    unit = _UNIT_NORMAL.get((m.group(f"{n}unit") or "").lower(), "?")
    if unit == "?":
        return None
    value = -raw if neg else raw
    if force_sign is not None and not sign:
        value = abs(raw) * force_sign
    conv = _normalise(ind, value, unit, "," in m.group(f"{n}num"))
    if conv is None:
        return None
    if conv[1] == "bps" and not sign and raw != 0:
        return None                      # "25bp" alone does not say cut or hike: refuse rather than guess
    q = Quantity(conv[0], conv[1])
    return q if _plausible(ind, q) else None


_NUM_RX = re.compile(_num("a_"), re.I)
_RANGE_RX = re.compile(_num("a_") + _RANGE_SEP + _num("b_"), re.I)


def parse_quantity(ind: Indicator, text: str, allow_range: bool = True) -> Optional[Quantity]:
    """
    Parse one figure such as '3.4%', '-33K', '(0.3%)', '1.2M', '+0.3% ', '4.25-4.50%' or '3.1% to 3.3%'
    in the units of `ind`. Ranges become their midpoint (low/high kept). Returns None if it cannot be
    parsed, the unit does not fit the indicator, or the value is implausible for it.
    """
    text = (text or "").strip()
    if allow_range:
        rm = _RANGE_RX.fullmatch(text)
        if rm:
            lo, hi = _quantity(ind, rm, "a_"), _quantity(ind, rm, "b_")
            # "3.1-3.3%": the unit sits on the last number only
            if lo is None and rm.group("a_unit") is None:
                unit_text = rm.group("b_unit") or ""
                lo_raw = _to_float(rm.group("a_num"))
                if lo_raw is not None:
                    sign = -1 if (rm.group("a_sign") in _NEG_SIGNS) else 1
                    conv = _normalise(ind, sign * lo_raw, _UNIT_NORMAL.get(unit_text.lower(), "?"), False)
                    lo = Quantity(conv[0], conv[1]) if conv else None
            if lo is None or hi is None or lo.kind != hi.kind or lo.value > hi.value:
                return None
            q = Quantity((lo.value + hi.value) / 2.0, lo.kind, lo.value, hi.value)
            return q if _plausible(ind, q) else None
    m = _NUM_RX.fullmatch(text)
    if not m:
        return None
    q = _quantity(ind, m, "a_")
    return q if q is not None and _plausible(ind, q) else None


def _range_quantity(ind: Indicator, m: "re.Match", a: str, b: str) -> Optional[Quantity]:
    """Midpoint Quantity of a range written as two numbers; the unit may sit on the last number only ("3.1-3.3%")."""
    lo, hi = _quantity(ind, m, a), _quantity(ind, m, b)
    if lo is None and m.group(f"{a}unit") is None and hi is not None:
        raw = _to_float(m.group(f"{a}num"))
        if raw is not None:
            sign = -1 if m.group(f"{a}sign") in _NEG_SIGNS else 1
            conv = _normalise(ind, sign * raw, _UNIT_NORMAL.get((m.group(f"{b}unit") or "").lower(), "?"), False)
            lo = Quantity(conv[0], conv[1]) if conv else None
    if lo is None or hi is None or lo.kind != hi.kind or lo.value > hi.value:
        return None
    q = Quantity((lo.value + hi.value) / 2.0, lo.kind, lo.value, hi.value)
    return q if _plausible(ind, q) else None


def _plausible(ind: Indicator, q: Quantity) -> bool:
    if q.kind == "bps":
        return abs(q.value) <= 300
    lo, hi = ind.plausible
    return lo <= q.value <= hi


# ═══════════════════════════════════════════════════════════════
#  Result type
# ═══════════════════════════════════════════════════════════════

# Direction of each leg when the surprise is HAWKISH; a dovish surprise flips every leg.
_USD_FULL = (("USD/DXY", "UP", "core"), ("US 2y yield", "UP", "core"), ("US 10y yield", "UP", "core"),
             ("ES", "DOWN", "regime-dependent"), ("NQ", "DOWN", "regime-dependent"),
             ("GOLD", "DOWN", "regime-dependent"), ("BTC", "DOWN", "regime-dependent"))
_USD_GROWTH = (("USD/DXY", "UP", "core"), ("US 2y yield", "UP", "core"), ("US 10y yield", "UP", "core"),
               ("GOLD", "DOWN", "regime-dependent"))
_LOCAL = lambda ccy: ((f"{ccy} vs USD", "UP", "core"), (f"{ccy} 2y yield", "UP", "core"),  # noqa: E731
                      (f"{ccy} 10y yield", "UP", "core"))
_FLIP = {"UP": "DOWN", "DOWN": "UP"}


def impact_map(ind: Indicator, country: str, hawkish: bool) -> List[dict]:
    """Instrument-level direction for a hawkish (True) or dovish (False) surprise. Empty when not applicable."""
    if ind.template == "energy":
        # builds are bearish for oil, draws bullish; only meaningful for US crude (EIA)
        if country != "USD":
            return []
        return [{"instrument": "OIL", "direction": "DOWN" if hawkish else "UP", "conviction": "regime-dependent"}]
    if country == "USD":
        legs = _USD_FULL if ind.template in ("inflation", "unemployment", "rate") else _USD_GROWTH
    else:
        legs = _LOCAL(country)
    return [{"instrument": name, "direction": d if hawkish else _FLIP[d], "conviction": conv} for name, d, conv in legs]


@dataclass
class DataRelease:
    indicator: str
    name: str
    country: str
    period: Optional[str]
    unit: str
    actual: float
    forecast: float
    previous: Optional[float]
    surprise: float                       # actual - forecast, in `unit` (bps for rate decisions)
    relative: Optional[float]             # surprise / |forecast|, None when forecast is 0
    z: float                              # surprise / typical_miss
    magnitude: str                        # NONE (in line) | SMALL | MEDIUM | LARGE
    tag: str                              # HOT / COOL / STRONG / WEAK / HIGH / LOW / BUILD / DRAW / HIGHER / LOWER / IN LINE
    bias: str                             # HAWKISH | DOVISH | BEARISH_OIL | BULLISH_OIL | NEUTRAL
    impact: List[dict] = field(default_factory=list)
    line: str = ""
    forecast_source: str = "headline"     # "headline" | "calendar"
    previous_revised_from: Optional[float] = None
    forecast_range: Optional[Tuple[float, float]] = None
    source_text: str = ""

    @property
    def actionable(self) -> bool:
        return self.magnitude != "NONE" and self.bias != "NEUTRAL"

    @property
    def key(self) -> tuple:
        return (self.indicator, self.country, round(self.actual, 6))

    def to_dict(self) -> dict:
        return {
            "type": "DATA_RELEASE", "indicator": self.indicator, "name": self.name, "country": self.country,
            "period": self.period, "unit": self.unit, "actual": self.actual, "forecast": self.forecast,
            "previous": self.previous, "surprise": self.surprise, "relative": self.relative, "z": self.z,
            "magnitude": self.magnitude, "tag": self.tag, "bias": self.bias, "impact": self.impact,
            "line": self.line, "forecast_source": self.forecast_source,
            "previous_revised_from": self.previous_revised_from,
            "forecast_range": list(self.forecast_range) if self.forecast_range else None,
            "actionable": self.actionable,
        }


def _fmt_num(v: float, min_decimals: int = 0) -> str:
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    if s in ("-0", ""):
        s = "0"
    if min_decimals:
        whole, _, frac = s.partition(".")
        s = f"{whole}.{frac.ljust(min_decimals, '0')}"
    return s


_VALUE_FMT = {"pct": ("%", 1), "K": ("K", 0), "M": ("M", 1), "pts": ("", 1), "rate": ("%", 2)}
_DIFF_FMT = {"pct": ("pp", 1), "K": ("K", 0), "M": ("M", 1), "pts": ("pts", 1), "rate": ("bps", 0)}


def fmt_value(v: float, ind: Indicator) -> str:
    unit, dec = _VALUE_FMT[ind.unit]
    return f"{_fmt_num(v, dec)}{unit}"


def fmt_diff(d: float, ind: Indicator) -> str:
    unit, dec = _DIFF_FMT[ind.unit]
    return f"{'+' if d > 0 else ''}{_fmt_num(d, dec)}{unit}"


def compute_release(ind: Indicator, country: str, period: Optional[str], actual: float, forecast: float,
                    previous: Optional[float] = None, forecast_source: str = "headline",
                    previous_revised_from: Optional[float] = None,
                    forecast_range: Optional[Tuple[float, float]] = None, source_text: str = "",
                    actual_kind: str = "", forecast_kind: str = "") -> Optional[DataRelease]:
    """Build the DATA_RELEASE for already-parsed numbers. None when the pair cannot be compared safely."""
    if ind.unit == "rate":
        if actual_kind != forecast_kind:
            return None                                       # a level cannot be compared with a change
        diff = (actual - forecast) * (100.0 if actual_kind == "level" else 1.0)         # bps
    else:
        diff = actual - forecast
    diff = round(diff, 6)
    z = round(diff / ind.typical_miss, 6)
    relative = round(diff / abs(forecast), 4) if (forecast and ind.unit != "rate") else None
    az = abs(z)
    magnitude = "NONE" if az < INLINE_Z else "SMALL" if az < SMALL_Z else "MEDIUM" if az < MEDIUM_Z else "LARGE"

    if magnitude == "NONE":
        tag, bias = "IN LINE", "NEUTRAL"
    else:
        higher = diff > 0
        tag = ind.up_tag if higher else ind.down_tag
        hawkish = higher == ind.hawkish_if_higher
        if ind.template == "energy":
            bias = "BEARISH_OIL" if hawkish else "BULLISH_OIL"
        else:
            bias = "HAWKISH" if hawkish else "DOVISH"

    impact: List[dict] = []
    if bias in ("HAWKISH", "DOVISH"):
        impact = impact_map(ind, country, bias == "HAWKISH")
    elif bias in ("BEARISH_OIL", "BULLISH_OIL"):
        impact = impact_map(ind, country, bias == "BEARISH_OIL")

    label = (f"{country} " if country != "USD" else "") + ind.name + (f" {period}" if period else "")

    def fmt(v: float) -> str:
        return f"{_fmt_num(v)}bps" if actual_kind == "bps" else fmt_value(v, ind)

    fmt_a, fmt_f = fmt(actual), fmt(forecast)
    prev_txt = ""
    if previous is not None:
        prev_txt = f" (prev {fmt(previous)}"
        if previous_revised_from is not None:
            prev_txt += f", revised from {fmt(previous_revised_from)}"
        prev_txt += ")"
    range_txt = f" [consensus range {_fmt_num(forecast_range[0])}-{_fmt_num(forecast_range[1])}]" if forecast_range else ""
    bias_txt = {"HAWKISH": "hawkish", "DOVISH": "dovish", "BEARISH_OIL": "bearish oil", "BULLISH_OIL": "bullish oil",
                "NEUTRAL": "no directional edge"}[bias]
    if magnitude == "NONE":
        line = f"{label} {fmt_a} vs {fmt_f} exp{prev_txt}{range_txt}: IN LINE -> {bias_txt}"
    else:
        line = f"{label} {fmt_a} vs {fmt_f} exp{prev_txt}{range_txt}: {tag} {fmt_diff(diff, ind)} -> {bias_txt}"
    if forecast_source == "calendar":
        line += " [forecast from calendar]"

    return DataRelease(
        indicator=ind.key, name=ind.name, country=country, period=period,
        unit={"pct": "pp", "K": "K", "M": "M", "pts": "pts", "rate": "bps"}[ind.unit],
        actual=actual, forecast=forecast, previous=previous, surprise=diff, relative=relative, z=round(z, 3),
        magnitude=magnitude, tag=tag, bias=bias, impact=impact, line=line, forecast_source=forecast_source,
        previous_revised_from=previous_revised_from, forecast_range=forecast_range, source_text=source_text[:200],
    )


# ═══════════════════════════════════════════════════════════════
#  Headline parsing
# ═══════════════════════════════════════════════════════════════

_VS = r"(?:vs\.?|versus|v\.?|compared (?:with|to)|against)"
# "ACTUAL vs FORECAST [marker]" with the first figure possibly a range-free point
_R1 = re.compile(
    r"(?<![\w.])" + _num("act_") + r"(?:" + _RANGE_SEP + _num("actb_") + r")?(?P<mid>[^;|\n\d]{0,28}?)\b" + _VS + r"\s*"
    + r"(?:" + _num("fa_") + _RANGE_SEP + _num("fb_") + r"|" + _num("fc_") + r")"
    + r"(?:\s*[,;(]?\s*(?P<marker>" + _MARKER_EXP + "|" + _MARKER_PREV + r")\b)?",
    re.I)  # marker = what the second figure is: a consensus (exp/est/...) or the previous value
_PERIOD_RX = [(n, rx) for n, rx in _PERIODS]

_NUM_LABEL = r"\s*[:=]?\s*"
_LBL_ACTUAL = re.compile(r"\bactual\b" + _NUM_LABEL + _num("n_"), re.I)
_LBL_FC = re.compile(r"\b" + _MARKER_EXP + r"\b" + _NUM_LABEL + _num("n_"), re.I)
_LBL_PREV = re.compile(r"\b(?:prev\w*|prior)\b\.?" + _NUM_LABEL + r"(?:rev\w*\.?\s*(?:to|from|down to|up to)?\s*)?" + _num("n_"), re.I)
_PREV_REV = re.compile(
    r"\b(?:prev\w*|prior)\b[^;|\n]{0,12}?\brevised\b\s*(?:down |up |lower |higher )?(?:to\s*" + _num("new_")
    + r"(?:\s*from\s*" + _num("old_") + r")?|from\s*" + _num("old2_") + r"\s*to\s*" + _num("new2_") + r")", re.I)
_FC_AFTER = re.compile(_num("n_") + r"\s*" + _MARKER_EXP + r"\b", re.I)
_PREV_AFTER = re.compile(_num("n_") + r"\s*" + _MARKER_PREV + r"\b", re.I)
_CORE_OF = {"CPI": "CORE_CPI", "PCE": "CORE_PCE", "PPI": "CORE_PPI", "RETAIL": "CORE_RETAIL"}
_HEADLINE_OF = {v: k for k, v in _CORE_OF.items()}
# a figure introduced by a forecaster / preview / recap is not a release
_FORECASTER_WORDS = re.compile(
    r"\b(?:expects?|expected to|sees|forecasts?|forecasting|preview|whisper|next week|tomorrow|recap|last month|"
    r"ahead of|projects?|projected|predicts?)\b", re.I)
# sub-series that share a name with an indicator but are not it
_SUBSERIES = re.compile(r"prices? (?:paid|received|index)|price index|deflator|gasoline|distillates?|cushing|"
                        r"private payrolls?|government payrolls?|manufacturing payrolls?|employment index|new orders|"
                        r"personal spending|consumer spending", re.I)
_DEFLATOR = re.compile(r"\bdeflator\b|personal spending|consumer spending", re.I)
_REVISION_BEFORE = re.compile(r"\b(?:revis\w*|prior|previous|prev)\b[^;|\n]{0,20}$", re.I)


def _norm_text(text: str) -> str:
    t = (text or "").replace("’", "'").replace(" ", " ")
    return re.sub(r"\s+", " ", t).strip()


def _group_quantity(ind: Indicator, m: "re.Match", n: str) -> Optional[Quantity]:
    return _quantity(ind, m, n)


def _statements(text: str) -> List[dict]:
    """Raw (actual, forecast, previous) statements with their positions, before indicator resolution."""
    out: List[dict] = []
    for m in _R1.finditer(text):
        out.append({"m": m, "start": m.start(), "end": m.end(), "style": "vs"})
    if not out:                                                    # labelled style: ACTUAL x (FORECAST y, PREVIOUS z)
        am = _LBL_ACTUAL.search(text)
        if am:
            out.append({"m": am, "start": am.start(), "end": am.end(), "style": "label"})
    return out


def parse_headline(text: str, calendar=None, now: Optional[float] = None) -> List[DataRelease]:
    """
    Releases found in a headline, as DataRelease objects. `calendar` (anything with
    `find_event(indicator_key, country, period, now)` returning an object with `.forecast` and
    `.previous` strings) supplies a missing forecast. Returns [] when nothing safe can be said.
    """
    text = _norm_text(text)
    if not text:
        return []
    bls = _parse_bls(text, calendar, now)
    if bls is not None:
        return bls
    if re.search(r"\badp\b", text, re.I):
        return []                                                   # ADP is not NFP

    stmts = _statements(text)
    releases: List[DataRelease] = []
    prev_end = 0
    carried: Optional[Indicator] = None
    for idx, st in enumerate(stmts):
        m = st["m"]
        vs_figure = False
        actual_hi = None
        next_start = stmts[idx + 1]["start"] if idx + 1 < len(stmts) else len(text)
        a_start = m.start("act_sign") if st["style"] == "vs" else m.start("n_sign")
        ctx = text[prev_end:a_start]
        ind = detect_indicator(ctx)
        if ind is None and carried is not None:
            # No indicator named between the statements. Carry the previous one only when the gap is just
            # punctuation / a period marker, or a bare "core" / "headline" switching variant; any other word
            # (spending, prices paid, gasoline...) names a different series we do not know.
            words = re.sub(r"y/y|m/m|q/q|yoy|mom|qoq|[^a-z ]", " ", ctx.lower()).split()
            if not words:
                ind = carried
            elif words == ["core"] and carried.key in _CORE_OF:
                ind = _BY_KEY[_CORE_OF[carried.key]]
            elif words == ["headline"] and carried.key in _HEADLINE_OF:
                ind = _BY_KEY[_HEADLINE_OF[carried.key]]
        if ind is None or _FORECASTER_WORDS.search(ctx) or (ind.template != "inflation" and _SUBSERIES.search(ctx)) \
                or (ind.template == "inflation" and _DEFLATOR.search(ctx)):
            prev_end = st["end"]
            continue
        carried = ind
        # skip revisions of older data: the figure sits right after "revised" / "prior" / "previous"
        if _REVISION_BEFORE.search(ctx):
            prev_end = st["end"]
            continue

        country = detect_country(text, ind)
        if country is None:
            prev_end = st["end"]
            continue

        if st["style"] == "vs":
            if m.group("actb_num") is not None:                     # a range as the ACTUAL: only a policy-rate target range
                actual = _range_quantity(ind, m, "act_", "actb_") if ind.unit == "rate" else None
                actual_hi = actual.high if actual is not None else None
            else:
                actual = _quantity(ind, m, "act_")
            if actual is None:
                prev_end = st["end"]
                continue
            fc_range: Optional[Tuple[float, float]] = None
            marker = (m.group("marker") or "").lower()
            if m.group("fa_num") is not None:
                fq = _range_quantity(ind, m, "fa_", "fb_")
                fc = Quantity(fq.value, fq.kind) if fq is not None else None
                fc_range = (fq.low, fq.high) if fq is not None else None
            else:
                fc = _quantity(ind, m, "fc_")
            vs_figure = True
            is_prev_marker = bool(re.match(_MARKER_PREV, marker)) if marker else False
            mid = m.group("mid") or ""
            period = detect_period(mid) or detect_period(text[prev_end:a_start]) or None
            # a "vs X prior" is not a consensus: treat as previous, forecast unknown
            previous: Optional[Quantity] = None
            revised_from: Optional[float] = None
            if is_prev_marker:
                previous, fc, fc_range = fc, None, None
            elif not marker:
                fc = None                                            # no consensus marker: could be anything
            tail = text[st["end"]:next_start][:80]
            actual_ok = actual is not None
        else:
            actual = _quantity(ind, m, "n_")
            period = detect_period(text[prev_end:a_start + 60]) or None
            fc, fc_range, previous, revised_from = None, None, None, None
            tail = text[st["end"]:next_start][:120]
            actual_ok = actual is not None
            fm = _LBL_FC.search(text[m.end():next_start]) or None
            fm2 = _FC_AFTER.search(text[m.end():next_start])
            hit, grp = (fm, "n_") if fm else (fm2, "n_")
            if hit:
                fc = _quantity(ind, hit, grp)
        if not actual_ok:
            prev_end = st["end"]
            continue

        # previous / revision info from the tail
        rv = _PREV_REV.search(text[m.start():next_start])
        if rv:
            new = _quantity(ind, rv, "new_") if rv.group("new_num") else _quantity(ind, rv, "new2_")
            old = _quantity(ind, rv, "old_") if rv.group("old_num") else (_quantity(ind, rv, "old2_") if rv.group("old2_num") else None)
            if new is not None:
                previous = new
                revised_from = old.value if old is not None else None
        elif previous is None:
            pm = _LBL_PREV.search(tail) or _PREV_AFTER.search(tail)
            if pm:
                previous = _quantity(ind, pm, "n_")

        forecast_source = "headline"
        # A second figure after "vs" that is not a consensus is a previous/revised value: never substitute the
        # calendar forecast then (it would compare an old figure with this month's consensus).
        if fc is None and calendar is not None and not vs_figure:
            ev = None
            try:
                ev = calendar.find_event(ind.key, country, period, now)
            except Exception as e:                                   # a calendar problem must never kill the fast path
                logger.debug(f"calendar lookup failed: {e}")
            if ev is not None and ev.forecast:
                fc = parse_quantity(ind, ev.forecast)
                if fc is not None:
                    forecast_source = "calendar"
                    fc_range = None
                    if previous is None and ev.previous:
                        previous = parse_quantity(ind, ev.previous)
        if fc is None:
            logger.debug(f"surprise: no forecast for {ind.key}: {text[:80]}")
            prev_end = st["end"]
            continue
        if actual.kind != fc.kind:
            prev_end = st["end"]
            continue
        if actual_hi is not None and fc_range is None:
            actual = Quantity(actual_hi, actual.kind)         # a target range vs a single level: compare the upper bound
        rel = compute_release(ind, country, period, actual.value, fc.value,
                              previous.value if previous is not None and previous.kind == actual.kind else None,
                              forecast_source, revised_from, fc_range, text,
                              actual_kind=actual.kind, forecast_kind=fc.kind)
        if rel is not None:
            releases.append(rel)
        prev_end = st["end"]
    return releases


# --- BLS headline shapes (verified against the live bls.gov feeds) -----------------

_BLS_CPI = re.compile(
    r"^CPI for all items(?P<core> less food and energy)?\s+(?P<verb>rises|rose|increases|increased|edges up|up|"
    r"falls|fell|decreases|decreased|declines|declined|edges down|down|unchanged)\s*(?:by\s+)?"
    r"(?:(?P<num>\d+(?:\.\d+)?)%)?\s*in\s+(?P<month>[A-Za-z]+)", re.I)
_UP_VERBS = {"rises", "rose", "increases", "increased", "edges up", "up"}
_DOWN_VERBS = {"falls", "fell", "decreases", "decreased", "declines", "declined", "edges down", "down"}
_BLS_PAYROLL = re.compile(
    r"payroll employment\s+(?:\((?P<sgn>[+\-−])(?P<n1>[\d,]+)\)|(?P<verb>rises|rose|increases|increased|edges up|"
    r"falls|fell|decreases|decreased|declines|declined|edges down|changes little|is little changed|unchanged)"
    r"\s*(?:by\s+)?(?P<n2>[\d,]+)?)", re.I)
_BLS_UNEMP = re.compile(r"unemployment rate\s*(?:\(|[a-z ]*?\bat\s+)(?P<u>\d{1,2}(?:\.\d)?)%", re.I)


def _parse_bls(text: str, calendar, now: Optional[float]) -> Optional[List[DataRelease]]:
    """BLS headlines carry actuals only; consensus comes from the calendar. None = not a BLS-shaped headline."""
    m = _BLS_CPI.match(text)
    if m:
        verb = m.group("verb").lower()
        if verb == "unchanged" or m.group("num") is None and verb != "unchanged":
            value = 0.0 if verb == "unchanged" else None
        else:
            value = float(m.group("num")) * (-1.0 if verb in _DOWN_VERBS else 1.0)
        if value is None:
            return []
        ind = _BY_KEY["CORE_CPI" if m.group("core") else "CPI"]
        return _from_actual_only(ind, "USD", "m/m", value, "pct", calendar, now, text)
    if re.match(r"^(?:both )?payroll employment|^total nonfarm payroll", text, re.I):
        out: List[DataRelease] = []
        pm = _BLS_PAYROLL.search(text)
        if pm:
            if pm.group("n1"):
                n = float(pm.group("n1").replace(",", "")) / 1000.0
                n = -n if pm.group("sgn") in ("-", "−") else n
            elif pm.group("n2"):
                n = float(pm.group("n2").replace(",", "")) / 1000.0
                n = -n if pm.group("verb").lower() in _DOWN_VERBS else n
            else:
                n = None                                              # "changes little": no figure
            if n is not None:
                out += _from_actual_only(_BY_KEY["NFP"], "USD", None, n, "K", calendar, now, text)
        um = _BLS_UNEMP.search(text)
        if um:
            out += _from_actual_only(_BY_KEY["UNEMPLOYMENT"], "USD", None, float(um.group("u")), "pct", calendar, now, text)
        return out
    return None


def _from_actual_only(ind: Indicator, country: str, period: Optional[str], actual: float, kind: str,
                      calendar, now: Optional[float], text: str) -> List[DataRelease]:
    q = Quantity(actual, kind)
    if not _plausible(ind, q) or calendar is None:
        return []
    try:
        ev = calendar.find_event(ind.key, country, period, now)
    except Exception as e:
        logger.debug(f"calendar lookup failed: {e}")
        return []
    if ev is None or not ev.forecast:
        return []
    fc = parse_quantity(ind, ev.forecast)
    if fc is None or fc.kind != q.kind:
        return []
    prev = parse_quantity(ind, ev.previous) if ev.previous else None
    rel = compute_release(ind, country, period, actual, fc.value,
                          prev.value if prev is not None else None, "calendar", None, None, text,
                          actual_kind=q.kind, forecast_kind=fc.kind)
    return [rel] if rel else []


# ═══════════════════════════════════════════════════════════════
#  Calendar events that carry an actual
# ═══════════════════════════════════════════════════════════════

def release_from_event(event) -> Optional[DataRelease]:
    """
    DATA_RELEASE for a calendar event that has actual and forecast (a feed that publishes actuals; the
    free feed currently used does not). None when the title is unknown or any figure is unparseable.
    """
    if not (event.actual and event.forecast):
        return None
    cls = classify_title(event.title)
    if cls is None:
        return None
    ind, period = cls
    actual, fc = parse_quantity(ind, event.actual), parse_quantity(ind, event.forecast)
    if actual is None or fc is None or actual.kind != fc.kind:
        return None
    prev = parse_quantity(ind, event.previous) if event.previous else None
    return compute_release(ind, event.country, period, actual.value, fc.value,
                           prev.value if prev is not None and prev.kind == actual.kind else None,
                           "calendar", None, (fc.low, fc.high) if fc.low is not None else None,
                           event.title, actual_kind=actual.kind, forecast_kind=fc.kind)


def analyze(text: str, calendar=None, now: Optional[float] = None) -> List[DataRelease]:
    """Public entry point used on the fast path. Never raises."""
    try:
        return parse_headline(text, calendar, now)
    except Exception as e:                  # a parser bug must not take the headline pipeline down
        logger.warning(f"surprise parser error on {text[:80]!r}: {e}")
        return []


class ReleaseDeduper:
    """Suppress the same figure arriving from several sources (FinancialJuice, BLS, investingLive...)."""

    def __init__(self, window_sec: float = 1800.0, clock: Callable[[], float] = None):
        import time
        self.window_sec = window_sec
        self._clock = clock or time.time
        self._seen: Dict[tuple, float] = {}

    def is_new(self, release: DataRelease) -> bool:
        now = self._clock()
        for k in [k for k, t in self._seen.items() if now - t > self.window_sec]:
            del self._seen[k]
        if release.key in self._seen:
            return False
        self._seen[release.key] = now
        return True
