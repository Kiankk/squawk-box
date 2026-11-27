# trading_config.py
"""
Central configuration for the LLM-powered news trading system.
All tunable parameters live here — edit this file to adjust behavior.
"""

import os
from dotenv import load_dotenv

load_dotenv()


# ═══════════════════════════════════════════════════════════════
#  Ollama / LLM Configuration
# ═══════════════════════════════════════════════════════════════

OLLAMA_BASE_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "deepseek-r1:14b")
OLLAMA_TIMEOUT = 60            # seconds — R1 thinking can be slow
OLLAMA_MAX_CONCURRENT = 2      # max parallel LLM calls

# Provider selection: "ollama" (default) or "openai_compatible" (any /chat/completions endpoint).
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").strip().lower()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").strip()      # e.g. https://api.openai.com/v1
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "1024"))  # openai_compatible only

# Rules-based fallback used when the LLM is unreachable (signal_source="rules_fallback").
# Confidence is capped at RULES_FALLBACK_MAX_CONFIDENCE; keep it below MIN_CONFIDENCE (the
# default) and fallback signals are shown but never traded. Raise it to >= MIN_CONFIDENCE to
# let the deterministic rules trade while the LLM is down.
LLM_FALLBACK_ENABLED = os.getenv("LLM_FALLBACK", "1").strip().lower() not in ("0", "false", "no", "off")
RULES_FALLBACK_MAX_CONFIDENCE = float(os.getenv("RULES_FALLBACK_MAX_CONFIDENCE", "0.70"))
LLM_REPROBE_SEC = 15           # minimum seconds between health re-probes while the LLM is down

# ═══════════════════════════════════════════════════════════════
#  Trading Mode
# ═══════════════════════════════════════════════════════════════

TRADING_ENABLED = True                          # Master kill switch
EXECUTOR_TYPE = os.getenv("EXECUTOR", "paper").strip().lower()  # "paper" (default) or "binance"
PAPER_MODE = EXECUTOR_TYPE != "binance"         # True = simulated fills, no exchange involved

# ═══════════════════════════════════════════════════════════════
#  Signal Thresholds
# ═══════════════════════════════════════════════════════════════

MIN_CONFIDENCE = 0.75          # Minimum LLM confidence — higher bar for fast trades
HIGH_CONFIDENCE = 0.85         # Threshold for larger position size
ULTRA_CONFIDENCE = 0.93        # Threshold for maximum position size

# Only analyze headlines with these priority levels (from filters.py)
# 3 = CRITICAL (Fed, Macro, Trump), 2 = HIGH (Geo, Commodities, Flow), 1 = MEDIUM
# Set to 3 = only trade on the BIGGEST headlines that will actually move markets
MIN_PRIORITY_FOR_TRADING = 2

# ═══════════════════════════════════════════════════════════════
#  Risk Management
# ═══════════════════════════════════════════════════════════════

MAX_OPEN_POSITIONS = 3         # Max simultaneous open trades
MAX_DAILY_LOSS_USD = float(os.getenv("MAX_DAILY_LOSS_USD", "500"))  # Daily loss circuit breaker ($)
# Daily loss circuit breaker as % of the day's starting equity. The effective limit is the
# TIGHTER of the USD and percent limits. Set to 0 to disable the percent limit.
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "5"))
MAX_DAILY_TRADES = 15          # Max trades per day (more room for scalps)

# Position sizing (fraction of max position)
POSITION_SIZE_TIERS = {
    "small":  0.30,   # confidence 0.75 – 0.84
    "medium": 0.60,   # confidence 0.85 – 0.92
    "large":  1.00,   # confidence 0.93+
}

# ─── SHORT-TERM SCALP SETTINGS ──────────────────────────────
# Tight stops, fast exits — we're trading the initial news reaction
DEFAULT_STOP_LOSS_PCT = 0.5     # 0.5% stop — tight for scalps
DEFAULT_TAKE_PROFIT_RATIO = 2.0 # TP = SL * 2 (1:2 risk:reward)

ENABLE_TRAILING_STOP = True
TRAILING_STOP_ACTIVATION_PCT = 0.3  # Update SL after price moves 0.3% in favor
TRAILING_STOP_DISTANCE_PCT = 0.2    # Distance to trail behind the high watermark

MAX_TRADE_DURATION_SEC = 3600   # AUTO-CLOSE after 60 minutes max
TRADE_DURATION_CHECK_SEC = 30   # Check trade duration every 30s

# Cooldowns
COOLDOWN_PER_INSTRUMENT_SEC = 120   # 2 min between trades on same instrument (faster)
COOLDOWN_AFTER_LOSS_SEC = 180       # 3 min cooldown after a losing trade
CONFLICTING_SIGNAL_WINDOW_SEC = 20  # Ignore if opposite signal within 20s

# ═══════════════════════════════════════════════════════════════
#  Instrument Configuration
# ═══════════════════════════════════════════════════════════════

# Paper trading starting balance
PAPER_STARTING_EQUITY = 10000.0

# Default position sizes per instrument (in units)
INSTRUMENT_CONFIG = {
    "BTC": {
        "symbol": "BTCUSDT",
        "max_position_usd": 2000.0,
        "stop_loss_pct": 2.0,
        "tick_size": 0.10,
    },
    "ETH": {
        "symbol": "ETHUSDT",
        "max_position_usd": 1500.0,
        "stop_loss_pct": 2.5,
        "tick_size": 0.01,
    },
    "NQ": {
        "symbol": "NQ",
        "max_position_usd": 3000.0,
        "stop_loss_pct": 1.0,
        "tick_size": 0.25,
    },
    "ES": {
        "symbol": "ES",
        "max_position_usd": 3000.0,
        "stop_loss_pct": 0.8,
        "tick_size": 0.25,
    },
    "GOLD": {
        "symbol": "XAUUSD",
        "max_position_usd": 1500.0,
        "stop_loss_pct": 1.5,
        "tick_size": 0.01,
    },
    "OIL": {
        "symbol": "CL",
        "max_position_usd": 1000.0,
        "stop_loss_pct": 2.0,
        "tick_size": 0.01,
    },
    "SPY": {
        "symbol": "SPY",
        "max_position_usd": 2000.0,
        "stop_loss_pct": 1.0,
        "tick_size": 0.01,
    },
    "DXY": {
        "symbol": "DX",
        "max_position_usd": 1000.0,
        "stop_loss_pct": 0.5,
        "tick_size": 0.01,
    },
}

# ═══════════════════════════════════════════════════════════════
#  Binance Configuration (for live trading)
# ═══════════════════════════════════════════════════════════════

BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "")
BINANCE_API_SECRET = os.getenv("BINANCE_SECRET", "")

# Real money needs BOTH EXECUTOR=binance AND this exact confirmation string. Anything else
# (including EXECUTOR=binance alone) talks to the Binance futures TESTNET (ccxt sandbox mode).
BINANCE_LIVE_PHRASE = "I_UNDERSTAND_THE_RISK"
BINANCE_LIVE_CONFIRM = os.getenv("BINANCE_LIVE_CONFIRM", "").strip()


def binance_is_live() -> bool:
    """True only when the operator explicitly opted in to real-money trading."""
    return EXECUTOR_TYPE == "binance" and BINANCE_LIVE_CONFIRM == BINANCE_LIVE_PHRASE


BINANCE_TESTNET = not binance_is_live()  # sandbox unless live is explicitly confirmed


def trading_mode() -> str:
    """PAPER (simulated), TESTNET (Binance sandbox) or LIVE (real money)."""
    if EXECUTOR_TYPE != "binance":
        return "PAPER"
    return "LIVE" if binance_is_live() else "TESTNET"

# ═══════════════════════════════════════════════════════════════
#  Database
# ═══════════════════════════════════════════════════════════════

_HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("SQUAWK_DB_PATH", "").strip() or os.path.join(_HERE, "trading.db")

# ═══════════════════════════════════════════════════════════════
#  Logging
# ═══════════════════════════════════════════════════════════════

LOG_TRADES_TO_FILE = True
TRADE_LOG_PATH = os.path.join(os.path.dirname(DB_PATH), "trades.log")
