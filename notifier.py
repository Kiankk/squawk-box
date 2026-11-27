# notifier.py
"""
Alert webhooks: Discord, Slack and Telegram (Bot HTTP API) notifications for
signals and trades.

Design rules:
  * NEVER block or break the trading path. ``notify_*`` are synchronous, O(1) and
    swallow every error; they only put an event on a bounded queue. A background
    worker does the formatting and the HTTP calls.
  * Bounded memory: when the queue is full the OLDEST pending alert is dropped.
  * Per-channel rate limit (token bucket) so a headline storm cannot spam a channel
    or trip the provider's own limits.
  * Retries with exponential backoff on network errors, HTTP 5xx and 429
    (honouring Retry-After). Other 4xx responses are not retried.
  * Secrets (webhook URLs, bot token) are never logged.

Configuration (environment):
  DISCORD_WEBHOOK_URL, SLACK_WEBHOOK_URL, TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
  NOTIFY_MIN_CONFIDENCE (0.75)  NOTIFY_MIN_PRIORITY (2)  NOTIFY_TRADES (1)
  NOTIFY_RATE_PER_MIN (20)      NOTIFY_MAX_RETRIES (3)   NOTIFY_BACKOFF_SEC (1.0)
  NOTIFY_QUEUE_SIZE (100)
"""

import asyncio
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional

import aiohttp

logger = logging.getLogger("squawkbox.notifier")

DISCORD = "discord"
SLACK = "slack"
TELEGRAM = "telegram"

_MAX_LEN = {DISCORD: 1900, SLACK: 3000, TELEGRAM: 4000}
_MENTION = re.compile(r"@(everyone|here)", re.I)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_num(name: str, default, cast=float):
    try:
        raw = os.getenv(name)
        return cast(raw) if raw not in (None, "") else default
    except ValueError:
        logger.warning(f"Ignoring invalid {name}={os.getenv(name)!r}")
        return default


@dataclass
class NotifierConfig:
    discord_url: str = ""
    slack_url: str = ""
    telegram_token: str = ""
    telegram_chat_id: str = ""
    min_confidence: float = 0.75
    min_priority: int = 2
    notify_trades: bool = True
    notify_fast_headlines: bool = True
    notify_releases: bool = True
    notify_cards: bool = True
    rate_per_min: int = 20
    max_retries: int = 3
    backoff_sec: float = 1.0
    queue_size: int = 100

    @classmethod
    def from_env(cls) -> "NotifierConfig":
        return cls(
            discord_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            slack_url=os.getenv("SLACK_WEBHOOK_URL", "").strip(),
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            min_confidence=_env_num("NOTIFY_MIN_CONFIDENCE", 0.75),
            min_priority=_env_num("NOTIFY_MIN_PRIORITY", 2, int),
            notify_trades=_env_bool("NOTIFY_TRADES", True),
            notify_fast_headlines=_env_bool("NOTIFY_FAST_HEADLINES", True),
            notify_releases=_env_bool("NOTIFY_RELEASES", True),
            notify_cards=_env_bool("NOTIFY_CARDS", True),
            rate_per_min=_env_num("NOTIFY_RATE_PER_MIN", 20, int),
            max_retries=_env_num("NOTIFY_MAX_RETRIES", 3, int),
            backoff_sec=_env_num("NOTIFY_BACKOFF_SEC", 1.0),
            queue_size=max(1, _env_num("NOTIFY_QUEUE_SIZE", 100, int)),
        )

    def channels(self) -> List[str]:
        out = []
        if self.discord_url:
            out.append(DISCORD)
        if self.slack_url:
            out.append(SLACK)
        if self.telegram_token and self.telegram_chat_id:
            out.append(TELEGRAM)
        return out


# ═══════════════════════════════════════════════════════════════
#  Formatting
# ═══════════════════════════════════════════════════════════════

def _bold(style: str, text: str) -> str:
    if style == DISCORD:
        return f"**{text}**"
    if style == SLACK:
        return f"*{text}*"
    return text                       # Telegram text is sent without parse_mode (no escaping pitfalls)


def _clean(text: str, limit: int = 200) -> str:
    text = _MENTION.sub(lambda m: "@​" + m.group(1), str(text or ""))   # defuse @everyone / @here
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _price(value) -> str:
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "n/a"


def format_message(event: dict, style: str) -> str:
    """Render an event dict ({"kind": "signal"|"trade_open"|"trade_close", ...}) for one channel."""
    kind = event.get("kind")
    b = lambda t: _bold(style, t)  # noqa: E731
    if kind == "signal":
        arrow = "LONG" if event.get("direction") == "LONG" else "SHORT"
        tag = "  [RULES FALLBACK - LLM unavailable]" if event.get("signal_source") == "rules_fallback" else ""
        lines = [
            f"{b('SIGNAL ' + arrow + ' ' + str(event.get('instrument')))}  conf {float(event.get('confidence', 0)):.0%}{tag}",
            _clean(event.get("headline_text", "")),
            f"{event.get('category', '?')} | {event.get('source', '?')} | urgency {event.get('urgency', '?')} "
            f"| magnitude {event.get('magnitude', '?')}",
        ]
        if event.get("reasoning"):
            lines.append(_clean(event["reasoning"], 240))
    elif kind == "headline":
        lines = [
            f"{b('FAST ' + str(event.get('category', '?')))}  {event.get('source', '?')} "
            f"(reliability {float(event.get('reliability', 0)):.0%}) - before analysis",
            _clean(event.get("title", "")),
        ]
    elif kind == "release":
        lines = [f"{b('DATA RELEASE')}  {event.get('magnitude', '?')}  (rules-based, no LLM)", _clean(event.get("line", ""), 300)]
        if event.get("impact"):
            lines.append("Impact: " + ", ".join(f"{i['instrument']} {i['direction']}" for i in event["impact"]))
    elif kind == "card":
        legs = ", ".join(f"{a['label']} {a['direction']}" for a in event.get("assets", [])[:6])
        lines = [f"{b('CARD ' + str(event.get('category', '?')))}  conf {float(event.get('confidence', 0)):.0%} | "
                 f"{event.get('horizon', '?')} | source reliability {float(event.get('source_reliability', 0)):.0%}",
                 _clean(event.get("headline", "")), f"Assets: {legs}", "Why: " + _clean(event.get("thesis", ""), 240),
                 "Wrong if: " + _clean(event.get("invalidation", ""), 200)]
        if event.get("conflicts"):
            lines.append("Conflicts: " + _clean(event["conflicts"], 200))
    elif kind == "card_invalidated":
        lines = [f"{b('CARD INVALIDATED')}  {event.get('reason', '')}", _clean(event.get("headline", "")),
                 "By: " + _clean(event.get("by", ""), 240)]
    elif kind == "briefing":
        text = _MENTION.sub(lambda m: "@\u200b" + m.group(1), str(event.get("text", "")))
        limit = _MAX_LEN.get(style, 1900)
        return text if len(text) <= limit else text[: limit - 1] + "…"
    elif kind == "trade_open":
        mode = " (paper)" if event.get("paper") else ""
        lines = [
            f"{b('TRADE OPENED ' + str(event.get('direction')) + ' ' + str(event.get('instrument')))}{mode}",
            f"entry {_price(event.get('entry_price'))} | size {_price(event.get('position_usd'))} | "
            f"SL {_price(event.get('stop_loss'))} | TP {_price(event.get('take_profit'))}",
            _clean(event.get("headline_text", "")),
        ]
    elif kind == "trade_close":
        pnl = event.get("pnl", 0.0) or 0.0
        lines = [
            f"{b('TRADE CLOSED ' + str(event.get('direction')) + ' ' + str(event.get('instrument')))} "
            f"[{event.get('reason', '')}]",
            f"entry {_price(event.get('entry_price'))} -> exit {_price(event.get('exit_price'))} | "
            f"P&L {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} ({event.get('pnl_pct', 0):+.2f}%) | "
            f"equity {_price(event.get('equity'))}",
        ]
    else:
        lines = [_clean(event.get("text", ""))]
    text = "\n".join(lines)
    limit = _MAX_LEN.get(style, 1900)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_request(channel: str, text: str, cfg: NotifierConfig):
    """(url, json_payload) for one channel."""
    if channel == DISCORD:
        return cfg.discord_url, {"content": text, "allowed_mentions": {"parse": []}}
    if channel == SLACK:
        return cfg.slack_url, {"text": text}
    return (
        f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
        {"chat_id": cfg.telegram_chat_id, "text": text, "disable_web_page_preview": True},
    )


# ═══════════════════════════════════════════════════════════════
#  Rate limiter
# ═══════════════════════════════════════════════════════════════

class RateLimiter:
    """Token bucket: at most `per_min` messages per rolling minute (burst == per_min)."""

    def __init__(self, per_min: int, clock: Callable[[], float] = time.monotonic):
        self.capacity = max(1, per_min)
        self.tokens = float(self.capacity)
        self.rate = self.capacity / 60.0
        self._clock = clock
        self._last = clock()

    def allow(self) -> bool:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self._last) * self.rate)
        self._last = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


# ═══════════════════════════════════════════════════════════════
#  Notifier
# ═══════════════════════════════════════════════════════════════

class Notifier:
    def __init__(
        self,
        config: Optional[NotifierConfig] = None,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
        sleep: Callable[[float], Awaitable] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config or NotifierConfig.from_env()
        self._session_factory = session_factory or (
            lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        )
        self._sleep = sleep
        self._queue: deque = deque()
        self._wakeup: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task] = None
        self._session = None
        self._limiters: Dict[str, RateLimiter] = {
            ch: RateLimiter(self.config.rate_per_min, clock) for ch in self.config.channels()
        }
        self.stats = {"queued": 0, "sent": 0, "failed": 0, "dropped_full": 0, "rate_limited": 0, "retries": 0}

    @property
    def enabled(self) -> bool:
        return bool(self._limiters)

    @property
    def channels(self) -> List[str]:
        return list(self._limiters)

    # ─── Producer side (synchronous, never raises) ────────────

    def enqueue(self, event: dict) -> bool:
        """Queue an event. Returns False when disabled. Drops the oldest item if the queue is full."""
        if not self.enabled:
            return False
        try:
            if len(self._queue) >= self.config.queue_size:
                self._queue.popleft()
                self.stats["dropped_full"] += 1
            self._queue.append(event)
            self.stats["queued"] += 1
            if self._wakeup is not None:
                self._wakeup.set()
            return True
        except Exception as e:  # pragma: no cover - defensive, enqueue must never raise
            logger.debug(f"notify enqueue failed: {e}")
            return False

    def notify_signal(self, signal, priority: Optional[int] = None) -> bool:
        """Queue an alert for an LLM/rules signal if it clears the confidence and priority bars."""
        try:
            if not self.enabled:
                return False
            if getattr(signal, "direction", None) not in ("LONG", "SHORT"):
                return False
            if signal.confidence < self.config.min_confidence:
                return False
            if priority is None:
                from filters import CATEGORY_PRIORITY
                priority = CATEGORY_PRIORITY.get(signal.category, 1)
            if priority < self.config.min_priority:
                return False
            return self.enqueue({
                "kind": "signal",
                "direction": signal.direction, "instrument": signal.instrument,
                "confidence": signal.confidence, "headline_text": signal.headline_text,
                "category": signal.category, "source": signal.source, "urgency": signal.urgency,
                "magnitude": signal.magnitude, "reasoning": signal.reasoning,
                "signal_source": getattr(signal, "signal_source", "llm"),
            })
        except Exception as e:
            logger.debug(f"notify_signal failed: {e}")
            return False

    def notify_headline(self, headline) -> bool:
        """
        Queue an immediate alert for a fast-lane headline (high-reliability source) without waiting for
        the LLM. Requires NOTIFY_FAST_HEADLINES and the filter priority to reach NOTIFY_MIN_PRIORITY.
        """
        try:
            if not self.enabled or not self.config.notify_fast_headlines:
                return False
            if not getattr(headline, "fast_lane", False) or headline.priority < self.config.min_priority:
                return False
            return self.enqueue({
                "kind": "headline", "title": headline.title, "category": headline.category,
                "source": headline.source_label or headline.source_id or headline.source,
                "reliability": headline.reliability, "priority": headline.priority,
            })
        except Exception as e:
            logger.debug(f"notify_headline failed: {e}")
            return False

    def notify_release(self, release: dict) -> bool:
        """Queue an alert for an actionable DATA_RELEASE (a surprise outside the in-line band with a known polarity)."""
        try:
            if not self.enabled or not self.config.notify_releases or not release.get("actionable"):
                return False
            return self.enqueue({"kind": "release", "line": release["line"], "magnitude": release["magnitude"],
                                 "impact": release.get("impact", []), "indicator": release["indicator"]})
        except Exception as e:
            logger.debug(f"notify_release failed: {e}")
            return False

    def notify_card(self, card: dict, invalidated: bool = False) -> bool:
        """Queue an alert for a signal card (confidence and priority bars as for signals), or for its invalidation."""
        try:
            if not self.enabled:
                return False
            if invalidated:
                by = card.get("invalidated_by") or {}
                return self.enqueue({"kind": "card_invalidated", "headline": card.get("headline", ""),
                                     "reason": by.get("kind", ""), "by": f"{by.get('headline', '')} ({by.get('source', '')})"})
            if card.get("confidence", 0) < self.config.min_confidence or not self.config.notify_cards:
                return False
            return self.enqueue({
                "kind": "card", "category": card.get("category"), "confidence": card.get("confidence", 0),
                "horizon": card.get("horizon"), "source_reliability": card.get("source_reliability", 0),
                "headline": card.get("headline", ""), "assets": card.get("assets", []), "thesis": card.get("thesis", ""),
                "invalidation": (card.get("invalidation") or {}).get("text", ""),
                "conflicts": "; ".join(f"{c['asset']} {c['direction']}" for c in card.get("conflicts", [])[:3]),
            })
        except Exception as e:
            logger.debug(f"notify_card failed: {e}")
            return False

    def notify_briefing(self, text: str, chunk: int = 1800) -> int:
        """Queue a Markdown briefing as messages of at most `chunk` characters, split at paragraph breaks. Returns messages queued."""
        try:
            if not self.enabled:
                return 0
            parts, cur = [], ""
            for para in str(text).split("\n\n"):
                while len(para) > chunk:
                    cut = para.rfind("\n", 0, chunk)
                    cut = cut if cut > chunk // 2 else chunk
                    if cur:
                        parts.append(cur)
                        cur = ""
                    parts.append(para[:cut])
                    para = para[cut:].lstrip("\n")
                if len(cur) + len(para) + 2 > chunk and cur:
                    parts.append(cur)
                    cur = ""
                cur = f"{cur}\n\n{para}" if cur else para
            if cur:
                parts.append(cur)
            return sum(1 for p in parts if self.enqueue({"kind": "briefing", "text": p}))
        except Exception as e:
            logger.debug(f"notify_briefing failed: {e}")
            return 0

    def notify_trade(self, event_type: str, data: dict) -> bool:
        """Queue an alert for an executor event ("trade_executed" / "trade_closed")."""
        try:
            if not self.enabled or not self.config.notify_trades:
                return False
            if event_type == "trade_executed":
                pos = data.get("position", {})
                sig = data.get("signal", {})
                if float(sig.get("confidence", 1.0)) < self.config.min_confidence:
                    return False
                return self.enqueue({
                    "kind": "trade_open", "direction": pos.get("direction"),
                    "instrument": pos.get("instrument"), "entry_price": pos.get("entry_price"),
                    "position_usd": pos.get("position_usd"), "stop_loss": pos.get("stop_loss"),
                    "take_profit": pos.get("take_profit"), "headline_text": pos.get("headline_text", ""),
                    "paper": data.get("paper", True),
                })
            if event_type == "trade_closed":
                return self.enqueue({"kind": "trade_close", **{
                    k: data.get(k) for k in (
                        "direction", "instrument", "entry_price", "exit_price", "pnl", "pnl_pct", "reason", "equity")
                }})
            return False
        except Exception as e:
            logger.debug(f"notify_trade failed: {e}")
            return False

    # ─── Consumer side ────────────────────────────────────────

    async def start(self):
        if not self.enabled or self._task is not None:
            return
        self._wakeup = asyncio.Event()
        if self._queue:
            self._wakeup.set()
        self._task = asyncio.create_task(self._worker(), name="notifier")
        logger.info(f"Notifier started - channels: {', '.join(self.channels)}")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None

    async def drain(self):
        """Process everything currently queued (used by tests and at shutdown)."""
        while self._queue:
            await self._process(self._queue.popleft())

    async def _worker(self):
        while True:
            try:
                if not self._queue:
                    self._wakeup.clear()
                    await self._wakeup.wait()
                    continue
                await self._process(self._queue.popleft())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Notifier worker error: {e}")

    async def _process(self, event: dict):
        for channel, limiter in self._limiters.items():
            if not limiter.allow():
                self.stats["rate_limited"] += 1
                logger.info(f"Notifier: {channel} rate limit hit, alert skipped")
                continue
            text = format_message(event, channel)
            url, payload = build_request(channel, text, self.config)
            ok = await self._post_with_retries(channel, url, payload)
            self.stats["sent" if ok else "failed"] += 1

    async def _post_with_retries(self, channel: str, url: str, payload: dict) -> bool:
        if self._session is None:
            self._session = self._session_factory()
        attempts = self.config.max_retries + 1
        for attempt in range(attempts):
            delay = self.config.backoff_sec * (2 ** attempt)
            try:
                async with self._session.post(url, json=payload) as resp:
                    status = resp.status
                    if 200 <= status < 300:
                        return True
                    if status == 429:
                        retry_after = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
                        try:
                            delay = max(delay, min(float(retry_after), 60.0))
                        except (TypeError, ValueError):
                            pass
                    elif status < 500:
                        logger.warning(f"Notifier: {channel} rejected the alert (HTTP {status}), not retrying")
                        return False
                    reason = f"HTTP {status}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reason = type(e).__name__          # never log the URL: it contains the secret
            if attempt < attempts - 1:
                self.stats["retries"] += 1
                logger.info(f"Notifier: {channel} {reason}; retry {attempt + 1}/{attempts - 1} in {delay:.1f}s")
                await self._sleep(delay)
            else:
                logger.warning(f"Notifier: {channel} failed after {attempts} attempts ({reason})")
        return False


# ═══════════════════════════════════════════════════════════════
#  Singleton
# ═══════════════════════════════════════════════════════════════

_notifier: Optional[Notifier] = None


def get_notifier() -> Notifier:
    global _notifier
    if _notifier is None:
        _notifier = Notifier()
    return _notifier


def reset_notifier():
    """Forget the singleton (tests, reload)."""
    global _notifier
    _notifier = None
