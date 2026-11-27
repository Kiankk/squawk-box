# briefing.py
"""
Daily pre-market briefing: what happened overnight, what is coming, and how the cards did yesterday.

    python -m squawkbox briefing [--hours 16] [--top 10] [--tz America/New_York] [--format md|html|json] [--out FILE]
                                 [--send] [--fetch-calendar]

Sections (Markdown and HTML, built from the same data):
  * top cards of the look-back window, ranked by `rank_score` (confidence, plus 0.1 for a DATA_RELEASE, plus 0.03 per extra
    confirming source up to three), with their assets, thesis and what would make them wrong; cards withdrawn since are listed apart
  * upcoming high-impact calendar events (the free weekly calendar kept in SQLite; `--fetch-calendar` refreshes it first)
  * yesterday's track record in the configured time zone: sample sizes first, every horizon, "insufficient data (<30)" flagged

It can be delivered through the alert channels (Discord, Slack, Telegram bot) on a schedule, see BriefingConfig / BriefingScheduler.
Nothing here is advice: the cards are rule-of-thumb and model estimates, and yesterday's table says how few samples a day gives.
"""

import asyncio
import html
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from typing import Awaitable, Callable, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("squawkbox.briefing")

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
KV_LAST_SENT = "briefing:last_sent"
KV_LATEST = "briefing:latest"


def _env(name: str, default: str) -> str:
    return (os.getenv(name, "") or "").strip() or default


@dataclass
class BriefingConfig:
    enabled: bool = False
    at: dtime = dtime(7, 30)
    tz: str = "America/New_York"
    days: tuple = ("mon", "tue", "wed", "thu", "fri")
    lookback_hours: float = 16.0
    top: int = 10
    calendar_hours: float = 24.0

    @classmethod
    def from_env(cls) -> "BriefingConfig":
        cfg = cls()
        cfg.enabled = _env("SQUAWK_BRIEFING", "0").lower() in ("1", "true", "yes", "on")
        cfg.at = parse_time(_env("SQUAWK_BRIEFING_TIME", "07:30"))
        cfg.tz = _env("SQUAWK_BRIEFING_TZ", cfg.tz)
        get_zone(cfg.tz)                                   # fail early on a typo
        cfg.days = parse_days(_env("SQUAWK_BRIEFING_DAYS", "mon,tue,wed,thu,fri"))
        try:
            cfg.lookback_hours = max(1.0, min(72.0, float(_env("SQUAWK_BRIEFING_LOOKBACK_HOURS", "16"))))
            cfg.top = max(1, min(50, int(_env("SQUAWK_BRIEFING_TOP", "10"))))
        except ValueError as e:
            raise ValueError(f"invalid briefing setting: {e}")
        return cfg


def parse_time(text: str) -> dtime:
    try:
        h, m = text.strip().split(":")
        return dtime(int(h), int(m))
    except (ValueError, AttributeError):
        raise ValueError(f"SQUAWK_BRIEFING_TIME must look like 07:30, got {text!r}")


def parse_days(text: str) -> tuple:
    out = []
    for part in text.lower().replace(" ", "").split(","):
        if "-" in part:
            a, _, b = part.partition("-")
            if a not in DAYS or b not in DAYS:
                raise ValueError(f"bad day range {part!r}")
            i, j = DAYS.index(a), DAYS.index(b)
            out += [DAYS[k % 7] for k in range(i, j + 1 if j >= i else j + 8)]
        elif part in DAYS:
            out.append(part)
        elif part:
            raise ValueError(f"unknown day {part!r} (use mon..sun)")
    if not out:
        raise ValueError("SQUAWK_BRIEFING_DAYS is empty")
    return tuple(dict.fromkeys(out))


def get_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(f"unknown time zone {name!r} (use an IANA name such as America/New_York; install `tzdata` on Windows)")


# ═══════════════════════════════════════════════════════════════
#  Data
# ═══════════════════════════════════════════════════════════════

def rank_score(card: dict) -> float:
    """Ordering of the top list: confidence + 0.1 for a data release + 0.03 per extra confirming source (max 3)."""
    return (card.get("confidence", 0.0) + (0.1 if card.get("category") == "DATA_RELEASE" else 0.0)
            + 0.03 * min(max(card.get("confirmations", 1) - 1, 0), 3))


def _local(ms: float, zone: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=zone)


def _card_view(c: dict, zone: ZoneInfo) -> dict:
    by = c.get("invalidated_by") or {}
    return {
        "id": c["id"], "time": _local(c["created_ms"], zone).strftime("%a %H:%M"), "created_ms": c["created_ms"],
        "headline": c.get("headline", ""), "category": c.get("category", ""), "origin": c.get("origin", ""),
        "confidence": c.get("confidence", 0.0), "horizon": c.get("horizon", ""),
        "assets": [f"{a['label']} {a['direction']}" for a in c.get("assets", [])],
        "thesis": c.get("thesis", ""), "wrong_if": (c.get("invalidation") or {}).get("text", ""),
        "source": c.get("source_label") or c.get("source", ""), "reliability": c.get("source_reliability", 0.0),
        "confirmations": c.get("confirmations", 1),
        "conflicts": [f"{x['asset']} {x['direction']}: {x['headline']}" for x in c.get("conflicts", [])[:3]],
        "status": c.get("status", "active"),
        "withdrawn_by": f"{by.get('source', '')}: {by.get('headline', '')}" if by else "",
    }


def _horizon_row(stats: dict) -> dict:
    return {"n": stats["n"], "n_cards": stats["n_cards"], "hit_rate": stats["hit_rate"], "ci95": stats["hit_rate_ci95"],
            "mean_return_pct": stats["mean_return_pct"], "median_return_pct": stats["median_return_pct"],
            "flag": stats["flag"]}


def previous_weekday(day: date) -> date:
    """The weekday before `day`: Tuesday -> Monday, Monday (or the weekend) -> Friday. Markets are shut on the weekend."""
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


async def build(db, cfg: BriefingConfig, now: Optional[float] = None, calendar=None, top: Optional[int] = None,
                lookback_hours: Optional[float] = None) -> dict:
    """The briefing data. `calendar` is an econ_calendar.CalendarService (its cached events are used, nothing is fetched here)."""
    import track_record as tr
    now = time.time() if now is None else now
    zone = get_zone(cfg.tz)
    hours = lookback_hours if lookback_hours is not None else cfg.lookback_hours
    since_ms = now * 1000.0 - hours * 3_600_000.0
    rows = await db.get_cards(limit=500, since_ms=since_ms)
    active = sorted((c for c in rows if c.get("status") != "invalidated"),
                    key=lambda c: (-rank_score(c), -c["created_ms"]))
    withdrawn = sorted((c for c in rows if c.get("status") == "invalidated"), key=lambda c: -c["created_ms"])
    n_top = top if top is not None else cfg.top

    cal = {"available": False, "events": [], "last_fetch": None, "stale": None, "note": "calendar disabled or never fetched"}
    if calendar is not None:
        events = calendar.upcoming(now=now, hours=cfg.calendar_hours, min_impact="high", past_minutes=0)
        last = calendar.status.last_fetch or None
        cal = {"available": bool(calendar.events), "last_fetch": last, "stale": bool(last and now - last > 12 * 3600),
               "note": "" if calendar.events else "no calendar data cached: run with --fetch-calendar or start the server",
               "events": [{"time": e.time.astimezone(zone).strftime("%a %H:%M"), "title": e.title, "country": e.country,
                           "impact": e.impact, "forecast": e.forecast, "previous": e.previous} for e in events]}

    local_now = _local(now * 1000.0, zone)
    y_day = previous_weekday(local_now.date())
    y_start = datetime.combine(y_day, dtime(0, 0), tzinfo=zone)
    y_end = datetime.combine(y_day + timedelta(days=1), dtime(0, 0), tzinfo=zone)
    y_rows = await db.track_sample_rows(y_start.timestamp() * 1000.0, True, y_end.timestamp() * 1000.0)
    y_cov = await db.track_coverage(y_start.timestamp() * 1000.0, y_end.timestamp() * 1000.0)
    y_report = tr.build_report(y_rows, y_cov, True, y_start.timestamp() * 1000.0, now * 1000.0, y_end.timestamp() * 1000.0)

    return {
        "generated_ms": now * 1000.0, "generated_local": local_now.strftime("%a %d %b %Y %H:%M %Z"), "tz": cfg.tz,
        "window": {"hours": hours, "from_ms": since_ms, "to_ms": now * 1000.0},
        "counts": {"cards": len(rows), "shown": min(n_top, len(active)), "withdrawn": len(withdrawn)},
        "cards": [_card_view(c, zone) for c in active[:n_top]],
        "withdrawn": [_card_view(c, zone) for c in withdrawn[:10]],
        "calendar": cal,
        "yesterday": {
            "date": y_start.strftime("%a %d %b %Y"), "min_samples": tr.MIN_SAMPLES,
            "overall": {h: _horizon_row(y_report["overall"][h]) for h in y_report["overall"]},
            "coverage": y_cov,
        },
    }


# ═══════════════════════════════════════════════════════════════
#  Rendering
# ═══════════════════════════════════════════════════════════════

NOT_ADVICE = ("Cards are rule-of-thumb and model estimates of the first-order reaction, not predictions or advice. "
              "Confidence is not a measured hit rate; read the track record and its sample sizes.")


def _pct(v: Optional[float], digits: int = 0) -> str:
    return "-" if v is None else f"{v * 100:.{digits}f}%"


def _ret(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:+.2f}%"


def _yesterday_lines(b: dict) -> List[tuple]:
    rows = []
    for h in ("1", "5", "15", "60"):
        r = b["yesterday"]["overall"].get(h)
        if r is None:
            continue
        ci = f"{_pct(r['ci95'][0])}-{_pct(r['ci95'][1])}" if r["ci95"] else "-"
        rows.append((f"+{h} min", r["n"], r["n_cards"] if r["n_cards"] is not None else 0, _pct(r["hit_rate"]), ci,
                     _ret(r["mean_return_pct"]), _ret(r["median_return_pct"]), r["flag"] or ""))
    return rows


def render_markdown(b: dict) -> str:
    out = [f"# Squawk Box briefing - {b['generated_local']}", ""]
    out.append(f"## Top cards, last {b['window']['hours']:g} h ({b['counts']['shown']} of {b['counts']['cards']})")
    if not b["cards"]:
        out += ["", "No cards in this window."]
    for c in b["cards"]:
        out += ["", f"**{c['time']} | {c['category'].replace('_', ' ')} | conf {_pct(c['confidence'])} | {c['horizon']}** - {c['headline']}",
                "Assets: " + (", ".join(c["assets"]) or "-"), f"Why: {c['thesis']}", f"Wrong if: {c['wrong_if']}",
                f"Source: {c['source']} (reliability {_pct(c['reliability'])}, {c['confirmations']} source"
                f"{'' if c['confirmations'] == 1 else 's'}, {c['origin']})"]
        if c["conflicts"]:
            out.append("Conflicts: " + "; ".join(c["conflicts"]))
    if b["withdrawn"]:
        out += ["", "## Withdrawn (retracted or contradicted)"]
        for c in b["withdrawn"]:
            out.append(f"- {c['time']} {c['headline']} -> {c['withdrawn_by']}")
    cal = b["calendar"]
    out += ["", "## Upcoming high-impact events"]
    if not cal["events"]:
        out.append(cal["note"] or "None scheduled in the window.")
    for e in cal["events"]:
        extra = ", ".join(x for x in (f"forecast {e['forecast']}" if e["forecast"] else "", f"previous {e['previous']}" if e["previous"] else "") if x)
        out.append(f"- {e['time']} {e['country']} {e['title']}" + (f" ({extra})" if extra else ""))
    if cal["stale"]:
        out.append("Calendar data is more than 12 hours old.")
    y = b["yesterday"]
    out += ["", f"## Yesterday's track record ({y['date']})"]
    lines = _yesterday_lines(b)
    cov = y["coverage"]
    if not cov.get("cards"):
        out.append("No cards were priced for yesterday.")
    else:
        legs = cov.get("legs", {})
        out.append(f"{cov['cards']} cards; legs resolved {legs.get('done', 0)}, pending {legs.get('pending', 0)}, "
                   f"no price {legs.get('failed', 0)}, unpriced {legs.get('unpriced', 0)}, no direction {legs.get('untracked', 0)}.")
        for h, n, nc, hit, ci, mean, med, flag in lines:
            out.append(f"- {h}: n={n} ({nc} cards), hit rate {hit} (95% {ci}), mean {mean}, median {med}" + (f"  [{flag}]" if flag else ""))
    out += ["", "---", NOT_ADVICE]
    return "\n".join(out)


def render_html(b: dict) -> str:
    e = html.escape
    parts = [f"<h1>Squawk Box briefing - {e(b['generated_local'])}</h1>",
             f"<h2>Top cards, last {b['window']['hours']:g} h ({b['counts']['shown']} of {b['counts']['cards']})</h2>"]
    if not b["cards"]:
        parts.append("<p>No cards in this window.</p>")
    for c in b["cards"]:
        parts.append(
            "<article><p class=meta>" + e(f"{c['time']} | {c['category'].replace('_', ' ')} | conf {_pct(c['confidence'])} | {c['horizon']}")
            + f"</p><h3>{e(c['headline'])}</h3><p class=assets>{e(', '.join(c['assets']) or '-')}</p>"
            f"<p><b>Why</b> {e(c['thesis'])}</p><p class=wrong><b>Wrong if</b> {e(c['wrong_if'])}</p>"
            f"<p class=meta>{e(c['source'])} - reliability {_pct(c['reliability'])}, {c['confirmations']} source"
            f"{'' if c['confirmations'] == 1 else 's'}, {e(c['origin'])}</p>"
            + (f"<p class=conflict><b>Conflicts</b> {e('; '.join(c['conflicts']))}</p>" if c["conflicts"] else "") + "</article>")
    if b["withdrawn"]:
        parts.append("<h2>Withdrawn (retracted or contradicted)</h2><ul>" + "".join(
            f"<li>{e(c['time'])} {e(c['headline'])} &rarr; {e(c['withdrawn_by'])}</li>" for c in b["withdrawn"]) + "</ul>")
    cal = b["calendar"]
    parts.append("<h2>Upcoming high-impact events</h2>")
    if cal["events"]:
        parts.append("<table><tr><th>Time</th><th></th><th>Event</th><th>Forecast</th><th>Previous</th></tr>" + "".join(
            f"<tr><td>{e(x['time'])}</td><td>{e(x['country'])}</td><td>{e(x['title'])}</td><td>{e(x['forecast'])}</td>"
            f"<td>{e(x['previous'])}</td></tr>" for x in cal["events"]) + "</table>")
    else:
        parts.append(f"<p>{e(cal['note'] or 'None scheduled in the window.')}</p>")
    if cal["stale"]:
        parts.append("<p class=conflict>Calendar data is more than 12 hours old.</p>")
    y = b["yesterday"]
    parts.append(f"<h2>Yesterday's track record ({e(y['date'])})</h2>")
    cov = y["coverage"]
    if not cov.get("cards"):
        parts.append("<p>No cards were priced for yesterday.</p>")
    else:
        parts.append("<table><tr><th></th><th>n</th><th>cards</th><th>hit rate</th><th>95% interval</th><th>mean</th><th>median</th><th></th></tr>"
                     + "".join("<tr>" + "".join(f"<td>{e(str(v))}</td>" for v in row) + "</tr>" for row in _yesterday_lines(b)) + "</table>")
    parts.append(f"<hr><p class=meta>{e(NOT_ADVICE)}</p>")
    style = ("body{font:15px/1.5 system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1a1a1a;background:#fff}"
             "@media(prefers-color-scheme:dark){body{color:#e5e7eb;background:#0a0e17}}"
             "article{border-left:3px solid #3b82f6;padding:.2rem 1rem;margin:1rem 0}.meta{color:#6b7280;font-size:12px;margin:.2rem 0}"
             ".wrong{color:#b91c1c}.conflict{color:#b45309}h3{margin:.2rem 0}table{border-collapse:collapse;width:100%}"
             "td,th{border-bottom:1px solid #8884;padding:4px 8px;text-align:left;font-size:13px}")
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Squawk Box briefing</title><style>{style}</style></head><body>{''.join(parts)}</body></html>")


# ═══════════════════════════════════════════════════════════════
#  Schedule
# ═══════════════════════════════════════════════════════════════

def next_run(now: datetime, cfg: BriefingConfig) -> datetime:
    """The next scheduled run strictly after `now` (timezone-aware), on a configured weekday at the configured local time."""
    zone = get_zone(cfg.tz)
    local = now.astimezone(zone)
    for add in range(0, 9):
        day = local.date() + timedelta(days=add)
        cand = datetime.combine(day, cfg.at, tzinfo=zone)
        if cand > local and DAYS[cand.weekday()] in cfg.days:
            return cand
    raise ValueError("no run day configured")


class BriefingScheduler:
    """Sends the briefing through the alert channels once per scheduled day (survives restarts via the kv cache)."""

    def __init__(self, db_getter: Callable[[], Awaitable], cfg: BriefingConfig, deliver: Callable[[str, dict], Awaitable],
                 calendar_getter: Callable[[], object], clock: Callable[[], float] = time.time):
        self._get_db = db_getter
        self.cfg = cfg
        self._deliver = deliver
        self._calendar = calendar_getter
        self._clock = clock

    async def run_once(self, scheduled: datetime) -> bool:
        """Build and deliver for the scheduled instant unless it was already sent. Returns whether a briefing went out."""
        db = await self._get_db()
        key_day = scheduled.date().isoformat()
        row = await db.kv_get(KV_LAST_SENT)
        if row and row[1] == key_day:
            return False
        b = await build(db, self.cfg, self._clock(), self._calendar())
        md = render_markdown(b)
        await db.kv_set(KV_LATEST, json.dumps({"markdown": md, "html": render_html(b), "generated_ms": b["generated_ms"]}),
                        self._clock())
        await self._deliver(md, b)
        await db.kv_set(KV_LAST_SENT, key_day, self._clock())
        return True

    async def catch_up(self) -> bool:
        """
        A process that starts after today's scheduled time (a deploy or a crash at 06:55 with the briefing due at 07:00) would
        otherwise wait for tomorrow. If today is a briefing day, the time has passed and nothing was sent for today, send it now.
        """
        zone = get_zone(self.cfg.tz)
        now = datetime.fromtimestamp(self._clock(), tz=zone)
        scheduled = datetime.combine(now.date(), self.cfg.at, tzinfo=zone)
        if DAYS[scheduled.weekday()] not in self.cfg.days or now < scheduled:
            return False
        return await self.run_once(scheduled)               # run_once is a no-op when today's date is already recorded

    async def run(self) -> None:
        zone = get_zone(self.cfg.tz)
        logger.info(f"Briefing scheduled {self.cfg.at.strftime('%H:%M')} {self.cfg.tz} on {','.join(self.cfg.days)}")
        try:
            if await self.catch_up():
                logger.info("Briefing delivered (catch-up after a late start)")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Briefing catch-up failed: {e}")
        while True:
            now = datetime.fromtimestamp(self._clock(), tz=zone)
            target = next_run(now, self.cfg)
            while True:
                remaining = (target - datetime.fromtimestamp(self._clock(), tz=zone)).total_seconds()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 30.0))                  # short sleeps: a clock change cannot strand us
            try:
                if await self.run_once(target):
                    logger.info("Briefing delivered")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Briefing failed: {e}")
            await asyncio.sleep(1.0)


# ═══════════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════════

async def _cli_async(args, out) -> int:
    import trading_config as cfg_mod
    from database import TradingDatabase
    import econ_calendar
    cfg = BriefingConfig.from_env()
    if args.tz:
        get_zone(args.tz)
        cfg.tz = args.tz
    db = TradingDatabase(args.db or cfg_mod.DB_PATH)
    await db.connect()
    try:
        service = econ_calendar.CalendarService()
        await service.attach_store(db)
        if args.fetch_calendar or not service.events:
            if args.fetch_calendar:
                import aiohttp
                async with aiohttp.ClientSession(headers={"User-Agent": econ_calendar.polling_user_agent()}) as session:
                    ok = await service.refresh(session, force=True)
                    if not ok:
                        print("warning: calendar fetch failed; using the cached copy", file=sys.stderr)
        b = await build(db, cfg, calendar=service, top=args.top, lookback_hours=args.hours)
    finally:
        await db.close()
    text = {"md": render_markdown, "html": render_html, "json": lambda x: json.dumps(x, indent=2)}[args.format](b)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        out(f"wrote {args.out}")
    else:
        out(text)
    if args.send:
        from notifier import Notifier, NotifierConfig
        notifier = Notifier(NotifierConfig.from_env())
        if not notifier.enabled:
            print("error: no alert channel configured (DISCORD_WEBHOOK_URL, SLACK_WEBHOOK_URL, TELEGRAM_*)", file=sys.stderr)
            return 1
        queued = notifier.notify_briefing(render_markdown(b))
        await notifier.drain()
        await notifier.stop()
        out(f"sent {queued} message(s) to {', '.join(notifier.channels)}; delivered {notifier.stats['sent']}, failed {notifier.stats['failed']}")
        return 0 if notifier.stats["failed"] == 0 and notifier.stats["sent"] >= queued else 1
    return 0


def main(argv: List[str], out: Callable[[str], None] = print) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="squawkbox briefing", description="Pre-market digest of cards, calendar and yesterday's track record")
    ap.add_argument("--hours", type=float, help="look-back window for cards (default SQUAWK_BRIEFING_LOOKBACK_HOURS, 16)")
    ap.add_argument("--top", type=int, help="how many cards to show (default SQUAWK_BRIEFING_TOP, 10)")
    ap.add_argument("--tz", help="IANA time zone (default SQUAWK_BRIEFING_TZ)")
    ap.add_argument("--format", choices=("md", "html", "json"), default="md")
    ap.add_argument("--out", help="write to this file instead of stdout")
    ap.add_argument("--db", help="SQLite file (default SQUAWK_DB_PATH)")
    ap.add_argument("--fetch-calendar", action="store_true", help="refresh the economic calendar from the network first")
    ap.add_argument("--send", action="store_true", help="also deliver the Markdown through the configured alert channels")
    args = ap.parse_args(argv)
    try:
        return asyncio.run(_cli_async(args, out))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
