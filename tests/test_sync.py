"""Тесты чистой логики синхронизации (без сети)."""

import unittest

from mirror.binance import SymbolFilters
from mirror.mexc import MexcPosition
from mirror.sync import (
    desired_positions,
    floor_to_step,
    format_quantity,
    plan_orders,
    to_binance_symbol,
)

BTC = SymbolFilters("BTCUSDT", step_size=0.001, min_qty=0.001, min_notional=5.0, quantity_precision=3)
ETH = SymbolFilters("ETHUSDT", step_size=0.01, min_qty=0.01, min_notional=5.0, quantity_precision=2)
FILTERS = {"BTCUSDT": BTC, "ETHUSDT": ETH}
PRICES = {"BTCUSDT": 50_000.0, "ETHUSDT": 3_000.0}


def price_fn(symbol: str) -> float:
    return PRICES[symbol]


def long(symbol: str, vol: float, leverage: float = 10) -> MexcPosition:
    return MexcPosition(symbol, 1, vol, leverage, 0.0)


def short(symbol: str, vol: float, leverage: float = 10) -> MexcPosition:
    return MexcPosition(symbol, 2, vol, leverage, 0.0)


class SymbolTest(unittest.TestCase):
    def test_usdt_symbol_converted(self):
        self.assertEqual(to_binance_symbol("BTC_USDT"), "BTCUSDT")

    def test_non_usdt_rejected(self):
        self.assertIsNone(to_binance_symbol("BTC_USD"))

    def test_manual_map_wins(self):
        self.assertEqual(to_binance_symbol("PEPE_USDT", {"PEPE_USDT": "1000PEPEUSDT"}), "1000PEPEUSDT")


class RoundingTest(unittest.TestCase):
    def test_floor_positive(self):
        self.assertAlmostEqual(floor_to_step(0.123456, 0.001), 0.123)

    def test_floor_keeps_sign(self):
        self.assertAlmostEqual(floor_to_step(-0.1239, 0.001), -0.123)

    def test_zero_step_is_noop(self):
        self.assertEqual(floor_to_step(1.2345, 0), 1.2345)

    def test_format_uses_step_precision(self):
        self.assertEqual(format_quantity(0.1, BTC), "0.100")
        self.assertEqual(format_quantity(1.005, ETH), "1.00")

    def test_format_avoids_scientific_notation(self):
        tiny = SymbolFilters("X", 0.00001, 0.00001, 5.0, 5)
        self.assertEqual(format_quantity(0.00002, tiny), "0.00002")


class DesiredPositionsTest(unittest.TestCase):
    sizes = {"BTC_USDT": 0.0001, "ETH_USDT": 0.01}

    def test_contracts_converted_to_base_asset(self):
        desired = desired_positions([long("BTC_USDT", 100)], self.sizes)
        self.assertAlmostEqual(desired["BTCUSDT"], 0.01)

    def test_short_is_negative(self):
        desired = desired_positions([short("ETH_USDT", 50)], self.sizes)
        self.assertAlmostEqual(desired["ETHUSDT"], -0.5)

    def test_ratio_applied(self):
        desired = desired_positions([long("BTC_USDT", 100)], self.sizes, size_ratio=0.5)
        self.assertAlmostEqual(desired["BTCUSDT"], 0.005)

    def test_whitelist_filters(self):
        desired = desired_positions(
            [long("BTC_USDT", 100), long("ETH_USDT", 100)], self.sizes, symbols={"BTC_USDT"}
        )
        self.assertEqual(list(desired), ["BTCUSDT"])

    def test_unknown_contract_skipped(self):
        self.assertEqual(desired_positions([long("DOGE_USDT", 10)], self.sizes), {})


class PlanOrdersTest(unittest.TestCase):
    def plan(self, desired, current, **kwargs):
        return plan_orders(desired, current, FILTERS, price_fn, **kwargs)

    def test_open_new_long(self):
        (order,) = self.plan({"BTCUSDT": 0.01}, {})
        self.assertEqual((order.side, order.quantity_str), ("BUY", "0.010"))
        self.assertFalse(order.reduce_only)
        self.assertEqual(order.reason, "открытие позиции")

    def test_open_new_short(self):
        (order,) = self.plan({"ETHUSDT": -0.5}, {})
        self.assertEqual((order.side, order.quantity_str), ("SELL", "0.50"))

    def test_increase_position(self):
        (order,) = self.plan({"BTCUSDT": 0.03}, {"BTCUSDT": 0.01})
        self.assertEqual(order.quantity_str, "0.020")
        self.assertFalse(order.reduce_only)

    def test_decrease_position_is_reduce_only(self):
        (order,) = self.plan({"BTCUSDT": 0.01}, {"BTCUSDT": 0.03})
        self.assertEqual((order.side, order.quantity_str), ("SELL", "0.020"))
        self.assertTrue(order.reduce_only)

    def test_close_position(self):
        (order,) = self.plan({}, {"BTCUSDT": 0.02})
        self.assertEqual((order.side, order.quantity_str), ("SELL", "0.020"))
        self.assertTrue(order.reduce_only)
        self.assertEqual(order.reason, "закрытие позиции")

    def test_flip_position_single_order(self):
        (order,) = self.plan({"BTCUSDT": -0.01}, {"BTCUSDT": 0.01})
        self.assertEqual((order.side, order.quantity_str), ("SELL", "0.020"))
        self.assertFalse(order.reduce_only)
        self.assertEqual(order.reason, "переворот позиции")

    def test_in_sync_produces_nothing(self):
        self.assertEqual(self.plan({"BTCUSDT": 0.01}, {"BTCUSDT": 0.01}), [])

    def test_dust_delta_ignored(self):
        self.assertEqual(self.plan({"BTCUSDT": 0.0105}, {"BTCUSDT": 0.01}), [])

    def test_below_min_notional_skipped(self):
        # 0.002 ETH * 3000 = 6 USDT < порога 20 USDT
        self.assertEqual(self.plan({"ETHUSDT": 0.02}, {}, min_order_notional=100.0), [])

    def test_closing_ignores_min_notional(self):
        (order,) = self.plan({}, {"ETHUSDT": 0.01}, min_order_notional=1000.0)
        self.assertTrue(order.reduce_only)

    def test_max_notional_caps_order(self):
        (order,) = self.plan({"BTCUSDT": 0.02}, {}, max_order_notional=500.0)
        self.assertEqual(order.quantity_str, "0.010")  # 500 / 50000
        self.assertAlmostEqual(order.notional, 500.0)

    def test_unknown_position_closed_when_enabled(self):
        (order,) = self.plan({}, {"ETHUSDT": -0.5})
        self.assertEqual(order.side, "BUY")
        self.assertTrue(order.reduce_only)

    def test_unknown_position_kept_when_disabled(self):
        self.assertEqual(self.plan({}, {"ETHUSDT": -0.5}, close_unknown=False), [])

    def test_unknown_position_outside_whitelist_untouched(self):
        plans = self.plan({}, {"ETHUSDT": -0.5}, allowed_binance_symbols={"BTCUSDT"})
        self.assertEqual(plans, [])

    def test_symbol_missing_on_binance_skipped(self):
        self.assertEqual(self.plan({"FOOUSDT": 1.0}, {}), [])


if __name__ == "__main__":
    unittest.main()
