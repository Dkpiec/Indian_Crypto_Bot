"""Entry liquidity gate: volume must come from a real measurement.

Regression cover for a total trading blocker: the gate read quoteVolume off
fetch_ticker(), which is the price-only endpoint and never carries volume. The
value was therefore always 0, and check_liquidity() vetoed EVERY entry
("Low volume: 0 < 100000 USDT"). "Unknown" (None) must skip the gate; 0 must
still block, so a genuinely dead market is not tradable.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from exchange.binance_papi import BinancePapiExchange
from utils.risk_manager import RiskManager

PAIR = "TRX/USDT:USDT"


class _FakeClient:
    def __init__(self, payload=None, raises=None):
        self.payload = payload
        self.raises = raises
        self.calls = []

    def get_ticker_24hr(self, symbol=None):
        self.calls.append(symbol)
        if self.raises:
            raise self.raises
        return self.payload


def _exchange(client):
    ex = BinancePapiExchange("dummy", "dummy", dry_run=False)
    ex._client = client
    return ex


class TestFetch24hVolume(unittest.TestCase):
    def test_returns_quote_volume_as_float(self):
        client = _FakeClient({"symbol": "TRXUSDT", "quoteVolume": "123456789.5"})
        vol = _exchange(client).fetch_24h_volume(PAIR)
        self.assertEqual(vol, 123456789.5)
        self.assertIsInstance(vol, float)
        self.assertEqual(client.calls, ["TRXUSDT"], "must query the papi symbol")

    def test_handles_list_payload(self):
        client = _FakeClient([{"quoteVolume": "500000"}])
        self.assertEqual(_exchange(client).fetch_24h_volume(PAIR), 500000.0)

    def test_missing_field_is_unknown_not_zero(self):
        """0 would block every entry; None tells the gate to skip."""
        client = _FakeClient({"symbol": "TRXUSDT", "price": "0.27"})
        self.assertIsNone(_exchange(client).fetch_24h_volume(PAIR))

    def test_request_failure_is_unknown_not_zero(self):
        client = _FakeClient(raises=RuntimeError("network down"))
        self.assertIsNone(_exchange(client).fetch_24h_volume(PAIR))

    def test_no_client_is_unknown(self):
        ex = BinancePapiExchange("dummy", "dummy", dry_run=True)
        self.assertIsNone(ex.fetch_24h_volume(PAIR))


class TestLiquidityGateSemantics(unittest.TestCase):
    def setUp(self):
        self.rm = RiskManager(
            max_daily_loss_pct=5.0,
            max_consecutive_losses=3,
            min_volume_usdt=100000.0,
            max_spread_pct=0.5,
        )

    def test_unknown_volume_skips_the_gate(self):
        ok, reason = self.rm.check_liquidity(spread_pct=None, volume_usdt=None)
        self.assertTrue(ok, f"unknown volume must not veto an entry: {reason}")

    def test_zero_volume_blocks(self):
        ok, reason = self.rm.check_liquidity(spread_pct=None, volume_usdt=0.0)
        self.assertFalse(ok)
        self.assertIn("Low volume", reason)

    def test_healthy_volume_passes(self):
        ok, _ = self.rm.check_liquidity(spread_pct=None, volume_usdt=5_000_000.0)
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()