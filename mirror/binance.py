"""Клиент Binance USDⓈ-M Futures (fapi): чтение позиций и рыночные ордера."""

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

POSITION_RISK_PATHS = ("/fapi/v2/positionRisk", "/fapi/v3/positionRisk")


class BinanceError(RuntimeError):
    """Ошибка обращения к API Binance."""


@dataclass(frozen=True)
class SymbolFilters:
    """Ограничения инструмента, нужные для расчёта объёма ордера."""

    symbol: str
    step_size: float
    min_qty: float
    min_notional: float
    quantity_precision: int


class BinanceFuturesClient:
    """Минимальный клиент Binance Futures."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://fapi.binance.com",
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
        self._filters: Dict[str, SymbolFilters] = {}
        self._position_risk_path: Optional[str] = None

    # ------------------------------------------------------------------ auth
    def _sign(self, query: str) -> str:
        return hmac.new(
            self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = False,
    ) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {"X-MBX-APIKEY": self.api_key} if self.api_key else {}
        url = f"{self.base_url}{path}"

        if signed:
            params["recvWindow"] = self.recv_window
            params["timestamp"] = int(time.time() * 1000)
            query = urlencode(params)
            url = f"{url}?{query}&signature={self._sign(query)}"
            params = None

        try:
            response = self.session.request(
                method, url, params=params, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise BinanceError(f"сеть недоступна ({method} {path}): {exc}") from exc

        if response.status_code >= 400:
            raise BinanceError(f"HTTP {response.status_code} {method} {path}: {response.text[:300]}")

        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise BinanceError(f"некорректный JSON от {path}: {response.text[:300]}") from exc

    # ------------------------------------------------------------------ api
    def get_symbol_filters(self, refresh: bool = False) -> Dict[str, SymbolFilters]:
        """Кэшируемая карта фильтров по всем бессрочным USDT-контрактам."""
        if self._filters and not refresh:
            return self._filters

        info = self._request("GET", "/fapi/v1/exchangeInfo")
        filters: Dict[str, SymbolFilters] = {}
        for item in info.get("symbols", []):
            if item.get("status") != "TRADING":
                continue
            step_size = min_qty = min_notional = 0.0
            for flt in item.get("filters", []):
                kind = flt.get("filterType")
                if kind == "LOT_SIZE":
                    step_size = float(flt.get("stepSize", 0) or 0)
                    min_qty = float(flt.get("minQty", 0) or 0)
                elif kind == "MIN_NOTIONAL":
                    min_notional = float(flt.get("notional", 0) or 0)
            symbol = item["symbol"].upper()
            filters[symbol] = SymbolFilters(
                symbol=symbol,
                step_size=step_size,
                min_qty=min_qty,
                min_notional=min_notional,
                quantity_precision=int(item.get("quantityPrecision", 8)),
            )
        if not filters:
            raise BinanceError("exchangeInfo не вернул ни одного инструмента")
        self._filters = filters
        return filters

    def get_positions(self) -> Dict[str, float]:
        """{'BTCUSDT': 0.5, 'ETHUSDT': -1.2} — знаковый объём открытых позиций."""
        paths = (
            (self._position_risk_path,) if self._position_risk_path else POSITION_RISK_PATHS
        )
        last_error: Optional[Exception] = None
        for path in paths:
            try:
                data = self._request("GET", path, signed=True)
            except BinanceError as exc:
                last_error = exc
                LOG.debug("путь %s не сработал: %s", path, exc)
                continue
            self._position_risk_path = path
            positions: Dict[str, float] = {}
            for item in data or []:
                amt = float(item.get("positionAmt", 0) or 0)
                if amt:
                    positions[item["symbol"].upper()] = amt
            return positions
        raise BinanceError(f"не удалось получить позиции Binance: {last_error}")

    def get_mark_price(self, symbol: str) -> float:
        data = self._request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})
        return float(data["markPrice"])

    def is_hedge_mode(self) -> bool:
        data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        return bool(data.get("dualSidePosition"))

    def get_leverage(self, symbol: str) -> Optional[int]:
        """Текущее плечо по символу (через v2 positionRisk, где оно есть)."""
        try:
            data = self._request("GET", "/fapi/v2/positionRisk", {"symbol": symbol}, signed=True)
        except BinanceError:
            return None
        for item in data or []:
            if "leverage" in item:
                return int(float(item["leverage"]))
        return None

    def set_leverage(self, symbol: str, leverage: int) -> Any:
        return self._request(
            "POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, signed=True
        )

    def new_market_order(
        self,
        symbol: str,
        side: str,
        quantity: str,
        reduce_only: bool = False,
        client_order_id: Optional[str] = None,
    ) -> Any:
        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": quantity,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        return self._request("POST", "/fapi/v1/order", params, signed=True)

    def ping_account(self) -> Any:
        """Проверка ключа: баланс фьючерсного счёта."""
        return self._request("GET", "/fapi/v2/balance", signed=True)
