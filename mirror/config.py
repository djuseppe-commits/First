"""Конфигурация бота: читается из переменных окружения (или .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Optional, Set

MEXC_BASE_URL = "https://contract.mexc.com"
BINANCE_BASE_URL = "https://fapi.binance.com"
BINANCE_TESTNET_URL = "https://testnet.binancefuture.com"


class ConfigError(RuntimeError):
    """Некорректная или неполная конфигурация."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    if raw.lower() in {"1", "true", "yes", "y", "on"}:
        return True
    if raw.lower() in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(f"{name}: ожидается true/false, получено {raw!r}")


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:  # pragma: no cover - тривиально
        raise ConfigError(f"{name}: ожидается число, получено {raw!r}") from exc


def _parse_symbols(raw: str) -> Optional[Set[str]]:
    """'BTC_USDT, ETH_USDT' -> {'BTC_USDT', 'ETH_USDT'}; пусто -> None (все символы)."""
    items = {s.strip().upper() for s in raw.split(",") if s.strip()}
    return items or None


def _parse_symbol_map(raw: str) -> Dict[str, str]:
    """'BTC_USDT:BTCUSDT,1000PEPE_USDT:1000PEPEUSDT' -> dict."""
    mapping: Dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            raise ConfigError(f"SYMBOL_MAP: ожидается 'MEXC:BINANCE', получено {chunk!r}")
        src, dst = chunk.split(":", 1)
        mapping[src.strip().upper()] = dst.strip().upper()
    return mapping


@dataclass
class Settings:
    """Все параметры запуска."""

    mexc_api_key: str = ""
    mexc_api_secret: str = ""
    binance_api_key: str = ""
    binance_api_secret: str = ""

    mexc_base_url: str = MEXC_BASE_URL
    binance_base_url: str = BINANCE_BASE_URL
    binance_testnet: bool = False

    # Поведение синхронизации
    poll_interval: float = 3.0
    size_ratio: float = 1.0            # 1.0 = 1:1 по базовому активу
    dry_run: bool = True               # по умолчанию НЕ торгуем, только логируем
    sync_leverage: bool = True
    min_order_notional: float = 5.0    # ниже этой суммы (USDT) дельту игнорируем
    max_order_notional: float = 0.0    # 0 = без ограничения на один ордер
    close_only_unknown: bool = True    # закрывать на Binance то, чего нет в MEXC

    symbols: Optional[Set[str]] = None            # белый список символов MEXC
    symbol_map: Dict[str, str] = field(default_factory=dict)

    state_file: str = "mexc_positions.json"
    recv_window: int = 5000
    http_timeout: float = 10.0
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        testnet = _env_bool("BINANCE_TESTNET", False)
        settings = cls(
            mexc_api_key=_env("MEXC_API_KEY"),
            mexc_api_secret=_env("MEXC_API_SECRET"),
            binance_api_key=_env("BINANCE_API_KEY"),
            binance_api_secret=_env("BINANCE_API_SECRET"),
            mexc_base_url=_env("MEXC_BASE_URL") or MEXC_BASE_URL,
            binance_base_url=(
                _env("BINANCE_BASE_URL")
                or (BINANCE_TESTNET_URL if testnet else BINANCE_BASE_URL)
            ),
            binance_testnet=testnet,
            poll_interval=_env_float("POLL_INTERVAL", 3.0),
            size_ratio=_env_float("SIZE_RATIO", 1.0),
            dry_run=_env_bool("DRY_RUN", True),
            sync_leverage=_env_bool("SYNC_LEVERAGE", True),
            min_order_notional=_env_float("MIN_ORDER_NOTIONAL", 5.0),
            max_order_notional=_env_float("MAX_ORDER_NOTIONAL", 0.0),
            close_only_unknown=_env_bool("CLOSE_UNKNOWN_POSITIONS", True),
            symbols=_parse_symbols(_env("SYMBOLS")),
            symbol_map=_parse_symbol_map(_env("SYMBOL_MAP")),
            state_file=_env("STATE_FILE", "mexc_positions.json") or "mexc_positions.json",
            recv_window=int(_env_float("RECV_WINDOW", 5000)),
            http_timeout=_env_float("HTTP_TIMEOUT", 10.0),
            log_level=_env("LOG_LEVEL", "INFO") or "INFO",
        )
        return settings

    def validate(self, require_binance: bool = True) -> None:
        required = [
            ("MEXC_API_KEY", self.mexc_api_key),
            ("MEXC_API_SECRET", self.mexc_api_secret),
        ]
        if require_binance:
            required += [
                ("BINANCE_API_KEY", self.binance_api_key),
                ("BINANCE_API_SECRET", self.binance_api_secret),
            ]
        missing = [name for name, value in required if not value]
        if missing:
            raise ConfigError("Не заданы переменные окружения: " + ", ".join(missing))
        if self.size_ratio <= 0:
            raise ConfigError("SIZE_RATIO должен быть > 0")
        if self.poll_interval < 0.5:
            raise ConfigError("POLL_INTERVAL должен быть >= 0.5 секунды")


def load_dotenv(path: str = ".env") -> None:
    """Простейший загрузчик .env: не перетирает уже заданные переменные."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)
