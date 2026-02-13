"""
config.py - Centralized configuration for the arbitrage bot.

Reads all variables from the .env file and exposes them as
typed constants for the rest of the system.
"""

import os
import logging
from pathlib import Path
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Load .env from the project root
# ---------------------------------------------------------------------------
_ENV_PATH = Path(__file__).resolve().parent / ".env"
load_dotenv(_ENV_PATH)


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _env_bool(key: str, default: bool = False) -> bool:
    return _env(key, str(default)).lower() in ("true", "1", "yes")


def _env_float(key: str, default: float = 0.0) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


def _env_int(key: str, default: int = 0) -> int:
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# API Keys
# ---------------------------------------------------------------------------
BINANCE_API_KEY: str = _env("BINANCE_API_KEY")
BINANCE_API_SECRET: str = _env("BINANCE_API_SECRET")

if not BINANCE_API_KEY or not BINANCE_API_SECRET:
    raise EnvironmentError(
        "BINANCE_API_KEY and BINANCE_API_SECRET must be defined in .env"
    )

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
USE_TESTNET: bool = _env_bool("USE_TESTNET", default=True)

# ---------------------------------------------------------------------------
# Bot Parameters
# ---------------------------------------------------------------------------
BASE_CURRENCY: str = _env("BASE_CURRENCY", "USDT")
TRADE_AMOUNT: float = _env_float("TRADE_AMOUNT_USDT", 100.0)
MIN_PROFIT_PCT: float = _env_float("MIN_PROFIT_PERCENTAGE", 0.2) / 100  # decimal
USE_BNB_FEE: bool = _env_bool("USE_BNB_FEE", False)
FEE_PCT: float = _env_float("FEE_PERCENTAGE", 0.1) / 100  # decimal (0.001)
MAX_SLIPPAGE_PCT: float = _env_float("MAX_SLIPPAGE_PERCENTAGE", 0.5) / 100
MAX_TRIANGLES: int = _env_int("MAX_TRIANGLES", 50)
EXECUTION_COOLDOWN: float = _env_float("EXECUTION_COOLDOWN_SECONDS", 2.0)

# ---------------------------------------------------------------------------
# Order Book
# ---------------------------------------------------------------------------
ORDERBOOK_DEPTH: int = _env_int("ORDERBOOK_DEPTH", 5)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_LEVEL: str = _env("LOG_LEVEL", "INFO").upper()
LOG_DIR: Path = Path(__file__).resolve().parent / _env("LOG_DIR", "logs")
LOG_DIR.mkdir(exist_ok=True)


def setup_logging() -> logging.Logger:
    """Configure the root logger with console and file output."""
    logger = logging.getLogger("arbitrage_bot")
    logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)-8s %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    # File handler
    fh = logging.FileHandler(LOG_DIR / "arbitrage.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # Separate file for executed trades
    th = logging.FileHandler(LOG_DIR / "trades.log", encoding="utf-8")
    th.setLevel(logging.INFO)
    th.setFormatter(fmt)
    trade_logger = logging.getLogger("arbitrage_bot.trades")
    trade_logger.addHandler(th)

    return logger
