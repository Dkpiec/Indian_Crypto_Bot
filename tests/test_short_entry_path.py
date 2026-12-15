"""End-to-end: a down-breakout must place a SELL, then be protected by a BUY stop.

Unit tests cover the helpers in isolation; this drives the real `_process_locked`
loop so the wiring between the strategy signal, the entry side, the position
direction and the protective stop is exercised together. A short that opened
correctly but was "protected" by selling more of the asset would be a
catastrophic bug that no helper-level test can catch.
"""
import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker, LONG, SHORT
from strategies.ATR_CHANNEL_2H import ATR_CHANNEL_2H

PAIR = "SOL/USDT:USDT"


def _candles(breakout_close=85.0, n_flat=80, price=100.0):
    """Flat market, then a decisive move on the last CLOSED bar.

    The final row is the still-forming candle; the loop acts on iloc[-2], so the
    breakout has to sit there.
    """
    rows = []
    ts = 1_700_000_000_000
    step = 2 * 3_600_000
    for i in range(n_flat):
        c = price + (0.5 if i % 2 else -0.5)
        rows.append([ts + i * step, c, c + 0.6, c - 0.6, c, 1000.0])
    # breakout bar (closed)
    rows.append([ts + n_flat * step, price, price + 1.0, breakout_close - 1.0, breakout_close, 5000.0])
    # forming bar
    rows.append([ts + (n_flat + 1) * step, breakout_close, breakout_close + 0.5,
                 breakout_close - 0.5, breakout_close, 100.0])
    return rows


class _Wallet:
    def __init__(self, total=100.0):
        self.total = total

    def get_total(self, _):
        return self.total

    def get_free(self, _):
        return self.total

    def get_used(self, _):
        return 0.0

    def update(self):
        pass


class _LoopExchange:
    def __init__(self, candles, last, position_amt=0.0, entry=None):
        self.candles = candles
        self.last = last
        self.position_amt = position_amt
        self.entry = entry or last
        self.orders = []
        self.stops = []
        self.cancelled = []

    def fetch_ohlcv(self, pair, timeframe, limit=500):
        return self.candles

    def fetch_ticker(self, pair):
        return {"last": self.last, "changePercent": 0.0}

    def fetch_24h_volume(self, pair):
        return 50_000_000.0

    def fetch_positions(self, pair=None):
        if not self.position_amt:
            return []
        return [{"positionAmt": str(self.position_amt),
                 "entryPrice": str(self.entry),
                 "unRealizedProfit": "0.0"}]

    def fetch_open_orders(self, pair=None):
        return []

    def fetch_balance(self):
        return {"USDT": {"free": 100.0, "used": 0.0, "total": 100.0}}

    def get_min_quantity(self, pair):
        return 0.0

    def create_order(self, **kw):
        self.orders.append(kw)
        return {"id": 1, "status": "NEW"}

    def create_conditional_stop_order(self, **kw):
        self.stops.append(kw)
        return {"algoId": 42, "status": "NEW"}

    def cancel_conditional_stop_order(self, *a, **k):
        return {"status": "CANCELLED"}

    def cancel_order(self, *a, **k):
        self.cancelled.append((a, k))
        return {"status": "CANCELED"}


def _worker(ex):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0, "max_open_trades": 4},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "allow_shorts": True,
            "min_stop_pct": 2.0,
            "entry_max_deviation_pct": 1.0,
            "entry_limit_expires_secs": 1800,
            "exit_max_deviation_pct": 1.0,
            "exit_limit_expires_secs": 1800,
            "exit_retry_secs": 5,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            "trail_breakeven_buffer_pct": 0.1,
            "trail_limit_expires_secs": 3600,
        },
        "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        "internals": {"process_throttle_secs": 1},
    }
    return BotWorker(cfg, ex, ATR_CHANNEL_2H(), _Wallet(), rpc_manager=None)


class TestShortEntryEndToEnd(unittest.TestCase):
    def test_down_breakout_places_a_sell_entry(self):
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        w = _worker(ex)
        w._process_locked()

        entry_orders = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(len(entry_orders), 1, f"expected one entry order, got {ex.orders}")
        order = entry_orders[0]
        self.assertEqual(order["side"], "SELL", "a short entry must SELL")
        self.assertFalse(order["reduce_only"], "an opening SELL cannot be reduce-only")
        self.assertTrue(
            str(order["client_order_id"]).startswith("s"),
            "short entries must be tagged 's' so the duplicate guard sees them",
        )

    def test_up_breakout_still_places_a_buy_entry(self):
        ex = _LoopExchange(_candles(breakout_close=115.0), last=115.0)
        w = _worker(ex)
        w._process_locked()

        entry_orders = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(len(entry_orders), 1)
        self.assertEqual(entry_orders[0]["side"], "BUY")
        self.assertTrue(str(entry_orders[0]["client_order_id"]).startswith("l"))

    def test_filled_short_gets_a_protective_buy_stop_above_entry(self):
        """After the entry fills, the stop must sit ABOVE the short's entry."""
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        w = _worker(ex)
        w._process_locked()          # places the entry limit
        ex.orders.clear()

        # Simulate the fill: a 5-unit short at 85, price unchanged.
        ex.position_amt = -5.0
        ex.entry = 85.0
        ex.last = 85.0
        w._process_locked()

        self.assertTrue(ex.stops, "a filled short must get a protective stop")
        stop = ex.stops[-1]
        self.assertEqual(stop["side"], "BUY", "protecting a short means BUYing it back")
        self.assertGreater(
            float(stop["stop_price"]), 85.0,
            "a short's stop must sit above its entry",
        )
        self.assertEqual(
            w._trail_state[PAIR]["direction"], SHORT,
        )

    def test_shorts_disabled_ignores_the_down_breakout(self):
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        w = _worker(ex)
        w.allow_shorts = False
        w._process_locked()

        entry_orders = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(entry_orders, [], "allow_shorts=false must stay long-only")

    def test_existing_short_is_not_stacked(self):
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0, position_amt=-5.0)
        w = _worker(ex)
        w._process_locked()
        entries = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(entries, [], "an open position must block a second entry")


if __name__ == "__main__":
    unittest.main()