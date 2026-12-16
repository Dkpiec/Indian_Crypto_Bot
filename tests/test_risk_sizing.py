"""Risk-normalised sizing: R (the stop distance actually placed) must equal
`risk_pct` of equity, and a sub-minimum order must be skipped, not submitted.

Why these matter: the live worker used to size every position at
equity/slots x leverage. On the 2h channel a 1xATR stop was ~2% of notional, so
that was survivable. On a 1-day ATR stop of 8-12% the same sizing produces
drawdowns of 80-88% on a strategy whose backtested maxDD at 2% risk is 11.9% —
the leverage multiplies the stop distance, not just the position. These tests
pin the arithmetic that keeps live risk equal to modelled risk.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker
from strategies.DONCHIAN_1D import DONCHIAN_1D
from tests.test_short_entry_path import PAIR, _LoopExchange, _Wallet, _candles

# 200+ flat bars so SMA200 is populated and the trend filter can pass.
N_FLAT = 220
# The loop acts on the last CLOSED bar: the frame's final row is still forming.
LAST_CLOSED_MS = sorted(int(r[0]) for r in _candles(115.0, n_flat=N_FLAT))[-2]


def _worker(ex, wallet_total=100.0, risk_pct=4.0, sizing_mode="risk"):
    cfg = {
        "strategy": {"max_position_loss_pct": 99.0, "max_open_trades": 2},
        "trading": {
            "leverage": 5,
            "use_full_balance": False,
            "sizing_mode": sizing_mode,
            "risk_pct": risk_pct,
            "allow_shorts": True,
            "min_stop_pct": 0.0,
            "entry_max_deviation_pct": 1.0,
            "entry_limit_expires_secs": 1800,
            "exit_max_deviation_pct": 1.0,
            "exit_limit_expires_secs": 1800,
            "exit_retry_secs": 5,
            "trail_activation_pct": 0.0,
            "trail_distance_pct": 0.0,
            "trail_breakeven_buffer_pct": 0.1,
            "trail_limit_expires_secs": 3600,
        },
        "pairlists": [{"method": "StaticPairList", "pairs": [PAIR]}],
        "internals": {"process_throttle_secs": 1},
    }
    return BotWorker(cfg, ex, DONCHIAN_1D(), _Wallet(total=wallet_total), rpc_manager=None)


def _up_breakout():
    return _LoopExchange(_candles(breakout_close=115.0, n_flat=N_FLAT), last=115.0)


class TestRiskSizing(unittest.TestCase):
    def test_notional_is_set_so_R_equals_risk_pct_of_equity(self):
        ex = _up_breakout()
        w = _worker(ex, wallet_total=100.0, risk_pct=4.0)
        w._process_locked()

        entries = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(len(entries), 1, f"expected one entry, got {ex.orders}")
        order = entries[0]

        price = 115.0
        stop_pct = w._atr_stop_pct(PAIR, price)
        qty = float(order["amount"])
        notional = qty * price
        risk_in_usdt = notional * (stop_pct / 100.0)

        self.assertAlmostEqual(
            risk_in_usdt, 100.0 * 4.0 / 100.0, places=2,
            msg=f"risk {risk_in_usdt:.4f} USDT must equal 4% of 100 USDT "
                f"(stop {stop_pct:.2f}%, notional {notional:.2f})",
        )

    def test_risk_scales_with_equity_not_with_leverage(self):
        """Doubling leverage must not double the risk per trade."""
        risks = []
        for lev in (2, 5, 10):
            ex = _up_breakout()
            w = _worker(ex, wallet_total=100.0, risk_pct=4.0)
            w.config["trading"]["leverage"] = lev
            w._process_locked()
            order = [o for o in ex.orders if not o.get("reduce_only")][0]
            stop_pct = w._atr_stop_pct(PAIR, 115.0)
            risks.append(float(order["amount"]) * 115.0 * stop_pct / 100.0)
        for r in risks:
            self.assertAlmostEqual(r, 4.0, places=2)

    def test_margin_never_exceeds_free_balance(self):
        """A tight balance must cap the position, not overdraw the account."""
        ex = _up_breakout()
        w = _worker(ex, wallet_total=8.0, risk_pct=40.0)   # deliberately huge risk
        w._process_locked()
        entries = [o for o in ex.orders if not o.get("reduce_only")]
        if entries:                       # may be skipped by min-notional
            notional = float(entries[0]["amount"]) * 115.0
            self.assertLessEqual(notional / 5.0, 8.0 + 1e-6)

    def test_sub_min_notional_order_is_skipped_not_submitted(self):
        """17 USDT of equity at 2% risk over a 10% stop is ~3.4 USDT — under the
        5 USDT floor, so Binance would reject it. It must be skipped with the
        candle marked, not fired hopefully at the API."""
        ex = _up_breakout()
        w = _worker(ex, wallet_total=17.0, risk_pct=2.0)
        # Force a wide stop so the notional is unambiguously tiny.
        w._atr_stop_pct = lambda pair, price: 25.0
        w._process_locked()
        entries = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(entries, [], "an order under minNotional must not be submitted")
        self.assertEqual(
            w._last_entry_candle_ms.get(PAIR), LAST_CLOSED_MS,
            "the skipped candle must still be marked handled",
        )

    def test_full_balance_mode_is_unchanged(self):
        """The old sizing path must still work for anyone reverting the config."""
        ex = _up_breakout()
        w = _worker(ex, wallet_total=100.0, sizing_mode="full_balance")
        w.config["trading"]["use_full_balance"] = True
        w._process_locked()
        entries = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(len(entries), 1)
        # equity 100 / 2 slots x 5 leverage / price 115
        self.assertAlmostEqual(float(entries[0]["amount"]), (100.0 / 2 * 5) / 115.0, places=6)


if __name__ == "__main__":
    unittest.main()
