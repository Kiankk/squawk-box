# sources.py
"""
Source registry for the Squawk Box ingestion engine.

Every news feed is described by a `Source` record: id, label, url, poll interval,
reliability weight (0-1), enabled flag and a category hint. Only feeds that were
verified to answer HTTP 200 with parseable entries are listed here.

Individual sources can be switched off without code changes through the
SQUAWK_DISABLED_SOURCES environment variable (comma-separated ids).
"""

import os
from dataclasses import dataclass, asdict
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlparse

# User-Agent profiles. Some official hosts (BLS, SEC) reject browser UAs and
# require a descriptive one; some commercial hosts (Yahoo) reject bots.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def bot_user_agent() -> str:
    contact = os.getenv("SQUAWK_CONTACT", "squawkbox@example.com")
    return f"SquawkBox/2.0 ({contact})"


VALID_GROUPS = ("FIN_JUICE", "WEB/RSS", "SEC_EDGAR", "TELEGRAM")
VALID_UA_PROFILES = ("browser", "bot")
VALID_TIERS = ("normal", "fast")


@dataclass(frozen=True)
class Source:
    """One news feed."""
    id: str                              # stable machine id, e.g. "fed_press"
    label: str                           # human readable name
    url: str
    poll_interval: float                 # seconds between polls
    reliability: float                   # 0.0 - 1.0 weight
    enabled: bool = True
    category_hint: Optional[str] = None  # category used for pass-through items
    group: str = "WEB/RSS"               # legacy UI channel (FIN_JUICE, WEB/RSS, SEC_EDGAR, TELEGRAM)
    user_agent: str = "browser"          # "browser" or "bot"
    # If set, items that match no filter category are still emitted with this
    # priority (curated / official feeds). None = strict filtering.
    passthrough_priority: Optional[int] = None
    force_category: bool = False         # always use category_hint instead of the filter result
    title_prefix: str = ""               # display prefix added to titles (e.g. "SEC 8-K: ")
    strip_prefixes: tuple = ()           # prefixes removed from raw titles
    # Polling tier. "fast" sources use `fast_interval` (seconds) instead of `poll_interval` unless
    # SQUAWK_FAST_TIER=0; `stagger` runs that many pollers offset by interval/stagger (see polling.py).
    tier: str = "normal"
    fast_interval: Optional[float] = None
    stagger: int = 1
    filings: bool = False                # SEC EDGAR 8-K feed: classify items and resolve the ticker (filings.py)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["strip_prefixes"] = list(self.strip_prefixes)
        return d


_GN = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
_CNBC = "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id={id}"
_YF = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={s}&region=US&lang=en-US"


def _build_sources() -> List[Source]:
    return [
        # ─── Fast curated squawk ──────────────────────────────
        Source("finjuice", "FinancialJuice", "https://www.financialjuice.com/feed.ashx?xy=rss",
               poll_interval=5, reliability=0.80, group="FIN_JUICE", category_hint="BREAKING",
               passthrough_priority=2, strip_prefixes=("FinancialJuice: ",),
               tier="fast", fast_interval=6, stagger=2),
        Source("investinglive", "investingLive (ForexLive)", "https://investinglive.com/feed",
               poll_interval=15, reliability=0.80, category_hint="MARKET_FLOW",
               tier="fast", fast_interval=10),

        # ─── Official sources ─────────────────────────────────
        Source("fed_monetary", "Federal Reserve - Monetary Policy", "https://www.federalreserve.gov/feeds/press_monetary.xml",
               poll_interval=20, reliability=0.99, user_agent="bot", category_hint="FED_SPEAK",
               passthrough_priority=3, tier="fast", fast_interval=10),
        Source("fed_press", "Federal Reserve - Press Releases", "https://www.federalreserve.gov/feeds/press_all.xml",
               poll_interval=30, reliability=0.98, user_agent="bot", category_hint="FED_SPEAK",
               passthrough_priority=1, tier="fast", fast_interval=15),
        Source("fed_speeches", "Federal Reserve - Speeches", "https://www.federalreserve.gov/feeds/speeches.xml",
               poll_interval=60, reliability=0.98, user_agent="bot", category_hint="FED_SPEAK",
               passthrough_priority=2),
        Source("ecb_press", "European Central Bank - Press", "https://www.ecb.europa.eu/rss/press.html",
               poll_interval=60, reliability=0.97, user_agent="bot", category_hint="CENTRAL_BANKS",
               passthrough_priority=2, tier="fast", fast_interval=30),
        Source("boe_news", "Bank of England - News", "https://www.bankofengland.co.uk/rss/news",
               poll_interval=120, reliability=0.96, user_agent="bot", category_hint="CENTRAL_BANKS",
               passthrough_priority=1),
        Source("boj_whatsnew", "Bank of Japan - What's New", "https://www.boj.or.jp/en/rss/whatsnew.xml",
               poll_interval=120, reliability=0.96, user_agent="bot", category_hint="CENTRAL_BANKS",
               passthrough_priority=1),
        Source("bls_cpi", "BLS - Consumer Price Index", "https://www.bls.gov/feed/cpi.rss",
               poll_interval=30, reliability=0.99, user_agent="bot", category_hint="MACRO_DATA",
               passthrough_priority=3, tier="fast", fast_interval=20),
        Source("bls_empsit", "BLS - Employment Situation", "https://www.bls.gov/feed/empsit.rss",
               poll_interval=30, reliability=0.99, user_agent="bot", category_hint="MACRO_DATA",
               passthrough_priority=3, tier="fast", fast_interval=20),
        Source("bls_latest", "BLS - Latest Numbers", "https://www.bls.gov/feed/bls_latest.rss",
               poll_interval=60, reliability=0.99, user_agent="bot", category_hint="MACRO_DATA",
               passthrough_priority=2),
        Source("census_indicators", "US Census - Economic Indicators", "https://www.census.gov/economic-indicators/indicator.xml",
               poll_interval=60, reliability=0.97, user_agent="bot", category_hint="MACRO_DATA",
               passthrough_priority=2),
        Source("eia_today", "EIA - Today in Energy", "https://www.eia.gov/rss/todayinenergy.xml",
               poll_interval=300, reliability=0.95, user_agent="bot", category_hint="COMMODITIES"),
        Source("eia_press", "EIA - Press Releases", "https://www.eia.gov/rss/press_rss.xml",
               poll_interval=300, reliability=0.95, user_agent="bot", category_hint="COMMODITIES"),
        Source("whitehouse_actions", "White House - Presidential Actions", "https://www.whitehouse.gov/presidential-actions/feed/",
               poll_interval=60, reliability=0.95, category_hint="TRUMP_POLICY",
               passthrough_priority=2),
        Source("sec_press", "SEC - Press Releases", "https://www.sec.gov/news/pressreleases.rss",
               poll_interval=120, reliability=0.95, user_agent="bot", category_hint="SEC_FILING",
               passthrough_priority=1),
        Source("sec_edgar_8k", "SEC EDGAR - 8-K filings",
               "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&dateb="
               "&owner=include&count=40&search_text=&start=0&output=atom",
               poll_interval=30, reliability=0.70, group="SEC_EDGAR", user_agent="bot",
               category_hint="SEC_FILING", passthrough_priority=1, force_category=True,
               title_prefix="SEC ", filings=True),

        # ─── Financial press ─────────────────────────────────
        Source("cnbc_top", "CNBC - Top News", _CNBC.format(id=100003114),
               poll_interval=30, reliability=0.80),
        Source("cnbc_economy", "CNBC - Economy", _CNBC.format(id=20910258),
               poll_interval=60, reliability=0.80, category_hint="MACRO_DATA"),
        Source("cnbc_finance", "CNBC - Finance", _CNBC.format(id=10000664),
               poll_interval=60, reliability=0.75),
        Source("cnbc_world", "CNBC - World News", _CNBC.format(id=100727362),
               poll_interval=60, reliability=0.78, category_hint="GEO_RISK"),
        Source("marketwatch_top", "MarketWatch - Top Stories", "https://feeds.content.dowjones.io/public/rss/mw_topstories",
               poll_interval=60, reliability=0.75),
        Source("wsj_markets", "WSJ - Markets", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
               poll_interval=60, reliability=0.85, category_hint="MARKET_FLOW"),
        Source("ft_home", "Financial Times - Home", "https://www.ft.com/rss/home",
               poll_interval=90, reliability=0.85),
        Source("bbc_business", "BBC - Business", "http://feeds.bbci.co.uk/news/business/rss.xml",
               poll_interval=120, reliability=0.75),
        Source("bbc_world", "BBC - World", "http://feeds.bbci.co.uk/news/world/rss.xml",
               poll_interval=90, reliability=0.75, category_hint="GEO_RISK"),
        Source("yahoo_nq", "Yahoo Finance - Nasdaq futures", _YF.format(s="NQ%3DF"),
               poll_interval=60, reliability=0.60),
        Source("seekingalpha_currents", "Seeking Alpha - Market Currents", "https://seekingalpha.com/market_currents.xml",
               poll_interval=60, reliability=0.65, category_hint="MARKET_FLOW"),
        Source("oilprice", "OilPrice.com", "https://oilprice.com/rss/main",
               poll_interval=180, reliability=0.60, category_hint="COMMODITIES"),

        # ─── Crypto ──────────────────────────────────────────
        Source("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/",
               poll_interval=60, reliability=0.70, category_hint="CRYPTO"),
        Source("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss",
               poll_interval=60, reliability=0.65, category_hint="CRYPTO"),
        Source("theblock", "The Block", "https://www.theblock.co/rss.xml",
               poll_interval=90, reliability=0.70, category_hint="CRYPTO"),

        # ─── Aggregator queries (Google News) ───────────────
        Source("gn_trump", "Google News - Trump / tariffs",
               _GN.format(q="%22Donald+Trump%22+OR+POTUS+OR+Tariffs+when:1h"),
               poll_interval=60, reliability=0.50, category_hint="TRUMP_POLICY"),
        Source("gn_fed", "Google News - Fed / macro",
               _GN.format(q="Federal+Reserve+OR+CPI+OR+NFP+OR+Powell+when:1h"),
               poll_interval=60, reliability=0.50, category_hint="FED_SPEAK"),
        Source("gn_geo", "Google News - Geopolitics",
               _GN.format(q="geopolitics+OR+military+OR+war+OR+sanctions+when:1h"),
               poll_interval=60, reliability=0.45, category_hint="GEO_RISK"),
        Source("gn_commodities", "Google News - Oil / gold",
               _GN.format(q="OPEC+OR+oil+price+OR+gold+price+OR+crude+when:1h"),
               poll_interval=60, reliability=0.50, category_hint="COMMODITIES"),
        Source("gn_treasury", "Google News - US Treasury",
               _GN.format(q="Bessent+OR+%22Treasury+Department%22+OR+%22Treasury+Secretary%22+when:1d"),
               poll_interval=120, reliability=0.50, category_hint="MACRO_DATA"),
        Source("gn_crypto", "Google News - Bitcoin / crypto regulation",
               _GN.format(q="bitcoin+ETF+OR+SEC+crypto+OR+crypto+exchange+hack+when:1d"),
               poll_interval=120, reliability=0.50, category_hint="CRYPTO"),
        Source("gn_chips", "Google News - Chips / export controls",
               _GN.format(q="chip+export+controls+OR+Nvidia+OR+semiconductor+tariff+when:1d"),
               poll_interval=120, reliability=0.50, category_hint="TECH_AI"),
        Source("gn_central_banks", "Google News - ECB / BoJ / BoE",
               _GN.format(q="ECB+OR+%22Bank+of+Japan%22+OR+%22Bank+of+England%22+rate+decision+when:1d"),
               poll_interval=120, reliability=0.50, category_hint="CENTRAL_BANKS"),
    ]


# Sources that were evaluated and dropped because they did not return HTTP 200
# with parseable entries from an unauthenticated client (kept for documentation).
DROPPED_SOURCES = {
    "treasury_press": "home.treasury.gov RSS endpoints return HTTP 404",
    "nasdaq_news": "nasdaq.com RSS returns HTTP 403 to non-browser clients",
    "yahoo_rssindex": "finance.yahoo.com/news/rssindex returns HTTP 404 (replaced by yahoo_nq)",
    "bea_releases": "bea.gov RSS returns HTTP 404",
    "kitco": "kitco.com RSS returns HTTP 404",
    "reuters_biz": "reutersagency.com feed returns HTTP 404",
    "nyfed": "newyorkfed.org feed returns HTML, zero entries",
    "marketwatch_realtime": "feed is stale (last item 2025)",
    "marketwatch_pulse": "feed is stale (last item 2025)",
}


# ═══════════════════════════════════════════════════════════════
#  Validation / registry helpers
# ═══════════════════════════════════════════════════════════════

class SourceValidationError(ValueError):
    pass


def validate_source(src: Source) -> None:
    if not src.id or not src.id.replace("_", "").isalnum() or src.id != src.id.lower():
        raise SourceValidationError(f"invalid source id: {src.id!r} (lowercase alphanumeric/underscore)")
    if not src.label.strip():
        raise SourceValidationError(f"{src.id}: label is empty")
    parsed = urlparse(src.url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SourceValidationError(f"{src.id}: invalid url {src.url!r}")
    if not (0.0 <= src.reliability <= 1.0):
        raise SourceValidationError(f"{src.id}: reliability must be within 0..1, got {src.reliability}")
    if src.poll_interval < 1:
        raise SourceValidationError(f"{src.id}: poll_interval must be >= 1s, got {src.poll_interval}")
    if src.group not in VALID_GROUPS:
        raise SourceValidationError(f"{src.id}: unknown group {src.group!r}")
    if src.user_agent not in VALID_UA_PROFILES:
        raise SourceValidationError(f"{src.id}: unknown user_agent profile {src.user_agent!r}")
    if src.tier not in VALID_TIERS:
        raise SourceValidationError(f"{src.id}: unknown tier {src.tier!r}")
    if src.tier == "fast" and (src.fast_interval is None or src.fast_interval < 1):
        raise SourceValidationError(f"{src.id}: fast tier needs fast_interval >= 1s")
    if src.tier == "normal" and src.fast_interval is not None:
        raise SourceValidationError(f"{src.id}: fast_interval is only valid for tier='fast'")
    if not (1 <= src.stagger <= 4):
        raise SourceValidationError(f"{src.id}: stagger must be 1..4, got {src.stagger}")
    if src.passthrough_priority is not None and src.passthrough_priority not in (0, 1, 2, 3):
        raise SourceValidationError(f"{src.id}: passthrough_priority must be 0..3")


def validate_registry(sources: Iterable[Source]) -> None:
    seen = set()
    for src in sources:
        validate_source(src)
        if src.id in seen:
            raise SourceValidationError(f"duplicate source id: {src.id}")
        seen.add(src.id)


def _disabled_from_env() -> set:
    raw = os.getenv("SQUAWK_DISABLED_SOURCES", "")
    return {s.strip() for s in raw.split(",") if s.strip()}


_REGISTRY: Dict[str, Source] = {}


def load_registry() -> Dict[str, Source]:
    """(Re)build the registry from the built-in list, applying env overrides."""
    sources = _build_sources()
    validate_registry(sources)
    disabled = _disabled_from_env()
    registry: Dict[str, Source] = {}
    for s in sources:
        if s.id in disabled:
            s = Source(**{**asdict(s), "enabled": False, "strip_prefixes": s.strip_prefixes})
        registry[s.id] = s
    _REGISTRY.clear()
    _REGISTRY.update(registry)
    return _REGISTRY


def get_registry() -> Dict[str, Source]:
    if not _REGISTRY:
        load_registry()
    return _REGISTRY


def enabled_sources() -> List[Source]:
    return [s for s in get_registry().values() if s.enabled]


def get_source(source_id: str) -> Optional[Source]:
    return get_registry().get(source_id)


def user_agent_for(src: Source) -> str:
    return bot_user_agent() if src.user_agent == "bot" else BROWSER_UA
