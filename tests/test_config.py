import importlib

import pytest

import trading_config


@pytest.fixture
def reload_cfg(monkeypatch):
    def _reload(**env):
        for k in ("OLLAMA_URL", "OLLAMA_MODEL", "EXECUTOR", "BINANCE_API_KEY", "BINANCE_SECRET", "BINANCE_LIVE_CONFIRM",
                  "LLM_PROVIDER", "MAX_DAILY_LOSS_USD", "MAX_DAILY_LOSS_PCT"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        return importlib.reload(trading_config)
    yield _reload
    monkeypatch.undo()
    importlib.reload(trading_config)


def test_defaults(reload_cfg):
    c = reload_cfg()
    assert c.OLLAMA_BASE_URL == "http://localhost:11434"
    assert c.OLLAMA_MODEL == "deepseek-r1:14b"
    assert c.EXECUTOR_TYPE == "paper"
    assert c.PAPER_MODE is True and c.BINANCE_TESTNET is True


def test_env_overrides(reload_cfg):
    c = reload_cfg(OLLAMA_URL="http://gpu-box:11434", OLLAMA_MODEL="llama3:8b", EXECUTOR="binance")
    assert c.OLLAMA_BASE_URL == "http://gpu-box:11434"
    assert c.OLLAMA_MODEL == "llama3:8b"
    assert c.EXECUTOR_TYPE == "binance"


def test_risk_config_is_sane():
    c = trading_config
    assert 0 < c.MIN_CONFIDENCE < c.HIGH_CONFIDENCE < c.ULTRA_CONFIDENCE <= 1
    assert c.POSITION_SIZE_TIERS["small"] < c.POSITION_SIZE_TIERS["medium"] < c.POSITION_SIZE_TIERS["large"] <= 1
    for name, inst in c.INSTRUMENT_CONFIG.items():
        assert inst["max_position_usd"] > 0 and inst["stop_loss_pct"] > 0 and inst["symbol"], name


def test_binance_executor_selected_but_never_live_without_confirmation(reload_cfg):
    c = reload_cfg(EXECUTOR="binance")
    assert c.PAPER_MODE is False and c.binance_is_live() is False and c.BINANCE_TESTNET is True
    assert c.trading_mode() == "TESTNET"


def test_live_requires_executor_and_exact_confirmation(reload_cfg):
    assert reload_cfg(EXECUTOR="binance", BINANCE_LIVE_CONFIRM="I_UNDERSTAND_THE_RISK").binance_is_live() is True
    assert reload_cfg(EXECUTOR="binance", BINANCE_LIVE_CONFIRM="yes").binance_is_live() is False
    c = reload_cfg(BINANCE_LIVE_CONFIRM="I_UNDERSTAND_THE_RISK")             # confirmation alone is not enough
    assert c.binance_is_live() is False and c.trading_mode() == "PAPER" and c.BINANCE_TESTNET is True


def test_env_overrides_for_loss_limits_and_llm_provider(reload_cfg):
    c = reload_cfg(MAX_DAILY_LOSS_USD="250", MAX_DAILY_LOSS_PCT="2.5", LLM_PROVIDER="OpenAI_Compatible")
    assert c.MAX_DAILY_LOSS_USD == 250.0 and c.MAX_DAILY_LOSS_PCT == 2.5
    assert c.LLM_PROVIDER == "openai_compatible"
