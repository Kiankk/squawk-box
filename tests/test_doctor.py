"""Doctor diagnostics, CLI and packaging files. Fully offline: HTTP is faked, nothing leaves the machine."""
import importlib
import json
import os
import socket
import sqlite3
import sys
import tomllib
from types import SimpleNamespace

import sources as sources_mod
import trading_config as cfg
from squawkbox import cli as cli_mod
from squawkbox import doctor
from squawkbox.doctor import FAIL, INFO, OK, WARN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Fed holds rates</title><link>http://x/1</link><guid>1</guid></item></channel></rss>"""


class Resp:
    def __init__(self, status=200, body=b"", payload=None):
        self.status, self._body, self._payload, self.headers = status, body, payload, {}

    async def read(self):
        return self._body

    async def json(self):
        return self._payload

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Session:
    def __init__(self, handler):
        self.handler, self.urls, self.closed = handler, [], False

    def get(self, url, **kw):
        self.urls.append(url)
        out = self.handler(url)
        if isinstance(out, Exception):
            raise out
        return out

    async def close(self):
        self.closed = True


def factory(handler):
    return lambda: Session(handler)


def by_name(checks):
    return {c.name: c for c in checks}


# --- python / dependencies / env -------------------------------------

def test_python_version_check(monkeypatch):
    assert doctor.check_python().status == OK
    monkeypatch.setattr(sys, "version_info", SimpleNamespace(major=3, minor=9, micro=1))
    c = doctor.check_python()
    assert c.status == FAIL and "3.11" in c.detail and c.fix


def test_dependency_check_levels():
    assert doctor.check_dependencies().status in (OK, WARN)

    def no_ccxt(name):
        if name == "ccxt":
            raise ImportError(name)
    c = doctor.check_dependencies(no_ccxt)
    assert c.status == FAIL and "ccxt" in c.detail and "pip install -r requirements.txt" in c.fix[0]

    def no_telethon(name):
        if name == "telethon":
            raise ImportError(name)
    assert doctor.check_dependencies(no_telethon).status == WARN


def test_env_file_check(tmp_path):
    assert doctor.check_env_file(str(tmp_path / ".env")).status == WARN
    f = tmp_path / ".env"
    f.write_text("X=1")
    assert doctor.check_env_file(str(f)).status == OK


# --- configuration ---------------------------------------------------

def test_default_config_has_no_failures():
    checks = by_name(doctor.check_config({}))
    assert checks["executor"].status == OK and checks["llm config"].status == OK
    assert checks["alerts"].status == INFO and checks["api access"].status == INFO
    assert all(c.status != FAIL for c in checks.values())


def test_binance_without_keys_fails_with_fix(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    monkeypatch.setattr(cfg, "BINANCE_API_KEY", "")
    monkeypatch.setattr(cfg, "BINANCE_API_SECRET", "")
    c = by_name(doctor.check_config({}))["executor"]
    assert c.status == FAIL and "BINANCE_API_KEY" in c.fix[0]


def test_binance_testnet_ok_and_live_warns(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    monkeypatch.setattr(cfg, "BINANCE_API_KEY", "k")
    monkeypatch.setattr(cfg, "BINANCE_API_SECRET", "s")
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "")
    c = by_name(doctor.check_config({}))["executor"]
    assert c.status == OK and "TESTNET" in c.detail
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", cfg.BINANCE_LIVE_PHRASE)
    c = by_name(doctor.check_config({}))["executor"]
    assert c.status == WARN and "LIVE" in c.detail


def test_stray_live_confirm_is_flagged(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "paper")
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "I_UNDERSTAND_THE_RISK")
    assert by_name(doctor.check_config({}))["live confirm"].status == WARN


def test_unknown_executor_and_provider(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "robinhood")
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "carrier-pigeon")
    c = by_name(doctor.check_config({}))
    assert c["executor"].status == FAIL and c["llm config"].status == FAIL


def test_openai_compatible_config_requirements(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "")
    monkeypatch.setattr(cfg, "LLM_MODEL", "")
    c = by_name(doctor.check_config({}))["llm config"]
    assert c.status == FAIL and "LLM_BASE_URL" in c.detail and "LLM_MODEL" in c.detail
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setattr(cfg, "LLM_MODEL", "m")
    assert by_name(doctor.check_config({}))["llm config"].status == WARN            # remote without key
    monkeypatch.setattr(cfg, "LLM_API_KEY", "k")
    assert by_name(doctor.check_config({}))["llm config"].status == OK
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setattr(cfg, "LLM_API_KEY", "")
    assert by_name(doctor.check_config({}))["llm config"].status == OK              # local servers need no key


def test_threshold_and_fallback_warnings(monkeypatch):
    monkeypatch.setattr(cfg, "MIN_CONFIDENCE", 0.95)
    assert by_name(doctor.check_config({}))["risk thresholds"].status == FAIL      # min > high
    monkeypatch.setattr(cfg, "MIN_CONFIDENCE", 0.75)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 0)
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_PCT", 0)
    assert by_name(doctor.check_config({}))["risk thresholds"].status == WARN
    monkeypatch.setattr(cfg, "MAX_DAILY_LOSS_USD", 500)
    monkeypatch.setattr(cfg, "RULES_FALLBACK_MAX_CONFIDENCE", 0.9)
    assert by_name(doctor.check_config({}))["rules fallback"].status == WARN


def test_partial_secrets_are_flagged():
    c = by_name(doctor.check_config({"TG_API_ID": "123", "TELEGRAM_BOT_TOKEN": "t"}))
    assert c["telegram ingester"].status == WARN and c["alerts"].status == WARN
    ok = by_name(doctor.check_config({"DISCORD_WEBHOOK_URL": "https://d", "SQUAWK_API_KEY": "k"}))
    assert ok["alerts"].status == OK and "api access" not in ok


# --- database / audio / port -----------------------------------------

def test_database_check(tmp_path):
    assert doctor.check_database(str(tmp_path / "t.db")).status == OK
    bad = doctor.check_database(str(tmp_path / "missing" / "t.db"))
    assert bad.status == FAIL and "SQUAWK_DB_PATH" in bad.fix[0]


def test_database_locked_by_another_writer(tmp_path):
    path = str(tmp_path / "t.db")
    holder = sqlite3.connect(path)
    holder.execute("CREATE TABLE x (a)")
    holder.commit()
    holder.execute("BEGIN EXCLUSIVE")
    try:
        c = doctor.check_database(path, timeout=0.1)
        assert c.status == FAIL and "locked" in c.detail.lower()
    finally:
        holder.rollback()
        holder.close()


def test_database_check_does_not_modify_the_database(tmp_path):
    path = str(tmp_path / "t.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE x (a)")
    conn.execute("INSERT INTO x VALUES (1)")
    conn.commit()
    conn.close()
    doctor.check_database(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM x").fetchone()[0] == 1
    conn.close()


def test_audio_dir_check(tmp_path):
    assert doctor.check_audio_dir(str(tmp_path / "audio")).status == OK
    f = tmp_path / "file"
    f.write_text("x")
    assert doctor.check_audio_dir(str(f / "sub")).status == WARN


def test_port_check():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        assert doctor.check_port("127.0.0.1", port).status == WARN               # in use
    assert doctor.check_port("127.0.0.1", port).status == OK
    assert doctor.check_port("127.0.0.1", "abc").status == FAIL


# --- LLM probe --------------------------------------------------------

async def test_llm_ok(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    f = factory(lambda url: Resp(200, payload={"models": [{"name": cfg.OLLAMA_MODEL}]}))
    c = await doctor.check_llm(f)
    assert c.status == OK


async def test_llm_model_not_pulled_gives_the_pull_command(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    f = factory(lambda url: Resp(200, payload={"models": [{"name": "llama3:8b"}]}))
    c = await doctor.check_llm(f)
    assert c.status == WARN and c.fix == [f"ollama pull {cfg.OLLAMA_MODEL}"]
    assert "fallback" in c.detail.lower()


async def test_llm_unreachable(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    c = await doctor.check_llm(factory(lambda url: ConnectionError("refused")))
    assert c.status == WARN and any("ollama serve" in x for x in c.fix)


async def test_llm_unreachable_without_fallback_says_so(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(cfg, "LLM_FALLBACK_ENABLED", False)
    c = await doctor.check_llm(factory(lambda url: ConnectionError("refused")))
    assert "no signals" in c.detail


async def test_llm_openai_compatible_auth_failure(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(cfg, "LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setattr(cfg, "LLM_MODEL", "m")
    monkeypatch.setattr(cfg, "LLM_API_KEY", "bad")
    c = await doctor.check_llm(factory(lambda url: Resp(401, payload={})))
    assert c.status == WARN and "LLM_API_KEY" in c.detail and any("LLM_BASE_URL" in x for x in c.fix)


async def test_probe_sessions_are_closed(monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")
    sessions = []

    def f():
        s = Session(lambda url: Resp(200, payload={"models": [{"name": cfg.OLLAMA_MODEL}]}))
        sessions.append(s)
        return s
    await doctor.check_llm(f)
    assert sessions and all(s.closed for s in sessions)


# --- feeds probe -------------------------------------------------------

async def test_feeds_all_ok():
    c = await doctor.check_feeds(factory(lambda url: Resp(200, RSS)), sample=5)
    assert c.status == OK and "5/5" in c.detail


async def test_feeds_partial_failure_warns_and_names_the_culprits():
    bad = {"n": 0}

    def handler(url):
        bad["n"] += 1
        return Resp(503) if bad["n"] % 2 else Resp(200, RSS)
    c = await doctor.check_feeds(factory(handler), sample=4)
    assert c.status == WARN and "HTTP 503" in c.detail and "SQUAWK_DISABLED_SOURCES" in c.fix[0]


async def test_feeds_garbage_body_counts_as_failure():
    c = await doctor.check_feeds(factory(lambda url: Resp(200, b"<html>captive portal</html>")), sample=3)
    assert c.status == FAIL


async def test_feeds_all_down_fails_with_network_hint():
    c = await doctor.check_feeds(factory(lambda url: OSError("dns")), sample=3)
    assert c.status == FAIL and "internet connection" in c.fix[0]


async def test_feeds_without_enabled_sources(monkeypatch):
    monkeypatch.setattr(sources_mod, "enabled_sources", lambda: [])
    c = await doctor.check_feeds(factory(lambda url: Resp(200, RSS)))
    assert c.status == FAIL and "SQUAWK_DISABLED_SOURCES" in c.fix[0]


async def test_feed_sample_is_spread_across_the_registry():
    s = Session(lambda url: Resp(200, RSS))
    await doctor.check_feeds(lambda: s, sample=6)
    assert len(s.urls) == 6 and len(set(s.urls)) == 6


# --- runner / report ----------------------------------------------------

async def test_offline_run_never_touches_the_network(tmp_path):
    def boom():
        raise AssertionError("network session requested in offline mode")
    checks = await doctor.run_checks(offline=True, session_factory=boom, db_path=str(tmp_path / "t.db"))
    names = by_name(checks)
    assert names["llm"].status == INFO and names["feeds"].status == INFO and names["database"].status == OK
    assert doctor.exit_code(checks) == 0


async def test_online_run_with_fakes_and_failure_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "LLM_PROVIDER", "ollama")

    def handler(url):
        if "/api/tags" in url:
            return Resp(200, payload={"models": [{"name": cfg.OLLAMA_MODEL}]})
        return Resp(200, RSS)
    checks = await doctor.run_checks(session_factory=factory(handler), feed_sample=3, db_path=str(tmp_path / "t.db"))
    assert by_name(checks)["llm"].status == OK and by_name(checks)["feeds"].status == OK
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "nonsense")
    assert doctor.exit_code(await doctor.run_checks(offline=True, db_path=str(tmp_path / "t.db"))) == 1


async def test_a_crashing_check_becomes_a_failure_not_an_exception(tmp_path, monkeypatch):
    async def explode(*a, **k):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(doctor, "check_llm", explode)
    checks = await doctor.run_checks(session_factory=factory(lambda u: Resp(200, RSS)), feed_sample=2,
                                     db_path=str(tmp_path / "t.db"))
    c = by_name(checks)["llm"]
    assert c.status == FAIL and "kaboom" in c.detail


def test_report_format_lists_fixes_and_summary():
    text = doctor.format_report([
        doctor.Check("python", OK, "3.13"),
        doctor.Check("llm", WARN, "down", ["ollama serve", "check URL"]),
        doctor.Check("db", FAIL, "locked", ["close other process"]),
    ])
    assert "[ OK ] python" in text and "[WARN] llm" in text and "[FAIL] db" in text
    assert "-> ollama serve" in text and "-> check URL" in text
    assert "1 ok, 1 warning(s), 1 failure(s)" in text and "Fix the failures" in text


def test_doctor_main_json_and_exit_code(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, "DB_PATH", str(tmp_path / "t.db"))
    rc = doctor.main(["--offline", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and {"name", "status", "detail", "fix"} <= set(data[0])


# --- CLI & packaging ---------------------------------------------------

def test_cli_usage_and_unknown_command(capsys):
    assert cli_mod.main([]) == 2
    assert cli_mod.main(["--help"]) == 0
    assert cli_mod.main(["frobnicate"]) == 2
    assert "doctor" in capsys.readouterr().out


def test_cli_version_matches_pyproject(capsys):
    assert cli_mod.main(["version"]) == 0
    printed = capsys.readouterr().out.strip()
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        assert tomllib.load(fh)["project"]["version"] == printed


def test_cli_dispatches_doctor(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, "DB_PATH", str(tmp_path / "t.db"))
    assert cli_mod.main(["doctor", "--offline"]) == 0
    assert "Squawk Box doctor" in capsys.readouterr().out


def test_healthcheck_exit_codes():
    class Ctx:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    assert cli_mod.healthcheck(8000, opener=lambda url, timeout: Ctx(200)) == 0
    assert cli_mod.healthcheck(8000, opener=lambda url, timeout: Ctx(503)) == 1

    def refuse(url, timeout):
        raise ConnectionRefusedError()
    assert cli_mod.healthcheck(8000, opener=refuse) == 1


def _requirement_names(lines):
    return {ln.split(">=")[0].split("[")[0].strip().lower() for ln in lines if ln.strip() and not ln.startswith("#")}


def test_pyproject_entry_point_and_modules_exist():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        meta = tomllib.load(fh)
    assert meta["project"]["scripts"]["squawkbox"] == "squawkbox.cli:main"
    for mod in meta["tool"]["setuptools"]["py-modules"]:
        assert os.path.isfile(os.path.join(ROOT, mod + ".py")), mod
    for pkg in meta["tool"]["setuptools"]["packages"]:
        assert os.path.isdir(os.path.join(ROOT, pkg))
    with open(os.path.join(ROOT, "requirements.txt"), encoding="utf-8") as fh:
        reqs = _requirement_names(fh)
    assert reqs == _requirement_names(meta["project"]["dependencies"])           # cannot drift apart


def test_every_top_level_module_is_packaged():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        listed = set(tomllib.load(fh)["tool"]["setuptools"]["py-modules"])
    on_disk = {f[:-3] for f in os.listdir(ROOT) if f.endswith(".py")}
    assert on_disk <= listed, on_disk - listed


def test_dockerfile_is_non_root_with_healthcheck():
    text = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
    assert "FROM python:3.12-slim" in text
    assert "USER squawk" in text and text.index("USER squawk") > text.index("COPY --chown")
    assert "HEALTHCHECK" in text and "healthcheck" in text
    assert "SQUAWK_DB_PATH=/data/trading.db" in text


def test_compose_has_optional_ollama_service_and_volumes():
    text = open(os.path.join(ROOT, "docker-compose.yml"), encoding="utf-8").read()
    assert "ollama/ollama" in text and 'profiles: ["ollama"]' in text
    assert "env_file" in text and "squawk-data:/data" in text and "ollama-models:/root/.ollama" in text


def test_makefile_targets_exist():
    text = open(os.path.join(ROOT, "Makefile"), encoding="utf-8").read()
    for target in ("run:", "test:", "lint:", "docker-build:", "docker-up:", "doctor:"):
        assert target in text


def test_db_path_env_override(monkeypatch):
    monkeypatch.setenv("SQUAWK_DB_PATH", "/data/trading.db")
    try:
        c = importlib.reload(cfg)
        assert c.DB_PATH == "/data/trading.db"
    finally:
        monkeypatch.undo()
        importlib.reload(cfg)
