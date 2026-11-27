"""
First-run diagnostics: python -m squawkbox doctor

Every check returns a Check(status, detail, fix). Network probes (LLM endpoint, news feeds)
take an injectable aiohttp session factory, so the whole thing is testable offline.

Exit code: 0 when nothing FAILED (warnings are fine), 1 otherwise.
"""

import asyncio
import importlib
import json
import os
import socket
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from typing import Callable, List, Optional

import aiohttp

import trading_config as cfg

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"

REQUIRED_MODULES = [
    ("fastapi", "fastapi"), ("uvicorn", "uvicorn"), ("aiohttp", "aiohttp"), ("feedparser", "feedparser"),
    ("aiosqlite", "aiosqlite"), ("ccxt", "ccxt"), ("python-dotenv", "dotenv"), ("edge-tts", "edge_tts"),
    ("certifi", "certifi"),
]
OPTIONAL_MODULES = [("telethon", "telethon")]


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _c(name, status, detail="", *fix) -> Check:
    return Check(name, status, detail, list(fix))


# ═══════════════════════════════════════════════════════════════
#  Offline checks
# ═══════════════════════════════════════════════════════════════

def check_python() -> Check:
    v = sys.version_info
    if (v.major, v.minor) >= (3, 11):
        return _c("python", OK, f"Python {v.major}.{v.minor}.{v.micro}")
    return _c("python", FAIL, f"Python {v.major}.{v.minor} is too old (3.11+ required)",
              "Install Python 3.11 or newer and recreate the virtualenv")


def check_dependencies(import_fn: Callable[[str], object] = importlib.import_module) -> Check:
    missing = []
    for pkg, mod in REQUIRED_MODULES:
        try:
            import_fn(mod)
        except Exception:
            missing.append(pkg)
    optional_missing = []
    for pkg, mod in OPTIONAL_MODULES:
        try:
            import_fn(mod)
        except Exception:
            optional_missing.append(pkg)
    if missing:
        return _c("dependencies", FAIL, "missing: " + ", ".join(missing), "pip install -r requirements.txt")
    if optional_missing:
        return _c("dependencies", WARN, "optional missing: " + ", ".join(optional_missing),
                  "pip install -r requirements.txt  (only needed for the Telegram channel ingester)")
    return _c("dependencies", OK, "all required packages import")


def check_env_file(path: Optional[str] = None) -> Check:
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.isfile(path):
        return _c("env file", OK, f"{path} found")
    return _c("env file", WARN, ".env not found (defaults and real environment variables are used)",
              "cp .env.example .env   and edit the values you need")


def check_config(env=None) -> List[Check]:
    """Validate the effective configuration. `env` defaults to os.environ; cfg values are read live."""
    env = os.environ if env is None else env
    out: List[Check] = []

    # --- execution mode
    ex = cfg.EXECUTOR_TYPE
    if ex == "paper":
        out.append(_c("executor", OK, "paper (simulated fills, no exchange)"))
    elif ex == "binance":
        if not (cfg.BINANCE_API_KEY and cfg.BINANCE_API_SECRET):
            out.append(_c("executor", FAIL, "EXECUTOR=binance but BINANCE_API_KEY / BINANCE_SECRET are empty "
                          "(the app would fall back to paper trading)",
                          "Create Binance futures TESTNET keys and set BINANCE_API_KEY and BINANCE_SECRET, "
                          "or set EXECUTOR=paper"))
        elif cfg.binance_is_live():
            out.append(_c("executor", WARN, "Binance LIVE - real orders with real funds",
                          "Unset BINANCE_LIVE_CONFIRM to return to the testnet if this is not intended"))
        else:
            out.append(_c("executor", OK, "Binance TESTNET (sandbox); live needs BINANCE_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK"))
    else:
        out.append(_c("executor", FAIL, f"unknown EXECUTOR '{ex}'", "Set EXECUTOR=paper or EXECUTOR=binance"))
    if cfg.BINANCE_LIVE_CONFIRM and ex != "binance":
        out.append(_c("live confirm", WARN, "BINANCE_LIVE_CONFIRM is set but EXECUTOR is not 'binance' (ignored)",
                      "Remove BINANCE_LIVE_CONFIRM from .env"))

    # --- LLM provider
    prov = cfg.LLM_PROVIDER
    if prov == "ollama":
        out.append(_c("llm config", OK, f"ollama @ {cfg.OLLAMA_BASE_URL}, model {cfg.OLLAMA_MODEL}"))
    elif prov == "openai_compatible":
        problems = []
        if not cfg.LLM_BASE_URL:
            problems.append("LLM_BASE_URL")
        if not cfg.LLM_MODEL:
            problems.append("LLM_MODEL")
        if problems:
            out.append(_c("llm config", FAIL, "openai_compatible provider needs " + " and ".join(problems),
                          "Set " + ", ".join(problems) + " in .env (e.g. LLM_BASE_URL=https://api.openai.com/v1)"))
        elif not cfg.LLM_API_KEY and not any(h in cfg.LLM_BASE_URL for h in ("localhost", "127.0.0.1", "[::1]")):
            out.append(_c("llm config", WARN, f"{cfg.LLM_BASE_URL} without LLM_API_KEY", "Set LLM_API_KEY if the endpoint requires auth"))
        else:
            out.append(_c("llm config", OK, f"openai_compatible @ {cfg.LLM_BASE_URL}, model {cfg.LLM_MODEL}"))
    else:
        out.append(_c("llm config", FAIL, f"unknown LLM_PROVIDER '{prov}'",
                      "Set LLM_PROVIDER=ollama or LLM_PROVIDER=openai_compatible"))

    # --- thresholds / risk
    if not (0 < cfg.MIN_CONFIDENCE <= cfg.HIGH_CONFIDENCE <= cfg.ULTRA_CONFIDENCE <= 1):
        out.append(_c("risk thresholds", FAIL, "need 0 < MIN_CONFIDENCE <= HIGH_CONFIDENCE <= ULTRA_CONFIDENCE <= 1",
                      "Edit the thresholds in trading_config.py"))
    elif cfg.MAX_DAILY_LOSS_USD <= 0 and cfg.MAX_DAILY_LOSS_PCT <= 0:
        out.append(_c("risk thresholds", WARN, "both daily loss limits are disabled",
                      "Set MAX_DAILY_LOSS_USD and/or MAX_DAILY_LOSS_PCT to a positive value"))
    else:
        out.append(_c("risk thresholds", OK,
                      f"min confidence {cfg.MIN_CONFIDENCE}, daily loss limit ${cfg.MAX_DAILY_LOSS_USD:g} / "
                      f"{cfg.MAX_DAILY_LOSS_PCT:g}% (tighter applies)"))
    if cfg.LLM_FALLBACK_ENABLED and cfg.RULES_FALLBACK_MAX_CONFIDENCE >= cfg.MIN_CONFIDENCE:
        out.append(_c("rules fallback", WARN, "fallback confidence cap is at/above MIN_CONFIDENCE: when the LLM is down "
                      "the rules-based signals WILL be traded",
                      "Lower RULES_FALLBACK_MAX_CONFIDENCE below MIN_CONFIDENCE to keep fallback signals informational"))

    # --- Telegram user session / notifier
    tg_id, tg_hash = (env.get("TG_API_ID") or "").strip(), (env.get("TG_API_HASH") or "").strip()
    if bool(tg_id) != bool(tg_hash):
        out.append(_c("telegram ingester", WARN, "only one of TG_API_ID / TG_API_HASH is set (ingester stays off)",
                      "Set both (from https://my.telegram.org) or clear both"))
    notif = [n for n, ok in (
        ("discord", env.get("DISCORD_WEBHOOK_URL")), ("slack", env.get("SLACK_WEBHOOK_URL")),
        ("telegram", env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"))) if ok]
    partial_tg = bool(env.get("TELEGRAM_BOT_TOKEN")) != bool(env.get("TELEGRAM_CHAT_ID"))
    if partial_tg:
        out.append(_c("alerts", WARN, "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must both be set",
                      "Set both, or clear them"))
    elif notif:
        out.append(_c("alerts", OK, "webhooks: " + ", ".join(notif)))
    else:
        out.append(_c("alerts", INFO, "no alert webhooks configured (optional)"))

    if not (env.get("SQUAWK_API_KEY") or "").strip():
        out.append(_c("api access", INFO, "SQUAWK_API_KEY unset: trading controls only work from localhost",
                      "Set SQUAWK_API_KEY before exposing the server beyond this machine"))
    return out


def check_database(path: Optional[str] = None, timeout: float = 3.0) -> Check:
    """The database directory must be writable and the file must accept a write lock (no data is changed)."""
    path = path or cfg.DB_PATH
    folder = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".doctor_")
        os.close(fd)
        os.remove(tmp)
    except OSError as e:
        return _c("database", FAIL, f"{folder} is not writable ({e})",
                  f"Fix permissions on {folder} or set SQUAWK_DB_PATH to a writable location (Docker: the compose file mounts a volume at /data)")
    try:
        conn = sqlite3.connect(path, timeout=timeout)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
    except sqlite3.Error as e:
        return _c("database", FAIL, f"{path} cannot be written ({e})",
                  "Stop other processes using the file, or delete a corrupt trading.db (it only holds signal/trade history)")
    return _c("database", OK, f"{path} is writable")


def check_audio_dir(path: Optional[str] = None) -> Check:
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "audio")
    try:
        os.makedirs(path, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path, prefix=".doctor_")
        os.close(fd)
        os.remove(tmp)
        return _c("audio dir", OK, f"{path} is writable")
    except OSError as e:
        return _c("audio dir", WARN, f"{path} is not writable ({e}); text-to-speech clips cannot be saved",
                  f"Fix permissions on {path}")


def check_port(host: Optional[str] = None, port: Optional[int] = None) -> Check:
    host = host or os.getenv("SQUAWK_HOST", "127.0.0.1")
    try:
        port = int(port if port is not None else os.getenv("SQUAWK_PORT", "8000"))
    except ValueError:
        return _c("port", FAIL, f"SQUAWK_PORT is not a number: {os.getenv('SQUAWK_PORT')!r}", "Set SQUAWK_PORT=8000")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError as e:
            return _c("port", WARN, f"{host}:{port} is not available ({e.strerror or e})",
                      "Stop the other process or set SQUAWK_PORT to a free port (it may be a running Squawk Box)")
    return _c("port", OK, f"{host}:{port} is free")


# ═══════════════════════════════════════════════════════════════
#  Network checks (injectable session)
# ═══════════════════════════════════════════════════════════════

def _default_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))


async def check_llm(session_factory: Callable[[], aiohttp.ClientSession] = _default_session) -> Check:
    from llm_providers import create_provider
    provider = create_provider()
    session = session_factory()
    try:
        result = await provider.health(session)
    finally:
        await session.close()
    label = f"{provider.name} @ {provider.base_url or '(unset)'} / {provider.model or '(no model)'}"
    if result.ok:
        return _c("llm", OK, f"{label}: {result.detail}")
    fixes = []
    if provider.name == "ollama":
        if "not pulled" in result.detail:
            fixes.append(f"ollama pull {provider.model}")
        else:
            fixes += ["Start Ollama: ollama serve   (install from https://ollama.com)",
                      f"Check OLLAMA_URL (currently {provider.base_url})"]
    else:
        fixes += ["Check LLM_BASE_URL, LLM_API_KEY and LLM_MODEL", "Test with: curl $LLM_BASE_URL/models"]
    suffix = ("Rules-based fallback signals will be used meanwhile (confidence-capped, not traded by default)."
              if cfg.LLM_FALLBACK_ENABLED else "LLM_FALLBACK is off: no signals will be produced.")
    return _c("llm", WARN, f"{label}: {result.detail}. {suffix}", *fixes)


async def check_feeds(session_factory: Callable[[], aiohttp.ClientSession] = _default_session,
                      sample: Optional[int] = 6) -> Check:
    """Fetch and parse a sample of enabled feeds (all of them when sample is None)."""
    from ingestion import SourceHealth, fetch_feed, parse_feed
    from sources import enabled_sources
    sources = [s for s in enabled_sources() if s.group != "TELEGRAM"]
    if not sources:
        return _c("feeds", FAIL, "no news sources are enabled", "Clear SQUAWK_DISABLED_SOURCES in .env")
    if sample is not None:
        # Spread the sample across the registry so one provider outage does not decide the verdict.
        step = max(1, len(sources) // sample)
        sources = sources[::step][:sample]
    session = session_factory()
    try:
        results = await asyncio.gather(*(fetch_feed(session, s, SourceHealth(s.id)) for s in sources))
    finally:
        await session.close()
    good, bad = [], []
    for src, res in zip(sources, results):
        if res.status == 200 and res.body:
            _, failed = parse_feed(res.body)
            (bad if failed else good).append((src.id, "not a valid feed") if failed else src.id)
        else:
            bad.append((src.id, res.error or f"HTTP {res.status}"))
    if not good:
        return _c("feeds", FAIL, f"0/{len(sources)} sampled feeds reachable: " +
                  "; ".join(f"{i}: {why}" for i, why in bad[:4]),
                  "Check your internet connection, proxy and firewall (feeds are plain HTTPS)",
                  "If only TLS errors appear, update certifi: pip install -U certifi")
    if bad:
        return _c("feeds", WARN, f"{len(good)}/{len(sources)} sampled feeds OK; failing: " +
                  "; ".join(f"{i} ({why})" for i, why in bad),
                  "Some providers rate-limit or block; failing sources back off automatically. "
                  "Disable noisy ones with SQUAWK_DISABLED_SOURCES=id1,id2")
    return _c("feeds", OK, f"{len(good)}/{len(sources)} sampled feeds reachable and parseable")


# ═══════════════════════════════════════════════════════════════
#  Runner / output
# ═══════════════════════════════════════════════════════════════

async def run_checks(offline: bool = False, session_factory: Callable[[], aiohttp.ClientSession] = _default_session,
                     feed_sample: Optional[int] = 6, db_path: Optional[str] = None) -> List[Check]:
    checks: List[Check] = [check_python(), check_dependencies(), check_env_file()]
    checks += check_config()
    checks += [check_database(db_path), check_audio_dir(), check_port()]
    if offline:
        checks.append(_c("llm", INFO, "skipped (--offline)"))
        checks.append(_c("feeds", INFO, "skipped (--offline)"))
    else:
        llm, feeds = await asyncio.gather(
            check_llm(session_factory), check_feeds(session_factory, feed_sample), return_exceptions=True)
        for name, res in (("llm", llm), ("feeds", feeds)):
            checks.append(res if isinstance(res, Check) else _c(name, FAIL, f"check crashed: {res!r}"))
    return checks


_TAGS = {OK: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]", INFO: "[INFO]"}


def format_report(checks: List[Check]) -> str:
    lines = ["Squawk Box doctor", ""]
    width = max(len(c.name) for c in checks)
    for c in checks:
        lines.append(f"{_TAGS[c.status]} {c.name.ljust(width)}  {c.detail}")
        for f in c.fix:
            lines.append(f"       {' ' * width}  -> {f}")
    n = {s: sum(1 for c in checks if c.status == s) for s in (OK, WARN, FAIL)}
    lines += ["", f"{n[OK]} ok, {n[WARN]} warning(s), {n[FAIL]} failure(s)"]
    lines.append("Ready to run: python -m squawkbox run" if not n[FAIL] else "Fix the failures above, then re-run: python -m squawkbox doctor")
    return "\n".join(lines)


def exit_code(checks: List[Check]) -> int:
    return 1 if any(c.status == FAIL for c in checks) else 0


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="squawkbox doctor", description="Validate configuration and connectivity.")
    ap.add_argument("--offline", action="store_true", help="Skip the LLM and news-feed network probes")
    ap.add_argument("--all-feeds", action="store_true", help="Probe every enabled feed instead of a sample")
    ap.add_argument("--json", action="store_true", help="Machine-readable output")
    args = ap.parse_args(argv)
    checks = asyncio.run(run_checks(offline=args.offline, feed_sample=None if args.all_feeds else 6))
    if args.json:
        print(json.dumps([c.to_dict() for c in checks], indent=2))
    else:
        print(format_report(checks))
    return exit_code(checks)
