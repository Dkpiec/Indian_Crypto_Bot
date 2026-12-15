"""Protective-stop replacement: exclusivity, restore, and adoption.

On Binance Portfolio Margin a closePosition=true conditional stop is exclusive
per symbol+direction: a second one is rejected with -4130. These tests pin the
required order of operations (cancel BEFORE place) and the two failure modes
that otherwise leave a live position unprotected or wrongly closed.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker

PAIR = "AVAX/USDT:USDT"


class _Wallet:
    def get_free(self, _):
        return 200.0

    def get_used(self, _):
        return 0.0

    def get_total(self, _):
        return 200.0

    def update(self):
        pass


class _Strategy:
    name = "ATR_CHANNEL_2H"
    timeframe = "2h"

    def custom_stoploss(self, *args, **kwargs):
        return None


class _Exchange:
    """Records the exact call order; can fail the first N placements."""

    def __init__(self, fail_msg=None, fail_times=1):
        self.calls = []
        self.fail_msg = fail_msg
        self.fail_times = fail_times
        self.place_count = 0

    def fetch_positions(self, symbol=None):
        return [
            {
                "positionAmt": "4",
                "entryPrice": "5.88",
                "unRealizedProfit": "-0.1",
            }
        ]

    def fetch_ticker(self, symbol):
        return {"last": 5.5}

    def create_conditional_stop_order(self, **kwargs):
        self.calls.append(("create", kwargs.get("stop_price")))
        self.place_count += 1
        if self.fail_msg and self.place_count <= self.fail_times:
            raise Exception(self.fail_msg)
        return {"algoId": 900 + self.place_count, "status": "NEW"}

    def cancel_conditional_stop_order(self, *args, **kwargs):
        self.calls.append(("cancel", kwargs.get("algo_id")))
        return {"status": "CANCELLED"}

    def create_order(self, *args, **kwargs):
        self.calls.append(("order", kwargs.get("order_type")))
        return {"id": 1, "status": "NEW"}


def _worker(exchange):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "entry_max_deviation_pct": 1.0,
            "entry_limit_expires_secs": 60,
            "exit_max_deviation_pct": 1.0,
            "exit_limit_expires_secs": 60,
            "exit_retry_secs": 7,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            "trail_limit_expires_secs": 60,
        },
        "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        "internals": {"process_throttle_secs": 1},
    }
    return BotWorker(cfg, exchange, _Strategy(), _Wallet(), rpc_manager=None)


def _state(worker, **overrides):
    state = {
        "entry_price": 5.88,
        "highest_price": 5.88,
        "stop_order_id": None,
        "stop_client_id": None,
        "stop_price": None,
        "active": False,
        "initial_stop_pct": 5.0,
        "exchange_stop_assumed": False,
    }
    state.update(overrides)
    worker._trail_state[PAIR] = state
    return state


class TestStopReplacement(unittest.TestCase):
    def test_existing_stop_is_cancelled_before_replacement_is_placed(self):
        """Exclusivity: the slot must be freed first, or Binance -4130s us."""
        ex = _Exchange()
        worker = _worker(ex)
        state = _state(worker, stop_order_id=111, stop_price=5.0)

        worker._place_trailing_stop_order(PAIR, state, 5.30)

        kinds = [c[0] for c in ex.calls]
        self.assertIn("cancel", kinds, "existing stop was never cancelled")
        self.assertIn("create", kinds, "replacement stop was never placed")
        self.assertLess(
            kinds.index("cancel"),
            kinds.index("create"),
            "replacement placed before the old stop was cancelled",
        )
        self.assertEqual(ex.calls[0][1], 111, "cancelled the wrong stop id")

    def test_successful_replacement_records_new_stop(self):
        ex = _Exchange()
        worker = _worker(ex)
        state = _state(worker)

        worker._place_trailing_stop_order(PAIR, state, 5.30)

        self.assertEqual(state["stop_price"], 5.30)
        self.assertIsNotNone(state["stop_order_id"])
        self.assertTrue(state["active"])
        self.assertFalse(state["exchange_stop_assumed"])
        self.assertNotIn(PAIR, worker._protection_failures)

    def test_existing_exchange_stop_is_adopted_not_flagged(self):
        """-4130 means a stop already exists: the position IS protected."""
        ex = _Exchange(fail_msg="-4130 closePosition stop already exists")
        worker = _worker(ex)
        state = _state(worker)

        worker._place_trailing_stop_order(PAIR, state, 5.30)

        self.assertTrue(state["exchange_stop_assumed"])
        self.assertTrue(state["active"])
        self.assertNotIn(
            PAIR,
            worker._protection_failures,
            "a protected position was flagged as a protection failure",
        )
        self.assertNotIn(
            ("order", "MARKET"),
            ex.calls,
            "adoption must not submit an emergency close",
        )

    def test_failed_replacement_restores_the_previous_stop(self):
        """A cancelled stop must be put back if the replacement is rejected."""
        ex = _Exchange(fail_msg="-1021 timestamp outside recvWindow", fail_times=1)
        worker = _worker(ex)
        state = _state(worker, stop_order_id=111, stop_price=5.0)

        worker._place_trailing_stop_order(PAIR, state, 5.30)

        self.assertEqual(
            state["stop_price"], 5.0, "previous stop level was not restored"
        )
        self.assertIsNotNone(state["stop_order_id"])
        self.assertTrue(state["active"])
        creates = [c[1] for c in ex.calls if c[0] == "create"]
        self.assertEqual(
            creates, [5.30, 5.0], "restore must re-place the original stop level"
        )

    def test_adopted_stop_is_left_alone_and_not_ratcheted(self):
        """An unidentifiable exchange stop cannot be replaced."""
        ex = _Exchange()
        worker = _worker(ex)
        state = _state(worker, exchange_stop_assumed=True, stop_price=5.0)

        worker._update_trailing_stop(PAIR, 6.10)  # +3.7%: would normally trail

        self.assertEqual(ex.calls, [], "adopted stop must not be re-placed")
        self.assertTrue(state["active"])

    def test_unprotected_position_still_places_initial_stop(self):
        ex = _Exchange()
        worker = _worker(ex)
        state = _state(worker)

        worker._update_trailing_stop(PAIR, 5.88)

        creates = [c for c in ex.calls if c[0] == "create"]
        self.assertEqual(len(creates), 1, "initial protective stop was not placed")
        self.assertEqual(state["stop_price"], 5.88 * 0.95)


if __name__ == "__main__":
    unittest.main()
