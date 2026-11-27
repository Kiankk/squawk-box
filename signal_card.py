# signal_card.py
"""
Fundamental signal cards.

A card is the product for a discretionary, fundamentals-driven trader: for one tradeable headline or
DATA_RELEASE it states what happened, which assets are affected and in which direction, why, over what
horizon, how sure we are, how reliable the source is, what would make the call wrong, and which recent
cards disagree with it.

Three producers fill the same structure:

  * release_card   DATA_RELEASE (surprise.py): legs come from the release's own impact map.
  * llm_card       the LLM answered with assets, thesis, horizon and invalidation (llm_engine.py).
  * rules_card     deterministic path: the macro playbook (squawkbox/data/macro_playbook.toml) maps
                   headline text to a theme and pole; thesis, horizon and invalidation are templated.
                   Used when the LLM is unreachable or did not name assets.

`CardEngine` keeps recent cards in memory and does two things on every add / headline:

  * conflicts      an earlier active card with the opposite direction on the same asset is listed in
                   `conflicts` on both cards.
  * invalidation   a headline that retracts (denial, correction) or contradicts (opposite polarity on
                   the same story) an earlier card within the invalidation window marks that card
                   `invalidated` and says why. A weaker-source contradiction is recorded as a
                   `challenge` instead.

The playbook is a maintainers' rule of thumb and regime dependent: it is documentation of a claim, and
the track record (track_record.py) is what measures it. Nothing here predicts a price.
"""

import hashlib
import logging
import os
import re
import time
import tomllib
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from importlib import resources
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import dedup
import filters

logger = logging.getLogger("squawkbox.cards")

HORIZONS = ("immediate", "intraday", "swing")
DIRECTIONS = ("UP", "DOWN", "WATCH")           # WATCH = named but no direction: shown, never tracked
CONVICTIONS = ("core", "regime-dependent", "model")
ORIGINS = ("data_release", "llm", "rules", "filing", "watchlist")
_FLIP = {"UP": "DOWN", "DOWN": "UP"}


# ═══════════════════════════════════════════════════════════════
#  Configuration
# ═══════════════════════════════════════════════════════════════

def _env_float(name: str, default: float) -> float:
    try:
        raw = os.getenv(name, "").strip()
        return float(raw) if raw else default
    except ValueError:
        logger.warning(f"Ignoring invalid {name}={os.getenv(name)!r}")
        return default


@dataclass
class CardConfig:
    enabled: bool = True
    min_confidence: float = 0.60          # LLM cards below this are dropped
    rules_min_reliability: float = 0.60   # a rules card needs a source this reliable, or two confirmations
    filings_min_severity: int = 3         # an 8-K for a ticker NOT on a watchlist needs this severity to make a card
    invalidation_window_min: float = 30.0
    conflict_window_min: float = 60.0

    @classmethod
    def from_env(cls) -> "CardConfig":
        return cls(
            enabled=os.getenv("SQUAWK_CARDS", "1").strip().lower() not in ("0", "false", "no", "off"),
            min_confidence=max(0.0, min(1.0, _env_float("SQUAWK_CARD_MIN_CONFIDENCE", 0.60))),
            rules_min_reliability=max(0.0, min(1.0, _env_float("SQUAWK_CARD_RULES_MIN_RELIABILITY", 0.60))),
            filings_min_severity=int(max(1, min(3, _env_float("SQUAWK_FILINGS_MIN_SEVERITY", 3)))),
            invalidation_window_min=max(1.0, _env_float("SQUAWK_CARD_INVALIDATION_WINDOW_MIN", 30.0)),
            conflict_window_min=max(1.0, _env_float("SQUAWK_CARD_CONFLICT_WINDOW_MIN", 60.0)),
        )


# ═══════════════════════════════════════════════════════════════
#  Assets
# ═══════════════════════════════════════════════════════════════

ASSET_LABELS = {
    "ES": "S&P 500 futures", "NQ": "Nasdaq 100 futures", "SPY": "S&P 500 ETF",
    "US2Y": "US 2y yield", "US10Y": "US 10y yield", "DXY": "US Dollar Index",
    "GOLD": "Gold", "OIL": "WTI crude", "BTC": "Bitcoin", "ETH": "Ether",
}
CCY = ("EUR", "GBP", "JPY", "CAD", "AUD", "NZD", "CHF")
for _c in CCY:
    ASSET_LABELS[_c] = f"{_c} vs USD"
    ASSET_LABELS[f"{_c}2Y"] = f"{_c} 2y yield"
    ASSET_LABELS[f"{_c}10Y"] = f"{_c} 10y yield"

_KIND = {"ES": "index", "NQ": "index", "SPY": "index", "US2Y": "rate", "US10Y": "rate", "DXY": "fx",
         "GOLD": "commodity", "OIL": "commodity", "BTC": "crypto", "ETH": "crypto"}

_NAME_ALIASES = {
    "USD/DXY": "DXY", "DXY": "DXY", "US 2Y YIELD": "US2Y", "US 10Y YIELD": "US10Y",
    "US2Y": "US2Y", "US10Y": "US10Y", "ES": "ES", "NQ": "NQ", "SPY": "SPY", "GOLD": "GOLD", "OIL": "OIL",
    "BTC": "BTC", "ETH": "ETH",
}
_TICKER_RX = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")
_VS_USD = re.compile(r"^([A-Z]{3}) VS USD$")
_CCY_YIELD = re.compile(r"^([A-Z]{3}) (2|10)Y YIELD$")


def canon_asset(name) -> Optional[str]:
    """Canonical asset id for a name used by surprise.py, the LLM or the playbook; None when unknown."""
    if not isinstance(name, str):
        return None
    n = " ".join(name.strip().upper().split())
    if not n:
        return None
    if n in _NAME_ALIASES:
        return _NAME_ALIASES[n]
    m = _VS_USD.match(n)
    if m and m.group(1) in CCY:
        return m.group(1)
    m = _CCY_YIELD.match(n)
    if m and m.group(1) in CCY:
        return f"{m.group(1)}{m.group(2)}Y"
    if n in ASSET_LABELS:
        return n
    if n.startswith("TICKER:") and _TICKER_RX.match(n[7:]):
        return n
    if n.startswith("SECTOR:") and re.fullmatch(r"[A-Z_]{2,20}", n[7:]):
        return n
    return None


def asset_kind(asset: str) -> str:
    if asset.startswith("TICKER:"):
        return "ticker"
    if asset.startswith("SECTOR:"):
        return "sector"
    if asset in _KIND:
        return _KIND[asset]
    if asset in CCY:
        return "fx"
    return "rate"                       # CCY2Y / CCY10Y


def asset_label(asset: str) -> str:
    if asset.startswith("TICKER:"):
        return asset[7:]
    if asset.startswith("SECTOR:"):
        return asset[7:].replace("_", " ").title() + " sector"
    return ASSET_LABELS.get(asset, asset)


def make_leg(asset: str, direction: str, conviction: str = "regime-dependent") -> Optional[dict]:
    asset = canon_asset(asset)
    direction = str(direction or "").strip().upper()
    if asset is None or direction not in DIRECTIONS:
        return None
    if conviction not in CONVICTIONS:
        conviction = "model"
    import price_feed
    return {"asset": asset, "label": asset_label(asset), "kind": asset_kind(asset), "direction": direction,
            "conviction": conviction, "priced": price_feed.bars_source(asset) is not None}


# ═══════════════════════════════════════════════════════════════
#  Playbook
# ═══════════════════════════════════════════════════════════════

@dataclass
class Theme:
    name: str
    label: str
    pos_name: str
    neg_name: str
    horizon: str
    base_confidence: float
    pos_why: str
    neg_why: str
    invalidation: str
    legs: List[dict]
    us_only: bool = False           # legs are US assets: refused for a headline about a non-US economy


@dataclass
class Trigger:
    id: str
    theme: str
    pole: str                       # "pos" | "neg"
    categories: Tuple[str, ...]
    rx: "re.Pattern"


@dataclass
class SectorRule:
    name: str
    etf: str
    rx: "re.Pattern"


class Playbook:
    """The parsed macro playbook. Load with Playbook.load(); pure and offline."""

    def __init__(self, data: dict):
        self.version = int(data.get("version", 1))
        self.default_window_min = float(data.get("default_window_min", 30))
        self.themes: Dict[str, Theme] = {}
        for name, t in (data.get("themes") or {}).items():
            legs = []
            for leg in t["legs"]:
                if canon_asset(leg["asset"]) != leg["asset"] or leg["direction"] not in _FLIP:
                    raise ValueError(f"playbook theme {name}: bad leg {leg}")
                legs.append(dict(leg))
            if t["horizon"] not in HORIZONS:
                raise ValueError(f"playbook theme {name}: bad horizon {t['horizon']}")
            self.themes[name] = Theme(
                name=name, label=t["label"], pos_name=t["pos_name"], neg_name=t["neg_name"], horizon=t["horizon"],
                base_confidence=float(t["base_confidence"]), pos_why=t["pos_why"], neg_why=t["neg_why"],
                invalidation=t["invalidation"], legs=legs, us_only=bool(t.get("us_only", False)))
        self.triggers: List[Trigger] = []
        for t in data.get("triggers") or []:
            if t["theme"] not in self.themes or t["pole"] not in ("pos", "neg"):
                raise ValueError(f"playbook trigger {t.get('id')}: unknown theme or pole")
            self.triggers.append(Trigger(t["id"], t["theme"], t["pole"], tuple(t.get("categories") or ()),
                                         re.compile(t["pattern"], re.I)))
        self.foreign_rx = re.compile(data["foreign_markers"], re.I) if data.get("foreign_markers") else None
        self.us_rx = re.compile(data.get("us_actors") or data.get("us_markers"), re.I) if (data.get("us_actors") or data.get("us_markers")) else None
        self.us_ref_rx = re.compile(data["us_reference"], re.I) if data.get("us_reference") else None
        self.suppress = [re.compile(x["pattern"], re.I) for x in data.get("suppress") or []]
        self.sectors = [SectorRule(s["name"], s["etf"], re.compile(s["pattern"], re.I))
                        for s in data.get("sectors") or []]

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Playbook":
        if path:
            with open(path, "rb") as f:
                return cls(tomllib.load(f))
        text = resources.files("squawkbox").joinpath("data", "macro_playbook.toml").read_bytes()
        return cls(tomllib.loads(text.decode("utf-8")))

    def legs_for(self, theme: str, pole: str) -> List[dict]:
        t = self.themes[theme]
        return [dict(l) if pole == "pos" else {**l, "direction": _FLIP[l["direction"]]} for l in t.legs]

    def match(self, text: str, categories: Iterable[str]) -> Dict[str, dict]:
        """
        theme -> {"poles": {"pos"|"neg"}, "triggers": [ids]}. A trigger whose match lies entirely inside a span
        already claimed by an earlier trigger is ignored (so "no rate cut" is not also a dovish "rate cut").
        """
        cats = set(categories)
        out: Dict[str, dict] = {}
        text = text or ""
        claimed: List[Tuple[int, int]] = [m.span() for rx in self.suppress for m in rx.finditer(text)]   # not market-moving as phrased
        non_us = bool(self.foreign_rx and self.foreign_rx.search(text) and not self._us_is_actor(text))
        for trig in self.triggers:
            if trig.categories and not (cats & set(trig.categories)):
                continue
            if non_us and self.themes[trig.theme].us_only:
                continue
            new_spans = []
            for m in trig.rx.finditer(text):
                span = m.span()
                if any(a <= span[0] and span[1] <= b for a, b in claimed):
                    continue
                if _NEGATED_BEFORE.search(text[max(0, span[0] - 28):span[0]]):
                    continue                              # "agrees not to use nuclear weapons" is not an escalation
                new_spans.append(span)
            if new_spans:
                claimed.extend(new_spans)
                slot = out.setdefault(trig.theme, {"poles": set(), "triggers": []})
                slot["poles"].add(trig.pole)
                slot["triggers"].append(trig.id)
        return out

    def _us_is_actor(self, text: str) -> bool:
        """The Fed or US data is what the headline is about, not a comparison ("will not follow the Fed", "against the U.S. dollar")."""
        if not self.us_rx:
            return False
        if self.us_ref_rx:
            text = self.us_ref_rx.sub(" ", text)
        return bool(self.us_rx.search(text))

    def named_sectors(self, text: str) -> List[SectorRule]:
        return [s for s in self.sectors if s.rx.search(text or "")]


_playbook: Optional[Playbook] = None


_NEGATED_BEFORE = re.compile(
    r"\b(?:not|never|no\s+longer|without|unlikely\s+to|(?:won|don|doesn|didn|isn|aren|wouldn|can)['\u2019]?t|cannot)\s+(?:\w+\s+){0,2}$", re.I)


def get_playbook() -> Playbook:
    global _playbook
    if _playbook is None:
        _playbook = Playbook.load()
    return _playbook


# ═══════════════════════════════════════════════════════════════
#  Retraction / contradiction detection
# ═══════════════════════════════════════════════════════════════

RETRACTION = re.compile(
    r"\b(?:den(?:y|ies|ied|ying)|denial|retract\w*|walks?\s+back|walked\s+back|backtracks?|backpedal\w*|"
    # a correction OF A REPORT, not a market correction: "issues a correction", "corrects its report", "Correction: ..."
    r"issues?\s+(?:a\s+)?correction|corrects?\s+(?:(?:its|the|an?|his|her|their|earlier|previous|prior)\s+)*"
    r"(?:report|statement|story|headline|comments?|remarks?|figures?|data)|"
    r"(?:report|story|statement|headline|figures?|data)\s+(?:was|were|has\s+been|have\s+been)\s+corrected|"
    r"clarif(?:y|ies|ied)\s+(?:(?:his|her|its|their|the|earlier|previous|prior)\s+)+(?:comments?|remarks?|statements?)|"
    r"not\s+true|(?:report|story|claim|rumou?r|news)s?(?:\s+of\s+[\w\s]{1,40}?)?\s+(?:is|are|was|were)\s+(?:false|untrue|fake)|false\s+(?:reports?|claims?|alarm)|"
    r"falsely\s+(?:reported|claimed)|hoax|debunk\w*|refut\w+|"
    r"(?:dismiss\w*|rejects?)\s+(?:the\s+)?(?:reports?|rumou?rs?|claims?)|rumou?rs?\s+(?:are\s+|is\s+)?(?:false|untrue)|"
    r"no\s+plans?\s+to|misreport\w*|erroneous\w*|in\s+error)\b|^\s*correction\s*[:\u2014-]", re.I)

# "fake news" retracts only when the denier is official: anyone can call a story fake.
FAKE_NEWS = re.compile(r"\bfake\s+news\b", re.I)
_OFFICIAL_SOURCE = re.compile(
    r"white\s+house|federal\s+reserve|\bfed\|treasury|\bbls\|\bbea\|\becb\|\bboj\|\bpboc\|ministry|"
    r"central\s+bank|government|commission|sec\b|department|press\s+office|official", re.I)

# Words that carry no story identity: sharing only these never links two headlines.
_GENERIC = frozenset("""
fed rate rates market markets stock stocks equity report reports says say said news official officials
government president white house trump u.s us bank central data economy economic inflation price prices
oil gold dollar yield yields treasury week day today amid after report reportedly
""".split())
_RETRACTION_TOKENS = frozenset("""
deny deni denies denied denying denial retract walk walked back backtrack backpedal correct corrected correction
clarif clarifies clarified clarification true false fake hoax debunk debunked refute refuted dismiss dismissed
reject rejects plan plans misreport misreported erroneous error
""".split())


# A DATA_RELEASE card is only withdrawn by an explicit revision/correction of the same figure.
RELEASE_REVISION = re.compile(r"\b(?:revis(?:es?|ed|ions?)|corrects?|corrected|corrections?|restates?|restated)\b", re.I)


def _same_indicator(a_title: str, b_title: str) -> bool:
    """Headline vs core-headline (CPI / core CPI) are different indicators."""
    a, b = dedup.tokenize(a_title), dedup.tokenize(b_title)
    return ("core" in a) == ("core" in b)


def _different_figures(a_title: str, b_title: str) -> bool:
    """Both headlines quote numbers and share none: different figures mean different stories (as dedup.similarity)."""
    a = {t for t in dedup.tokenize(a_title) if any(ch.isdigit() for ch in t)}
    b = {t for t in dedup.tokenize(b_title) if any(ch.isdigit() for ch in t)}
    return bool(a and b and not (a & b))


def has_retraction_marker(title: str, official: bool = False) -> bool:
    """Does the headline withdraw or deny a report? `official`: the speaker is an official source (allows "fake news")."""
    title = title or ""
    return bool(RETRACTION.search(title)) or (official and bool(FAKE_NEWS.search(title)))


def is_official_source(label: str, reliability: float = 0.0) -> bool:
    return reliability >= 0.9 or bool(_OFFICIAL_SOURCE.search(label or ""))


def story_overlap(a_title: str, b_title: str) -> Tuple[float, int]:
    """(containment of the smaller token set, number of shared non-generic tokens), retraction words ignored."""
    a = {t for t in dedup.tokenize(a_title) if t not in _RETRACTION_TOKENS}
    b = {t for t in dedup.tokenize(b_title) if t not in _RETRACTION_TOKENS}
    if not a or not b:
        return 0.0, 0
    inter = a & b
    return len(inter) / min(len(a), len(b)), len([t for t in inter if t not in _GENERIC])


# ═══════════════════════════════════════════════════════════════
#  The card
# ═══════════════════════════════════════════════════════════════

def _one_line(text, limit: int = 280) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _iso_ms(ms: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000.0)) + f".{int(ms % 1000):03d}Z"


@dataclass
class SignalCard:
    id: str
    created_ms: float
    headline: str
    category: str
    origin: str
    assets: List[dict]
    thesis: str
    horizon: str
    confidence: float
    invalidation: dict                       # {"text", "window_min", "expires_ms"}
    created_at: str = ""
    headline_id: Optional[str] = None
    url: Optional[str] = None
    headline_category: Optional[str] = None  # the filter category when `category` is DATA_RELEASE
    signal_source: str = ""                  # "llm" | "rules" | "surprise_engine" | "sec_edgar"
    source: str = ""
    source_label: str = ""
    source_reliability: float = 0.0
    confirmations: int = 1
    confirmation_sources: List[str] = field(default_factory=list)
    conflicts: List[dict] = field(default_factory=list)
    challenges: List[dict] = field(default_factory=list)
    status: str = "active"                   # "active" | "invalidated"
    invalidated_at: Optional[float] = None
    invalidated_by: Optional[dict] = None
    playbook: Optional[dict] = None          # {"theme", "pole", "triggers", "rule_of_thumb": True}
    extra: dict = field(default_factory=dict)
    revision: int = 1
    seq: int = 0                             # id of the latest event for this card (set when persisted)

    def __post_init__(self):
        if not self.created_at:
            self.created_at = _iso_ms(self.created_ms)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SignalCard":
        names = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in names})

    @property
    def tracked_legs(self) -> List[dict]:
        return [l for l in self.assets if l["direction"] in _FLIP]


def _invalidation(text: str, window_min: float, created_ms: float) -> dict:
    return {"text": _one_line(text.replace("{window}", f"{window_min:g}")), "window_min": window_min,
            "expires_ms": created_ms + window_min * 60_000.0}


def _card_id(*parts) -> str:
    return "card-" + hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:14]


def _headline_fields(h, created_ms: Optional[float] = None) -> dict:
    return dict(
        created_ms=created_ms if created_ms is not None else (getattr(h, "first_seen_ms", 0) or time.time() * 1000.0),
        headline_id=getattr(h, "id", None), headline=_one_line(getattr(h, "title", ""), 300),
        url=getattr(h, "url", None), source=getattr(h, "source", ""),
        source_label=getattr(h, "source_label", "") or getattr(h, "source_id", ""),
        source_reliability=round(float(getattr(h, "combined_reliability", 0) or getattr(h, "reliability", 0) or 0), 4),
        confirmations=int(getattr(h, "confirmations", 1) or 1),
        confirmation_sources=list(getattr(h, "confirmation_sources", []) or []))


def merge_legs(groups: List[List[dict]]) -> List[dict]:
    """Union of legs; an asset that two groups disagree on is dropped (ambiguous), the stronger conviction wins otherwise."""
    rank = {"core": 2, "regime-dependent": 1, "model": 0}
    by_asset: Dict[str, dict] = OrderedDict()
    banned = set()
    for legs in groups:
        for leg in legs:
            a = leg["asset"]
            if a in banned:
                continue
            cur = by_asset.get(a)
            if cur is None:
                by_asset[a] = leg
            elif cur["direction"] != leg["direction"] and "WATCH" not in (cur["direction"], leg["direction"]):
                banned.add(a)
                del by_asset[a]
            elif rank.get(leg["conviction"], 0) > rank.get(cur["conviction"], 0):
                by_asset[a] = leg
    return list(by_asset.values())


def entity_legs(text: str, tickers: Iterable[str], playbook: Playbook, tone: Optional[float] = None) -> List[dict]:
    """Sector and ticker legs for names the headline mentions; the direction follows the headline's own tone."""
    score = filters.sentiment_score(text) if tone is None else tone
    direction = "UP" if score >= 0.75 else "DOWN" if score <= -0.75 else "WATCH"
    legs = []
    for s in playbook.named_sectors(text):
        leg = make_leg(f"SECTOR:{s.name}", direction, "model")
        if leg:
            legs.append(leg)
    for t in tickers:
        leg = make_leg(f"TICKER:{str(t).upper()}", direction, "model")
        if leg:
            legs.append(leg)
    return legs


def rules_confidence_card(base: float, confirmations: int, reliability: float) -> float:
    """base + 0.05 per extra confirming source (max 2) + 0.10 x (source reliability - 0.5), clamped to [0.30, 0.80]."""
    conf = base + 0.05 * (min(max(confirmations, 1), 3) - 1) + 0.10 * (max(0.0, min(1.0, reliability)) - 0.5)
    return round(max(0.30, min(0.80, conf)), 4)


def rules_card(h, cfg: Optional[CardConfig] = None, playbook: Optional[Playbook] = None,
               created_ms: Optional[float] = None) -> Optional[SignalCard]:
    """
    Deterministic card from the playbook. Same headline in, same card out. Returns None when no theme
    applies, when the headline is a retraction (those only invalidate), or when two poles of a theme
    both match (ambiguous: no call is better than a wrong one).
    """
    cfg = cfg or CardConfig.from_env()
    playbook = playbook or get_playbook()
    title = getattr(h, "title", "") or ""
    if has_retraction_marker(title):
        return None
    reliability = float(getattr(h, "combined_reliability", 0) or getattr(h, "reliability", 0) or 0)
    if reliability < cfg.rules_min_reliability and int(getattr(h, "confirmations", 1) or 1) < 2:
        return None                    # the playbook is crude: do not act on a weak, unconfirmed source
    cats = set(filters.match_categories(title))
    if getattr(h, "category", None):
        cats.add(h.category)
    hits = playbook.match(title, cats)
    hits = {t: v for t, v in hits.items() if len(v["poles"]) == 1}      # ambiguous themes are dropped
    ticker = getattr(h, "ticker", None)
    tickers = list(filters.extract_tickers(title)) + ([ticker] if ticker else [])
    if not hits:
        return None
    primary = max(hits, key=lambda t: playbook.themes[t].base_confidence)
    groups, triggers = [], []
    for name, v in hits.items():
        pole = next(iter(v["poles"]))
        legs = [make_leg(l["asset"], l["direction"], l["conviction"]) for l in playbook.legs_for(name, pole)]
        groups.append([l for l in legs if l])
        triggers.extend(v["triggers"])
    legs = merge_legs(groups + [entity_legs(title, tickers, playbook)])
    if not any(l["direction"] in _FLIP for l in legs):
        return None
    theme = playbook.themes[primary]
    pole = next(iter(hits[primary]["poles"]))
    why = theme.pos_why if pole == "pos" else theme.neg_why
    pole_name = theme.pos_name if pole == "pos" else theme.neg_name
    others = [f"{playbook.themes[t].label} ({playbook.themes[t].pos_name if next(iter(v['poles'])) == 'pos' else playbook.themes[t].neg_name})"
              for t, v in hits.items() if t != primary]
    thesis = f"{theme.label}: {pole_name}. {why}" + (f" Also: {', '.join(others)}." if others else "")
    fields = _headline_fields(h, created_ms)
    window = cfg.invalidation_window_min
    conf = rules_confidence_card(theme.base_confidence, fields["confirmations"], fields["source_reliability"])
    return SignalCard(
        id=_card_id("rules", fields["headline_id"] or title), category=getattr(h, "category", "") or "BREAKING",
        origin="rules", assets=legs, thesis=_one_line(thesis, 420), horizon=theme.horizon, confidence=conf,
        invalidation=_invalidation(theme.invalidation, window, fields["created_ms"]), signal_source="rules",
        playbook={"theme": primary, "pole": pole, "triggers": triggers, "rule_of_thumb": True}, **fields)


def _clean_assets(raw, headline_text: str, extra_tickers: Iterable[str] = ()) -> List[dict]:
    """Validate the assets an LLM named: known ids only; a ticker must actually appear in the headline."""
    legs, seen = [], set()
    if not isinstance(raw, list):
        return legs
    allowed_tickers = {t.upper() for t in extra_tickers}
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        asset = canon_asset(item.get("asset"))
        if asset is None or asset in seen:
            continue
        if asset.startswith("TICKER:"):
            sym = asset[7:]
            if sym not in allowed_tickers and not re.search(rf"(?<![A-Za-z]){re.escape(sym)}(?![A-Za-z])", headline_text):
                continue
        leg = make_leg(asset, item.get("direction"), "model")
        if leg:
            seen.add(asset)
            legs.append(leg)
    return legs


def llm_card(h, signal, cfg: Optional[CardConfig] = None, playbook: Optional[Playbook] = None,
             created_ms: Optional[float] = None) -> Optional[SignalCard]:
    """Card from an LLM signal that carries assets/thesis/horizon/invalidation. None when it names nothing usable."""
    cfg = cfg or CardConfig.from_env()
    playbook = playbook or get_playbook()
    if getattr(signal, "signal_source", "llm") != "llm" or getattr(signal, "urgency", "") == "IGNORE":
        return None
    if signal.confidence < cfg.min_confidence:
        return None
    ticker = getattr(h, "ticker", None)
    legs = _clean_assets(getattr(signal, "assets", None), getattr(h, "title", ""), ([ticker] if ticker else []))
    if not legs or not any(l["direction"] in _FLIP for l in legs):
        return None
    fields = _headline_fields(h, created_ms)
    horizon = str(getattr(signal, "horizon", "") or "").strip().lower()
    if horizon not in HORIZONS:
        horizon = "intraday"
    thesis = _one_line(getattr(signal, "thesis", "") or getattr(signal, "reasoning", ""), 420) or "No thesis provided."
    inv_text = _one_line(getattr(signal, "invalidation", ""), 280) or (
        "A denial or correction from an official source, or a contradicting headline, within {window} min.")
    return SignalCard(
        id=_card_id("llm", fields["headline_id"] or h.title), category=getattr(h, "category", "") or "BREAKING",
        origin="llm", assets=legs, thesis=thesis, horizon=horizon, confidence=round(float(signal.confidence), 4),
        invalidation=_invalidation(inv_text, cfg.invalidation_window_min, fields["created_ms"]),
        signal_source="llm", **fields)


def entity_card(h, cfg: Optional[CardConfig] = None, playbook: Optional[Playbook] = None,
                created_ms: Optional[float] = None) -> Optional[SignalCard]:
    """
    Card for a company: an SEC 8-K (`h.filing`, severity and direction from form8k_items.toml) and/or a watchlist match
    (`h.watchlist_hits`). Needs a resolved ticker: without one there is no asset to name, so no card.

    8-K rules: an amendment (8-K/A) never makes a card; an item that is adverse on its face (bankruptcy, restatement, delisting
    notice, accelerated obligation, impairment) gives DOWN, anything else WATCH (affected, direction unknown). A filing for a
    ticker that is not on a watchlist needs severity >= SQUAWK_FILINGS_MIN_SEVERITY (default 3), because the feed is mostly
    routine paperwork from thousands of companies. Watchlist-only matches take their direction from the headline's tone.
    """
    cfg = cfg or CardConfig.from_env()
    playbook = playbook or get_playbook()
    title = getattr(h, "title", "") or ""
    if has_retraction_marker(title):
        return None
    hits = list(getattr(h, "watchlist_hits", None) or [])
    filing = getattr(h, "filing", None)
    watched = {x["ticker"] for x in hits if x.get("ticker")}
    fields = _headline_fields(h, created_ms)
    window = cfg.invalidation_window_min
    if filing:
        ticker = filing.get("ticker")
        if not ticker or filing.get("amendment") or filing.get("severity", 0) < 1:
            return None
        if ticker not in watched and filing["severity"] < cfg.filings_min_severity:
            return None
        import filings
        table = filings.item_table()
        rule = table.rules.get(filing.get("deciding") or "")
        adverse = filing["lean"] == "adverse"
        leg = make_leg(f"TICKER:{ticker}", "DOWN" if adverse else "WATCH", "core" if adverse else "model")
        if leg is None:
            return None
        also = [i for i in filing["items"] if i["code"] != filing.get("deciding") and i["severity"] > 0]
        thesis = f"{filing['form']} Item {filing['deciding']}: {rule.label if rule else ''}. {rule.why if rule else ''}"
        if also:
            thesis += " Also filed: " + ", ".join(f"Item {i['code']}" for i in also[:4]) + "."
        confidence = rule.confidence if rule else 0.4
        inv = ("An amended filing (8-K/A) or a statement from the company correcting the item, or the news being old "
               "(filed earlier and only now listed), within {window} min.")
        return SignalCard(
            id=_card_id("filing", fields["headline_id"] or title), category="SEC_FILING", origin="filing", assets=[leg],
            thesis=_one_line(thesis, 420), horizon=rule.horizon if rule else "intraday", confidence=round(confidence, 4),
            invalidation=_invalidation(inv, window, fields["created_ms"]), signal_source="sec_edgar",
            extra={"filing": {k: filing[k] for k in ("form", "company", "cik", "items", "severity", "lean", "deciding")},
                   "watchlist_hits": hits}, **fields)
    tickers = [t for t in dict.fromkeys(x["ticker"] for x in hits if x.get("ticker"))]
    if not tickers:
        return None                                     # a theme-only match raised priority but names no asset
    legs = entity_legs(title, tickers, playbook)
    legs = [l for l in legs if l["asset"].startswith("TICKER:")]
    if not legs:
        return None
    names = ", ".join(dict.fromkeys(x["name"] for x in hits))
    tone = {"UP": "positive", "DOWN": "negative", "WATCH": "neutral or unclear"}[legs[0]["direction"]]
    conf = rules_confidence_card(0.45, fields["confirmations"], fields["source_reliability"])
    return SignalCard(
        id=_card_id("watchlist", fields["headline_id"] or title), category=getattr(h, "category", "") or "BREAKING",
        origin="watchlist", assets=legs, thesis=_one_line(f"On your watchlist ({names}). The headline's own tone is {tone}; "
                                                         "no model or playbook judgement of the company-specific impact.", 420),
        horizon="intraday", confidence=conf,
        invalidation=_invalidation("A denial or correction from the company or a contradicting headline within {window} min.",
                                   window, fields["created_ms"]),
        signal_source="watchlist", extra={"watchlist_hits": hits}, **fields)


# Release magnitude -> card confidence. Heuristic, not calibrated: the track record is the check.
_RELEASE_CONFIDENCE = {"SMALL": 0.55, "MEDIUM": 0.70, "LARGE": 0.82}


def release_card(release: dict, h=None, cfg: Optional[CardConfig] = None,
                 created_ms: Optional[float] = None) -> Optional[SignalCard]:
    """Card from an actionable DATA_RELEASE dict (surprise.DataRelease.to_dict()). Legs are the release's impact map."""
    cfg = cfg or CardConfig.from_env()
    if not release.get("actionable"):
        return None
    legs = []
    for item in release.get("impact") or []:
        leg = make_leg(item.get("instrument"), item.get("direction"), item.get("conviction", "regime-dependent"))
        if leg:
            legs.append(leg)
    if not legs:
        return None
    fields = _headline_fields(h, created_ms) if h is not None else dict(
        created_ms=created_ms if created_ms is not None else time.time() * 1000.0, headline_id=None,
        headline=_one_line(release.get("line", ""), 300), url=None, source="CALENDAR", source_label="Economic calendar",
        source_reliability=0.9, confirmations=1, confirmation_sources=[])
    magnitude = release.get("magnitude", "SMALL")
    bias = release.get("bias", "")
    thesis = (f"{release.get('line', '')}. Surprise vs consensus moves expected policy rates "
              f"({bias.lower()}); the legs are the conventional first-order reaction and regime-dependent legs may not follow.")
    if release.get("indicator") and str(bias).endswith("_OIL"):
        thesis = f"{release.get('line', '')}. Inventory surprise vs consensus: the conventional first-order oil reaction."
    inv = ("A revision of the figure, a correction from the statistics agency, or the forecast being a different "
           "consensus than the one used, within {window} min.")
    fields["headline"] = _one_line(release.get("line") or fields["headline"], 300)
    return SignalCard(
        id=_card_id("release", fields["headline_id"] or "cal", release.get("indicator"), release.get("country"),
                    release.get("actual")),
        category="DATA_RELEASE", headline_category=getattr(h, "category", None), origin="data_release", assets=legs,
        thesis=_one_line(thesis, 420), horizon="immediate" if magnitude in ("MEDIUM", "LARGE") else "intraday",
        confidence=_RELEASE_CONFIDENCE.get(magnitude, 0.55),
        invalidation=_invalidation(inv, cfg.invalidation_window_min, fields["created_ms"]),
        signal_source="surprise_engine", extra={"release": {k: release.get(k) for k in (
            "indicator", "name", "country", "period", "unit", "actual", "forecast", "previous", "surprise", "z",
            "magnitude", "tag", "bias", "line", "forecast_source")}}, **fields)


# ═══════════════════════════════════════════════════════════════
#  Engine: conflicts and invalidation
# ═══════════════════════════════════════════════════════════════

Event = Tuple[str, SignalCard]     # ("card" | "card_update", card)


class CardEngine:
    """Bounded in-memory store of recent cards with conflict and invalidation bookkeeping. Single event loop, no locks."""

    def __init__(self, cfg: Optional[CardConfig] = None, max_cards: int = 1000, clock: Callable[[], float] = time.time):
        self.cfg = cfg or CardConfig.from_env()
        self.max_cards = max_cards
        self._clock = clock
        self._cards: "OrderedDict[str, SignalCard]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._cards)

    def get(self, card_id: str) -> Optional[SignalCard]:
        return self._cards.get(card_id)

    def cards(self) -> List[SignalCard]:
        return list(self._cards.values())

    def for_headline(self, headline_id: Optional[str]) -> Optional[SignalCard]:
        if not headline_id:
            return None
        for c in self._cards.values():
            if c.headline_id == headline_id or headline_id in c.extra.get("merged_headline_ids", ()):
                return c
        return None

    def load(self, cards: Iterable[SignalCard]) -> None:
        for c in sorted(cards, key=lambda c: c.created_ms):
            self._store(c)

    def _store(self, card: SignalCard) -> None:
        self._cards[card.id] = card
        self._cards.move_to_end(card.id)
        while len(self._cards) > self.max_cards:
            self._cards.popitem(last=False)

    def add(self, card: SignalCard) -> List[Event]:
        """
        Register a new card. Returns the events to publish: the card, then every earlier card whose conflicts changed.
        A card about a story an active card already covers (same direction on the same assets, same names) is not a new
        card: it is counted as a confirmation of the earlier one and only that card's update is returned.
        """
        same = self.find_same_story(card)
        if same is not None:
            self.merge_confirmation(same, card)
            return [("card_update", same)]
        events: List[Event] = []
        window = self.cfg.conflict_window_min * 60_000.0
        mine = {l["asset"]: l for l in card.assets if l["direction"] in _FLIP}
        touched: Dict[str, SignalCard] = {}
        for other in self._cards.values():
            if other.status != "active" or other.id == card.id:
                continue
            if abs(card.created_ms - other.created_ms) > window:
                continue
            for leg in other.assets:
                m = mine.get(leg["asset"])
                if m is None or leg["direction"] not in _FLIP or m["direction"] == leg["direction"]:
                    continue
                if not any(c["card_id"] == other.id and c["asset"] == leg["asset"] for c in card.conflicts):
                    card.conflicts.append({"card_id": other.id, "asset": leg["asset"], "headline": other.headline,
                                           "direction": leg["direction"], "confidence": other.confidence,
                                           "created_ms": other.created_ms})
                if not any(c["card_id"] == card.id and c["asset"] == leg["asset"] for c in other.conflicts):
                    other.conflicts.append({"card_id": card.id, "asset": leg["asset"], "headline": card.headline,
                                            "direction": m["direction"], "confidence": card.confidence,
                                            "created_ms": card.created_ms})
                    other.revision += 1
                    touched[other.id] = other
        self._store(card)
        events.append(("card", card))
        events.extend(("card_update", c) for c in touched.values())
        return events

    def find_same_story(self, card: SignalCard) -> Optional[SignalCard]:
        """An active card in the conflict window that says the same thing about the same story, or None."""
        if card.origin == "data_release":
            return None                                # releases are deduplicated by figure (surprise.ReleaseDeduper)
        window = self.cfg.conflict_window_min * 60_000.0
        mine = {l["asset"]: l["direction"] for l in card.assets}        # WATCH legs count: same company, same story
        if not mine:
            return None
        for other in self._cards.values():
            if other.status != "active" or other.origin == "data_release" or other.id == card.id:
                continue
            if abs(card.created_ms - other.created_ms) > window:
                continue
            theirs = {l["asset"]: l["direction"] for l in other.assets}
            shared = set(mine) & set(theirs)
            if not shared or any(mine[a] != theirs[a] for a in shared):
                continue
            if len(shared) < min(len(mine), len(theirs)) * 0.6:
                continue
            containment, names = story_overlap(card.headline, other.headline)
            if containment >= 0.5 and names >= 2:
                return other
        return None

    @staticmethod
    def merge_confirmation(into: SignalCard, dup: SignalCard) -> None:
        sources = into.extra.setdefault("merged", [])
        label = dup.source_label or dup.source
        if dup.headline_id:
            into.extra.setdefault("merged_headline_ids", []).append(dup.headline_id)
        if label and label not in into.confirmation_sources and label != into.source_label:
            into.confirmation_sources.append(label)
        into.confirmations = max(into.confirmations, 1) + 1
        into.source_reliability = round(dedup.combined_reliability([into.source_reliability, dup.source_reliability]), 4)
        sources.append({"headline": dup.headline, "source": label, "url": dup.url, "created_ms": dup.created_ms})
        del sources[:-10]
        if into.origin == "rules" and into.playbook:
            theme = get_playbook().themes.get(into.playbook["theme"])
            if theme:
                into.confidence = max(into.confidence, rules_confidence_card(
                    theme.base_confidence, into.confirmations, into.source_reliability))
        into.revision += 1

    def process_headline(self, title: str, headline_id: Optional[str], source_label: str, reliability: float,
                         now_ms: Optional[float] = None) -> List[Event]:
        """
        Does this headline retract or contradict an active card inside its invalidation window?
        Same story = token containment >= 0.6 with >= 2 shared non-generic tokens (retraction words ignored).
        Retraction marker + same story, from a source at least as reliable as the card's (or >= 0.7) -> invalidated.
        No marker but opposite polarity on the same story from a source at least as reliable -> invalidated.
        A weaker source is recorded under `challenges` and changes nothing else.
        """
        now_ms = self._clock() * 1000.0 if now_ms is None else now_ms
        events: List[Event] = []
        marker = has_retraction_marker(title, is_official_source(source_label, reliability))
        norm = dedup.normalize(title)
        for card in list(self._cards.values()):
            if card.status != "active" or card.headline_id == headline_id and headline_id:
                continue
            if now_ms > card.invalidation.get("expires_ms", 0) or now_ms < card.created_ms:
                continue
            containment, shared = story_overlap(title, card.headline)
            if containment < 0.6 or shared < 2:
                continue
            if card.origin == "data_release":
                # A second release (core CPI after CPI, a new print of anything) is never a contradiction or a retraction.
                if not (RELEASE_REVISION.search(title or "") and _same_indicator(title, card.headline)):
                    continue
                kind = "retraction"
                strong = reliability >= 0.7 or reliability >= card.source_reliability
            elif marker:
                kind = "retraction"
                strong = reliability >= 0.7 or reliability >= card.source_reliability
            elif dedup.polarity_conflict(norm, dedup.normalize(card.headline)) and not _different_figures(title, card.headline):
                kind = "contradiction"
                strong = reliability >= card.source_reliability
            else:
                continue
            note = {"headline": _one_line(title, 300), "source": source_label, "reliability": round(reliability, 4),
                    "kind": kind, "headline_id": headline_id, "at_ms": now_ms}
            if strong:
                card.status = "invalidated"
                card.invalidated_at = now_ms
                card.invalidated_by = note
            else:
                if any(c.get("headline_id") == headline_id and headline_id for c in card.challenges):
                    continue
                card.challenges.append(note)
            card.revision += 1
            events.append(("card_update", card))
        return events


def find_conflicts_summary(card: SignalCard) -> str:
    """One line for alerts/briefings."""
    if not card.conflicts:
        return ""
    return "; ".join(f"{c['asset']} {c['direction']} ({c['headline'][:60]})" for c in card.conflicts[:3])
