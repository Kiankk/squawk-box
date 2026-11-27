# card_service.py
"""
Glue between the pipeline and the card engine: decides when a card is produced, persists every card event,
and fans events out to listeners (WebSocket, track recorder, subscribers, alerts).

  on_headline(h)       fast path, no LLM: retraction / contradiction check, then DATA_RELEASE, 8-K and watchlist cards
  on_signal(h, signal) slow path: LLM card when the model named assets, the playbook rules card otherwise

An event is {"seq", "type": "card" | "card_update", "ts_ms", "card": {...}}. `seq` is the SQLite autoincrement of
card_events and is the cursor used by the subscriber API.
"""

import asyncio
import logging
import time
from typing import Awaitable, Callable, List, Optional, Set

import signal_card as sc

logger = logging.getLogger("squawkbox.cards")

Listener = Callable[[dict], Awaitable[None]]


class CardService:
    def __init__(self, db_getter: Callable[[], Awaitable], cfg: Optional[sc.CardConfig] = None,
                 engine: Optional[sc.CardEngine] = None, clock: Callable[[], float] = time.time):
        self._get_db = db_getter
        self.cfg = cfg or sc.CardConfig.from_env()
        self.engine = engine or sc.CardEngine(self.cfg, clock=clock)
        self._clock = clock
        self.listeners: List[Listener] = []
        self._publish_lock = asyncio.Lock()        # persist + fan-out is one critical section: listeners see events in seq order
        self._retracting: Set[str] = set()       # headline ids that invalidated a card (they never become cards themselves)
        self.stats = {"cards": 0, "updates": 0, "invalidated": 0, "listener_errors": 0}

    def add_listener(self, fn: Listener) -> None:
        if fn not in self.listeners:
            self.listeners.append(fn)

    def remove_listener(self, fn: Listener) -> None:
        if fn in self.listeners:
            self.listeners.remove(fn)

    async def start(self, hours: float = 6.0) -> int:
        """Reload recent cards so conflicts and invalidations work across a restart."""
        db = await self._get_db()
        rows = await db.get_cards(limit=self.engine.max_cards, since_ms=self._clock() * 1000.0 - hours * 3_600_000.0)
        self.engine.load(sc.SignalCard.from_dict(r) for r in rows)
        return len(rows)

    async def _publish(self, events: List[sc.Event]) -> List[dict]:
        out = []
        if not events:
            return out
        async with self._publish_lock:
            return await self._publish_locked(events, out)

    async def _publish_locked(self, events: List[sc.Event], out: List[dict]) -> List[dict]:
        db = await self._get_db()
        for typ, card in events:
            now_ms = self._clock() * 1000.0
            d = card.to_dict()
            try:
                card.seq = await db.save_card_event(d, typ, now_ms)
            except Exception as e:
                logger.warning(f"Could not persist card event: {e}")
                continue
            d["seq"] = card.seq
            event = {"seq": card.seq, "type": typ, "ts_ms": now_ms, "card": d}
            self.stats["cards" if typ == "card" else "updates"] += 1
            if typ == "card_update" and card.status == "invalidated":
                self.stats["invalidated"] += 1
            out.append(event)
            for fn in list(self.listeners):
                try:
                    await fn(event)
                except Exception as e:
                    self.stats["listener_errors"] += 1
                    logger.warning(f"Card listener failed: {e}")
        return out

    async def publish_card(self, card: Optional[sc.SignalCard]) -> List[dict]:
        if card is None or self.engine.get(card.id) is not None:
            return []
        return await self._publish(self.engine.add(card))

    async def on_headline(self, h) -> List[dict]:
        """Fast path. Never calls an LLM. Returns the events published."""
        if not self.cfg.enabled:
            return []
        events: List[dict] = []
        try:
            inval = self.engine.process_headline(
                h.title, h.id, getattr(h, "source_label", "") or getattr(h, "source_id", "") or h.source,
                float(getattr(h, "combined_reliability", 0) or getattr(h, "reliability", 0) or 0),
                now_ms=getattr(h, "first_seen_ms", None) or None)
            if inval:
                self._retracting.add(h.id)
                events += await self._publish(inval)
            # An invalidation never suppresses a data-release card: a release is its own event.
            for rel in getattr(h, "releases", []) or []:
                if rel.get("duplicate") or not rel.get("actionable"):
                    continue
                events += await self.publish_card(sc.release_card(rel, h, self.cfg))
            if not events and not inval and (getattr(h, "filing", None) or getattr(h, "watchlist_hits", None)):
                events += await self.publish_card(sc.entity_card(h, self.cfg))
        except Exception as e:
            logger.warning(f"Card fast path failed for {getattr(h, 'id', '?')}: {e}")
        return events

    async def on_signal(self, h, signal) -> List[dict]:
        """Slow path, after the LLM or the rules fallback answered. At most one card per headline."""
        if not self.cfg.enabled or h.id in self._retracting or self.engine.for_headline(h.id) is not None:
            return []
        try:
            card = None
            if signal is not None and getattr(signal, "signal_source", "") == "llm":
                card = sc.llm_card(h, signal, self.cfg)
                named_assets = bool(getattr(signal, "assets", None))
                judged_routine = signal.direction == "NO_TRADE" and not named_assets
                if card is None and not judged_routine and not named_assets:
                    card = sc.rules_card(h, self.cfg)      # tradeable by the model but no assets named
            else:
                card = sc.rules_card(h, self.cfg)           # LLM unreachable or disabled
            return await self.publish_card(card)
        except Exception as e:
            logger.warning(f"Card slow path failed for {getattr(h, 'id', '?')}: {e}")
            return []
