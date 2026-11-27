# subscribers.py
"""
Subscriber accounts for the paid API: API keys, plans, entitlements, per-key rate limits, webhook settings.

* Keys look like `sqb_<id>_<secret>`. Only `sha256(secret)` is stored, so a database leak does not reveal a key, and the
  plaintext is shown exactly once, at creation. It is never logged. Lookup is by the public `<id>`; the hash comparison is
  constant time and an unknown id is compared against a dummy hash so timing does not reveal which ids exist.
* A plan sets a rate limit and a default entitlement (which card categories and which assets the key may see). A key may
  override both. An asset entitlement trims the legs of a card; a card with no entitled leg is not delivered at all.
* Webhook secrets must be readable to sign payloads, so they are stored as is (they authenticate us to the subscriber, not
  the subscriber to us). The database file should be protected like any secret store.

Pure stdlib sqlite3: the CLI (`squawkbox keys ...`) and the server share the same file.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

logger = logging.getLogger("squawkbox.subscribers")

KEY_PREFIX = "sqb"
_KEY_RX = re.compile(r"^sqb_([0-9a-f]{8})_([A-Za-z0-9_-]{20,128})$")
_DUMMY_HASH = hashlib.sha256(b"squawkbox-dummy-secret").hexdigest()


@dataclass(frozen=True)
class Plan:
    name: str
    rate_per_min: int
    categories: Optional[Tuple[str, ...]]        # None = every category
    assets: Optional[Tuple[str, ...]]            # None = every asset
    webhooks: bool
    max_streams: int
    description: str


# Example plans, maintained here, not a pricing decision. Any key can override the rate limit and the entitlement.
_RATES_AND_MACRO = ("ES", "NQ", "SPY", "US2Y", "US10Y", "DXY", "GOLD", "OIL")
PLANS: Dict[str, Plan] = {p.name: p for p in (
    Plan("basic", 30, ("DATA_RELEASE", "FED_SPEAK", "MACRO_DATA", "CENTRAL_BANKS"), _RATES_AND_MACRO, False, 1,
         "Macro cards on indices, rates, USD, gold and oil. Polling and one SSE stream, no webhooks."),
    Plan("pro", 120, None, None, True, 3, "Every category and asset, webhooks, three concurrent streams."),
    Plan("internal", 600, None, None, True, 10, "Operator and test use."),
)}


def parse_list(value, upper: bool = True) -> Optional[Tuple[str, ...]]:
    """'a, b' / ['a','b'] -> ('A','B'); None or empty -> None."""
    if value is None:
        return None
    items = value.split(",") if isinstance(value, str) else list(value)
    out = tuple(dict.fromkeys((str(i).strip().upper() if upper else str(i).strip()) for i in items if str(i).strip()))
    return out or None


PUBLIC_EXTRA = ("release", "filing")             # the parsed figure and the 8-K items; everything else in `extra` is internal


def subscriber_view(card: dict) -> dict:
    """
    A card as a subscriber receives it: no rules-engine `playbook` internals, only the public parts of `extra` (never the operator's
    `watchlist_hits`), and no "On your watchlist" wording, which describes the operator's own list. A copy; the input is untouched.
    """
    out = dict(card)
    if out.get("playbook") is not None:
        out["playbook"] = None                    # the rules engine's theme and trigger ids are internals (key kept: stable schema)
    extra = card.get("extra")
    if isinstance(extra, dict):
        out["extra"] = {k: v for k, v in extra.items() if k in PUBLIC_EXTRA}
    thesis = card.get("thesis")
    if isinstance(thesis, str) and "watchlist" in thesis.lower():
        out["thesis"] = re.sub(r"on your watchlist", "Watchlist match", thesis, flags=re.I)
        out["thesis"] = re.sub(r"your watchlist", "the watchlist", out["thesis"], flags=re.I)
    return out


@dataclass
class Subscriber:
    key_id: str
    name: str
    plan: str
    rate_per_min: int
    categories: Optional[Tuple[str, ...]]
    assets: Optional[Tuple[str, ...]]
    max_streams: int = 1
    webhook_url: str = ""
    webhook_secret: str = ""
    filters: dict = field(default_factory=dict)       # min_confidence, categories, assets, watchlist
    created_ms: float = 0.0
    revoked_ms: Optional[float] = None
    last_used_ms: Optional[float] = None

    @property
    def active(self) -> bool:
        return self.revoked_ms is None

    @property
    def webhooks_allowed(self) -> bool:
        return PLANS.get(self.plan, PLANS["basic"]).webhooks

    def entitled(self, card: dict) -> Optional[dict]:
        """The card as this subscriber may see it (legs trimmed to entitled assets), or None when nothing is entitled."""
        if self.categories is not None and card.get("category") not in self.categories:
            return None
        card = subscriber_view(card)
        if self.assets is None:
            return card
        legs = [l for l in card.get("assets", []) if l.get("asset") in self.assets]
        if not legs:
            return None
        # a conflict names another card's headline on an asset: show only those on assets this key is entitled to
        conflicts = [c for c in card.get("conflicts", []) if c.get("asset") in self.assets]
        return {**card, "assets": legs, "conflicts": conflicts}

    def public(self) -> dict:
        """Safe to show the subscriber: never the hash, never the webhook secret."""
        return {"key_id": self.key_id, "name": self.name, "plan": self.plan, "rate_per_min": self.rate_per_min,
                "categories": list(self.categories) if self.categories else "all",
                "assets": list(self.assets) if self.assets else "all", "max_streams": self.max_streams,
                "webhook": {"url": self.webhook_url, "filters": self.filters} if self.webhook_url else None,
                "created_ms": self.created_ms}


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class KeyStore:
    """API keys and webhook settings in SQLite (shared with trading.db)."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time):
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    key_hash TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    rate_per_min INTEGER NOT NULL,
                    categories TEXT,              -- JSON list or NULL (= plan default)
                    assets TEXT,                  -- JSON list or NULL (= plan default)
                    created_ms REAL NOT NULL,
                    revoked_ms REAL,
                    last_used_ms REAL,
                    webhook_url TEXT,
                    webhook_secret TEXT,
                    filters TEXT                  -- JSON: min_confidence, categories, assets, watchlist
                );
                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_id TEXT NOT NULL,
                    event_seq INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    ok INTEGER NOT NULL,
                    status_code INTEGER,
                    error TEXT,
                    ts_ms REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_key ON webhook_deliveries(key_id, id);
            """)
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    # ─── rows -> Subscriber ───

    def _plan_default(self, plan: str) -> Plan:
        return PLANS.get(plan, PLANS["basic"])

    def _from_row(self, row: sqlite3.Row) -> Subscriber:
        plan = self._plan_default(row["plan"])
        cats = json.loads(row["categories"]) if row["categories"] else (list(plan.categories) if plan.categories else None)
        assets = json.loads(row["assets"]) if row["assets"] else (list(plan.assets) if plan.assets else None)
        return Subscriber(
            key_id=row["key_id"], name=row["name"], plan=row["plan"], rate_per_min=row["rate_per_min"],
            categories=tuple(cats) if cats else None, assets=tuple(assets) if assets else None,
            max_streams=plan.max_streams, webhook_url=row["webhook_url"] or "", webhook_secret=row["webhook_secret"] or "",
            filters=json.loads(row["filters"]) if row["filters"] else {}, created_ms=row["created_ms"],
            revoked_ms=row["revoked_ms"], last_used_ms=row["last_used_ms"])

    # ─── admin ───

    def create(self, name: str, plan: str = "pro", rate_per_min: Optional[int] = None,
               categories: Optional[Sequence[str]] = None, assets: Optional[Sequence[str]] = None) -> Tuple[str, Subscriber]:
        """Create a key. Returns (plaintext key, subscriber). The plaintext is not recoverable afterwards."""
        name = " ".join((name or "").split())[:80]
        if not name:
            raise ValueError("a name is required")
        if plan not in PLANS:
            raise ValueError(f"unknown plan {plan!r}; choose one of {', '.join(PLANS)}")
        rate = int(rate_per_min) if rate_per_min is not None else PLANS[plan].rate_per_min
        if rate < 1 or rate > 100_000:
            raise ValueError("rate limit must be between 1 and 100000 requests per minute")
        with self._lock:
            while True:
                key_id = secrets.token_hex(4)
                if not self._conn.execute("SELECT 1 FROM api_keys WHERE key_id = ?", (key_id,)).fetchone():
                    break
            secret = secrets.token_urlsafe(32)
            self._conn.execute(
                "INSERT INTO api_keys (key_id, name, key_hash, plan, rate_per_min, categories, assets, created_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (key_id, name, _hash_secret(secret), plan, rate,
                 json.dumps(list(parse_list(categories))) if parse_list(categories) else None,
                 json.dumps(list(parse_list(assets))) if parse_list(assets) else None, self._clock() * 1000.0))
            self._conn.commit()
        logger.info(f"API key {key_id} created for {name!r} on plan {plan}")
        return f"{KEY_PREFIX}_{key_id}_{secret}", self.get(key_id)

    def get(self, key_id: str) -> Optional[Subscriber]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
        return self._from_row(row) if row else None

    def list(self) -> List[Subscriber]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM api_keys ORDER BY created_ms").fetchall()
        return [self._from_row(r) for r in rows]

    def revoke(self, key_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE api_keys SET revoked_ms = ? WHERE key_id = ? AND revoked_ms IS NULL",
                                     (self._clock() * 1000.0, key_id))
            self._conn.commit()
        if cur.rowcount:
            logger.info(f"API key {key_id} revoked")
        return bool(cur.rowcount)

    # ─── authentication ───

    def authenticate(self, raw_key: Optional[str]) -> Optional[Subscriber]:
        """The subscriber for a plaintext key, or None (malformed, unknown, wrong secret or revoked), in constant time."""
        m = _KEY_RX.match((raw_key or "").strip())
        key_id, secret = (m.group(1), m.group(2)) if m else ("00000000", "x" * 32)
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
        stored = row["key_hash"] if row else _DUMMY_HASH
        match = hmac.compare_digest(_hash_secret(secret), stored)
        if not (m and row and match) or row["revoked_ms"] is not None:
            return None
        sub = self._from_row(row)
        now = self._clock() * 1000.0
        if not sub.last_used_ms or now - sub.last_used_ms > 60_000:            # at most one write a minute per key
            with self._lock:
                self._conn.execute("UPDATE api_keys SET last_used_ms = ? WHERE key_id = ?", (now, key_id))
                self._conn.commit()
            sub.last_used_ms = now
        return sub

    # ─── webhook + filters ───

    def set_webhook(self, key_id: str, url: str, filters: Optional[dict] = None, rotate_secret: bool = False) -> Optional[str]:
        """Set the webhook URL and filters. Returns a new secret when one was generated (first time or rotated), else None."""
        sub = self.get(key_id)
        if sub is None:
            raise KeyError(key_id)
        secret = None
        if rotate_secret or not sub.webhook_secret:
            secret = "whsec_" + secrets.token_urlsafe(32)
        with self._lock:
            self._conn.execute("UPDATE api_keys SET webhook_url = ?, webhook_secret = ?, filters = ? WHERE key_id = ?",
                               (url, secret or sub.webhook_secret, json.dumps(filters if filters is not None else sub.filters), key_id))
            self._conn.commit()
        return secret

    def clear_webhook(self, key_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE api_keys SET webhook_url = NULL, webhook_secret = NULL WHERE key_id = ?", (key_id,))
            self._conn.commit()

    def set_filters(self, key_id: str, filters: dict) -> None:
        with self._lock:
            self._conn.execute("UPDATE api_keys SET filters = ? WHERE key_id = ?", (json.dumps(filters), key_id))
            self._conn.commit()

    def webhook_subscribers(self) -> List[Subscriber]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM api_keys WHERE revoked_ms IS NULL AND webhook_url IS NOT NULL AND webhook_url != ''").fetchall()
        return [s for s in (self._from_row(r) for r in rows) if s.webhooks_allowed]

    def log_delivery(self, key_id: str, event_seq: int, attempts: int, ok: bool, status: Optional[int], error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO webhook_deliveries (key_id, event_seq, attempts, ok, status_code, error, ts_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key_id, event_seq, attempts, int(ok), status, error[:300], self._clock() * 1000.0))
            self._conn.commit()

    def deliveries(self, key_id: str, limit: int = 20) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_seq, attempts, ok, status_code, error, ts_ms FROM webhook_deliveries WHERE key_id = ? "
                "ORDER BY id DESC LIMIT ?", (key_id, limit)).fetchall()
        return [dict(r) for r in rows]


# ═══════════════════════════════════════════════════════════════
#  Per-key rate limiting
# ═══════════════════════════════════════════════════════════════

class TokenBucket:
    """Capacity = the per-minute limit, refilled continuously. `take` returns (allowed, remaining, retry_after_sec)."""

    def __init__(self, per_min: int, clock: Callable[[], float] = time.monotonic):
        self.capacity = float(per_min)
        self.rate = per_min / 60.0
        self.tokens = float(per_min)
        self._clock = clock
        self._last = clock()

    def take(self) -> Tuple[bool, int, float]:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self._last) * self.rate)
        self._last = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True, int(self.tokens), 0.0
        return False, 0, (1.0 - self.tokens) / self.rate


class RateLimits:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._buckets: Dict[str, TokenBucket] = {}

    def take(self, sub: Subscriber) -> Tuple[bool, int, float]:
        b = self._buckets.get(sub.key_id)
        if b is None or b.capacity != float(sub.rate_per_min):
            b = self._buckets[sub.key_id] = TokenBucket(sub.rate_per_min, self._clock)
        return b.take()


# ═══════════════════════════════════════════════════════════════
#  Filters and webhook helpers
# ═══════════════════════════════════════════════════════════════

def clean_filters(raw: Optional[dict]) -> dict:
    """Validate subscriber-supplied filters: min_confidence 0-1, upper-case categories / assets, a bounded watchlist."""
    raw = raw or {}
    out: dict = {}
    if raw.get("min_confidence") not in (None, ""):
        mc = float(raw["min_confidence"])
        if not 0.0 <= mc <= 1.0:
            raise ValueError("min_confidence must be between 0 and 1")
        out["min_confidence"] = mc
    for k in ("categories", "assets"):
        v = parse_list(raw.get(k))
        if v:
            out[k] = list(v)[:50]
    wl = parse_list(raw.get("watchlist"), upper=False)
    if wl:
        out["watchlist"] = clean_watchlist_terms(wl)
    return out


MAX_WATCHLIST_TERMS = 100
_TICKER_TERM = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")
# Words that appear in nearly every headline: a term like this would match everything and defeat the filter.
_TERM_STOPLIST = frozenset("""
a an the and or of to in on at by for from with as is are was were be been it its this that these those not no
has have had will would can could may new says said say news stock stocks market markets today after over
""".split())


def clean_watchlist_terms(terms: Sequence[str]) -> List[str]:
    """
    Validate a subscriber's watchlist terms. They only filter that subscriber's own deliveries, but a junk term ("the") would
    match every card, so reject it: at most MAX_WATCHLIST_TERMS, 2-60 characters, a ticker-shaped upper-case symbol or a
    phrase of 3+ characters, and never a stopword.
    """
    out: List[str] = []
    for raw in terms:
        t = str(raw).strip()
        bare = t.lstrip("$")
        if len(t) > 60:
            raise ValueError("watchlist terms are limited to 60 characters")
        if len(bare) < 2:
            raise ValueError(f"watchlist term {t!r} is too short")
        if bare.lower() in _TERM_STOPLIST:
            raise ValueError(f"watchlist term {t!r} is too common to be useful")
        if len(bare) < 3 and not _TICKER_TERM.match(bare):
            raise ValueError(f"watchlist term {t!r} must be an upper-case ticker or at least 3 characters")
        if t not in out:
            out.append(t)
    if len(out) > MAX_WATCHLIST_TERMS:
        raise ValueError(f"at most {MAX_WATCHLIST_TERMS} watchlist terms per key")
    return out


def card_matches_filters(card: dict, filters: dict) -> bool:
    """Per-subscriber filter: min confidence, categories, assets (any leg), watchlist (any term). Empty filter = everything."""
    if card.get("confidence", 0.0) < float(filters.get("min_confidence", 0.0)):
        return False
    cats = filters.get("categories")
    if cats and card.get("category") not in cats:
        return False
    assets = filters.get("assets")
    if assets and not any(l.get("asset") in assets for l in card.get("assets", [])):
        return False
    terms = filters.get("watchlist")
    if terms and not watchlist_match(terms, card):
        return False
    return True


def watchlist_match(terms: Sequence[str], card: dict) -> bool:
    """A term matches a ticker leg (`AAPL` or `$AAPL`), or appears as whole words in the headline or thesis."""
    tickers = {l["asset"][7:] for l in card.get("assets", []) if str(l.get("asset", "")).startswith("TICKER:")}
    text = f"{card.get('headline', '')} {card.get('thesis', '')}"
    for raw in terms:
        t = raw.strip().lstrip("$")
        if not t:
            continue
        if t.upper() in tickers:
            return True
        if len(t) >= 3 and re.search(rf"(?<!\w){re.escape(t)}(?!\w)", text, re.I):
            return True
    return False


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    """`v1=<hex>`: HMAC-SHA256 of `<timestamp>.<body>` keyed with the webhook secret."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"v1={mac}"


def verify_signature(secret: str, timestamp: int, body: bytes, header: str, tolerance_sec: int = 300,
                     now: Optional[float] = None) -> bool:
    """What a subscriber runs: constant-time compare, and reject a stale timestamp (replay)."""
    if abs((time.time() if now is None else now) - int(timestamp)) > tolerance_sec:
        return False
    return hmac.compare_digest(sign_payload(secret, timestamp, body), header or "")


def _is_public_ip(ip: str) -> bool:
    """True only for a globally routable unicast address (`is_global` also rejects CGNAT 100.64/10, benchmarking, ...)."""
    try:
        a = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address):
        # An IPv6 form that carries an IPv4 address is judged by the IPv4 address it carries.
        embedded = a.ipv4_mapped or a.sixtofour or (a.teredo[1] if a.teredo else None)
        if embedded is None and a in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(a) & 0xFFFFFFFF)
        if embedded is not None:
            return _is_public_ip(str(embedded))
    return a.is_global and not a.is_multicast and not a.is_unspecified


class NonPublicAddress(OSError):
    """A webhook host resolved to an address that is not publicly routable."""


def validate_webhook_url(url: str, allow_insecure: bool = False) -> str:
    """https only (http with `allow_insecure`), no credentials in the URL, no private or loopback IP literal."""
    url = (url or "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        raise ValueError("invalid webhook URL")
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ValueError("webhook URL must be http(s) with a host")
    if parsed.scheme == "http" and not allow_insecure:
        raise ValueError("webhook URL must use https")
    if parsed.username or parsed.password:
        raise ValueError("webhook URL must not contain credentials")
    host = parsed.hostname
    if not allow_insecure:
        if host.lower() == "localhost" or host.lower().endswith((".local", ".internal", ".localhost")):
            raise ValueError("webhook URL must not point at a local host")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass                                   # a name, not an IP literal: checked again when delivering
        else:
            if not _is_public_ip(host):
                raise ValueError("webhook URL must not point at a private or loopback address")
    return url


def resolve_public(host: str, port: int = 0, family: int = 0) -> List[Tuple[int, str]]:
    """
    Resolve `host` ONCE and return its (family, ip) pairs, raising NonPublicAddress unless every address is public. The caller
    connects to these addresses, not to the name, so a second DNS answer can never redirect the connection (DNS rebinding).
    """
    infos = socket.getaddrinfo(host, port or None, family, socket.SOCK_STREAM)
    out = [(i[0], i[4][0].split("%", 1)[0]) for i in infos]
    if not out or not all(_is_public_ip(ip) for _, ip in out):
        raise NonPublicAddress(f"{host} does not resolve to a public address")
    return out


def host_resolves_public(host: str) -> bool:
    """True when every address the name resolves to is public."""
    try:
        resolve_public(host)
    except OSError:
        return False
    return True
