# ingestion.py
"""
Multi-source data ingestion engine for the Financial Squawk Box.
Aggregates headlines from the source registry (RSS/Atom feeds, SEC EDGAR) and
optional Telegram channels. Each source is polled by its own task, tracked with
health metrics, backed off exponentially on failure, and fetched with
conditional GET (ETag / If-Modified-Since) where the server supports it.
Normalised Headline objects are pushed to shared queues.
"""

import asyncio
import calendar
import hashlib
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone, timedelta
from html import unescape
from typing import Callable, Dict, List, Optional

import aiohttp
import feedparser

import filters
import latency
import polling
from dedup import Deduper
from polling import compute_backoff  # noqa: F401  (re-exported for callers and tests)
from sources import Source, enabled_sources, get_registry, user_agent_for

logger = logging.getLogger("squawkbox.ingestion")


# ═══════════════════════════════════════════════════════════════
#  Headline Data Model
# ═══════════════════════════════════════════════════════════════

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Headline:
    id: str
    timestamp: str       # local HH:MM:SS at ingest (shown by the dashboard)
    source: str          # FIN_JUICE, TELEGRAM, WEB/RSS, SEC_EDGAR (UI channel)
    category: str        # TRUMP_POLICY, FED_SPEAK, GEO_RISK, etc.
    sentiment: str       # BULLISH, BEARISH, NEUTRAL
    title: str
    url: Optional[str] = None
    ticker: Optional[str] = None
    audio_url: Optional[str] = None
    priority: int = 0    # 0=normal, 1=medium, 2=high, 3=critical
    # ─── Added fields (all additive, the existing frontend ignores them) ───
    source_id: str = ""                 # registry id, e.g. "fed_press"
    source_label: str = ""              # human readable source name
    reliability: float = 0.5            # 0..1 weight of the originating source
    published: Optional[str] = None     # ISO-8601 UTC, parsed from the feed entry
    timestamp_utc: str = ""             # ISO-8601 UTC at ingest
    impact: int = 0                     # 0-100 impact score from the filter
    confirmations: int = 1              # number of independent sources reporting it
    confirmation_sources: List[str] = field(default_factory=list)
    combined_reliability: float = 0.0   # noisy-OR of all confirming sources' reliability
    # ─── Latency instrumentation (see latency.py) ───
    first_seen_ms: float = 0.0          # epoch ms when the response carrying this item arrived
    detect_lag_ms: Optional[int] = None  # first_seen - published; None when published is missing/untrusted
    pipeline_ms: Optional[float] = None  # broadcast - first_seen (set when the headline is broadcast)
    stamps: Dict[str, float] = field(default_factory=dict)  # stage -> epoch ms (latency.STAGES)
    # ─── Fast lane ───
    fast_lane: bool = False             # high-reliability source: alerted before the LLM runs
    signal: Optional[dict] = None       # LLM / rules signal, attached later as an update to this headline id
    releases: List[dict] = field(default_factory=list)   # DATA_RELEASE signals parsed from the title (surprise.py)
    # ─── Filings and watchlists ───
    filing: Optional[dict] = None       # SEC 8-K classification (filings.Filing.to_dict()): items, severity, lean, ticker
    watchlist_hits: List[dict] = field(default_factory=list)   # watchlist.Hit dicts the headline matched

    def __post_init__(self):
        if not self.combined_reliability:
            self.combined_reliability = self.reliability
        if not self.first_seen_ms:
            self.first_seen_ms = latency.now_ms()
        if not self.timestamp_utc:
            self.timestamp_utc = latency.ms_to_iso(self.first_seen_ms)
        if not self.confirmation_sources and self.source_id:
            self.confirmation_sources = [self.source_id]

    def stamp(self, stage: str, ms: Optional[float] = None) -> float:
        """Record when this headline reached a pipeline stage (first stamp per stage wins)."""
        if stage in self.stamps:
            return self.stamps[stage]
        ms = latency.now_ms() if ms is None else ms
        self.stamps[stage] = ms
        if stage == "broadcast":
            self.pipeline_ms = round(ms - self.first_seen_ms, 1)
        return ms

    def to_dict(self) -> dict:
        return asdict(self)


# ═══════════════════════════════════════════════════════════════
#  Shared State
# ═══════════════════════════════════════════════════════════════

class LRUSet:
    """Bounded set that evicts the least recently used key."""

    def __init__(self, maxsize: int = 20000):
        self.maxsize = maxsize
        self._d: "OrderedDict[str, None]" = OrderedDict()

    def add(self, key: str) -> bool:
        """Add key. Returns True if it was new, False if already present."""
        if key in self._d:
            self._d.move_to_end(key)
            return False
        self._d[key] = None
        if len(self._d) > self.maxsize:
            self._d.popitem(last=False)
        return True

    def __contains__(self, key) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)

    def clear(self):
        self._d.clear()


headline_queue: asyncio.Queue = asyncio.Queue()
trading_queue: asyncio.Queue = asyncio.Queue()   # fan-out for trading engine (each story once)
confirmation_queue: asyncio.Queue = asyncio.Queue()  # headlines whose confirmations just changed
deduper = Deduper.from_env()
seen_ids = LRUSet(20000)

MAX_ITEM_AGE = timedelta(minutes=int(os.getenv("SQUAWK_MAX_ITEM_AGE_MIN", "180")))
MAX_BACKOFF_SEC = polling.MAX_BACKOFF_SEC


async def fan_out(headline: Headline):
    """Push a headline to both the UI queue and the trading queue."""
    await headline_queue.put(headline)
    await trading_queue.put(headline)


def _make_id(text: str) -> str:
    """Short stable dedup ID (BLAKE2b, 12 hex chars)."""
    return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=6).hexdigest()


# ═══════════════════════════════════════════════════════════════
#  Source health
# ═══════════════════════════════════════════════════════════════

@dataclass
class SourceHealth:
    source_id: str
    last_ok: Optional[str] = None        # ISO UTC of last successful poll
    last_error: Optional[str] = None     # last error message
    last_error_at: Optional[str] = None
    last_status: Optional[int] = None    # last HTTP status
    items_seen: int = 0                  # new (unseen) entries observed
    items_emitted: int = 0               # entries that passed filters and were emitted
    polls: int = 0
    consecutive_failures: int = 0
    total_failures: int = 0
    next_poll_in: float = 0.0            # seconds until next poll
    retry_after: float = 0.0             # server-requested minimum delay (429/503)
    throttle_level: int = 0              # raised by HTTP 429, multiplies the poll interval (polling.py)
    ok_streak: int = 0                   # consecutive successful polls since the last failure
    bursting: bool = False               # polled at the burst interval around a scheduled release
    # conditional-GET validators (not exposed)
    etag: Optional[str] = field(default=None, repr=False)
    last_modified: Optional[str] = field(default=None, repr=False)

    def record_ok(self, status: int = 200):
        self.polls += 1
        self.last_ok = utc_now_iso()
        self.last_status = status
        self.consecutive_failures = 0
        self.ok_streak += 1
        if self.throttle_level and self.ok_streak >= polling.OK_STREAK_TO_RELAX:
            self.throttle_level -= 1                 # the host has tolerated us for a while: speed back up one step
            self.ok_streak = 0

    def record_failure(self, message: str, status: Optional[int] = None):
        self.polls += 1
        self.ok_streak = 0
        if status == 429:
            self.throttle_level = min(polling.MAX_THROTTLE_LEVEL, self.throttle_level + 1)
        self.consecutive_failures += 1
        self.total_failures += 1
        self.last_error = message[:200]
        self.last_error_at = utc_now_iso()
        self.last_status = status

    @property
    def status(self) -> str:
        if self.polls == 0:
            return "pending"
        if self.consecutive_failures == 0:
            return "ok"
        return "degraded" if self.consecutive_failures < 5 else "down"

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("etag", None)
        d.pop("last_modified", None)
        d["status"] = self.status
        return d


source_health: Dict[str, SourceHealth] = {}
telegram_health = SourceHealth("telegram")
_telegram_active = False


def get_health(source_id: str) -> SourceHealth:
    h = source_health.get(source_id)
    if h is None:
        h = source_health[source_id] = SourceHealth(source_id)
    return h


def sources_snapshot() -> List[dict]:
    """Registry + health, for GET /api/sources."""
    out = []
    settings = polling.PollSettings.from_env()
    for src in get_registry().values():
        item = src.to_dict()
        item.pop("strip_prefixes", None)
        item["health"] = get_health(src.id).to_dict() if src.enabled else None
        item["effective_interval"] = round(polling.effective_interval(src, settings), 2)
        out.append(item)
    if _telegram_active:
        out.append({
            "id": "telegram", "label": "Telegram channels", "url": "telegram://mtproto",
            "poll_interval": 0, "reliability": 0.4, "enabled": True,
            "category_hint": None, "group": "TELEGRAM",
            "health": telegram_health.to_dict(),
        })
    return out


# ═══════════════════════════════════════════════════════════════
#  Feed fetching / parsing
# ═══════════════════════════════════════════════════════════════

@dataclass
class FeedItem:
    title: str
    link: str
    published: Optional[datetime]   # timezone-aware UTC, or None
    guid: str = ""
    summary: str = ""               # the entry's summary (the SEC feed lists the 8-K item codes here)


@dataclass
class FetchResult:
    status: Optional[int]
    body: Optional[bytes] = None
    not_modified: bool = False
    error: Optional[str] = None
    retry_after: Optional[float] = None   # seconds, from a Retry-After header


_WS = re.compile(r"\s+")
_TAGS = re.compile(r"<[^>]+>")


def clean_title(raw: str, strip_prefixes: tuple = ()) -> str:
    t = unescape(_TAGS.sub(" ", raw or ""))
    t = _WS.sub(" ", t).strip()
    for p in strip_prefixes:
        if t.startswith(p):
            t = t[len(p):].strip()
    return t


def parse_feed(body: bytes) -> "tuple[List[FeedItem], bool]":
    """
    Parse feed bytes. Returns (items, parse_failed). parse_failed is True when
    the document is not a feed at all (no entries and the parser flagged it).
    """
    parsed = feedparser.parse(body)
    items: List[FeedItem] = []
    for entry in parsed.entries:
        title = getattr(entry, "title", "") or ""
        if not title.strip():
            continue
        pub = None
        tm = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        if tm:
            try:
                pub = datetime.fromtimestamp(calendar.timegm(tm), tz=timezone.utc)
            except (OverflowError, ValueError, OSError):
                pub = None
        items.append(FeedItem(
            title=title,
            link=getattr(entry, "link", "") or "",
            published=pub,
            guid=getattr(entry, "id", "") or "",
            summary=getattr(entry, "summary", "") or "",
        ))
    # feedparser sets `version` only when it recognised an RSS/Atom document
    failed = (not items) and not getattr(parsed, "version", "")
    return items, failed


def _ssl_context():
    try:
        import ssl
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None  # fall back to the platform default


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Retry-After in delta-seconds form (HTTP-date form is ignored). Capped at 1 hour."""
    if not value:
        return None
    try:
        return max(0.0, min(3600.0, float(value.strip())))
    except ValueError:
        return None


async def fetch_feed(session: aiohttp.ClientSession, src: Source, health: SourceHealth) -> FetchResult:
    """GET a feed with conditional headers. Never raises (except cancellation)."""
    headers = {
        "User-Agent": user_agent_for(src),
        "Accept": "application/rss+xml,application/atom+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if health.etag:
        headers["If-None-Match"] = health.etag
    if health.last_modified:
        headers["If-Modified-Since"] = health.last_modified
    try:
        async with session.get(src.url, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 304:
                return FetchResult(304, not_modified=True)
            if resp.status != 200:
                return FetchResult(resp.status, error=f"HTTP {resp.status}",
                                   retry_after=_parse_retry_after(resp.headers.get("Retry-After")))
            body = await resp.read()
            health.etag = resp.headers.get("ETag") or None
            health.last_modified = resp.headers.get("Last-Modified") or None
            return FetchResult(200, body=body)
    except asyncio.TimeoutError:
        return FetchResult(None, error="timeout")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # network, TLS, DNS ...
        return FetchResult(None, error=f"{type(e).__name__}: {e}")


# ═══════════════════════════════════════════════════════════════
#  Analysis plumbing
# ═══════════════════════════════════════════════════════════════

def _analyze(analyze_fn: Callable, text: str, group: str):
    """Call analyze_fn and normalise to (category, sentiment, priority, impact)."""
    res = analyze_fn(text, source=group)
    if isinstance(res, tuple):
        category, sentiment, priority = res[:3]
        return category, sentiment, priority, 0
    return res.category, res.sentiment, res.priority, getattr(res, "impact", 0)


def build_headline(src: Source, title: str, link: str, published: Optional[datetime],
                   analyze_fn: Callable, first_seen_ms: Optional[float] = None, summary: str = "") -> Optional[Headline]:
    """Run the filter for one item. Returns None when the item is filtered out."""
    t_ingested = latency.now_ms()
    category, sentiment, priority, impact = _analyze(analyze_fn, title, src.group)
    t_classified = latency.now_ms()

    filing = None
    if src.filings:
        import filings
        if filings.filings_enabled():
            filing = filings.enrich(title, summary)
            if filing is not None:
                title = filings.headline_title(filing)
                category = "SEC_FILING"
                priority = max(priority, src.passthrough_priority or 0, min(3, filing.severity) if filing.severity >= 2 else 0)
                impact = max(impact, 30 + 15 * filing.severity)

    if filing is None:
        if src.force_category and src.category_hint:
            category = src.category_hint
            if src.passthrough_priority is not None:
                priority = src.passthrough_priority
        elif category:
            if src.passthrough_priority is not None:
                priority = max(priority, src.passthrough_priority)
        elif src.passthrough_priority is not None:
            category = src.category_hint or "BREAKING"
            priority = src.passthrough_priority
        else:
            # Not a market category: a watchlist name still earns a place (never for noise).
            import watchlist
            if watchlist.current and not filters.is_noise(title) and watchlist.current.match(title):
                category, priority = "BREAKING", max(priority, watchlist.WATCHLIST_PRIORITY)
            else:
                return None

    first_seen = first_seen_ms if first_seen_ms else t_ingested
    published_ms = published.timestamp() * 1000.0 if published else None
    headline = Headline(
        id=_make_id(f"{src.id}|{link or title}"),
        timestamp=datetime.now().strftime("%H:%M:%S"),
        source=src.group,
        category=category,
        sentiment=sentiment or "NEUTRAL",
        title=(src.title_prefix + title)[:200].strip(),
        url=link or None,
        priority=priority,
        source_id=src.id,
        source_label=src.label,
        reliability=src.reliability,
        published=published.astimezone(timezone.utc).isoformat(timespec="seconds") if published else None,
        impact=impact,
        first_seen_ms=first_seen,
        detect_lag_ms=latency.compute_detect_lag(published_ms, first_seen),
        stamps={"ingested": t_ingested, "classified": t_classified},
        fast_lane=polling.is_fast_lane(src.reliability),
        ticker=filing.ticker if filing else None,
        filing=filing.to_dict() if filing else None,
    )
    import watchlist
    watchlist.apply(headline)
    return headline


async def process_items(src: Source, items: List[FeedItem], analyze_fn: Callable,
                        health: SourceHealth, first_poll: bool,
                        now: Optional[datetime] = None,
                        fetched_ms: Optional[float] = None) -> int:
    """
    Turn parsed feed items into headlines and emit them.
    Returns the number of headlines emitted. Old items (and, on the very first
    poll, undated items) are recorded as seen but not emitted so a restart does
    not replay stale news.
    """
    now = now or datetime.now(timezone.utc)
    fetched_ms = fetched_ms or latency.now_ms()      # when the response arrived = "first seen"
    emitted = 0
    for item in reversed(items):          # feeds are newest-first; emit oldest-first
        title = clean_title(item.title, src.strip_prefixes)
        if not title:
            continue
        key = f"{src.id}|{item.link or item.guid or title}"
        if not seen_ids.add(key):
            continue
        health.items_seen += 1

        if item.published is not None:
            if now - item.published > MAX_ITEM_AGE:
                continue
        elif first_poll:
            continue

        for w in polling.burst_plan.mark_item(src.id, title):
            logger.info(f"[{src.id}] release seen for '{w.label}' - ending burst polling")

        headline = build_headline(src, title, item.link, item.published, analyze_fn, fetched_ms, item.summary)
        if headline is None:
            continue
        # A first poll replays whatever the feed already holds; items without a trustworthy lag there are
        # backlog, not detections, so they stay out of the latency statistics.
        track = not (first_poll and headline.detect_lag_ms is None)
        if await emit(headline, track_latency=track):
            health.items_emitted += 1
            emitted += 1
            logger.info(f"[{src.id}] {headline.category} | {headline.title[:80]}")
    return emitted


async def emit(headline: Headline, track_latency: bool = True) -> bool:
    """
    Single exit point for new headlines. Fuzzy-duplicates of a story already
    seen in the rolling window are merged into the first headline (which gains
    a confirmation) and are NOT sent to the UI or trading queues again.
    Returns True when the headline was new.
    """
    first = deduper.check(headline)
    headline.stamp("deduped")
    if first is None:
        if track_latency:
            latency.tracker.note_report(headline.id, headline)
        await fan_out(headline)
        return True
    if track_latency:
        latency.tracker.note_report(first.id, headline)
    logger.debug(f"[dedup] {headline.source_id} merged into {first.source_id}: {headline.title[:70]}")
    if deduper.last_changed:
        await confirmation_queue.put(first)
    return False


# ═══════════════════════════════════════════════════════════════
#  Per-source polling loop
# ═══════════════════════════════════════════════════════════════

async def poll_source_once(session: aiohttp.ClientSession, src: Source, analyze_fn: Callable,
                           first_poll: bool) -> SourceHealth:
    """One poll of one source; updates and returns its health record."""
    health = get_health(src.id)
    result = await fetch_feed(session, src, health)
    fetched_ms = latency.now_ms()

    if result.not_modified:
        health.record_ok(304)
        return health
    if result.error or result.body is None:
        health.retry_after = result.retry_after or 0.0
        health.record_failure(result.error or "empty response", result.status)
        return health
    health.retry_after = 0.0

    try:
        items, parse_failed = parse_feed(result.body)
    except Exception as e:
        health.record_failure(f"parse error: {e}", result.status)
        return health
    if parse_failed:
        health.record_failure("response is not a parseable feed", result.status)
        return health

    health.record_ok(result.status or 200)
    try:
        await process_items(src, items, analyze_fn, health, first_poll, fetched_ms=fetched_ms)
    except Exception as e:
        logger.error(f"[{src.id}] processing error: {e}")
    return health


_wakers: Dict[str, asyncio.Event] = {}      # source id -> event that cuts worker 0's sleep short (burst start)


def wake_source(source_id: str) -> bool:
    """Interrupt the sleep of a source's first poller so it can re-plan (a burst window just opened)."""
    ev = _wakers.get(source_id)
    if ev is None:
        return False
    ev.set()
    return True


async def _sleep_or_wake(delay: float, wake: Optional[asyncio.Event]):
    if wake is None:
        await asyncio.sleep(delay)
        return
    try:
        await asyncio.wait_for(wake.wait(), delay)
    except asyncio.TimeoutError:
        pass
    wake.clear()


async def burst_watcher(plan: Optional[polling.BurstPlan] = None, max_sleep: float = 5.0):
    """Wake the pollers of every source whose burst window has just opened."""
    plan = plan or polling.burst_plan
    while True:
        for sid in plan.activate_due():
            if wake_source(sid):
                logger.info(f"[{sid}] burst polling started")
        nxt = plan.next_change(plan._clock())
        wait = max_sleep if nxt is None else max(0.05, min(max_sleep, nxt - plan._clock()))
        await asyncio.sleep(wait)


async def _source_loop(session: aiohttp.ClientSession, src: Source, analyze_fn: Callable,
                       worker: int = 0, settings: Optional[polling.PollSettings] = None,
                       plan: Optional[polling.BurstPlan] = None):
    """
    One poller of `src`. Sources with `stagger` > 1 run several of these (worker 0..N-1), offset by
    interval/N, sharing one SourceHealth and therefore one set of ETag/Last-Modified validators.
    """
    settings = settings or polling.PollSettings.from_env()
    plan = plan or polling.burst_plan
    health = get_health(src.id)
    first_poll = True
    wake = None
    if worker == 0:
        wake = _wakers.setdefault(src.id, asyncio.Event())
    await asyncio.sleep(polling.start_offset(src, worker, settings))   # spread start-up load, set stagger phase
    while True:
        try:
            await poll_source_once(session, src, analyze_fn, first_poll)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            health.record_failure(f"unexpected: {e}")
        if health.consecutive_failures == 0:
            first_poll = False
        bursting = plan.active_for(src.id) is not None
        delay = polling.next_delay(src, health, settings, bursting=bursting)
        health.next_poll_in = round(delay, 1)
        health.bursting = bursting
        if health.consecutive_failures:
            logger.warning(
                f"[{src.id}] failure #{health.consecutive_failures}: {health.last_error} "
                f"- retry in {delay:.0f}s"
            )
        await _sleep_or_wake(delay, wake)


async def rss_ingester(analyze_fn: Callable, sources: Optional[List[Source]] = None):
    """Run one polling task per enabled source until cancelled."""
    srcs = sources if sources is not None else enabled_sources()
    logger.info(f"RSS ingester started - {len(srcs)} sources")
    connector = aiohttp.TCPConnector(ssl=_ssl_context(), limit=40)
    async with aiohttp.ClientSession(connector=connector) as session:
        settings = polling.PollSettings.from_env()
        tasks = [asyncio.create_task(_source_loop(session, s, analyze_fn, w, settings), name=f"src:{s.id}:{w}")
                 for s in srcs for w in range(polling.pollers_for(s, settings))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


# ═══════════════════════════════════════════════════════════════
#  Telegram Ingester (optional)
# ═══════════════════════════════════════════════════════════════

TELEGRAM_CHANNELS = [
    'newrulesgeo', 'rybar_in_english', 'intelslava',
    'ClashReport', 'worldnews'
]

_TELEGRAM_SRC = Source(
    id="telegram", label="Telegram channels", url="https://t.me/",
    poll_interval=1, reliability=0.4, group="TELEGRAM",
)


async def telegram_ingester(queue: asyncio.Queue, analyze_fn: Callable,
                            api_id: int, api_hash: str):
    """
    Listens to Telegram channels via MTProto.
    Requires Telethon, valid Telegram API credentials and an already
    authorized session file. Skips itself (info log) when any of that is missing.
    """
    global _telegram_active
    try:
        from telethon import TelegramClient, events
    except ImportError:
        logger.info("Telethon not installed - Telegram ingester disabled")
        return

    # Session file: TG_SESSION env (default "terminal_session") next to this module.
    # The session must already be authorized (see legacy/main.py for first-time login).
    session_name = os.getenv('TG_SESSION', 'terminal_session')
    session_path = session_name if os.path.isabs(session_name) else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), session_name
    )

    if not os.path.exists(session_path + '.session'):
        logger.info(
            "Telegram session file not found (%s.session) - Telegram ingester skipped. "
            "Authenticate once with `python legacy/main.py` to enable it.", session_path
        )
        return

    client = TelegramClient(session_path, api_id, api_hash)

    try:
        # Connect without prompting for phone number
        await client.connect()

        if not await client.is_user_authorized():
            logger.info("Telegram session not authorized - Telegram ingester skipped (run legacy/main.py to log in)")
            await client.disconnect()
            return

    except Exception as e:
        logger.warning(f"Telegram connection failed - ingester skipped: {e}")
        return

    _telegram_active = True
    telegram_health.record_ok()
    logger.info(f"Telegram Ingester started - listening to {len(TELEGRAM_CHANNELS)} channels")

    @client.on(events.NewMessage(chats=TELEGRAM_CHANNELS))
    async def _handler(event):
        text = event.message.message or ''
        if not text or len(text) < 10:
            return

        clean_text = text.replace('\n', ' | ').strip()
        if not seen_ids.add(f"telegram|{_make_id(text)}"):
            return
        telegram_health.items_seen += 1
        telegram_health.record_ok()

        headline = build_headline(_TELEGRAM_SRC, clean_text, "", None, analyze_fn)
        if headline is None:
            return
        headline.id = _make_id(text)
        if await emit(headline):
            telegram_health.items_emitted += 1
            logger.info(f"[TELEGRAM] {headline.category} | {clean_text[:80]}")

    try:
        await client.run_until_disconnected()
    finally:
        _telegram_active = False
        await client.disconnect()
