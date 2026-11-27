# watchlist.py
"""
Watchlists: tickers, companies and themes a trader cares about.

A headline that matches
  * is flagged (`watchlist_hits`) and its priority raised to WATCHLIST_PRIORITY so it reaches the signal stage even when no
    filter category matched it ("Apple unveils ..." is not a market-moving category, but it is on this list);
  * gets a card for the matched tickers (card_service / signal_card.entity_card), direction from the headline's own tone or
    WATCH when it has none. A theme-only match boosts priority but names no asset, so it makes no card.

Two sources feed one matcher: the operator's file (`SQUAWK_WATCHLIST_FILE`, edited by hand or through `PUT /api/watchlist`) and
the terms subscribers set on their own keys (`PUT /api/v1/watchlist`, also used as their webhook filter).

File format (JSON):

    {"tickers": ["AAPL", "NVDA"],
     "companies": [{"name": "Apple", "ticker": "AAPL", "aliases": ["iPhone maker"]}],
     "themes": [{"name": "AI chips", "keywords": ["nvidia", "semiconductor", "hbm"]}]}

Matching is deliberate about false positives. A ticker matches `$AAPL`, `(AAPL)`, `NASDAQ: AAPL`, an upper-case bare `AAPL` when it
has three or more letters (`F` or `T` need a `$`, parentheses or an exchange prefix), or the ticker the SEC map gave an 8-K. A company
name or alias matches as whole words, case-insensitive. Noise (listicles, "stocks to buy") never matches.
"""

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

logger = logging.getLogger("squawkbox.watchlist")

WATCHLIST_PRIORITY = 3          # a watchlist hit is treated as top priority
MAX_ENTRIES = 500
_TICKER_OK = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")


@dataclass(frozen=True)
class Hit:
    kind: str                 # ticker | company | theme
    name: str
    ticker: Optional[str] = None

    def to_dict(self) -> dict:
        return {"kind": self.kind, "name": self.name, "ticker": self.ticker}


def default_path() -> str:
    raw = os.getenv("SQUAWK_WATCHLIST_FILE", "").strip()
    if raw:
        return raw
    import trading_config as cfg
    return os.path.join(os.path.dirname(os.path.abspath(cfg.DB_PATH)), "watchlist.json")


def _clean_ticker(raw) -> str:
    t = str(raw or "").strip().lstrip("$").upper()
    if not _TICKER_OK.match(t):
        raise ValueError(f"invalid ticker {raw!r}")
    return t


def _phrase(text: str) -> "re.Pattern":
    return re.compile(rf"(?<!\w){re.escape(text.strip())}(?!\w)", re.I)


def _ticker_rx(t: str) -> List["re.Pattern"]:
    e = re.escape(t)
    rxs = [re.compile(rf"\${e}(?![A-Za-z0-9])", re.I),
           re.compile(rf"\(\s*(?:(?:NASDAQ|NYSE|AMEX|NYSEARCA|NYSE\s+American|CBOE|OTC)\s*:\s*)?{e}\s*\)"),
           re.compile(rf"\b(?:NASDAQ|NYSE|AMEX|NYSEARCA|CBOE|OTC)\s*:\s*{e}(?![A-Za-z0-9])")]
    if len(t.replace(".", "").replace("-", "")) >= 3:
        rxs.append(re.compile(rf"(?<![A-Za-z0-9$.]){e}(?![A-Za-z0-9])"))          # case-sensitive bare upper-case ticker
    return rxs


class Watchlist:
    def __init__(self, tickers: Iterable[str] = (), companies: Iterable[dict] = (), themes: Iterable[dict] = ()):
        self.tickers: List[str] = []
        self.companies: List[dict] = []
        self.themes: List[dict] = []
        for t in tickers:
            c = _clean_ticker(t)
            if c not in self.tickers:
                self.tickers.append(c)
        for c in companies:
            name = " ".join(str(c.get("name", "")).split())
            if not name or len(name) > 80:
                raise ValueError("a company needs a name of 1-80 characters")
            aliases = [" ".join(str(a).split()) for a in (c.get("aliases") or []) if str(a).strip()][:10]
            if any(len(a) > 80 for a in aliases):
                raise ValueError("aliases are limited to 80 characters")
            self.companies.append({"name": name, "ticker": _clean_ticker(c["ticker"]) if c.get("ticker") else None,
                                   "aliases": aliases})
        for t in themes:
            name = " ".join(str(t.get("name", "")).split())
            kws = [" ".join(str(k).split()) for k in (t.get("keywords") or []) if str(k).strip()]
            if not name or not kws or len(name) > 80 or any(len(k) > 60 or len(k) < 3 for k in kws):
                raise ValueError("a theme needs a name and keywords of 3-60 characters")
            self.themes.append({"name": name, "keywords": kws[:30]})
        if len(self.tickers) + len(self.companies) + len(self.themes) > MAX_ENTRIES:
            raise ValueError(f"at most {MAX_ENTRIES} entries")
        self._extra_terms: List[str] = []
        self._compile()

    # ─── construction ───

    @classmethod
    def from_dict(cls, d: dict) -> "Watchlist":
        if not isinstance(d, dict):
            raise ValueError("watchlist must be a JSON object")
        for k in ("tickers", "companies", "themes"):
            if k in d and not isinstance(d[k], list):
                raise ValueError(f"{k} must be a list")
        return cls(d.get("tickers") or [], d.get("companies") or [], d.get("themes") or [])

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Watchlist":
        path = path or default_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                return cls.from_dict(json.load(f))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as e:
            logger.warning(f"Could not read the watchlist {path}: {e}; starting empty")
            return cls()

    def to_dict(self) -> dict:
        return {"tickers": list(self.tickers), "companies": [dict(c) for c in self.companies],
                "themes": [dict(t) for t in self.themes]}

    def save(self, path: Optional[str] = None) -> str:
        path = path or default_path()
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
        os.replace(tmp, path)
        return path

    # ─── subscriber terms ───

    def set_extra_terms(self, terms: Iterable[str]) -> None:
        """Terms from subscribers' own watchlists: an upper-case ticker (`AAPL`, `$AAPL`) or a phrase."""
        self._extra_terms = sorted({t.strip() for t in terms if t and t.strip()})[:2000]
        self._compile()

    # ─── matching ───

    def _compile(self) -> None:
        self._matchers: List[tuple] = []        # (Hit, [patterns])
        seen_tickers = set()

        def add_ticker(t: str, kind: str, name: str):
            if (t, kind) in seen_tickers:
                return
            seen_tickers.add((t, kind))
            self._matchers.append((Hit(kind, name, t), _ticker_rx(t)))

        for t in self.tickers:
            add_ticker(t, "ticker", t)
        for c in self.companies:
            pats = [_phrase(c["name"])] + [_phrase(a) for a in c["aliases"]]
            if c["ticker"]:
                pats += _ticker_rx(c["ticker"])
            self._matchers.append((Hit("company", c["name"], c["ticker"]), pats))
        for t in self.themes:
            self._matchers.append((Hit("theme", t["name"]), [_phrase(k) for k in t["keywords"]]))
        for term in self._extra_terms:
            bare = term.lstrip("$")
            if _TICKER_OK.match(bare) and (term.startswith("$") or bare.isupper()):
                add_ticker(bare, "ticker", bare)
            elif len(bare) >= 3:
                self._matchers.append((Hit("company", bare, None), [_phrase(bare)]))

    def __bool__(self) -> bool:
        return bool(self._matchers)

    def match(self, title: str, ticker: Optional[str] = None) -> List[Hit]:
        """Hits for a headline. `ticker` is a ticker already known (an 8-K resolved through the SEC map)."""
        title = title or ""
        hits: List[Hit] = []
        seen = set()
        for hit, pats in self._matchers:
            key = (hit.kind, hit.name)
            if key in seen:
                continue
            if (ticker and hit.ticker and hit.ticker == ticker.upper()) or any(p.search(title) for p in pats):
                seen.add(key)
                hits.append(hit)
        return hits

    def tickers_of(self, hits: Sequence[Hit]) -> List[str]:
        out: List[str] = []
        for h in hits:
            if h.ticker and h.ticker not in out:
                out.append(h.ticker)
        return out


current = Watchlist()


def set_current(w: Watchlist, keep_extra: bool = True) -> None:
    global current
    if keep_extra:
        w.set_extra_terms(current._extra_terms)
    current = w


def apply(headline) -> List[Hit]:
    """Flag a headline that matches the current watchlist and lift its priority. Returns the hits."""
    if not current:
        return []
    hits = current.match(headline.title, getattr(headline, "ticker", None))
    if hits:
        headline.watchlist_hits = [h.to_dict() for h in hits]
        headline.priority = max(headline.priority, WATCHLIST_PRIORITY)
        headline.impact = max(getattr(headline, "impact", 0), 55)
    return hits
