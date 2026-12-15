"""Short side: signals, protective stop, trailing direction and exits.

The engine was long-only end to end — every closing order hardcoded `SELL`,
every stop placed below entry, every P&L sign long. Adding `enter_short` to the
strategy without inverting all of that would have opened real shorts and then
"protected" them by selling more of the same asset.
"""
import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import (
    BotWorker,
    LONG,
    SHORT,
    _close_side,
    _direction_from_position_amt,
    _entry_side,
)
from strategies.ATR_CHANNEL_2H import ATR_CHANNEL_2H

PAIR = "TRX/USDT:USDT"


class _Exchange:
    def __init__(self, position_amt=-70.0, entry=0.27, last=0.27, open_orders=None):
        self.position_amt = position_amt
        self.entry = entry
        self.last = last
        self.orders = []
        self.stops = []
        self.open_orders = open_orders or []

    def fetch_positions(self, symbol=None):
        if self.position_amt == 0:
            return []
        return [{
            "positionAmt": str(self.position_amt),
            "entryPrice": str(self.entry),
            "unRealizedProfit": "-0.5",
        }]

    def fetch_ticker(self, symbol):
        return {"last": self.last, "changePercent": 0.0}

    def fetch_open_orders(self, symbol=None):
        return self.open_orders

    def create_order(self, **kwargs):
        self.orders.append(kwargs)
        return {"id": 11, "status": "NEW"}

    def create_conditional_stop_order(self, **kwargs):
        self.stops.append(kwargs)
        return {"algoId": 22, "status": "NEW"}

    def cancel_conditional_stop_order(self, *a, **k):
        return {"status": "CANCELLED"}


def _worker(ex, **trading):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "allow_shorts": True,
            "min_stop_pct": 2.0,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            "trail_breakeven_buffer_pct": 0.1,
            **trading,
        },
        "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        "internals": {"process_throttle_secs": 1},
    }
    return BotWorker(cfg, ex, ATR_CHANNEL_2H(), None, rpc_manager=None)


def _short_state(entry=100.0, best=None, stop_price=None, stop_id=None, **extra):
    state = {
        "entry_price": entry,
        "highest_price": best if best is not None else entry,
        "direction": SHORT,
        "stop_order_id": stop_id,
        "stop_client_id": "tsX" if stop_id else None,
        "stop_price": stop_price,
        "active": bool(stop_id),
        "initial_stop_pct": 2.0,
        "exchange_stop_assumed": False,
        "entered_here": True,
    }
    state.update(extra)
    return state


class TestSideHelpers(unittest.TestCase):
    def test_entry_and_close_sides_are_mirrored(self):
        self.assertEqual(_entry_side(LONG), "BUY")
        self.assertEqual(_close_side(LONG), "SELL")
        self.assertEqual(_entry_side(SHORT), "SELL")
        self.assertEqual(_close_side(SHORT), "BUY")

    def test_sign_maps_to_direction(self):
        self.assertEqual(_direction_from_position_amt(5.0), LONG)
        self.assertEqual(_direction_from_position_amt(-5.0), SHORT)
        self.assertIsNone(_direction_from_position_amt(0.0))


class TestStrategyEmitsShorts(unittest.TestCase):
    def _frame(self, final_close):
        n = 80
        close = [100.0 + (0.5 if i % 2 else -0.5) for i in range(n)]
        high = [c + 0.6 for c in close]
        low = [c - 0.6 for c in close]
        close.append(final_close)
        high.append(max(final_close, 100.0) + 1.0)
        low.append(min(final_close, 100.0) - 1.0)
        return pd.DataFrame(
            {"open": close, "high": high, "low": low, "close": close, "volume": 1000.0}
        )

    def test_down_breakout_signals_short(self):
        s = ATR_CHANNEL_2H()
        df = s.populate_entry_trend(
            s.populate_indicators(self._frame(85.0), {"pair": PAIR}), {"pair": PAIR}
        )
        self.assertEqual(int(df["enter_short"].iloc[-1]), 1)
        self.assertEqual(int(df["enter_long"].iloc[-1]), 0)
        self.assertEqual(df["enter_tag"].iloc[-1], "atr_channel_breakout_down")

    def test_up_breakout_signals_long_only(self):
        s = ATR_CHANNEL_2H()
        df = s.populate_entry_trend(
            s.populate_indicators(self._frame(115.0), {"pair": PAIR}), {"pair": PAIR}
        )
        self.assertEqual(int(df["enter_long"].iloc[-1]), 1)
        self.assertEqual(int(df["enter_short"].iloc[-1]), 0)

    def test_up_breakout_exits_a_short(self):
        s = ATR_CHANNEL_2H()
        df = s.populate_exit_trend(
            s.populate_indicators(self._frame(115.0), {"pair": PAIR}), {"pair": PAIR}
        )
        self.assertEqual(int(df["exit_short"].iloc[-1]), 1)
        self.assertEqual(int(df["exit_long"].iloc[-1]), 0)

    def test_down_breakout_exits_a_long(self):
        s = ATR_CHANNEL_2H()
        df = s.populate_exit_trend(
            s.populate_indicators(self._frame(85.0), {"pair": PAIR}), {"pair": PAIR}
        )
        self.assertEqual(int(df["exit_long"].iloc[-1]), 1)
        self.assertEqual(int(df["exit_short"].iloc[-1]), 0)

    def test_flat_market_emits_nothing(self):
        s = ATR_CHANNEL_2H()
        flat = [100.0 + (0.5 if i % 2 else -0.5) for i in range(80)]
        df = pd.DataFrame(
            {"open": flat, "high": [c + 0.6 for c in flat],
             "low": [c - 0.6 for c in flat], "close": flat, "volume": 1000.0}
        )
        df = s.populate_entry_trend(s.populate_indicators(df, {"pair": PAIR}), {"pair": PAIR})
        self.assertEqual(int(df["enter_short"].sum()), 0)
        self.assertEqual(int(df["enter_long"].sum()), 0)


class TestShortProtectiveStop(unittest.TestCase):
    def test_stop_is_placed_above_entry_with_a_buy(self):
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        w._trail_state[PAIR] = _short_state(entry=100.0, stop_id=None)
        w._update_trailing_stop(PAIR, 100.0)
        self.assertTrue(ex.stops, "a short must be protected from its first tick")
        stop = ex.stops[-1]
        self.assertEqual(stop["side"], "BUY", "a SELL stop would ADD to the short")
        self.assertAlmostEqual(float(stop["stop_price"]), 102.0, places=6)

    def test_sell_side_for_a_long_unchanged(self):
        ex = _Exchange(position_amt=70.0, entry=100.0)
        w = _worker(ex)
        w._trail_state[PAIR] = _short_state(entry=100.0, stop_id=None)
        w._trail_state[PAIR]["direction"] = LONG
        w._update_trailing_stop(PAIR, 100.0)
        self.assertEqual(ex.stops[-1]["side"], "SELL")
        self.assertAlmostEqual(float(ex.stops[-1]["stop_price"]), 98.0, places=6)


class TestShortTrailing(unittest.TestCase):
    def test_gain_counts_a_falling_price(self):
        """Price down 5% on a short is a +5% move; the stop must trail DOWN."""
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        w._trail_state[PAIR] = _short_state(entry=100.0, stop_price=102.0, stop_id=1)
        w._update_trailing_stop(PAIR, 95.0)
        self.assertTrue(ex.stops, "a falling price should tighten a short's stop")
        self.assertLess(float(ex.stops[-1]["stop_price"]), 102.0)

    def test_breakeven_cap_stops_above_entry_from_locking_a_loss(self):
        """+1.02% on a short: naive trail (low*1.015) is ABOVE entry."""
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        low = 100.0 * 0.9898
        w._trail_state[PAIR] = _short_state(entry=100.0, stop_price=102.0, stop_id=1)
        w._update_trailing_stop(PAIR, low)
        self.assertTrue(ex.stops)
        placed = float(ex.stops[-1]["stop_price"])
        naive = low * 1.015
        self.assertGreater(naive, 100.0, "precondition: naive trail sits above entry")
        self.assertLessEqual(
            placed, 100.0 * (1 - 0.1 / 100) + 1e-9,
            f"stop {placed} sits above entry: it would lock in a loss on a short",
        )

    def test_short_trail_never_moves_up(self):
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        w._trail_state[PAIR] = _short_state(entry=100.0, best=90.0, stop_price=91.35, stop_id=1)
        w._update_trailing_stop(PAIR, 95.0)  # bounce, no new low
        self.assertFalse(ex.stops, "a bounce must not loosen a short's stop")

    def test_long_direction_is_not_flipped_by_a_bounce(self):
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        w._trail_state[PAIR] = _short_state(entry=100.0, stop_price=98.5, stop_id=1)
        w._update_trailing_stop(PAIR, 99.0)  # adverse move for a short
        self.assertFalse(ex.stops, "moving against a short must not place a tighter stop")


class TestShortTakeProfit(unittest.TestCase):
    def test_exit_buys_back_reduce_only(self):
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        self.assertTrue(w._take_profit_exit(PAIR, 70.0, "4R", direction=SHORT))
        order = ex.orders[-1]
        self.assertEqual(order["side"], "BUY")
        self.assertTrue(order["reduce_only"], "closing a short must be reduce-only")

    def test_target_uses_recorded_r_for_a_short(self):
        w = _worker(_Exchange())
        w._trail_state[PAIR] = _short_state(initial_stop_pct=2.0)
        self.assertAlmostEqual(w._tp_target_pct(PAIR), w.tp_r * 2.0, places=6)


class TestShortRiskExit(unittest.TestCase):
    def test_emergency_exit_buys(self):
        ex = _Exchange(position_amt=-70.0, entry=100.0)
        w = _worker(ex)
        self.assertTrue(
            w._emergency_reduce_only_exit(PAIR, 70.0, "5% stop", direction=SHORT)
        )
        order = ex.orders[-1]
        self.assertEqual(order["side"], "BUY")
        self.assertTrue(order["reduce_only"])


class TestEntryGuards(unittest.TestCase):
    def test_open_short_blocks_a_second_entry(self):
        ex = _Exchange(position_amt=-70.0)
        w = _worker(ex)
        self.assertTrue(w._pair_has_open_position(PAIR))

    def test_flat_pair_allows_entry(self):
        ex = _Exchange(position_amt=0.0)
        w = _worker(ex)
        self.assertFalse(w._pair_has_open_position(PAIR))

    def test_unreadable_book_fails_closed(self):
        class _Broken(_Exchange):
            def fetch_positions(self, symbol=None):
                raise RuntimeError("network down")

        w = _worker(_Broken())
        self.assertTrue(w._pair_has_open_position(PAIR))

    def test_resting_short_limit_counts_as_duplicate(self):
        ex = _Exchange(open_orders=[{"clientOrderId": "sTRX123"}])
        w = _worker(ex)
        self.assertTrue(w._has_resting_entry_order(PAIR))

    def test_shorts_can_be_disabled(self):
        w = _worker(_Exchange(), allow_shorts=False)
        self.assertFalse(w.allow_shorts)


if __name__ == "__main__":
    unittest.main()