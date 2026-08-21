"""Тесты детекта событий по позициям MEXC (без сети)."""

import json
import os
import tempfile
import unittest

from mirror.mexc import MexcPosition
from mirror.watcher import (
    CLOSED,
    INCREASED,
    OPENED,
    REDUCED,
    PositionWatcher,
    diff_snapshots,
    snapshot_by_key,
)

SIZES = {"BTC_USDT": 0.0001, "ETH_USDT": 0.01}


def pos(symbol="BTC_USDT", side=1, vol=100, position_id=1, leverage=20, price=50_000.0):
    return MexcPosition(symbol, side, vol, leverage, price, position_id)


class FakeMexc:
    """Отдаёт заранее подготовленные ответы, считает обращения."""

    def __init__(self, positions=None):
        self.positions = list(positions or [])
        self.calls = 0

    def get_open_positions(self, symbol=None):
        self.calls += 1
        return list(self.positions)

    def get_contract_sizes(self, refresh=False):
        return dict(SIZES)


def diff(before, after, initial=False):
    return diff_snapshots(
        snapshot_by_key(before), snapshot_by_key(after), SIZES, initial=initial
    )


class DiffTest(unittest.TestCase):
    def test_new_position_detected(self):
        (event,) = diff([], [pos(vol=100)])
        self.assertEqual(event.type, OPENED)
        self.assertEqual((event.symbol, event.side), ("BTC_USDT", "LONG"))
        self.assertAlmostEqual(event.base_qty, 0.01)
        self.assertAlmostEqual(event.delta_base_qty, 0.01)
        self.assertFalse(event.initial)

    def test_short_position_is_negative(self):
        (event,) = diff([], [pos(side=2, vol=50)])
        self.assertEqual(event.side, "SHORT")
        self.assertAlmostEqual(event.base_qty, -0.005)

    def test_unchanged_position_is_silent(self):
        self.assertEqual(diff([pos(vol=100)], [pos(vol=100)]), [])

    def test_increase_is_not_a_new_position(self):
        (event,) = diff([pos(vol=100)], [pos(vol=150)])
        self.assertEqual(event.type, INCREASED)
        self.assertAlmostEqual(event.delta_vol, 50)
        self.assertAlmostEqual(event.delta_base_qty, 0.005)

    def test_partial_close(self):
        (event,) = diff([pos(vol=100)], [pos(vol=40)])
        self.assertEqual(event.type, REDUCED)
        self.assertAlmostEqual(event.delta_base_qty, -0.006)

    def test_close(self):
        (event,) = diff([pos(vol=100)], [])
        self.assertEqual(event.type, CLOSED)
        self.assertEqual(event.vol, 0)
        self.assertAlmostEqual(event.delta_base_qty, -0.01)

    def test_reopen_with_new_id_is_a_new_position(self):
        events = diff([pos(vol=100, position_id=1)], [pos(vol=100, position_id=2)])
        self.assertEqual([e.type for e in events], [CLOSED, OPENED])  # сначала закрытие

    def test_flip_long_to_short(self):
        events = diff(
            [pos(side=1, vol=100, position_id=1)], [pos(side=2, vol=100, position_id=2)]
        )
        self.assertEqual({(e.type, e.side) for e in events}, {(OPENED, "SHORT"), (CLOSED, "LONG")})

    def test_several_symbols_at_once(self):
        events = diff(
            [pos("BTC_USDT", vol=100, position_id=1)],
            [pos("BTC_USDT", vol=100, position_id=1), pos("ETH_USDT", vol=5, position_id=2)],
        )
        self.assertEqual([(e.type, e.symbol) for e in events], [(OPENED, "ETH_USDT")])

    def test_initial_flag_marks_cold_start(self):
        (event,) = diff([], [pos()], initial=True)
        self.assertTrue(event.initial)
        self.assertIn("уже открыта", event.describe())

    def test_event_serializes_to_json(self):
        (event,) = diff([], [pos()])
        payload = json.loads(event.to_json())
        self.assertEqual(payload["type"], OPENED)
        self.assertEqual(payload["symbol"], "BTC_USDT")


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state.json")

    def test_cold_start_reports_existing_positions(self):
        watcher = PositionWatcher(FakeMexc([pos()]), state_path=self.state)
        events = watcher.poll()
        self.assertEqual([e.type for e in events], [OPENED])
        self.assertTrue(events[0].initial)

    def test_cold_start_can_stay_quiet(self):
        watcher = PositionWatcher(FakeMexc([pos()]), state_path=self.state, emit_initial=False)
        self.assertEqual(watcher.poll(), [])

    def test_second_poll_without_changes_is_quiet(self):
        client = FakeMexc([pos()])
        watcher = PositionWatcher(client, state_path=self.state)
        watcher.poll()
        self.assertEqual(watcher.poll(), [])

    def test_new_position_between_polls(self):
        client = FakeMexc([pos()])
        watcher = PositionWatcher(client, state_path=self.state)
        watcher.poll()
        client.positions.append(pos("ETH_USDT", vol=5, position_id=2))
        (event,) = watcher.poll()
        self.assertEqual((event.type, event.symbol), (OPENED, "ETH_USDT"))
        self.assertFalse(event.initial)

    def test_state_survives_restart(self):
        client = FakeMexc([pos()])
        PositionWatcher(client, state_path=self.state).poll()

        restarted = PositionWatcher(client, state_path=self.state)
        restarted.load_state()
        self.assertEqual(restarted.poll(), [])

    def test_restart_detects_changes_made_while_offline(self):
        client = FakeMexc([pos(vol=100)])
        PositionWatcher(client, state_path=self.state).poll()

        client.positions = [pos(vol=100), pos("ETH_USDT", vol=5, position_id=2)]
        restarted = PositionWatcher(client, state_path=self.state)
        restarted.load_state()
        (event,) = restarted.poll()
        self.assertEqual((event.type, event.symbol, event.initial), (OPENED, "ETH_USDT", False))

    def test_state_file_written_atomically(self):
        watcher = PositionWatcher(FakeMexc([pos()]), state_path=self.state)
        watcher.poll()
        with open(self.state, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["positions"][0]["symbol"], "BTC_USDT")
        self.assertEqual(os.listdir(self.tmp.name), ["state.json"])

    def test_broken_state_file_does_not_crash(self):
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write("{не json")
        watcher = PositionWatcher(FakeMexc([pos()]), state_path=self.state)
        watcher.load_state()
        self.assertEqual([e.type for e in watcher.poll()], [OPENED])

    def test_disabled_state_writes_nothing(self):
        watcher = PositionWatcher(FakeMexc([pos()]), state_path="")
        watcher.poll()
        self.assertEqual(os.listdir(self.tmp.name), [])


if __name__ == "__main__":
    unittest.main()
