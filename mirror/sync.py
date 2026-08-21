"""Чистая логика синхронизации: MEXC-позиции -> список ордеров для Binance.

Подход — реконсиляция (сверка состояний), а не повтор сделок:
на каждом тике считаем целевую позицию из MEXC, сравниваем с фактической
на Binance и добиваем разницу рыночным ордером. Пропущенный тик,
рестарт бота или частичное исполнение самовосстанавливаются на следующем тике.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Callable, Dict, Iterable, List, Optional, Set

from .binance import SymbolFilters
from .mexc import MexcPosition

FLOAT_NOISE_EPS = Decimal("1E-9")


@dataclass(frozen=True)
class OrderPlan:
    """Один рыночный ордер, выравнивающий позицию на Binance."""

    symbol: str
    side: str                # BUY / SELL
    quantity: float
    quantity_str: str
    reduce_only: bool
    target: float            # целевая знаковая позиция
    current: float           # текущая знаковая позиция
    notional: float
    reason: str

    def describe(self) -> str:
        flag = " reduceOnly" if self.reduce_only else ""
        return (
            f"{self.symbol} {self.side} {self.quantity_str}{flag} "
            f"(~{self.notional:.2f} USDT, {self.current:g} -> {self.target:g}, {self.reason})"
        )


def to_binance_symbol(mexc_symbol: str, symbol_map: Optional[Dict[str, str]] = None) -> Optional[str]:
    """'BTC_USDT' -> 'BTCUSDT'. Не-USDT контракты не поддерживаются -> None."""
    symbol = mexc_symbol.upper()
    if symbol_map and symbol in symbol_map:
        return symbol_map[symbol]
    if not symbol.endswith("_USDT"):
        return None
    return symbol.replace("_", "")


def floor_to_step(quantity: float, step: float) -> float:
    """Округление объёма вниз до шага лота (по модулю, знак сохраняется)."""
    if step <= 0:
        return quantity
    sign = -1 if quantity < 0 else 1
    dec_step = Decimal(str(step))
    steps = Decimal(str(abs(quantity))) / dec_step
    # Гасим шум float (0.03 - 0.01 = 0.019999...), иначе теряем целый шаг лота.
    steps = steps.quantize(FLOAT_NOISE_EPS, rounding=ROUND_HALF_UP)
    value = steps.to_integral_value(rounding=ROUND_DOWN) * dec_step
    return sign * float(value)


def format_quantity(quantity: float, filters: SymbolFilters) -> str:
    """Строковое представление объёма без экспоненты и лишних нулей."""
    step = Decimal(str(filters.step_size)) if filters.step_size > 0 else Decimal("1")
    exponent = -step.as_tuple().exponent
    precision = max(0, min(int(exponent), filters.quantity_precision))
    return f"{abs(quantity):.{precision}f}"


def desired_positions(
    positions: Iterable[MexcPosition],
    contract_sizes: Dict[str, float],
    size_ratio: float = 1.0,
    symbols: Optional[Set[str]] = None,
    symbol_map: Optional[Dict[str, str]] = None,
) -> Dict[str, float]:
    """Целевые знаковые позиции на Binance в базовом активе.

    Объём MEXC хранится в контрактах, поэтому умножаем на contractSize.
    """
    desired: Dict[str, float] = {}
    for position in positions:
        if symbols and position.symbol not in symbols:
            continue
        binance_symbol = to_binance_symbol(position.symbol, symbol_map)
        if not binance_symbol:
            continue
        contract_size = contract_sizes.get(position.symbol)
        if not contract_size:
            continue
        qty = position.hold_vol * contract_size * size_ratio * position.sign
        desired[binance_symbol] = desired.get(binance_symbol, 0.0) + qty
    return desired


def managed_symbols(
    desired: Dict[str, float],
    current: Dict[str, float],
    close_unknown: bool,
    allowed: Optional[Set[str]] = None,
) -> List[str]:
    """Символы, которые бот имеет право трогать на этом тике."""
    result: Set[str] = set(desired)
    if close_unknown:
        result |= {s for s in current if allowed is None or s in allowed}
    return sorted(result)


def plan_orders(
    desired: Dict[str, float],
    current: Dict[str, float],
    filters: Dict[str, SymbolFilters],
    price_fn: Callable[[str], float],
    min_order_notional: float = 5.0,
    max_order_notional: float = 0.0,
    close_unknown: bool = True,
    allowed_binance_symbols: Optional[Set[str]] = None,
) -> List[OrderPlan]:
    """Считает ордера, приводящие Binance к целевому состоянию."""
    plans: List[OrderPlan] = []

    for symbol in managed_symbols(desired, current, close_unknown, allowed_binance_symbols):
        symbol_filters = filters.get(symbol)
        if symbol_filters is None:
            continue

        target = desired.get(symbol, 0.0)
        actual = current.get(symbol, 0.0)
        delta = target - actual
        if abs(delta) < max(symbol_filters.step_size, 1e-12):
            continue

        closing = target == 0.0 and actual != 0.0
        reducing = actual != 0.0 and (
            closing or (target * actual > 0 and abs(target) < abs(actual))
        )

        quantity = abs(floor_to_step(delta, symbol_filters.step_size))
        if quantity <= 0:
            continue

        price = price_fn(symbol)
        if max_order_notional > 0 and quantity * price > max_order_notional:
            capped = floor_to_step(max_order_notional / price, symbol_filters.step_size)
            if capped <= 0:
                continue
            quantity = abs(capped)

        notional = quantity * price
        threshold = max(min_order_notional, symbol_filters.min_notional)
        # Ордера на закрытие (reduceOnly) не обязаны проходить MIN_NOTIONAL.
        if not closing:
            if quantity < symbol_filters.min_qty or notional < threshold:
                continue

        if closing:
            reason = "закрытие позиции"
        elif actual == 0.0:
            reason = "открытие позиции"
        elif target * actual < 0:
            reason = "переворот позиции"
        elif abs(target) > abs(actual):
            reason = "наращивание позиции"
        else:
            reason = "сокращение позиции"

        plans.append(
            OrderPlan(
                symbol=symbol,
                side="BUY" if delta > 0 else "SELL",
                quantity=quantity,
                quantity_str=format_quantity(quantity, symbol_filters),
                reduce_only=reducing,
                target=target,
                current=actual,
                notional=notional,
                reason=reason,
            )
        )

    return plans
