"""Движок зеркалирования: опрос MEXC -> выравнивание позиций на Binance."""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Set

from .binance import BinanceError, BinanceFuturesClient
from .config import Settings
from .mexc import MexcError, MexcFuturesClient, MexcPosition
from .sync import OrderPlan, desired_positions, plan_orders, to_binance_symbol

LOG = logging.getLogger("mirror")


class MirrorEngine:
    """Держит позиции на Binance равными позициям на MEXC."""

    def __init__(
        self,
        settings: Settings,
        mexc: Optional[MexcFuturesClient] = None,
        binance: Optional[BinanceFuturesClient] = None,
    ) -> None:
        self.settings = settings
        self.mexc = mexc or MexcFuturesClient(
            settings.mexc_api_key,
            settings.mexc_api_secret,
            base_url=settings.mexc_base_url,
            recv_window=settings.recv_window,
            timeout=settings.http_timeout,
        )
        self.binance = binance or BinanceFuturesClient(
            settings.binance_api_key,
            settings.binance_api_secret,
            base_url=settings.binance_base_url,
            recv_window=settings.recv_window,
            timeout=settings.http_timeout,
        )
        self._leverage_applied: Dict[str, int] = {}
        self._last_state: Dict[str, float] = {}

    # ------------------------------------------------------------- служебное
    def preflight(self) -> None:
        """Проверяет ключи и режим счёта до первой торговой операции."""
        self.settings.validate()

        self.mexc.get_account_assets()
        LOG.info("MEXC: ключ валиден, доступ к фьючерсному счёту есть")

        self.binance.ping_account()
        LOG.info(
            "Binance: ключ валиден (%s)",
            "TESTNET" if self.settings.binance_testnet else "PROD",
        )

        if self.binance.is_hedge_mode():
            raise RuntimeError(
                "На Binance включён hedge-режим (Dual Side). Бот работает только "
                "в одностороннем режиме: отключите Hedge Mode в настройках фьючерсов."
            )

        filters = self.binance.get_symbol_filters()
        sizes = self.mexc.get_contract_sizes()
        LOG.info("Загружено %d контрактов MEXC и %d инструментов Binance", len(sizes), len(filters))

        if self.settings.dry_run:
            LOG.warning("DRY_RUN=true — ордера НЕ отправляются, только лог планов")

    def _allowed_binance_symbols(self) -> Optional[Set[str]]:
        if not self.settings.symbols:
            return None
        mapped = {
            to_binance_symbol(symbol, self.settings.symbol_map)
            for symbol in self.settings.symbols
        }
        return {s for s in mapped if s}

    def _sync_leverage(self, plans: List[OrderPlan], leverages: Dict[str, int]) -> None:
        for plan in plans:
            if plan.reduce_only:
                continue
            leverage = leverages.get(plan.symbol)
            if not leverage or self._leverage_applied.get(plan.symbol) == leverage:
                continue
            if self.settings.dry_run:
                LOG.info("[dry-run] выставил бы плечо %sx для %s", leverage, plan.symbol)
                self._leverage_applied[plan.symbol] = leverage
                continue
            try:
                self.binance.set_leverage(plan.symbol, leverage)
                self._leverage_applied[plan.symbol] = leverage
                LOG.info("Плечо %s: %sx", plan.symbol, leverage)
            except BinanceError as exc:
                LOG.warning("Не удалось выставить плечо для %s: %s", plan.symbol, exc)

    # ------------------------------------------------------------------ тик
    def build_plans(self) -> tuple[List[OrderPlan], Dict[str, float], Dict[str, int]]:
        """Собирает состояние обеих бирж и считает необходимые ордера."""
        positions: List[MexcPosition] = self.mexc.get_open_positions()
        contract_sizes = self.mexc.get_contract_sizes()
        desired = desired_positions(
            positions,
            contract_sizes,
            size_ratio=self.settings.size_ratio,
            symbols=self.settings.symbols,
            symbol_map=self.settings.symbol_map,
        )
        current = self.binance.get_positions()
        filters = self.binance.get_symbol_filters()

        leverages: Dict[str, int] = {}
        for position in positions:
            symbol = to_binance_symbol(position.symbol, self.settings.symbol_map)
            if symbol and position.leverage:
                leverages[symbol] = int(position.leverage)

        price_cache: Dict[str, float] = {}

        def price_fn(symbol: str) -> float:
            if symbol not in price_cache:
                price_cache[symbol] = self.binance.get_mark_price(symbol)
            return price_cache[symbol]

        plans = plan_orders(
            desired,
            current,
            filters,
            price_fn,
            min_order_notional=self.settings.min_order_notional,
            max_order_notional=self.settings.max_order_notional,
            close_unknown=self.settings.close_only_unknown,
            allowed_binance_symbols=self._allowed_binance_symbols(),
        )
        return plans, desired, leverages

    def tick(self) -> List[OrderPlan]:
        """Один цикл сверки. Возвращает отправленные (или запланированные) ордера."""
        plans, desired, leverages = self.build_plans()

        if desired != self._last_state:
            LOG.info(
                "Целевые позиции MEXC: %s",
                ", ".join(f"{s}={q:g}" for s, q in sorted(desired.items())) or "нет открытых",
            )
            self._last_state = dict(desired)

        if not plans:
            return []

        if self.settings.sync_leverage:
            self._sync_leverage(plans, leverages)

        executed: List[OrderPlan] = []
        for plan in plans:
            if self.settings.dry_run:
                LOG.info("[dry-run] %s", plan.describe())
                executed.append(plan)
                continue
            try:
                response = self.binance.new_market_order(
                    plan.symbol,
                    plan.side,
                    plan.quantity_str,
                    reduce_only=plan.reduce_only,
                )
                LOG.info(
                    "Исполнено: %s | orderId=%s avgPrice=%s",
                    plan.describe(),
                    response.get("orderId"),
                    response.get("avgPrice"),
                )
                executed.append(plan)
            except BinanceError as exc:
                LOG.error("Ордер отклонён (%s): %s", plan.describe(), exc)
        return executed

    # ------------------------------------------------------------------ цикл
    def run(self) -> None:
        """Бесконечный цикл опроса до Ctrl+C."""
        self.preflight()
        LOG.info("Старт синхронизации, интервал %.1f с", self.settings.poll_interval)
        backoff = self.settings.poll_interval
        while True:
            try:
                self.tick()
                backoff = self.settings.poll_interval
            except (MexcError, BinanceError) as exc:
                LOG.error("Ошибка тика: %s", exc)
                backoff = min(backoff * 2, 60.0)
            except KeyboardInterrupt:
                LOG.info("Остановлено пользователем")
                return
            time.sleep(backoff)

    # ----------------------------------------------------------------- отчёт
    def status(self) -> str:
        """Текстовый снимок состояния обеих бирж."""
        positions = self.mexc.get_open_positions()
        contract_sizes = self.mexc.get_contract_sizes()
        desired = desired_positions(
            positions,
            contract_sizes,
            size_ratio=self.settings.size_ratio,
            symbols=self.settings.symbols,
            symbol_map=self.settings.symbol_map,
        )
        current = self.binance.get_positions()

        lines = ["MEXC (позиции в базовом активе):"]
        if positions:
            for position in positions:
                size = contract_sizes.get(position.symbol, 0.0)
                side = "LONG" if position.sign > 0 else "SHORT"
                lines.append(
                    f"  {position.symbol:<16} {side:<5} vol={position.hold_vol:g} "
                    f"({position.hold_vol * size:g} базового) плечо={position.leverage:g} "
                    f"вход={position.open_avg_price:g}"
                )
        else:
            lines.append("  нет открытых позиций")

        lines.append("Binance (факт):")
        if current:
            for symbol, amount in sorted(current.items()):
                lines.append(f"  {symbol:<16} {amount:g}")
        else:
            lines.append("  нет открытых позиций")

        lines.append("Целевое состояние Binance:")
        if desired:
            for symbol, amount in sorted(desired.items()):
                diff = amount - current.get(symbol, 0.0)
                lines.append(f"  {symbol:<16} {amount:g} (расхождение {diff:+g})")
        else:
            lines.append("  нет целей")
        return "\n".join(lines)
