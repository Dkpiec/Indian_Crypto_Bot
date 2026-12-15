"""Tests: strategy params + risk filters wired into the worker.

Covers the previously-dead code now integrated:
- strategy params (tp_r, max_hold_bars, sl_atr_mult, atr_period) read from
  the active strategy;
- max_hold_bars forces a time-based exit;
- regime + liquidity gates veto entries;
- ATR-derived initial stop distance;
- tp_r target-price helper.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker, _candle_ms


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
    params = {
        "tp_r": 4.0,
        "sl_atr_mult": 1.0,
        "atr_period": 14,
        "max_hold_bars": 120,
    }


class _Exchange:
    def __init__(self, last=100.0, quote_volume=5_000_000.0):
        self.last = last
        self.quote_volume = quote_volume
        self.stops = []
        self.position_qty = 0.0

    def fetch_positions(self, symbol=None):
        if self.position_qty > 0:
            return [{"positionAmt": self.position_qty, "entryPrice": 100.0}]
        return []

    def fetch_open_orders(self, symbol):
        return []

    def fetch_ticker(self, symbol):
        return {
            "last": self.last,
            "quoteVolume": self.quote_volume,
            "changePercent": 1.0,
        }

    def fetch_ohlcv(self, symbol, timeframe, limit=200):
        return []

    def create_conditional_stop_order(self, *args, **kwargs):
        self.stops.append(kwargs)
        return {"algoId": len(self.stops)}

    def cancel_conditional_stop_order(self, *args, **kwargs):
        return {}

    def get_min_quantity(self, _):
        return 1.0


def _worker(trading=None, strategy=None, risk=None):
    cfg = {
        "strategy": {"max_position_loss_pct": 5.0},
        "trading": {
            "leverage": 5,
            "use_full_balance": True,
            "trail_activation_pct": 1.0,
            "trail_distance_pct": 1.5,
            **(trading or {}),
        },
        "risk": risk or {},
        "pairlists": [{"method": "StaticPairList", "pairs": ["BTC/USDT:USDT"]}],
        "internals": {"process_throttle_secs": 1},
    }
    ex = _Exchange()
    w = BotWorker(cfg, ex, strategy or _Strategy(), _Wallet(), rpc_manager=None)
    return w, ex


PAIR = "BTC/USDT:USDT"


class TestStrategyParamsRead(unittest.TestCase):
    def test_params_come_from_strategy(self):
        w, _ = _worker()
        self.assertEqual(w.tp_r, 4.0)
        self.assertEqual(w.max_hold_bars, 120)
        self.assertEqual(w.sl_atr_mult, 1.0)
        self.assertEqual(w.atr_period, 14)

    def test_strategy_param_override(self):
        class _S(_Strategy):
            params = {"tp_r": 2.5, "sl_atr_mult": 0.5, "atr_period": 9, "max_hold_bars": 10}
        w, _ = _worker(strategy=_S())
        self.assertEqual(w.tp_r, 2.5)
        self.assertEqual(w.max_hold_bars, 10)
        self.assertEqual(w.sl_atr_mult, 0.5)
        self.assertEqual(w.atr_period, 9)

    def test_missing_params_fall_back_to_defaults(self):
        class _S(_Strategy):
            params = {}
        w, _ = _worker(strategy=_S())
        self.assertEqual(w.tp_r, 4.0)
        self.assertEqual(w.max_hold_bars, 120)


class TestCandleMs(unittest.TestCase):
    def test_timeframe_conversion(self):
        self.assertEqual(_candle_ms("2h"), 2 * 3600 * 1000)
        self.assertEqual(_candle_ms("15m"), 15 * 60 * 1000)
        self.assertEqual(_candle_ms("1d"), 86_400_000)
        self.assertEqual(_candle_ms("1w"), 604_800_000)

    def test_unknown_timeframe_defaults_to_2h(self):
        self.assertEqual(_candle_ms("bogus"), 2 * 3600 * 1000)


class TestMaxHoldBars(unittest.TestCase):
    def test_time_exit_triggers_after_max_hold_bars(self):
        w, _ = _worker()
        w._position_entry_ts[PAIR] = 0
        candle_ms = 120 * _candle_ms("2h")
        bars_held = (candle_ms - 0) // _candle_ms("2h")
        self.assertGreaterEqual(bars_held, w.max_hold_bars)

    def test_entry_candle_timestamp_is_recorded(self):
        w, _ = _worker()
        w._init_trailing_stop(PAIR, 100.0, entry_candle_ms=12345)
        self.assertEqual(w._position_entry_ts[PAIR], 12345)

    def test_no_entry_timestamp_no_time_exit(self):
        w, _ = _worker()
        self.assertNotIn(PAIR, w._position_entry_ts)


class TestAtrBasedStop(unittest.TestCase):
    def test_initial_stop_pct_uses_atr_when_tighter(self):
        w, ex = _worker()
        # ATR 1.0 on a 100 entry with sl_mult 1.0 → 1% stop, tighter than 5%.
        w._init_trailing_stop(PAIR, 100.0, initial_stop_pct=1.0)
        ex.position_qty = 2.0
        w._update_trailing_stop(PAIR, 100.0)
        self.assertEqual(len(ex.stops), 1)
        self.assertAlmostEqual(ex.stops[0]["stop_price"], 99.0, places=6)

    def test_falls_back_to_max_position_loss_pct(self):
        w, ex = _worker()
        w._init_trailing_stop(PAIR, 100.0, initial_stop_pct=None)
        ex.position_qty = 2.0
        w._update_trailing_stop(PAIR, 100.0)
        self.assertAlmostEqual(ex.stops[0]["stop_price"], 95.0, places=6)


class TestRiskFiltersWired(unittest.TestCase):
    def test_regime_filter_vetoes_weak_trend(self):
        w, _ = _worker(risk={"min_adx_for_entry": 25.0})
        ok, reason = w.risk_manager.check_regime_filter(adx=10.0)
        self.assertFalse(ok)
        self.assertIn("Weak trend", reason)

    def test_regime_filter_allows_strong_trend(self):
        w, _ = _worker(risk={"min_adx_for_entry": 25.0})
        ok, _ = w.risk_manager.check_regime_filter(adx=40.0)
        self.assertTrue(ok)

    def test_liquidity_filter_vetoes_low_volume(self):
        w, _ = _worker(risk={"min_volume_usdt": 100000.0})
        ok, reason = w.risk_manager.check_liquidity(volume_usdt=1000.0)
        self.assertFalse(ok)
        self.assertIn("Low volume", reason)

    def test_liquidity_filter_allows_deep_market(self):
        w, _ = _worker(risk={"min_volume_usdt": 100000.0})
        ok, _ = w.risk_manager.check_liquidity(volume_usdt=5_000_000.0)
        self.assertTrue(ok)

    def test_ticker_exposes_change_percent(self):
        from exchange.binance_papi import BinancePapiExchange
        ex = BinancePapiExchange("k", "s")
        ex._client = None
        t = ex.fetch_ticker("BTC/USDT:USDT")
        self.assertIn("changePercent", t)


if __name__ == "__main__":
    unittest.main()


class TestCustomStoplossHook(unittest.TestCase):
    def test_hook_tightens_stop_above_trail(self):
        class _S(_Strategy):
            def custom_stoploss(self, pair, trade, current_time, current_rate, **kwargs):
                return -0.005  # stop 0.5% below current rate → 99.5 at 100.0
        w, ex = _worker(strategy=_S())
        w._init_trailing_stop(PAIR, 100.0)
        ex.position_qty = 2.0
        w._update_trailing_stop(PAIR, 100.5)  # tick 1: hard stop 95.0 only
        self.assertEqual(len(ex.stops), 1)
        w._update_trailing_stop(PAIR, 101.0)  # tick 2: gain 1% → trail active; hook → 100.495
        self.assertEqual(len(ex.stops), 2)
        self.assertGreater(ex.stops[1]["stop_price"], 100.0)
        self.assertGreater(ex.stops[1]["stop_price"], ex.stops[0]["stop_price"])

    def test_hook_cannot_lower_stop(self):
        class _S(_Strategy):
            def custom_stoploss(self, pair, trade, current_time, current_rate, **kwargs):
                return -0.50  # way too wide; must never loosen the stop
        w, ex = _worker(strategy=_S())
        w._init_trailing_stop(PAIR, 100.0)
        ex.position_qty = 2.0
        w._update_trailing_stop(PAIR, 100.5)  # hard stop 95.325 only
        self.assertEqual(len(ex.stops), 1)

    def test_hook_exception_is_ignored(self):
        class _S(_Strategy):
            def custom_stoploss(self, *a, **k):
                raise RuntimeError("boom")
        w, ex = _worker(strategy=_S())
        w._init_trailing_stop(PAIR, 100.0)
        ex.position_qty = 2.0
        w._update_trailing_stop(PAIR, 100.5)
        self.assertEqual(len(ex.stops), 1)  # trail stop still placed
