"""Клиент фьючерсного (contract) API MEXC — только чтение позиций.

Подпись запроса (contract API v1):
    signature = HMAC_SHA256(secret, access_key + request_time_ms + param_string)
где param_string — отсортированная query-строка для GET/DELETE
и тело JSON как есть — для POST.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests

LOG = logging.getLogger(__name__)

# В разных версиях документации путь к открытым позициям отличается —
# пробуем по порядку и запоминаем рабочий.
OPEN_POSITION_PATHS = (
    "/api/v1/private/position/open_positions",
    "/api/v1/private/position/list/open_positions",
)

POSITION_TYPE_LONG = 1
POSITION_TYPE_SHORT = 2


class MexcError(RuntimeError):
    """Ошибка обращения к API MEXC."""


@dataclass(frozen=True)
class MexcPosition:
    """Открытая позиция на MEXC (объём — в контрактах)."""

    symbol: str
    position_type: int          # 1 = long, 2 = short
    hold_vol: float             # объём в контрактах
    leverage: float
    open_avg_price: float
    position_id: Optional[int] = None
    open_type: int = 0          # 1 = изолированная, 2 = кросс
    create_time: Optional[int] = None
    update_time: Optional[int] = None

    @property
    def sign(self) -> int:
        return 1 if self.position_type == POSITION_TYPE_LONG else -1

    @property
    def side(self) -> str:
        return "LONG" if self.position_type == POSITION_TYPE_LONG else "SHORT"

    @property
    def key(self) -> tuple:
        """Идентификатор позиции.

        MEXC сохраняет positionId при доливе и выдаёт новый после полного
        закрытия, поэтому по нему отличается «новая позиция» от «долива».
        Если биржа не вернула id, откатываемся на пару символ+сторона.
        """
        return (self.symbol, self.position_type, self.position_id)

    def base_qty(self, contract_size: float) -> float:
        """Объём позиции в базовом активе (знаковый)."""
        return self.hold_vol * contract_size * self.sign

    @classmethod
    def from_api(cls, raw: Dict[str, Any]) -> "MexcPosition":
        return cls(
            symbol=str(raw.get("symbol", "")).upper(),
            position_type=int(raw.get("positionType", 0) or 0),
            hold_vol=float(raw.get("holdVol", 0) or 0),
            leverage=float(raw.get("leverage", 0) or 0),
            open_avg_price=float(raw.get("holdAvgPrice", 0) or 0),
            position_id=raw.get("positionId"),
            open_type=int(raw.get("openType", 0) or 0),
            create_time=raw.get("createTime"),
            update_time=raw.get("updateTime"),
        )


class MexcFuturesClient:
    """Минимальный клиент MEXC contract API."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://contract.mexc.com",
        recv_window: int = 5000,
        timeout: float = 10.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.recv_window = recv_window
        self.timeout = timeout
        self.session = session or requests.Session()
        self._contract_sizes: Dict[str, float] = {}
        self._positions_path: Optional[str] = None

    # ------------------------------------------------------------------ auth
    def _sign(self, timestamp: str, param_string: str) -> str:
        payload = f"{self.api_key}{timestamp}{param_string}"
        return hmac.new(
            self.api_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    @staticmethod
    def _param_string(params: Optional[Dict[str, Any]]) -> str:
        if not params:
            return ""
        clean = {k: v for k, v in params.items() if v is not None}
        return urlencode(sorted(clean.items()))

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = True,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json"}
        param_string = self._param_string(params)

        if signed:
            timestamp = str(int(time.time() * 1000))
            headers.update(
                {
                    "ApiKey": self.api_key,
                    "Request-Time": timestamp,
                    "Recv-Window": str(self.recv_window),
                    "Signature": self._sign(timestamp, param_string),
                }
            )

        try:
            response = self.session.request(
                method,
                url,
                params=params or None,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise MexcError(f"сеть недоступна ({method} {path}): {exc}") from exc

        if response.status_code >= 400:
            raise MexcError(f"HTTP {response.status_code} {method} {path}: {response.text[:300]}")

        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise MexcError(f"некорректный JSON от {path}: {response.text[:300]}") from exc

        if isinstance(body, dict) and not body.get("success", True):
            raise MexcError(f"MEXC вернул ошибку {body.get('code')}: {body.get('message')}")
        if isinstance(body, dict):
            return body.get("data")
        return body

    # ------------------------------------------------------------------ api
    def get_contract_sizes(self, refresh: bool = False) -> Dict[str, float]:
        """{'BTC_USDT': 0.0001, ...} — сколько базового актива в одном контракте."""
        if self._contract_sizes and not refresh:
            return self._contract_sizes

        data = self._request("GET", "/api/v1/contract/detail", signed=False) or []
        sizes: Dict[str, float] = {}
        for item in data:
            symbol = str(item.get("symbol", "")).upper()
            size = item.get("contractSize")
            if symbol and size:
                sizes[symbol] = float(size)
        if not sizes:
            raise MexcError("не удалось получить список контрактов MEXC")
        self._contract_sizes = sizes
        return sizes

    def get_open_positions(self, symbol: Optional[str] = None) -> List[MexcPosition]:
        """Открытые позиции по API-ключу (только чтение)."""
        params = {"symbol": symbol} if symbol else None
        paths = (self._positions_path,) if self._positions_path else OPEN_POSITION_PATHS

        last_error: Optional[Exception] = None
        for path in paths:
            try:
                data = self._request("GET", path, params=params) or []
            except MexcError as exc:
                last_error = exc
                LOG.debug("путь %s не сработал: %s", path, exc)
                continue
            self._positions_path = path
            positions = [MexcPosition.from_api(item) for item in data]
            return [p for p in positions if p.hold_vol > 0 and p.position_type in (1, 2)]

        raise MexcError(f"не удалось получить позиции MEXC: {last_error}")

    def get_account_assets(self) -> Any:
        """Балансы фьючерсного счёта — используется для проверки ключа."""
        return self._request("GET", "/api/v1/private/account/assets")
