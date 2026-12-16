"""Regression: an exit signal on a pair with NO position must be silent.

Reported live as continuous Telegram traffic with the account flat:

    313 x  "EXIT signal on WIF/USDT:USDT: donchian_exit_down | candle=1797292800000"
    many   "EXIT on WIF/USDT:USDT SKIPPED: live 0.1033 is 4.028% from signal
            0.099300 (max 1.0%); price moved."
    + a sendMessage roughly every 10-20s

Cause: the exit block resolved the price deviation and sent its alerts BEFORE
checking whether a position existed. The "No open position to exit" branch that
would have silenced it sat at the BOTTOM of the block, unreachable behind the
skip's `continue`. The skip branch also sent TWO messages per attempt and retried
every exit_retry_secs (5s), so a single unplaceable exit could emit a message
every 2.5s indefinitely.

Reproduction note: the exit signal must arrive WITHOUT an entry signal. On
ATR_CHANNEL_2H a down-breakout is simultaneously the short entry and exit_long,
and the entry path consumes the tick (continues) before the exit block runs — so
these tests force an exit-only strategy, which is the shape the live 1D Donchian
produced on WIF (its 10-bar exit low is a weaker condition than the 20-bar entry
low, so exit_down fired alone).
"""
import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_short_entry_path import PAIR, _LoopExchange, _candles, _worker

LAST_CLOSED_MS = sorted(int(r[0]) for r in _candles(breakout_close=85.0, n_flat=220))[-2]


def _exit_only(worker):
    """Force exit_long on every bar, entries off — an exit with no entry signal."""

    def _no_entry(dataframe: pd.DataFrame, _md):
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        return dataframe

    def _exit_long(dataframe: pd.DataFrame, _md):
        dataframe["exit_long"] = 1
        dataframe["exit_short"] = 0
        return dataframe

    worker.strategy.populate_entry_trend = _no_entry
    worker.strategy.populate_exit_trend = _exit_long
    return worker


class _Rpc:
    def __init__(self):
        self.messages = []

    def send_message(self, text, *a, **k):
        self.messages.append(text)
        return True


class TestPhantomExitIsSilent(unittest.TestCase):
    def _flat_worker(self, last=103.3):
        """Holds nothing; live price 21.5% from the 85.00 signal close — the shape
        of the live lines ("live 0.1033 is 4.028% from signal 0.099300")."""
        ex = _LoopExchange(_candles(breakout_close=85.0, n_flat=220), last=last)
        w = _exit_only(_worker(ex))
        rpc = _Rpc()
        w.rpc_manager = rpc
        return w, ex, rpc

    def test_no_position_produces_no_telegram(self):
        w, _, rpc = self._flat_worker()
        for _ in range(12):                       # 12 ticks, same candle
            w._process_locked()
        exit_msgs = [m for m in rpc.messages if "xit" in m]
        self.assertEqual(exit_msgs, [],
                         f"a flat pair must not produce exit alerts, got {exit_msgs}")

    def test_phantom_exit_candle_is_marked_and_does_not_reschedule(self):
        w, _, _ = self._flat_worker()
        w._process_locked()
        self.assertEqual(w._last_exit_candle_ms.get(PAIR), LAST_CLOSED_MS,
                         "the phantom exit candle must be marked handled")
        self.assertFalse(w._exit_retry_after.get(PAIR, 0) > 0,
                         "a flat pair must not schedule exit retries")

    def test_second_tick_is_a_no_op(self):
        w, _, rpc = self._flat_worker()
        w._process_locked()
        first = len(rpc.messages)
        w._process_locked()
        self.assertEqual(len(rpc.messages), first, "the second tick must add nothing")

    def test_unplaceable_exit_alerts_once_per_candle(self):
        """With a REAL position, a stuck exit alerts once — not every 5s retry."""
        ex = _LoopExchange(_candles(breakout_close=85.0, n_flat=220), last=85.0)
        w = _exit_only(_worker(ex))
        rpc = _Rpc()
        w.rpc_manager = rpc
        ex.position_amt = 5.0                     # a genuine long
        ex.entry = 100.0
        w._resolve_exit_mode = lambda pair, p: {
            "live_price": 103.3, "deviation": 4.0, "mode": "SKIP",
        }
        for _ in range(10):                       # ten ticks = several retries
            w._process_locked()
        # Match either the old or the new wording, so the test fails against the
        # pre-fix code rather than keying off the message this fix introduced.
        pending = [m for m in rpc.messages
                   if "pending" in m.lower() or "skipped" in m.lower()]
        self.assertEqual(
            len(pending), 1,
            f"an unplaceable exit must alert once per candle, got {len(pending)}: {pending}",
        )


if __name__ == "__main__":
    unittest.main()
