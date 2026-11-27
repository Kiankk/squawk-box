# filings.py
"""
SEC EDGAR 8-K intelligence.

The "current events" Atom feed (verified live, no key needed) has one entry per filing:

    <title>8-K - SILVER BOW MINING CORP. (0002067674) (Filer)</title>
    <summary type="html"> <b>Filed:</b> 2026-11-27 <b>AccNo:</b> 0001539497-26-003114 <b>Size:</b> 203 KB
        <br>Item 7.01: Regulation FD Disclosure <br>Item 9.01: Financial Statements and Exhibits </summary>

This module turns that into a classification and a ticker:

  parse_entry       form, company, CIK and the item codes with their descriptions
  classify          severity (0-3) and a direction hint from squawkbox/data/form8k_items.toml (a rule of thumb)
  TickerMap         CIK -> ticker from https://www.sec.gov/files/company_tickers.json (verified reachable without a key),
                    cached on disk and refreshed daily; fetched with the User-Agent that carries SQUAWK_CONTACT, as the
                    SEC's fair-access policy asks
  enrich            the headline title, ticker and filing dict for one feed entry

The feed carries item codes only, never the filing text: an Item 2.02 can be a beat or a miss and an Item 5.02 a retirement
or a fraud resignation, so only items that are adverse on their face (bankruptcy, restatement, delisting notice,
accelerated obligations, impairments) get a direction; everything else is "affected, direction unknown".
"""

import asyncio
import html
import json
import logging
import os
import re
import tempfile
import time
import tomllib
from dataclasses import dataclass
from importlib import resources
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("squawkbox.filings")

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

_TITLE_RX = re.compile(r"^\s*(8-K(?:/A)?)\s*-\s*(.+?)\s*\((\d{4,10})\)\s*\(([^)]*)\)\s*$", re.I)
_ITEM_RX = re.compile(r"Item\s+(\d\.\d{2})\s*:?\s*([^\n]*)", re.I)
_TAGS = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class ItemRule:
    code: str
    label: str
    severity: int
    lean: str                 # adverse | unknown | neutral
    confidence: float
    horizon: str
    why: str


class ItemTable:
    def __init__(self, data: dict):
        self.rules: Dict[str, ItemRule] = {}
        for code, r in (data.get("items") or {}).items():
            if r["lean"] not in ("adverse", "unknown", "neutral") or not 0 <= int(r["severity"]) <= 3:
                raise ValueError(f"form8k item {code}: bad severity or lean")
            self.rules[code] = ItemRule(code, r["label"], int(r["severity"]), r["lean"], float(r["confidence"]),
                                        r["horizon"], r["why"])

    @classmethod
    def load(cls, path: Optional[str] = None) -> "ItemTable":
        if path:
            with open(path, "rb") as f:
                return cls(tomllib.load(f))
        return cls(tomllib.loads(resources.files("squawkbox").joinpath("data", "form8k_items.toml").read_bytes().decode("utf-8")))


_table: Optional[ItemTable] = None


def item_table() -> ItemTable:
    global _table
    if _table is None:
        _table = ItemTable.load()
    return _table


@dataclass
class Filing:
    form: str
    amendment: bool
    company: str
    cik: int
    role: str
    items: List[dict]            # {"code", "label", "feed_label", "severity", "lean", "known"}
    severity: int
    lean: str
    deciding: Optional[str]      # item code that decided severity and lean
    ticker: Optional[str] = None
    ticker_name: Optional[str] = None

    def to_dict(self) -> dict:
        return {"form": self.form, "amendment": self.amendment, "company": self.company, "cik": self.cik, "role": self.role,
                "items": self.items, "severity": self.severity, "lean": self.lean, "deciding": self.deciding,
                "ticker": self.ticker, "ticker_name": self.ticker_name}


def parse_entry(title: str, summary: str = "", table: Optional[ItemTable] = None) -> Optional[Filing]:
    """Filing from an EDGAR 'current events' entry, or None when the title is not an 8-K shape."""
    table = table or item_table()
    m = _TITLE_RX.match(html.unescape(title or ""))
    if not m:
        return None
    form, company, cik, role = m.group(1).upper(), " ".join(m.group(2).split()), int(m.group(3)), m.group(4).strip()
    text = html.unescape(_TAGS.sub("\n", html.unescape(summary or "")))
    items, seen = [], set()
    for im in _ITEM_RX.finditer(text):
        code = im.group(1)
        if code in seen:
            continue
        seen.add(code)
        rule = table.rules.get(code)
        items.append({"code": code, "label": rule.label if rule else (im.group(2).strip() or f"Item {code}"),
                      "feed_label": im.group(2).strip(), "severity": rule.severity if rule else 1,
                      "lean": rule.lean if rule else "unknown", "known": rule is not None})
    severity, lean, deciding = classify(items)
    return Filing(form=form, amendment=form.endswith("/A"), company=company, cik=cik, role=role, items=items,
                  severity=severity, lean=lean, deciding=deciding)


def classify(items: List[dict]) -> Tuple[int, str, Optional[str]]:
    """(severity, lean, deciding item). The deciding item has the top severity; an adverse one wins a tie, then the lowest code."""
    real = [i for i in items if i["severity"] > 0]
    if not real:
        return 0, "neutral", None
    best = max(real, key=lambda i: (i["severity"], i["lean"] == "adverse", [-int(p) for p in i["code"].split(".")]))
    return best["severity"], best["lean"], best["code"]


# ═══════════════════════════════════════════════════════════════
#  CIK -> ticker
# ═══════════════════════════════════════════════════════════════

def default_cache_path() -> str:
    import trading_config as cfg
    return os.path.join(os.path.dirname(os.path.abspath(cfg.DB_PATH)), "sec_company_tickers.json")


def cache_max_age_sec() -> float:
    try:
        return max(1.0, float(os.getenv("SQUAWK_TICKER_CACHE_HOURS", "24") or 24)) * 3600.0
    except ValueError:
        return 24 * 3600.0


class TickerMap:
    """CIK -> (ticker, company name) from the SEC's company_tickers.json, cached on disk."""

    def __init__(self, cache_path: Optional[str] = None, fetcher: Optional[Callable] = None,
                 clock: Callable[[], float] = time.time, max_age_sec: Optional[float] = None):
        self.cache_path = cache_path or default_cache_path()
        self._fetcher = fetcher or self._http_fetch
        self._clock = clock
        self.max_age_sec = cache_max_age_sec() if max_age_sec is None else max_age_sec
        self._by_cik: Dict[int, Tuple[str, str]] = {}
        self.loaded_at: Optional[float] = None
        self.source = "none"             # "cache" | "network" | "none"
        self.last_error = ""

    def __len__(self) -> int:
        return len(self._by_cik)

    @staticmethod
    def parse(payload) -> Dict[int, Tuple[str, str]]:
        """{ "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, ... }; the first ticker per CIK wins."""
        out: Dict[int, Tuple[str, str]] = {}
        rows = payload.values() if isinstance(payload, dict) else payload
        for row in rows or []:
            try:
                cik, ticker = int(row["cik_str"]), str(row["ticker"]).strip().upper()
            except (KeyError, TypeError, ValueError):
                continue
            if ticker and cik not in out:
                out[cik] = (ticker, str(row.get("title", "")).strip())
        return out

    def lookup(self, cik: int) -> Optional[Tuple[str, str]]:
        return self._by_cik.get(int(cik))

    def load_cache(self) -> bool:
        try:
            with open(self.cache_path, "rb") as f:
                mapping = self.parse(json.loads(f.read()))
            if not mapping:
                return False
            self._by_cik = mapping
            self.loaded_at = os.path.getmtime(self.cache_path)
            self.source = "cache"
            return True
        except (OSError, ValueError):
            return False

    def stale(self) -> bool:
        return self.loaded_at is None or self._clock() - self.loaded_at > self.max_age_sec

    def _save_cache(self, raw: bytes) -> None:
        directory = os.path.dirname(self.cache_path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp, self.cache_path)

    async def refresh(self) -> bool:
        """Download the map if the cache is missing or old. A failure keeps whatever is already loaded."""
        if not self.stale():
            return True
        try:
            raw = await self._fetcher()
            mapping = self.parse(json.loads(raw))
            if not mapping:
                raise ValueError("empty ticker map")
            self._by_cik = mapping
            self.loaded_at = self._clock()
            self.source = "network"
            self.last_error = ""
            try:
                self._save_cache(raw)
            except OSError as e:
                logger.warning(f"Could not write the ticker cache: {e}")
            logger.info(f"SEC ticker map: {len(mapping)} companies")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"SEC ticker map refresh failed ({self.last_error}); keeping {len(self._by_cik)} cached entries")
            return False

    async def _http_fetch(self) -> bytes:
        import aiohttp
        import sources
        async with aiohttp.ClientSession(headers={"User-Agent": sources.bot_user_agent(), "Accept-Encoding": "gzip, deflate"},
                                         timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(TICKERS_URL) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                return await resp.read()

    async def run(self, check_every_sec: float = 3600.0) -> None:
        self.load_cache()
        while True:
            await self.refresh()
            await asyncio.sleep(check_every_sec)


_ticker_map: Optional[TickerMap] = None


def get_ticker_map() -> TickerMap:
    global _ticker_map
    if _ticker_map is None:
        _ticker_map = TickerMap()
    return _ticker_map


# ═══════════════════════════════════════════════════════════════
#  Feed entry -> headline pieces
# ═══════════════════════════════════════════════════════════════

def filings_enabled() -> bool:
    return os.getenv("SQUAWK_FILINGS", "1").strip().lower() not in ("0", "false", "no", "off")


def headline_title(f: Filing) -> str:
    name = f"{f.company} ({f.ticker})" if f.ticker else f.company
    shown = [i for i in f.items if i["severity"] > 0] or f.items
    items = "; ".join(f"Item {i['code']} {i['label'].split(';')[0]}" for i in shown[:3])
    more = f" (+{len(shown) - 3} more)" if len(shown) > 3 else ""
    return f"{f.form} {name}: {items}{more}" if items else f"{f.form} {name}"


def enrich(title: str, summary: str, tmap: Optional[TickerMap] = None) -> Optional[Filing]:
    """Parse and classify one EDGAR entry and attach the ticker when the CIK is in the SEC map."""
    f = parse_entry(title, summary)
    if f is None:
        return None
    tmap = tmap or get_ticker_map()
    hit = tmap.lookup(f.cik)
    if hit:
        f.ticker, f.ticker_name = hit
    return f
