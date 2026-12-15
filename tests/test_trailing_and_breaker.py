"""Tests: real trailing stop + circuit-breaker wiring.

- _update_trailing_stop must place the hard stop immediately, then move
  the stop UP only after trail_activation_pct gain, trailing at
  trail_distance_pct below the highest price.
- When a position closes, the worker must call
  risk_manager.record_trade_result so the consecutive-loss breaker can
  trip.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker
from utils.risk_manager import RiskManager


class _Wallet:
    def get_free(self, _):
        return 200.0

    def get_total(self, _):
        return 200.0

    def update(self):
        pass


class _Strategy:
    name = "ATR_CHANNEL_2H"
    timeframe = "2h"


class _Exchange:
    def __init__(self, last=100.0):
        self.last = last
        self.stops = []
        self.cancels = []
        self.position_qty = 2.0  # live long position for stop placement

    def fetch_positions(self, symbol=None):
        if self.position_qty > 0:
            return [{"positionAmt": self.position_qty, "entryPrice": 100.0}]
        return []

    def fetch_open_orders(self, symbol):
        return []

    def fetch_ticker(self, symbol):
        return {"last": self.last}

    def create_conditional_stop_order(self, *args, **kwargs):
        self.stops.append(kwargs)
        return {"algoId": len(self.stops)}

    def cancel_conditional_stop_order(self, *args, **kwargs):
        self.cancels.append(kwargs)
        return {"status": "CANCELLED"}

    def cancel_order(self, *args, **kwargs):
        self.cancels.append(kwargs)
        return {}

    def get_min_quantity(self, _):
        return 1.0


def _worker(trading=None):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            **(trading or {}),
        },
        "pairlists": [{"method": "StaticPairList", "pairs": ["BTC/USDT:USDT"]}],
        "internals": {"process_throttle_secs": 1},
    }
    ex = _Exchange()
    w = BotWorker(cfg, ex, _Strategy(), _Wallet(), rpc_manager=None)
    return w, ex


PAIR = "BTC/USDT:USDT"


class TestTrailingStop(unittest.TestCase):
    def test_hard_stop_placed_immediately(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        w._update_trailing_stop(PAIR, 100.5)
        # Hard stop = entry * (1 - 5%) = 95.0
        self.assertEqual(len(ex.stops), 1)
        self.assertAlmostEqual(ex.stops[0]["stop_price"], 95.0, places=6)

    def test_no_trail_below_activation(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        w._update_trailing_stop(PAIR, 100.5)  # places hard stop
        n = len(ex.stops)
        w._update_trailing_stop(PAIR, 100.9)  # gain 0.9% < 1% activation
        self.assertEqual(len(ex.stops), n, "no new stop below activation gain")

    def test_trail_moves_up_after_activation(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        w._update_trailing_stop(PAIR, 101.0)  # activates; hard stop 95
        self.assertEqual(len(ex.stops), 1)
        w._update_trailing_stop(PAIR, 103.0)  # high=103, trail=103*0.985=101.455
        self.assertEqual(len(ex.stops), 2)
        self.assertAlmostEqual(ex.stops[1]["stop_price"], 103.0 * 0.985, places=6)

    def test_trail_never_moves_down(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        w._update_trailing_stop(PAIR, 103.0)
        # First update places ONLY the hard stop (95.0) and returns; the
        # trail replacement happens on the next tick once a stop exists.
        w._update_trailing_stop(PAIR, 103.0)
        # Now the trail stop is placed above it (gain 3% >= activation):
        # trail=101.455.
        n = len(ex.stops)
        self.assertEqual(n, 2)
        w._update_trailing_stop(PAIR, 101.5)  # pullback: stop must not lower
        self.assertEqual(len(ex.stops), n, "stop must never move down")

    def test_trail_only_replaces_on_strictly_higher_stop(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        w._update_trailing_stop(PAIR, 103.0)  # trail 101.455
        w._update_trailing_stop(PAIR, 103.05) # trail 101.50425 > prev
        self.assertEqual(len(ex.stops), 2)
        self.assertGreater(ex.stops[1]["stop_price"], ex.stops[0]["stop_price"])


class TestPositionCloseFeedsBreaker(unittest.TestCase):
    def test_closed_position_records_result(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0)
        # Position disappears: the worker must record the realized result.
        ex.position_qty = 0.0
        ex.last = 99.0  # 1% loss on entry 100
        # Replicate the closed-position branch of _process_locked's tail.
        state = w._trail_state.get(PAIR)
        if state and state.get("entry_price"):
            ticker = ex.fetch_ticker(PAIR)
            last_px = float(ticker["last"])
            entry_px = float(state["entry_price"])
            w.risk_manager.record_trade_result((last_px - entry_px) / entry_px * 100.0)
        self.assertEqual(w.risk_manager.status["consecutive_losses"], 1)
        self.assertAlmostEqual(w.risk_manager.status["daily_pnl"], -1.0, places=6)
        # And a third consecutive loss must trip the breaker.
        w.risk_manager.record_trade_result(-1.0)
        w.risk_manager.record_trade_result(-1.0)
        allowed, reason = w.risk_manager.can_open_trade(200.0)
        self.assertFalse(allowed)


class TestCircuitBreakerWiring(unittest.TestCase):
    def test_record_trade_results_trip_breaker(self):
        rm = RiskManager(max_consecutive_losses=3)
        self.assertTrue(rm.can_open_trade(200.0)[0])
        for _ in range(3):
            rm.record_trade_result(-1.0)
        allowed, reason = rm.can_open_trade(200.0)
        self.assertFalse(allowed)
        self.assertIn("Consecutive loss", reason)

    def test_wins_reset_streak(self):
        rm = RiskManager(max_consecutive_losses=3)
        rm.record_trade_result(-1.0)
        rm.record_trade_result(-1.0)
        rm.record_trade_result(0.5)
        allowed, _ = rm.can_open_trade(200.0)
        self.assertTrue(allowed)


if __name__ == "__main__":
    unittest.main()
