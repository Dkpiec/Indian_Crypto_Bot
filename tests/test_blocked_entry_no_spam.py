"""Regression: a latched breaker must not flood Telegram.

Reported live as repeated alerts — "Entry Blocked NEAR/USDT:USDT Consecutive
loss limit: 3 >= 3" — first every ~20s, then one per pair per candle once the
candle was marked.

The breaker is a STATE, not an event. Alerting on every blocked entry produced as
many messages as there were pairs with a live signal, for as long as it stayed
latched. The alert is now edge-triggered: one message when it latches, silence
while it holds, one message when it clears.
"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_short_entry_path import PAIR, _LoopExchange, _candles, _worker

# The worker acts on the last CLOSED bar, which is the second-to-last row: the
# final row of the frame is still forming.
LAST_CLOSED_MS = sorted(int(c[0]) for c in _candles(breakout_close=85.0))[-2]


class _Rpc:
    """Captures every message the worker tries to send."""

    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, text, *a, **k):
        self.messages.append(text)
        return True


class TestBlockedEntryDoesNotSpam(unittest.TestCase):
    def _blocked_worker(self):
        # A down-breakout guarantees a live entry signal on this candle.
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        rpc = _Rpc()
        w = _worker(ex)
        w.rpc_manager = rpc
        # Latch the breaker the way three consecutive losses do. The reset date
        # must be today, otherwise can_open_trade()'s daily reset clears the
        # streak before it is ever checked.
        w.risk_manager._last_reset_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        w.risk_manager._consecutive_losses = w.risk_manager.max_consecutive_losses
        return w, ex, rpc

    def test_block_alert_is_sent_once_per_episode(self):
        w, ex, rpc = self._blocked_worker()
        for _ in range(6):            # six ticks against the SAME closed candle
            w._process_locked()
        self.assertEqual(
            len(rpc.messages), 1,
            f"expected 1 alert for one breaker episode, got {len(rpc.messages)}: {rpc.messages}",
        )
        self.assertIn("Entry Blocked", rpc.messages[0])
        self.assertEqual(ex.orders, [], "a blocked entry must not place an order")

    def test_candle_is_marked_handled_on_the_block(self):
        w, _, _ = self._blocked_worker()
        w._process_locked()
        self.assertEqual(
            w._last_entry_candle_ms.get(PAIR), LAST_CLOSED_MS,
            "the blocked candle must be recorded so the signal is not retried",
        )

    def test_a_new_candle_while_latched_does_not_realert(self):
        """A new candle is not a new event — only a new breaker state is."""
        w, _, rpc = self._blocked_worker()
        w._process_locked()
        self.assertEqual(len(rpc.messages), 1)
        for _ in range(4):                        # pretend four more candles close
            w._last_entry_candle_ms[PAIR] = 0
            w._process_locked()
        self.assertEqual(
            len(rpc.messages), 1,
            f"a latched breaker must stay quiet across candles, got {rpc.messages}",
        )

    def test_unblocked_entry_is_unaffected(self):
        """Guard against the fix suppressing legitimate entries."""
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        rpc = _Rpc()
        w = _worker(ex)
        w.rpc_manager = rpc
        w._process_locked()
        entries = [o for o in ex.orders if not o.get("reduce_only")]
        self.assertEqual(len(entries), 1, "a healthy signal must still place its entry")
        blocked = [m for m in rpc.messages if "Entry Blocked" in m]
        self.assertEqual(blocked, [], "no block alert when nothing is blocked")
        self.assertTrue(
            any("ENTRY ORDER SUBMITTED" in m for m in rpc.messages),
            "the entry itself should still be notified",
        )

    def test_clearing_the_breaker_announces_once(self):
        """Inverse edge: the operator learns entries resumed, exactly once."""
        w, _, rpc = self._blocked_worker()
        w._process_locked()
        self.assertEqual(len(rpc.messages), 1)
        # Three losses clear: the breaker resets (as /reset_breaker does).
        w.risk_manager.reset_circuit_breaker()   # the /reset_breaker path
        w._last_entry_candle_ms[PAIR] = 0
        w._process_locked()
        cleared = [m for m in rpc.messages if "cleared" in m.lower()]
        self.assertEqual(len(cleared), 1, f"expected one clear notice: {rpc.messages}")
        w._last_entry_candle_ms[PAIR] = 0
        w._process_locked()
        self.assertEqual(
            len([m for m in rpc.messages if "cleared" in m.lower()]), 1,
            "the clear notice must not repeat",
        )

    def test_protection_block_also_marks_the_candle(self):
        ex = _LoopExchange(_candles(breakout_close=85.0), last=85.0)
        w = _worker(ex)
        w.rpc_manager = _Rpc()
        w._protection_failures.add(PAIR)
        w._process_locked()
        self.assertEqual(w._last_entry_candle_ms.get(PAIR), LAST_CLOSED_MS)


if __name__ == "__main__":
    unittest.main()