"""`squawkbox keys`: create, list and revoke subscriber API keys and configure their webhooks."""

import argparse
import datetime
import json
import sys
from typing import Callable, List, Optional

import subscribers as subs

USAGE = """usage: squawkbox keys <command> [options]

commands:
  create   --name NAME [--plan basic|pro|internal] [--rate-limit N] [--categories A,B] [--assets A,B]
           create a key; the plaintext key is printed once and cannot be recovered
  list     [--json]                 keys with plan, status and last use (never the key itself)
  revoke   KEY_ID                   the key stops working immediately, including open streams
  webhook  KEY_ID (--url URL | --off) [--min-confidence X] [--categories A,B] [--assets A,B] [--watchlist T1,T2]
           [--rotate-secret]        set or clear the key's webhook; a new signing secret is printed once
  plans                             the built-in plans and what they include
"""


def _fmt_ms(ms: Optional[float]) -> str:
    return "-" if not ms else datetime.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M")


def main(argv: List[str], store: Optional[subs.KeyStore] = None, out: Callable[[str], None] = print) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        out(USAGE)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "plans":
        for p in subs.PLANS.values():
            out(f"{p.name:9} {p.rate_per_min:>4} req/min  streams {p.max_streams}  webhooks {'yes' if p.webhooks else 'no '}  "
                f"categories {','.join(p.categories) if p.categories else 'all'}  assets {','.join(p.assets) if p.assets else 'all'}")
        return 0
    if store is None:
        import trading_config as cfg
        store = subs.KeyStore(cfg.DB_PATH)
    try:
        return _run(cmd, rest, store, out)
    except (ValueError, KeyError) as e:
        print(f"error: {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
        return 2


def _run(cmd: str, rest: List[str], store: subs.KeyStore, out) -> int:
    if cmd == "create":
        ap = argparse.ArgumentParser(prog="squawkbox keys create")
        ap.add_argument("--name", required=True)
        ap.add_argument("--plan", default="pro", choices=sorted(subs.PLANS))
        ap.add_argument("--rate-limit", type=int)
        ap.add_argument("--categories")
        ap.add_argument("--assets")
        a = ap.parse_args(rest)
        key, sub = store.create(a.name, a.plan, a.rate_limit, a.categories, a.assets)
        out(f"key id:   {sub.key_id}")
        out(f"plan:     {sub.plan} ({sub.rate_per_min} requests/min)")
        out(f"API key:  {key}")
        out("Store this key now: only its hash is kept, so it cannot be shown again. Send it as 'Authorization: Bearer <key>'.")
        return 0
    if cmd == "list":
        as_json = "--json" in rest
        rows = store.list()
        if as_json:
            out(json.dumps([{**s.public(), "active": s.active, "revoked_ms": s.revoked_ms, "last_used_ms": s.last_used_ms}
                            for s in rows], indent=2))
            return 0
        if not rows:
            out("no keys")
        for s in rows:
            out(f"{s.key_id}  {'active ' if s.active else 'REVOKED'}  {s.plan:8} {s.rate_per_min:>4}/min  "
                f"created {_fmt_ms(s.created_ms)}  last used {_fmt_ms(s.last_used_ms)}  "
                f"webhook {'yes' if s.webhook_url else 'no '}  {s.name}")
        return 0
    if cmd == "revoke":
        if len(rest) != 1:
            raise ValueError("usage: squawkbox keys revoke KEY_ID")
        if store.revoke(rest[0]):
            out(f"revoked {rest[0]}")
            return 0
        print(f"no active key with id {rest[0]}", file=sys.stderr)
        return 1
    if cmd == "webhook":
        ap = argparse.ArgumentParser(prog="squawkbox keys webhook")
        ap.add_argument("key_id")
        ap.add_argument("--url")
        ap.add_argument("--off", action="store_true")
        ap.add_argument("--min-confidence", type=float)
        ap.add_argument("--categories")
        ap.add_argument("--assets")
        ap.add_argument("--watchlist")
        ap.add_argument("--rotate-secret", action="store_true")
        a = ap.parse_args(rest)
        sub = store.get(a.key_id)
        if sub is None:
            raise ValueError(f"no key with id {a.key_id}")
        if a.off:
            store.clear_webhook(a.key_id)
            out(f"webhook cleared for {a.key_id}")
            return 0
        if not sub.webhooks_allowed:
            raise ValueError(f"plan {sub.plan} does not include webhooks")
        if not a.url:
            raise ValueError("--url or --off is required")
        from webhooks import allow_insecure_webhooks
        url = subs.validate_webhook_url(a.url, allow_insecure_webhooks())
        filters = subs.clean_filters({"min_confidence": a.min_confidence, "categories": a.categories,
                                      "assets": a.assets, "watchlist": a.watchlist})
        secret = store.set_webhook(a.key_id, url, filters, rotate_secret=a.rotate_secret)
        out(f"webhook set for {a.key_id}: {url}")
        out(f"filters: {json.dumps(filters)}")
        if secret:
            out(f"signing secret (shown once): {secret}")
        return 0
    print(f"unknown keys command '{cmd}'\n\n{USAGE}", file=sys.stderr)
    return 2
