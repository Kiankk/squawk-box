# track_record.py
"""
Track record: how did the cards actually do?

For every card, each affected asset (leg) is priced twice, from free public 1-minute bars:

  reference  the close of the last bar that had COMPLETED at the card's PUBLISH time (the card event's `ts_ms`, the instant a
             subscriber could first have seen it; `first_seen_ms`, when the story first arrived, is stored and reported too).
             Nothing after that instant is used: no lookahead.
  forward    the same rule applied at +1, +5, +15 and +60 minutes.

The return is measured in the direction the card signalled (UP: p1/p0 - 1, DOWN: p0/p1 - 1 sign-flipped), in percent. For
the US 10y yield it is the relative change of the yield level. A positive return is a hit.

Honesty rules, all enforced by tests:

  * An asset with no free feed (US 2y yield, non-US yields) is `unpriced`: shown on the card, excluded from every
    statistic, never estimated. A `WATCH` leg (named, no direction) is `untracked` and excluded too.
  * If the last completed bar is older than the stale limit (market closed, feed gap) at the reference or at a horizon,
    that sample is dropped (`unavailable` / `stale`), not carried forward.
  * All four horizons are always reported side by side; there is no "best window" and no filter on the outcome.
  * Every number carries its sample size; below `MIN_SAMPLES` (30) it is flagged "insufficient data (<30)". The trial is the
    CARD (a hawkish card has seven legs that move on one cause): `n` is the number of cards, a card is a hit when the mean
    directional return of its legs is positive, and the flag and the Wilson 95% interval use that n. Leg-level figures are
    shown under `legs`, marked non-independent.
  * Cards are included once issued, including those later invalidated (`include_invalidated=false` removes them).
"""

import asyncio
import bisect
import logging
import math
import os
import statistics
import time
from collections import defaultdict
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import price_feed
from price_feed import Bar

logger = logging.getLogger("squawkbox.track")

HORIZONS_MIN = (1, 5, 15, 60)
MIN_SAMPLES = 30
GRACE_MS = 20_000.0                  # wait this long after a target so the bar that ends at it is final
RETRY_WINDOW_MS = 2 * 3_600_000.0    # keep retrying a failing fetch this long past the last horizon, then give up
INSUFFICIENT = "insufficient data (<30)"
CONFIDENCE_BUCKETS = (("<0.60", 0.0, 0.60), ("0.60-0.70", 0.60, 0.70), ("0.70-0.80", 0.70, 0.80), (">=0.80", 0.80, 1.01))


def stale_ms_from_env() -> float:
    try:
        return max(60.0, float(os.getenv("SQUAWK_TRACK_STALE_SEC", "180") or 180)) * 1000.0
    except ValueError:
        return 180_000.0


def tracking_enabled() -> bool:
    return os.getenv("SQUAWK_TRACK_RECORD", "1").strip().lower() not in ("0", "false", "no", "off")


# ═══════════════════════════════════════════════════════════════
#  Pure functions
# ═══════════════════════════════════════════════════════════════

def price_at(bars: Sequence[Bar], t_ms: float, max_stale_ms: float) -> Optional[Tuple[float, float]]:
    """
    (close, bar_end_ms) of the last bar that had ended at or before `t_ms`, or None when there is none or it ended more than
    `max_stale_ms` before `t_ms`. A bar still forming at `t_ms` is never used, so what happens after `t_ms` cannot leak in.
    `bars` must be sorted by open time.
    """
    ends = [b.end_ms for b in bars]                 # bars are short lists (about an hour); clarity over micro-optimisation
    i = bisect.bisect_right(ends, t_ms) - 1
    if i < 0:
        return None
    bar = bars[i]
    if t_ms - bar.end_ms > max_stale_ms:
        return None
    return bar.close, float(bar.end_ms)


def directional_return_pct(direction: str, ref: float, price: float) -> float:
    """Return in percent in the signalled direction; a move the card called is positive."""
    raw = (price / ref - 1.0) * 100.0
    return raw if direction == "UP" else -raw


def wilson_interval(hits: int, n: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = hits / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def confidence_bucket(conf: Optional[float]) -> str:
    c = 0.0 if conf is None else conf
    for name, lo, hi in CONFIDENCE_BUCKETS:
        if lo <= c < hi:
            return name
    return CONFIDENCE_BUCKETS[-1][0]


def summarize(returns: Sequence[float], card_ids: Optional[Sequence[str]] = None) -> dict:
    """
    One group at one horizon. The independent trial is the CARD, not the leg: a hawkish card has seven legs that move on one
    cause. So each card contributes one return (the mean directional return of its legs in this group), and `n`, hit rate, its
    Wilson 95% interval, mean/median and the `insufficient` flag all use those card-level trials. Leg-level figures are reported
    under `legs`, labelled non-independent, with no interval, and they never clear the n < 30 flag.
    Without `card_ids` every return is its own card.
    """
    n_legs = len(returns)
    if card_ids is None:
        card_returns = list(returns)
    else:
        by_card: Dict[str, List[float]] = defaultdict(list)
        for cid, r in zip(card_ids, returns):
            by_card[cid].append(r)
        card_returns = [statistics.fmean(v) for v in by_card.values()]
    n = len(card_returns)
    hits = sum(1 for r in card_returns if r > 0)
    misses = sum(1 for r in card_returns if r < 0)
    lo, hi = wilson_interval(hits, n)
    leg_hits = sum(1 for r in returns if r > 0)
    return {
        "n": n, "n_cards": n, "n_legs": n_legs,
        "hits": hits, "misses": misses, "flat": n - hits - misses,
        "hit_rate": round(hits / n, 4) if n else None,
        "hit_rate_ci95": [round(lo, 4), round(hi, 4)] if n else None,
        "mean_return_pct": round(statistics.fmean(card_returns), 4) if n else None,
        "median_return_pct": round(statistics.median(card_returns), 4) if n else None,
        "insufficient": n < MIN_SAMPLES,
        "flag": INSUFFICIENT if n < MIN_SAMPLES else None,
        "legs": {"n": n_legs, "hit_rate": round(leg_hits / n_legs, 4) if n_legs else None,
                 "mean_return_pct": round(statistics.fmean(returns), 4) if n_legs else None,
                 "independent": False,
                 "note": "legs of one card share one cause: descriptive only, no interval, not a sample size"},
    }


def _group(rows: List[dict], key: Callable[[dict], str]) -> Dict[str, Dict[str, dict]]:
    buckets: Dict[str, Dict[int, List[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        buckets[key(r)][r["horizon_min"]].append(r)
    out = {}
    for k in sorted(buckets):
        out[k] = {str(h): summarize([x["ret_pct"] for x in buckets[k].get(h, [])],
                                    [x["card_id"] for x in buckets[k].get(h, [])]) for h in HORIZONS_MIN}
    return out


def _timing(rows: List[dict]) -> dict:
    """Prices are taken from the publish time; `first_seen_ms` is when the story arrived. The gap is our own delay."""
    delays: Dict[str, float] = {}
    for r in rows:
        if r.get("first_seen_ms") is not None and r.get("signal_ms") is not None:
            delays[r["card_id"]] = (r["signal_ms"] - r["first_seen_ms"]) / 1000.0
    return {"reference": "card publish time (signal_ms)", "also_stored": "first_seen_ms", "n_cards": len(delays),
            "median_publish_delay_sec": round(statistics.median(delays.values()), 3) if delays else None,
            "max_publish_delay_sec": round(max(delays.values()), 3) if delays else None}


def build_report(rows: List[dict], coverage: dict, include_invalidated: bool = True, since_ms: Optional[float] = None,
                 now_ms: Optional[float] = None, until_ms: Optional[float] = None) -> dict:
    """The GET /api/track-record body from resolved sample rows and the leg coverage counts."""
    now_ms = time.time() * 1000.0 if now_ms is None else now_ms
    return {
        "as_of_ms": now_ms, "min_samples": MIN_SAMPLES, "horizons_min": list(HORIZONS_MIN),
        "include_invalidated": include_invalidated, "since_ms": since_ms, "until_ms": until_ms,
        "overall": _group(rows, lambda r: "all").get("all") or {str(h): summarize([]) for h in HORIZONS_MIN},
        "by_category": _group(rows, lambda r: r.get("category") or "unknown"),
        "by_source": _group(rows, lambda r: r.get("source") or "unknown"),
        "by_confidence": _group(rows, lambda r: confidence_bucket(r.get("confidence"))),
        "by_asset": _group(rows, lambda r: r["asset"]),
        "by_origin": _group(rows, lambda r: r.get("origin") or "unknown"),
        "coverage": coverage,
        "timing": _timing(rows),
        "method": [
            "Reference price: close of the last 1-minute bar completed at the card's publish time (first_seen_ms is kept alongside); forward price: same rule at +1/+5/+15/+60 min.",
            "Return is in the signalled direction, in percent; a positive return is a hit. For the US 10y it is the relative change of the yield level.",
            "Assets without a free price feed (US 2y yield, non-US yields) are unpriced and excluded; WATCH legs have no direction and are excluded.",
            "Samples whose nearest completed bar is stale (market closed, feed gap) are dropped, not filled.",
            "All horizons are shown; nothing is selected by outcome. The trial is the card: a card is a hit when the mean directional return of its legs is positive; leg-level figures (`legs`) are not independent.",
            f"Groups with fewer than {MIN_SAMPLES} cards are flagged '{INSUFFICIENT}'. hit_rate_ci95 is a Wilson interval.",
        ],
    }


# ═══════════════════════════════════════════════════════════════
#  Recorder
# ═══════════════════════════════════════════════════════════════

class HttpBarProvider:
    """Bars from the free public endpoints (price_feed.fetch_bars)."""

    def __init__(self):
        self._session = None

    async def bars(self, asset: str, start_ms: float, end_ms: float) -> Optional[List[Bar]]:
        source = price_feed.bars_source(asset)
        if source is None:
            return []
        if self._session is None or self._session.closed:
            import aiohttp
            self._session = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        return await price_feed.fetch_bars(self._session, source, int(start_ms), int(end_ms))

    async def close(self):
        if self._session is not None:
            await self._session.close()


class TrackRecorder:
    """
    Registers the legs of every new card and resolves them as their horizons elapse. Resolution reads bars by timestamp, so it
    is correct however late it runs (after a restart, after an outage) as long as the source still serves the window.
    """

    def __init__(self, db_getter, provider, clock: Callable[[], float] = time.time,
                 horizons: Sequence[int] = HORIZONS_MIN, stale_ms: Optional[float] = None):
        self._get_db = db_getter
        self.provider = provider
        self._clock = clock
        self.horizons = list(horizons)
        self.stale_ms = stale_ms_from_env() if stale_ms is None else stale_ms
        self.stats = {"registered": 0, "resolved": 0, "stale": 0, "failed_legs": 0, "fetch_errors": 0}

    async def on_card_event(self, event: dict) -> None:
        """Card listener: only newly created cards are registered (updates change status, not what was signalled)."""
        if event.get("type") != "card":
            return
        card = event["card"]
        publish_ms = float(event.get("ts_ms") or card["created_ms"])        # when the card was published, not when the story arrived
        legs = []
        for leg in card.get("assets", []):
            if leg["direction"] not in ("UP", "DOWN"):
                status, reason = "untracked", "no direction"
            elif price_feed.bars_source(leg["asset"]) is None:
                status, reason = "unpriced", "no free price feed"
            else:
                status, reason = "pending", None
            legs.append({"card_id": card["id"], "asset": leg["asset"], "direction": leg["direction"],
                         "signal_ms": publish_ms, "first_seen_ms": card["created_ms"], "category": card.get("category"),
                         "source": card.get("source_label") or card.get("source"), "origin": card.get("origin"),
                         "confidence": card.get("confidence"), "conviction": leg.get("conviction"),
                         "status": status, "reason": reason})
        if legs:
            db = await self._get_db()
            await db.track_register(legs, self.horizons)
            self.stats["registered"] += len(legs)

    async def tick(self, now_ms: Optional[float] = None) -> int:
        """Resolve everything that is due. Returns the number of horizon samples resolved this tick."""
        now_ms = self._clock() * 1000.0 if now_ms is None else now_ms
        db = await self._get_db()
        by_asset: Dict[str, List[dict]] = defaultdict(list)
        for leg in await db.track_pending():
            due = [(h, t) for h, t in leg["pending"] if t + GRACE_MS <= now_ms]
            if due:
                leg["due"] = due
                by_asset[leg["asset"]].append(leg)
        resolved = 0
        for asset, legs in by_asset.items():
            start = min(l["signal_ms"] for l in legs) - self.stale_ms - 120_000.0
            end = max(t for l in legs for _, t in l["due"])
            try:
                bars = await self.provider.bars(asset, start, end)
            except Exception as e:
                logger.debug(f"bar provider failed for {asset}: {e}")
                bars = None
            if bars is None:
                self.stats["fetch_errors"] += 1
                for leg in legs:
                    last_target = max(t for _, t in leg["pending"])
                    if now_ms > last_target + RETRY_WINDOW_MS:
                        await db.track_finish_leg(leg["card_id"], asset, "failed", "price fetch kept failing")
                        self.stats["failed_legs"] += 1
                continue
            bars = sorted(bars, key=lambda b: b.open_ms)
            for leg in legs:
                resolved += await self._resolve_leg(db, leg, bars)
        return resolved

    async def _resolve_leg(self, db, leg: dict, bars: List[Bar]) -> int:
        cid, asset = leg["card_id"], leg["asset"]
        ref = leg["ref_price"]
        if ref is None:
            got = price_at(bars, leg["signal_ms"], self.stale_ms)
            if got is None:
                await db.track_finish_leg(cid, asset, "failed", "no reference price (market closed or feed gap)")
                self.stats["failed_legs"] += 1
                return 0
            ref = got[0]
            await db.track_save_reference(cid, asset, ref, got[1])
        count = 0
        for horizon, target in leg["due"]:
            got = price_at(bars, target, self.stale_ms)
            if got is None:
                await db.track_save_return(cid, asset, horizon, "stale")
                self.stats["stale"] += 1
            else:
                ret = directional_return_pct(leg["direction"], ref, got[0])
                await db.track_save_return(cid, asset, horizon, "ok", got[0], got[1], ret)
                self.stats["resolved"] += 1
            count += 1
        if len(leg["due"]) == len(leg["pending"]):
            await db.track_finish_leg(cid, asset, "done")
        return count

    async def run(self, interval_sec: float = 15.0):
        logger.info("Track recorder online")
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Track recorder tick failed: {e}")
            await asyncio.sleep(interval_sec)

    async def report(self, include_invalidated: bool = True, since_ms: Optional[float] = None,
                     until_ms: Optional[float] = None) -> dict:
        db = await self._get_db()
        rows = await db.track_sample_rows(since_ms, include_invalidated, until_ms)
        return build_report(rows, await db.track_coverage(since_ms, until_ms), include_invalidated, since_ms,
                            self._clock() * 1000.0, until_ms)
