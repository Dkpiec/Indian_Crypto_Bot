"""Risk-state persistence: the breakers must survive a restart.

Previously `_daily_pnl` / `_consecutive_losses` lived only in memory, so every
deploy reset both the daily-loss and consecutive-loss breakers — the losing
streak was forgotten exactly when it mattered.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.risk_manager import RiskManager


class _TmpState(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.path = os.path.join(self.dir, "risk_state.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _manager(self, **kwargs):
        kwargs.setdefault("state_path", self.path)
        return RiskManager(**kwargs)


class TestPersistenceRoundTrip(_TmpState):
    def test_losses_survive_a_restart(self):
        rm = self._manager(max_daily_loss_pct=5.0, max_consecutive_losses=3)
        rm.record_trade_result(-1.5)
        rm.record_trade_result(-0.75)

        revived = self._manager(max_daily_loss_pct=5.0, max_consecutive_losses=3)
        self.assertAlmostEqual(revived._daily_pnl, -2.25, places=6)
        self.assertEqual(revived._consecutive_losses, 2)

    def test_breaker_state_survives(self):
        rm = self._manager()
        rm._circuit_breaker_active = True
        rm._consecutive_losses = 3
        rm._save_state()

        revived = self._manager()
        self.assertTrue(revived._circuit_breaker_active)
        self.assertEqual(revived._consecutive_losses, 3)

    def test_winning_trade_clears_the_streak_on_disk(self):
        rm = self._manager()
        rm.record_trade_result(-1.0)
        rm.record_trade_result(+2.0)

        revived = self._manager()
        self.assertEqual(revived._consecutive_losses, 0)
        self.assertAlmostEqual(revived._daily_pnl, 1.0, places=6)

    def test_reset_clears_the_persisted_streak(self):
        rm = self._manager()
        rm.record_trade_result(-1.0)
        rm.reset_circuit_breaker()
        revived = self._manager()
        self.assertEqual(revived._consecutive_losses, 0)
        self.assertFalse(revived._circuit_breaker_active)


class TestStaleAndCorruptState(_TmpState):
    def test_previous_day_state_is_reset_on_load(self):
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        with open(self.path, "w") as fh:
            json.dump(
                {
                    "daily_pnl": -4.0,
                    "consecutive_losses": 3,
                    "circuit_breaker_active": True,
                    "last_reset_date": yesterday,
                },
                fh,
            )
        rm = self._manager()
        self.assertEqual(rm._daily_pnl, 0.0, "a new UTC day must clear the daily loss")
        self.assertEqual(rm._consecutive_losses, 0)
        self.assertFalse(rm._circuit_breaker_active)

    def test_same_day_state_is_kept(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with open(self.path, "w") as fh:
            json.dump(
                {"daily_pnl": -2.0, "consecutive_losses": 2,
                 "circuit_breaker_active": False, "last_reset_date": today},
                fh,
            )
        rm = self._manager()
        self.assertAlmostEqual(rm._daily_pnl, -2.0, places=6)
        self.assertEqual(rm._consecutive_losses, 2)

    def test_corrupt_file_does_not_block_boot(self):
        with open(self.path, "w") as fh:
            fh.write("{not json")
        rm = self._manager()
        self.assertEqual(rm._daily_pnl, 0.0)

    def test_unwritable_path_does_not_raise(self):
        rm = self._manager(state_path="/proc/definitely/not/writable/state.json")
        rm.record_trade_result(-1.0)  # must not raise
        self.assertAlmostEqual(rm._daily_pnl, -1.0, places=6)

    def test_no_state_path_still_works(self):
        rm = RiskManager(state_path=None)
        rm.record_trade_result(-1.0)
        self.assertAlmostEqual(rm._daily_pnl, -1.0, places=6)


class TestRegimeGateIsNotDeadByDefault(_TmpState):
    def test_adx_gate_disabled_by_default(self):
        """The gate must be OFF explicitly (0), not silently dead at 25."""
        rm = self._manager()
        self.assertEqual(rm.min_adx_for_entry, 0.0)
        ok, _ = rm.check_regime_filter(adx=None)
        self.assertTrue(ok)

    def test_adx_gate_works_when_enabled(self):
        rm = self._manager(min_adx_for_entry=25.0)
        weak, reason = rm.check_regime_filter(adx=12.0)
        self.assertFalse(weak, "a choppy market must be vetoed when the gate is on")
        self.assertIn("ADX", reason)
        strong, _ = rm.check_regime_filter(adx=31.0)
        self.assertTrue(strong)


class TestStatusSurface(_TmpState):
    def test_status_reports_persisted_values(self):
        rm = self._manager()
        rm.record_trade_result(-1.25)
        status = rm.status
        self.assertAlmostEqual(status["daily_pnl"], -1.25, places=6)
        self.assertEqual(status["consecutive_losses"], 1)


if __name__ == "__main__":
    unittest.main()