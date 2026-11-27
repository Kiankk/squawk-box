# econ_calendar.py
"""
Economic calendar and release-time burst scheduling.

(Named econ_calendar rather than calendar because a top-level calendar.py would shadow the standard
library module that feedparser, datetime-adjacent code and this project's own ingestion import.)

Source: the free weekly Forex Factory calendar mirror at
https://nfs.faireconomy.media/ff_calendar_thisweek.json (no API key). Verified to answer HTTP 200
with a JSON list of objects carrying exactly title, country (a currency code such as USD), date
(ISO-8601 with offset), impact (Low/Medium/High/Holiday), forecast and previous. It carries NO
`actual` field, so the calendar can announce a release but not report the number; `actual` is
parsed if a feed ever supplies it. The week after this one is not available (nextweek returns 404),
so events from Sunday evening onwards are only visible once the file rolls over.

Rate-limit respect: one request per SQUAWK_CALENDAR_REFRESH_SEC (floor 300 s) using ETag
conditional GET, exponential backoff on failures, `Retry-After` honoured on 429/503, and the last good
copy (kept in SQLite too, so a restart does not need a fresh request) is served while the host is
unavailable.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

import aiohttp

import polling
from polling import BurstTarget, BurstWindow

logger = logging.getLogger("squawkbox.calendar")

DEFAULT_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
IMPACT_RANK = {"holiday": 0, "low": 1, "medium": 2, "high": 3}
DEFAULT_CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CAD", "AUD", "NZD", "CHF")
CACHE_KEY = "calendar_thisweek"
MIN_REFRESH_SEC = 300.0
MAX_BACKOFF_SEC = 3600.0


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def burst_lead_sec() -> float:
    return _env_float("SQUAWK_BURST_LEAD_SEC", 60.0, 0.0)


def burst_timeout_sec() -> float:
    return _env_float("SQUAWK_BURST_TIMEOUT_SEC", 120.0, 5.0)


def configured_currencies() -> Tuple[str, ...]:
    raw = os.getenv("SQUAWK_CALENDAR_CURRENCIES", "")
    out = tuple(c.strip().upper() for c in raw.split(",") if c.strip())
    return out or DEFAULT_CURRENCIES


def configured_min_impact() -> str:
    raw = os.getenv("SQUAWK_CALENDAR_MIN_IMPACT", "High").strip().lower()
    return raw if raw in IMPACT_RANK else "high"


def calendar_enabled() -> bool:
    return os.getenv("SQUAWK_CALENDAR", "1").strip().lower() not in ("0", "false", "no", "off")


# ═══════════════════════════════════════════════════════════════
#  Data
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    country: str          # currency code as published, e.g. "USD"
    time: datetime        # timezone-aware UTC
    impact: str           # "High" | "Medium" | "Low" | "Holiday"
    forecast: str = ""
    previous: str = ""
    actual: str = ""      # not present in the verified feed; parsed when a feed supplies it

    @property
    def impact_rank(self) -> int:
        return IMPACT_RANK.get(self.impact.lower(), 0)

    def to_dict(self, now: Optional[float] = None) -> dict:
        d = {"id": self.id, "title": self.title, "country": self.country,
             "time_utc": self.time.isoformat(), "impact": self.impact,
             "forecast": self.forecast, "previous": self.previous, "actual": self.actual}
        if now is not None:
            d["seconds_until"] = round(self.time.timestamp() - now)
        return d


def _event_id(title: str, country: str, date: str) -> str:
    return hashlib.blake2b(f"{country}|{title}|{date}".encode("utf-8", "replace"), digest_size=6).hexdigest()


def parse_calendar(data) -> List[CalendarEvent]:
    """Parse the JSON list. Malformed entries are skipped; a non-list payload raises ValueError."""
    if not isinstance(data, list):
        raise ValueError("calendar payload is not a JSON list")
    events: List[CalendarEvent] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        date = str(row.get("date") or "").strip()
        if not title or not date:
            continue
        try:
            when = datetime.fromisoformat(date)
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        country = str(row.get("country") or "").strip().upper()
        events.append(CalendarEvent(
            id=_event_id(title, country, date), title=title, country=country,
            time=when.astimezone(timezone.utc), impact=str(row.get("impact") or "Low").strip().title(),
            forecast=str(row.get("forecast") or "").strip(), previous=str(row.get("previous") or "").strip(),
            actual=str(row.get("actual") or "").strip(),
        ))
    events.sort(key=lambda e: (e.time, e.country, e.title))
    return events


# ═══════════════════════════════════════════════════════════════
#  Which sources to hammer for which release
# ═══════════════════════════════════════════════════════════════

NEWS_SOURCES = ("finjuice", "investinglive")   # fast squawk feeds that carry the number within seconds

# (currency or None for any, title regex, terms that identify the release in a headline, official source targets)
# Each official target is (source_id, terms-or-None). None = any new item on that source ends the burst,
# which is right for dedicated feeds (BLS CPI) and wrong for general ones (Fed press).
_Rule = Tuple[Optional[str], "re.Pattern", Tuple[str, ...], Tuple[Tuple[str, Optional[Tuple[str, ...]]], ...]]

BURST_RULES: List[_Rule] = [
    ("USD", re.compile(r"\b(core )?cpi\b|consumer price", re.I), ("cpi", "consumer price"),
     (("bls_cpi", None), ("bls_latest", ("consumer price", "cpi")))),
    ("USD", re.compile(r"\b(core )?ppi\b|producer price", re.I), ("ppi", "producer price"),
     (("bls_latest", ("producer price", "ppi")),)),
    ("USD", re.compile(r"non-?farm|employment change|unemployment rate|average hourly earnings|payroll", re.I),
     ("nonfarm", "non-farm", "nfp", "payroll", "unemployment rate", "employment situation"),
     (("bls_empsit", None), ("bls_latest", ("employment situation", "payroll", "unemployment")))),
    ("USD", re.compile(r"unemployment claims|jobless claims", re.I), ("jobless claims", "unemployment claims", "initial claims"), ()),
    ("USD", re.compile(r"retail sales", re.I), ("retail sales",), (("census_indicators", ("retail",)),)),
    ("USD", re.compile(r"\bgdp\b", re.I), ("gdp",), ()),
    ("USD", re.compile(r"\bpce\b", re.I), ("pce",), ()),
    ("USD", re.compile(r"\bism\b", re.I), ("ism",), ()),
    ("USD", re.compile(r"crude oil inventories|crude oil stocks|eia", re.I), ("crude", "eia", "oil inventories"),
     (("eia_press", ("crude", "petroleum", "inventor", "stocks")), ("eia_today", ("crude", "petroleum", "inventor", "stocks")))),
    ("USD", re.compile(r"fomc|federal funds rate|fed chair|monetary policy", re.I),
     ("fomc", "federal reserve", "powell", "rate decision"),
     (("fed_monetary", None), ("fed_press", ("fomc", "federal open market", "monetary policy", "federal reserve issues")))),
    ("USD", re.compile(r"\bspeaks\b|testif", re.I), ("powell", "speaks"), (("fed_speeches", None),)),
    ("EUR", re.compile(r"main refinancing|deposit facility|monetary policy|ecb press|ecb president|lagarde", re.I),
     ("ecb", "lagarde", "rate decision"),
     (("ecb_press", ("monetary policy", "interest rate", "key ecb", "press conference", "decisions")),)),
    ("GBP", re.compile(r"official bank rate|mpc|monetary policy|boe", re.I), ("boe", "bank of england", "bank rate", "mpc"),
     (("boe_news", ("bank rate", "monetary policy", "mpc", "interest rate")),)),
    ("JPY", re.compile(r"boj|policy rate|monetary policy", re.I), ("boj", "bank of japan", "policy rate"),
     (("boj_whatsnew", ("monetary", "policy", "interest")),)),
]


def burst_targets(event: CalendarEvent, enabled_ids: Optional[set] = None) -> List[BurstTarget]:
    """
    Sources to burst-poll for `event`. Only events matching a known release rule get any: without terms
    to recognise the release there is no way to know when to stop. Disabled/unknown sources are dropped.
    """
    for currency, pattern, news_terms, official in BURST_RULES:
        if currency is not None and currency != event.country:
            continue
        if not pattern.search(event.title):
            continue
        targets = [BurstTarget(sid, news_terms) for sid in NEWS_SOURCES]
        targets += [BurstTarget(sid, terms or ()) for sid, terms in official]
        if enabled_ids is not None:
            targets = [t for t in targets if t.source_id in enabled_ids]
        return targets
    return []


def build_windows(events: List[CalendarEvent], enabled_ids: Optional[set] = None,
                  lead: Optional[float] = None, timeout: Optional[float] = None,
                  currencies: Optional[Tuple[str, ...]] = None) -> List[BurstWindow]:
    """One burst window per high-impact event of a tracked currency that maps to at least one source."""
    lead = burst_lead_sec() if lead is None else lead
    timeout = burst_timeout_sec() if timeout is None else timeout
    currencies = currencies or configured_currencies()
    out = []
    for ev in events:
        if ev.impact_rank < IMPACT_RANK["high"] or ev.country not in currencies:
            continue
        targets = burst_targets(ev, enabled_ids)
        if not targets:
            continue
        t = ev.time.timestamp()
        out.append(BurstWindow(event_id=ev.id, label=f"{ev.country} {ev.title}", start=t - lead, scheduled=t,
                               end=t + timeout, targets=tuple(targets)))
    return out


# ═══════════════════════════════════════════════════════════════
#  Service: fetching, caching, rate-limit respect
# ═══════════════════════════════════════════════════════════════

@dataclass
class CalendarStatus:
    url: str
    last_fetch: Optional[float] = None       # epoch s of last successful fetch (200 or 304)
    last_attempt: Optional[float] = None
    last_status: Optional[int] = None
    last_error: Optional[str] = None
    consecutive_failures: int = 0
    next_attempt: float = 0.0
    events: int = 0
    from_cache: bool = False

    def to_dict(self, now: float, refresh_sec: float) -> dict:
        age = None if self.last_fetch is None else round(now - self.last_fetch)
        return {
            "url": self.url, "events": self.events, "last_fetch_age_sec": age,
            "last_status": self.last_status, "last_error": self.last_error,
            "consecutive_failures": self.consecutive_failures,
            "next_attempt_in_sec": max(0, round(self.next_attempt - now)),
            "stale": age is None or age > 3 * refresh_sec, "from_cache": self.from_cache,
            "refresh_sec": refresh_sec,
        }


class CalendarService:
    def __init__(self, url: Optional[str] = None, refresh_sec: Optional[float] = None,
                 clock: Callable[[], float] = time.time, plan: Optional[polling.BurstPlan] = None,
                 enabled_ids: Optional[Callable[[], set]] = None):
        self.url = url or os.getenv("SQUAWK_CALENDAR_URL", "").strip() or DEFAULT_URL
        self.refresh_sec = refresh_sec if refresh_sec is not None else _env_float(
            "SQUAWK_CALENDAR_REFRESH_SEC", 900.0, MIN_REFRESH_SEC)
        self._clock = clock
        self.plan = plan if plan is not None else polling.burst_plan
        self._enabled_ids = enabled_ids
        self.events: List[CalendarEvent] = []
        self.status = CalendarStatus(self.url)
        self._etag: Optional[str] = None
        self._store = None            # object with kv_get(key) / kv_set(key, value) coroutines (database)
        self.on_release: Optional[Callable] = None   # called with (DataRelease, CalendarEvent) when an actual appears

    # --- fetch --------------------------------------------------

    async def _http_get(self, session) -> Tuple[Optional[int], Optional[bytes], Optional[str], Optional[float]]:
        """(status, body, etag, retry_after). Never raises except for cancellation."""
        headers = {"User-Agent": polling_user_agent(), "Accept": "application/json"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        try:
            async with session.get(self.url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                retry = None
                ra = resp.headers.get("Retry-After")
                if ra:
                    try:
                        retry = max(0.0, min(3600.0, float(ra)))
                    except ValueError:
                        retry = None
                if resp.status == 200:
                    return 200, await resp.read(), resp.headers.get("ETag"), retry
                return resp.status, None, None, retry
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return None, None, None, None
        except Exception as e:
            logger.debug(f"calendar fetch error: {type(e).__name__}: {e}")
            return None, None, None, None

    def _apply(self, body: bytes, from_cache: bool = False) -> bool:
        try:
            events = parse_calendar(json.loads(body))
        except (ValueError, TypeError) as e:
            self.status.last_error = f"unparseable calendar: {e}"
            return False
        previous = {e.id: e.actual for e in self.events}
        self.events = events
        self.status.events = len(events)
        self.status.from_cache = from_cache
        if not from_cache and previous:
            self._announce_new_actuals(previous)
        return True

    def _announce_new_actuals(self, previous: Dict[str, str]):
        """A feed that starts publishing an actual for an event gets a DATA_RELEASE immediately."""
        if self.on_release is None:
            return
        import surprise
        now = self._clock()
        for e in self.events:
            if e.actual and not previous.get(e.id, "") and abs(e.time.timestamp() - now) <= 6 * 3600:
                rel = surprise.release_from_event(e)
                if rel is not None:
                    try:
                        self.on_release(rel, e)
                    except Exception as err:
                        logger.warning(f"release callback failed: {err}")

    async def refresh(self, session, force: bool = False) -> bool:
        """Fetch if allowed by the rate limit. Returns True when fresh data (or a 304) was obtained."""
        now = self._clock()
        if not force and now < self.status.next_attempt:
            return False
        self.status.last_attempt = now
        status, body, etag, retry_after = await self._http_get(session)
        self.status.last_status = status
        ok = False
        if status == 304:
            ok = True
        elif status == 200 and body is not None:
            ok = self._apply(body)
            if ok:
                self._etag = etag or None
                await self._save(body, now)
        else:
            self.status.last_error = f"HTTP {status}" if status else "network error or timeout"
        if ok:
            self.status.last_fetch = now
            self.status.last_error = None
            self.status.consecutive_failures = 0
            self.status.next_attempt = now + self.refresh_sec
        else:
            self.status.consecutive_failures += 1
            backoff = min(MAX_BACKOFF_SEC, self.refresh_sec * (2 ** min(self.status.consecutive_failures, 6)))
            self.status.next_attempt = now + max(backoff, retry_after or 0.0)
            logger.warning(f"calendar refresh failed ({self.status.last_error}); next try in "
                           f"{self.status.next_attempt - now:.0f}s, serving {len(self.events)} cached events")
        return ok

    # --- persistence ---------------------------------------------

    async def attach_store(self, store):
        """Load the last good copy from the database so a restart needs no immediate request."""
        self._store = store
        try:
            row = await store.kv_get(CACHE_KEY)
        except Exception as e:
            logger.debug(f"calendar cache read failed: {e}")
            return False
        if not row:
            return False
        saved_at, body = row
        if self._apply(body.encode("utf-8"), from_cache=True):
            self.status.last_fetch = saved_at
            self.status.next_attempt = max(self.status.next_attempt, saved_at + self.refresh_sec)
            return True
        return False

    async def _save(self, body: bytes, now: float):
        if self._store is None:
            return
        try:
            await self._store.kv_set(CACHE_KEY, body.decode("utf-8"), now)
        except Exception as e:
            logger.debug(f"calendar cache write failed: {e}")

    # --- queries -------------------------------------------------

    def upcoming(self, now: Optional[float] = None, hours: float = 72.0, min_impact: Optional[str] = None,
                 currencies: Optional[Tuple[str, ...]] = None, past_minutes: float = 30.0) -> List[CalendarEvent]:
        """Events from `past_minutes` ago to `hours` ahead at or above `min_impact` for `currencies`."""
        now = self._clock() if now is None else now
        rank = IMPACT_RANK.get((min_impact or configured_min_impact()).lower(), 3)
        ccys = currencies or configured_currencies()
        lo, hi = now - past_minutes * 60, now + hours * 3600
        return [e for e in self.events
                if lo <= e.time.timestamp() <= hi and e.impact_rank >= rank and e.country in ccys]

    def find_event(self, indicator_key: str, country: str, period: Optional[str], now: Optional[float] = None,
                   before_hours: float = 8.0, after_hours: float = 1.0) -> Optional[CalendarEvent]:
        """
        The scheduled event a just-published figure belongs to: same indicator and currency, scheduled
        within `before_hours` before / `after_hours` after `now`, closest in time. A period (m/m, y/y,
        q/q) that is known on both sides must agree; if the headline has none but the event does, the
        match is ambiguous (CPI m/m vs y/y) and nothing is returned.
        """
        import surprise
        now = self._clock() if now is None else now
        best, best_gap, tied = None, None, False
        for e in self.events:
            if e.country != country:
                continue
            gap = e.time.timestamp() - now
            if not (-before_hours * 3600 <= gap <= after_hours * 3600):
                continue
            cls = surprise.classify_title(e.title)
            if cls is None or cls[0].key != indicator_key:
                continue
            ev_period = cls[1]
            if (period and ev_period and period != ev_period) or (period is None and ev_period is not None):
                continue
            if best is None or abs(gap) < best_gap - 1:
                best, best_gap, tied = e, abs(gap), False
            elif abs(abs(gap) - best_gap) <= 1 and e.title != best.title:
                tied = True                                    # two different series released together: ambiguous
        return None if tied else best

    def update_plan(self) -> int:
        """Rebuild the burst schedule from the cached events. Returns the number of windows."""
        enabled = self._enabled_ids() if self._enabled_ids else None
        windows = build_windows(self.events, enabled)
        self.plan.set_windows(windows)
        return len(windows)

    async def tick(self, session) -> None:
        """One scheduler step: refresh if the rate limit allows, then rebuild the burst plan."""
        await self.refresh(session)
        self.update_plan()

    async def run(self, session_factory=None, interval: float = 30.0):
        """Background loop: tick every `interval` seconds (the rate limiter decides whether that fetches)."""
        factory = session_factory or (lambda: aiohttp.ClientSession())
        async with factory() as session:
            while True:
                try:
                    await self.tick(session)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"calendar loop error: {e}")
                await asyncio.sleep(interval)

    def snapshot(self, now: Optional[float] = None, hours: float = 72.0, min_impact: Optional[str] = None,
                 currencies: Optional[Tuple[str, ...]] = None) -> dict:
        now = self._clock() if now is None else now
        enabled = self._enabled_ids() if self._enabled_ids else None
        events = []
        for e in self.upcoming(now, hours, min_impact, currencies):
            d = e.to_dict(now)
            d["burst_sources"] = [t.source_id for t in burst_targets(e, enabled)] if e.impact_rank >= 3 else []
            events.append(d)
        return {
            "status": self.status.to_dict(now, self.refresh_sec),
            "min_impact": (min_impact or configured_min_impact()).title(),
            "currencies": list(currencies or configured_currencies()),
            "events": events,
            "burst": {
                "lead_sec": burst_lead_sec(), "timeout_sec": burst_timeout_sec(),
                "interval_sec": polling.PollSettings.from_env().burst_interval,
                "windows": [w.to_dict(now) for w in sorted(self.plan.windows.values(), key=lambda w: w.start)
                            if w.end >= now - 600],
            },
        }


def polling_user_agent() -> str:
    from sources import bot_user_agent
    return bot_user_agent()


_service: Optional[CalendarService] = None


def get_calendar() -> CalendarService:
    global _service
    if _service is None:
        def _enabled() -> set:
            from sources import enabled_sources
            return {s.id for s in enabled_sources()}
        _service = CalendarService(enabled_ids=_enabled)
    return _service


def reset_calendar():
    global _service
    _service = None
