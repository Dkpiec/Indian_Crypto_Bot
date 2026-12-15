"""Regression cover for the ATR_CHANNEL_2H strategy audit.

Each test pins a defect that existed before the audit:

- no ADX was ever computed, so `risk.min_adx_for_entry` was dead;
- the entry rule carried a `volume > 0` clause that filtered nothing;
- `params` could not be overridden from config, although the strategy
  documented that they could;
- the declared take-profit (`tp_r`) was parsed and never used;
- the trailing stop could sit BELOW entry the moment it activated;
- the initial stop's ATR came from the still-forming candle.
"""
import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.main import apply_config_to_strategy
from bot.worker import BotWorker
from strategies.ATR_CHANNEL_2H import ATR_CHANNEL_2H

PAIR = "TRX/USDT:USDT"


def _worker(exchange, strategy=None, **strategy_cfg):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0, **strategy_cfg},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            "trail_breakeven_buffer_pct": 0.1,
            "trail_limit_expires_secs": 60,
        },
        "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        "internals": {"process_throttle_secs": 1},
    }
    return BotWorker(cfg, exchange, strategy or ATR_CHANNEL_2H(), None, rpc_manager=None)


class _Recorder:
    """Minimal exchange that records order calls."""

    def __init__(self, ohlcv=None):
        self.orders = []
        self.ohlcv = ohlcv or []
        self.stops = []

    def fetch_ohlcv(self, pair, timeframe, limit=500):
        return self.ohlcv

    def create_conditional_stop_order(self, **kwargs):
        self.stops.append(kwargs)
        return {"algoId": 1, "status": "NEW"}

    def cancel_conditional_stop_order(self, *a, **k):
        return {"status": "CANCELLED"}

    def create_order(self, **kwargs):
        self.orders.append(kwargs)
        return {"id": 7, "status": "NEW"}

    def fetch_positions(self, symbol=None):
        return [{"positionAmt": "70", "entryPrice": "5.88", "unRealizedProfit": "0.0"}]


def _ohlcv(closed_atr_range=2.0, forming_atr_range=100.0, n=20, price=100.0):
    """Candles whose LAST (forming) bar is wildly more volatile than closed ones."""
    candles = []
    for i in range(n - 1):
        candles.append([i, price, price + closed_atr_range / 2, price - closed_atr_range / 2, price, 1000.0])
    # forming bar: huge range
    candles.append([n - 1, price, price + forming_atr_range / 2, price - forming_atr_range / 2, price, 1000.0])
    return candles


class TestAdxIsComputed(unittest.TestCase):
    def _frame(self, n=120, drift=0.3):
        rng = np.random.default_rng(11)
        close = pd.Series(100 + np.cumsum(rng.normal(drift, 0.8, n)))
        return pd.DataFrame(
            {
                "open": close,
                "high": close + 0.6,
                "low": close - 0.6,
                "close": close,
                "volume": 1000.0,
            }
        )

    def test_populate_indicators_adds_adx_column(self):
        df = ATR_CHANNEL_2H().populate_indicators(self._frame(), {"pair": PAIR})
        self.assertIn("adx", df.columns, "the regime filter reads last_closed['adx']")
        self.assertTrue(df["adx"].notna().iloc[-1], "ADX must be numeric on the last bar")

    def test_adx_is_within_bounds(self):
        df = ATR_CHANNEL_2H().populate_indicators(self._frame(), {"pair": PAIR})
        val = float(df["adx"].iloc[-1])
        self.assertGreaterEqual(val, 0.0)
        self.assertLessEqual(val, 100.0)

    def test_adx_reacts_to_trend_strength(self):
        """A steady trend must score higher than a flat chop."""
        trend = ATR_CHANNEL_2H().populate_indicators(
            pd.DataFrame(
                {
                    "open": 100 + np.arange(120) * 1.0,
                    "high": 100 + np.arange(120) * 1.0 + 0.5,
                    "low": 100 + np.arange(120) * 1.0 - 0.5,
                    "close": 100 + np.arange(120) * 1.0,
                    "volume": 1000.0,
                }
            ),
            {"pair": PAIR},
        )
        self.assertGreater(float(trend["adx"].iloc[-1]), 25.0)


class TestEntryRule(unittest.TestCase):
    def _breakout_frame(self, volume):
        n = 80
        close = [100.0 + (0.5 if i % 2 else -0.5) for i in range(n)]
        high = [c + 0.6 for c in close]
        low = [c - 0.6 for c in close]
        close.append(115.0)   # decisive close above mid + 1.5*ATR
        high.append(116.0)
        low.append(100.0)
        return pd.DataFrame(
            {
                "open": close,
                "high": high,
                "low": low,
                "close": close,
                "volume": [volume] * len(close),
            }
        )

    def test_breakout_signals_regardless_of_volume(self):
        """The old `volume > 0` clause was decorative; signals must not depend on it."""
        strat = ATR_CHANNEL_2H()
        for vol in (0.0, 1.0, 1e9):
            df = strat.populate_entry_trend(
                strat.populate_indicators(self._breakout_frame(vol), {"pair": PAIR}),
                {"pair": PAIR},
            )
            self.assertEqual(int(df["enter_long"].iloc[-1]), 1, f"volume={vol}")

    def test_no_signal_without_breakout(self):
        strat = ATR_CHANNEL_2H()
        n = 80
        flat = [100.0 + (0.5 if i % 2 else -0.5) for i in range(n)]
        df = pd.DataFrame(
            {"open": flat, "high": [c + 0.6 for c in flat], "low": [c - 0.6 for c in flat],
             "close": flat, "volume": 1000.0}
        )
        out = strat.populate_entry_trend(strat.populate_indicators(df, {"pair": PAIR}), {"pair": PAIR})
        self.assertEqual(int(out["enter_long"].sum()), 0)


class TestStrategyDefaults(unittest.TestCase):
    def test_stoploss_is_a_real_stop(self):
        self.assertGreater(ATR_CHANNEL_2H.stoploss, -1.0)
        self.assertLess(ATR_CHANNEL_2H.stoploss, 0.0)

    def test_take_profit_declared(self):
        self.assertGreater(ATR_CHANNEL_2H().params["tp_r"], 0)

    def test_custom_stoploss_is_inert_by_default(self):
        """The worker calls this hook; the base must express 'no opinion'."""
        self.assertIsNone(ATR_CHANNEL_2H().custom_stoploss(PAIR, None, 0, 100.0))


class TestConfigParamWiring(unittest.TestCase):
    def test_params_override_strategy_defaults(self):
        strat = ATR_CHANNEL_2H()
        applied = apply_config_to_strategy(
            strat, {"timeframe": "4h", "params": {"tp_r": 3.0, "atr_period": 20}}
        )
        self.assertEqual(strat.params["tp_r"], 3.0)
        self.assertEqual(strat.params["atr_period"], 20)
        # untouched keys keep their defaults
        self.assertEqual(strat.params["chan_lookback"], 40)
        self.assertEqual(strat.timeframe, "4h")
        self.assertEqual(applied, ["atr_period", "tp_r"])

    def test_absent_params_section_changes_nothing(self):
        strat = ATR_CHANNEL_2H()
        before = dict(strat.params)
        self.assertEqual(apply_config_to_strategy(strat, {"timeframe": "2h"}), [])
        self.assertEqual(strat.params, before)


class TestTakeProfit(unittest.TestCase):
    def test_target_scales_with_position_risk(self):
        w = _worker(_Recorder())
        w._trail_state[PAIR] = {"initial_stop_pct": 2.0, "entered_here": True}
        # tp_r 4.0 x R 2.0% = 8%
        self.assertAlmostEqual(w._tp_target_pct(PAIR), 8.0, places=6)

    def test_target_disabled_when_tp_r_zero(self):
        w = _worker(_Recorder())
        w.tp_r = 0.0
        w._trail_state[PAIR] = {"initial_stop_pct": 2.0, "entered_here": True}
        self.assertEqual(w._tp_target_pct(PAIR), 0.0)

    def test_target_falls_back_to_max_position_loss(self):
        w = _worker(_Recorder())  # max_position_loss_pct 5.0
        w._trail_state[PAIR] = {"entered_here": True}
        self.assertAlmostEqual(w._tp_target_pct(PAIR), w.tp_r * 5.0, places=6)

    def test_no_target_for_an_inherited_position(self):
        """A position this process did not open has no recorded R.

        Inventing one from today's ATR is what closed the live TRX position
        against a fabricated 0.48% R.
        """
        w = _worker(_Recorder())
        w._trail_state[PAIR] = {"initial_stop_pct": 0.48, "entered_here": False}
        self.assertEqual(w._tp_target_pct(PAIR), 0.0)

    def test_no_target_without_any_state(self):
        w = _worker(_Recorder())
        self.assertEqual(w._tp_target_pct(PAIR), 0.0)

    def test_exit_is_reduce_only_market_sell(self):
        ex = _Recorder()
        w = _worker(ex)
        self.assertTrue(w._take_profit_exit(PAIR, 70.0, "4R target"))
        self.assertEqual(len(ex.orders), 1)
        order = ex.orders[0]
        self.assertEqual(order["side"], "SELL")
        self.assertEqual(order["order_type"], "MARKET")
        self.assertTrue(order["reduce_only"], "a take-profit must never open a short")
        self.assertIn(PAIR, w._tp_exit_submitted)

    def test_exit_is_not_resubmitted_while_filling(self):
        ex = _Recorder()
        w = _worker(ex)
        w._take_profit_exit(PAIR, 70.0, "4R target")
        w._take_profit_exit(PAIR, 70.0, "4R target")
        self.assertEqual(len(ex.orders), 1, "a slow fill must not be re-submitted")

    def test_exit_failure_is_reported_not_raised(self):
        class _Broken(_Recorder):
            def create_order(self, **kwargs):
                raise RuntimeError("-2019 Margin is insufficient")

        w = _worker(_Broken())
        self.assertFalse(w._take_profit_exit(PAIR, 70.0, "4R target"))
        self.assertNotIn(PAIR, w._tp_exit_submitted)


class TestTrailingNeverLocksInALoss(unittest.TestCase):
    def _active_state(self, entry, highest, stop_price):
        return {
            "entry_price": entry,
            "highest_price": highest,
            "stop_order_id": 1,
            "stop_client_id": "x",
            "stop_price": stop_price,
            "active": True,
            "initial_stop_pct": 2.0,
            "exchange_stop_assumed": False,
        }

    def test_initial_stop_uses_atr_distance(self):
        """Before trailing engages, the protective stop sits at entry - R."""
        ex = _Recorder()
        w = _worker(ex)
        entry = 5.88
        w._trail_state[PAIR] = {
            "entry_price": entry,
            "highest_price": entry,
            "stop_order_id": None,
            "stop_client_id": None,
            "stop_price": None,
            "active": False,
            "initial_stop_pct": 2.0,
            "exchange_stop_assumed": False,
        }
        w._update_trailing_stop(PAIR, entry)
        self.assertTrue(ex.stops, "the position must be protected from the first tick")
        self.assertAlmostEqual(
            float(ex.stops[-1]["stop_price"]), entry * 0.98, places=6
        )

    def test_first_trail_stop_is_at_or_above_entry(self):
        """+1.02% move: naive trail (high*0.985) is BELOW entry and would lock in a loss."""
        ex = _Recorder()
        w = _worker(ex)
        entry = 5.88
        w._trail_state[PAIR] = self._active_state(entry, entry, entry * 0.98)
        w._update_trailing_stop(PAIR, entry * 1.0102)
        self.assertTrue(ex.stops, "a higher trail stop should be placed")
        placed = float(ex.stops[-1]["stop_price"])
        naive = entry * 1.0102 * 0.985
        self.assertLess(naive, entry, "precondition: the naive trail is below entry")
        breakeven = entry * (1 + 0.1 / 100)
        self.assertGreaterEqual(
            placed, breakeven - 1e-9,
            f"trail stop {placed} sits below entry {entry}: it would lock in a loss",
        )

    def test_trail_still_ratchets_up_with_a_strong_move(self):
        ex = _Recorder()
        w = _worker(ex)
        entry = 100.0
        w._trail_state[PAIR] = self._active_state(entry, entry, entry * 0.98)
        w._update_trailing_stop(PAIR, 110.0)  # new high -> stop 110*0.985 = 108.35
        self.assertTrue(ex.stops)
        self.assertAlmostEqual(float(ex.stops[-1]["stop_price"]), 108.35, places=4)

    def test_trail_never_moves_down(self):
        ex = _Recorder()
        w = _worker(ex)
        entry = 100.0
        w._trail_state[PAIR] = self._active_state(entry, 110.0, 108.35)
        w._update_trailing_stop(PAIR, 105.0)  # pullback, no new high
        self.assertFalse(ex.stops, "the stop must not be lowered on a pullback")


class TestDuplicateEntryGuard(unittest.TestCase):
    def test_resting_entry_limit_blocks_a_second_one(self):
        class _Ex(_Recorder):
            def fetch_open_orders(self, symbol=None):
                return [{"clientOrderId": "lTRX8f3a9c21", "side": "BUY"}]

        w = _worker(_Ex())
        self.assertTrue(w._has_resting_entry_order(PAIR))

    def test_unrelated_open_orders_do_not_block(self):
        class _Ex(_Recorder):
            def fetch_open_orders(self, symbol=None):
                return [
                    {"clientOrderId": "tsTRX1"},
                    {"clientOrderId": "xTRX2"},
                    {"clientOrderId": "riskTRX3"},
                ]

        w = _worker(_Ex())
        self.assertFalse(w._has_resting_entry_order(PAIR))

    def test_unverifiable_book_fails_closed(self):
        class _Ex(_Recorder):
            def fetch_open_orders(self, symbol=None):
                raise RuntimeError("network down")

        w = _worker(_Ex())
        self.assertTrue(
            w._has_resting_entry_order(PAIR),
            "an unreadable book must not be treated as clear to double-enter",
        )


class TestAtrStopUsesClosedBar(unittest.TestCase):
    def test_stop_ignores_the_forming_candle(self):
        """iloc[-1] is the still-open bar; a 100-wide wick there must not size the stop."""
        ex = _Recorder(ohlcv=_ohlcv(closed_atr_range=2.0, forming_atr_range=100.0))
        w = _worker(ex)
        pct = w._atr_stop_pct(PAIR, 100.0)
        # closed ATR ~2.0 -> 2% stop. Using the forming bar would give ~9%+.
        self.assertLess(pct, 3.5, f"stop {pct}% was sized from the incomplete candle")
        self.assertGreater(pct, 1.0)

    def test_falls_back_when_candles_unavailable(self):
        ex = _Recorder(ohlcv=[])
        w = _worker(ex)
        self.assertEqual(w._atr_stop_pct(PAIR, 100.0), w.max_position_loss_pct)

    def test_noise_level_atr_is_floored(self):
        """A 0.2%-wide ATR must not become the stop distance (and hence R)."""
        ex = _Recorder(ohlcv=_ohlcv(closed_atr_range=0.2, forming_atr_range=0.2))
        w = _worker(ex)
        pct = w._atr_stop_pct(PAIR, 100.0)
        self.assertAlmostEqual(pct, w.min_stop_pct, places=6)
        self.assertGreaterEqual(pct, 2.0)

    def test_stop_is_capped_by_max_loss(self):
        ex = _Recorder(ohlcv=_ohlcv(closed_atr_range=40.0, forming_atr_range=40.0))
        w = _worker(ex)
        self.assertLessEqual(w._atr_stop_pct(PAIR, 100.0), w.max_position_loss_pct)


class TestStopDistanceDerivation(unittest.TestCase):
    def _strategy(self, stoploss):
        s = ATR_CHANNEL_2H()
        s.stoploss = stoploss
        return s

    def test_stoploss_is_used_when_pct_absent(self):
        cfg = {
            "strategy": {},
            "trading": {"trail_distance_pct": 1.5, "trail_activation_pct": 1.0},
            "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        }
        w = BotWorker(cfg, _Recorder(), self._strategy(-0.07), None, rpc_manager=None)
        self.assertAlmostEqual(w.max_position_loss_pct, 7.0, places=6)

    def test_disabled_stoploss_falls_back_to_five_percent(self):
        cfg = {
            "strategy": {},
            "trading": {"trail_distance_pct": 1.5, "trail_activation_pct": 1.0},
            "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        }
        w = BotWorker(cfg, _Recorder(), self._strategy(-0.99), None, rpc_manager=None)
        self.assertAlmostEqual(w.max_position_loss_pct, 5.0, places=6)

    def test_explicit_pct_wins(self):
        w = _worker(_Recorder(), _strategy_with_stoploss(-0.20), max_position_loss_pct=3.0)
        self.assertAlmostEqual(w.max_position_loss_pct, 3.0, places=6)


def _strategy_with_stoploss(sl):
    s = ATR_CHANNEL_2H()
    s.stoploss = sl
    return s


if __name__ == "__main__":
    unittest.main()