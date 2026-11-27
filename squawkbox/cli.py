"""squawkbox command line: run | doctor | backtest | export | keys | version."""

import os
import sys
from typing import List, Optional

USAGE = """usage: squawkbox <command> [options]

commands:
  run        start the server (dashboard + API)    env: SQUAWK_HOST, SQUAWK_PORT
  doctor     validate config and connectivity      (--offline, --all-feeds, --json)
  backtest   replay headlines over historical prices (see docs/BACKTESTING.md)
  export     dump recorded signals from trading.db to the backtest replay format
  briefing   pre-market digest of cards, calendar and yesterday's track record (--format md|html|json, --send)
  keys       create, list and revoke subscriber API keys; set webhooks (see docs/SUBSCRIBER_API.md)
  healthcheck  exit 0 when GET /api/health answers 200 (used by the Docker HEALTHCHECK)
  version    print the version
"""


def _version() -> str:
    import server
    return server.VERSION


def healthcheck(port: Optional[int] = None, timeout: float = 4.0, opener=None) -> int:
    """0 when the local server's /api/health answers 200, else 1."""
    import urllib.request
    port = port or int(os.getenv("SQUAWK_PORT", "8000"))
    try:
        with (opener or urllib.request.urlopen)(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "doctor":
        from squawkbox.doctor import main as doctor_main
        return doctor_main(rest)
    if cmd == "backtest":
        from backtest.cli import main as bt_main
        return bt_main(rest)
    if cmd == "export":
        from backtest.export import main as export_main
        return export_main(rest)
    if cmd == "briefing":
        from briefing import main as briefing_main
        return briefing_main(rest)
    if cmd == "keys":
        from squawkbox.keys_cli import main as keys_main
        return keys_main(rest)
    if cmd == "healthcheck":
        return healthcheck()
    if cmd == "version":
        print(_version())
        return 0
    if cmd == "run":
        import uvicorn
        uvicorn.run("server:app", host=os.getenv("SQUAWK_HOST", "127.0.0.1"),
                    port=int(os.getenv("SQUAWK_PORT", "8000")), log_level="info")
        return 0
    print(f"unknown command '{cmd}'\n\n{USAGE}", file=sys.stderr)
    return 2
