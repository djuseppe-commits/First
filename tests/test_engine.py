"""Тесты движка на фейковых клиентах (без обращения к биржам)."""

import unittest

from mirror.binance import SymbolFilters
from mirror.config import Settings
from mirror.engine import MirrorEngine
from mirror.mexc import MexcPosition


class FakeMexc:
    def __init__(self, positions=None):
        self.positions = positions or []

    def get_open_positions(self, symbol=None):
        return list(self.positions)

    def get_contract_sizes(self, refresh=False):
        return {"BTC_USDT": 0.0001, "ETH_USDT": 0.01}

    def get_account_assets(self):
        return []


class FakeBinance:
    def __init__(self, positions=None, hedge=False):
        self.positions = dict(positions or {})
        self.hedge = hedge
        self.orders = []
        self.leverages = {}

    def get_positions(self):
        return dict(self.positions)

    def get_symbol_filters(self, refresh=False):
        return {
            "BTCUSDT": SymbolFilters("BTCUSDT", 0.001, 0.001, 5.0, 3),
            "ETHUSDT": SymbolFilters("ETHUSDT", 0.01, 0.01, 5.0, 2),
        }

    def get_mark_price(self, symbol):
        return {"BTCUSDT": 50_000.0, "ETHUSDT": 3_000.0}[symbol]

    def is_hedge_mode(self):
        return self.hedge

    def set_leverage(self, symbol, leverage):
        self.leverages[symbol] = leverage
        return {"leverage": leverage}

    def new_market_order(self, symbol, side, quantity, reduce_only=False, client_order_id=None):
        self.orders.append((symbol, side, quantity, reduce_only))
        signed = float(quantity) * (1 if side == "BUY" else -1)
        self.positions[symbol] = self.positions.get(symbol, 0.0) + signed
        if abs(self.positions[symbol]) < 1e-12:
            self.positions.pop(symbol)
        return {"orderId": len(self.orders), "avgPrice": "0"}

    def ping_account(self):
        return []


def make_settings(**overrides):
    settings = Settings(
        mexc_api_key="k",
        mexc_api_secret="s",
        binance_api_key="k",
        binance_api_secret="s",
        dry_run=False,
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def engine_with(positions=None, binance_positions=None, **overrides):
    mexc = FakeMexc(positions)
    binance = FakeBinance(binance_positions)
    return MirrorEngine(make_settings(**overrides), mexc=mexc, binance=binance), binance


class EngineTest(unittest.TestCase):
    def test_mirrors_new_long(self):
        engine, binance = engine_with([MexcPosition("BTC_USDT", 1, 100, 20, 50_000)])
        engine.tick()
        self.assertEqual(binance.orders, [("BTCUSDT", "BUY", "0.010", False)])
        self.assertEqual(binance.leverages, {"BTCUSDT": 20})

    def test_second_tick_is_idempotent(self):
        engine, binance = engine_with([MexcPosition("BTC_USDT", 1, 100, 20, 50_000)])
        engine.tick()
        engine.tick()
        self.assertEqual(len(binance.orders), 1)

    def test_closes_when_mexc_position_disappears(self):
        engine, binance = engine_with([MexcPosition("BTC_USDT", 1, 100, 20, 50_000)])
        engine.tick()
        engine.mexc.positions = []
        engine.tick()
        self.assertEqual(binance.orders[-1], ("BTCUSDT", "SELL", "0.010", True))
        self.assertEqual(binance.positions, {})

    def test_flip_long_to_short(self):
        engine, binance = engine_with([MexcPosition("BTC_USDT", 1, 100, 20, 50_000)])
        engine.tick()
        engine.mexc.positions = [MexcPosition("BTC_USDT", 2, 100, 20, 50_000)]
        engine.tick()
        self.assertEqual(binance.orders[-1], ("BTCUSDT", "SELL", "0.020", False))
        self.assertAlmostEqual(binance.positions["BTCUSDT"], -0.01)

    def test_dry_run_sends_nothing(self):
        engine, binance = engine_with(
            [MexcPosition("BTC_USDT", 1, 100, 20, 50_000)], dry_run=True
        )
        plans = engine.tick()
        self.assertEqual(binance.orders, [])
        self.assertEqual(len(plans), 1)

    def test_size_ratio_halves_position(self):
        engine, binance = engine_with(
            [MexcPosition("BTC_USDT", 1, 100, 20, 50_000)], size_ratio=0.5
        )
        engine.tick()
        self.assertEqual(binance.orders[0][2], "0.005")

    def test_leverage_sync_can_be_disabled(self):
        engine, binance = engine_with(
            [MexcPosition("BTC_USDT", 1, 100, 20, 50_000)], sync_leverage=False
        )
        engine.tick()
        self.assertEqual(binance.leverages, {})

    def test_whitelist_ignores_other_symbols(self):
        engine, binance = engine_with(
            [
                MexcPosition("BTC_USDT", 1, 100, 20, 50_000),
                MexcPosition("ETH_USDT", 1, 100, 10, 3_000),
            ],
            symbols={"BTC_USDT"},
        )
        engine.tick()
        self.assertEqual([order[0] for order in binance.orders], ["BTCUSDT"])

    def test_manual_position_on_binance_left_alone_when_disabled(self):
        engine, binance = engine_with([], {"ETHUSDT": 1.0}, close_only_unknown=False)
        engine.tick()
        self.assertEqual(binance.orders, [])

    def test_hedge_mode_blocks_start(self):
        engine = MirrorEngine(make_settings(), mexc=FakeMexc(), binance=FakeBinance(hedge=True))
        with self.assertRaises(RuntimeError):
            engine.preflight()

    def test_status_reports_both_sides(self):
        engine, _ = engine_with(
            [MexcPosition("BTC_USDT", 1, 100, 20, 50_000)], {"BTCUSDT": 0.004}
        )
        report = engine.status()
        self.assertIn("BTC_USDT", report)
        self.assertIn("BTCUSDT", report)
        self.assertIn("+0.006", report)


if __name__ == "__main__":
    unittest.main()
