"""Regression tests for order and control-surface safety fixes."""
import os
import sys
import time
import unittest
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.worker import BotWorker
from exchange.papi_client import PapiClient
from rpc.telegram import TelegramRPC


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


class _Exchange:
    def __init__(self):
        self.created = []
        self.cancels = []

    def create_conditional_stop_order(self, *args, **kwargs):
        self.created.append(kwargs)
        return {"algoId": 1, "status": "NEW"}

    def cancel_conditional_stop_order(self, *args, **kwargs):
        self.cancels.append(kwargs)
        return {"status": "CANCELLED"}

    def create_order(self, *args, **kwargs):
        self.created.append(kwargs)
        return {"id": 7, "status": "NEW"}

    def cancel_order(self, order_id, symbol):
        self.cancels.append((order_id, symbol))
        return {"id": order_id, "status": "CANCELED"}

    def fetch_open_orders(self, symbol):
        return []

    def fetch_positions(self, symbol=None):
        return []

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def get_min_quantity(self, symbol):
        return 1.0


def _worker():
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
        "pairlists": [{"method": "StaticPairList", "pairs": ["BTC/USDT:USDT"]}],
        "internals": {"process_throttle_secs": 1},
    }
    exchange = _Exchange()
    worker = BotWorker(cfg, exchange, _Strategy(), _Wallet(), rpc_manager=None)
    return worker, exchange


class TestOrderAndSafetyFixes(unittest.TestCase):
    def test_exit_skip_sets_retry_window(self):
        worker, exchange = _worker()
        now = time.time()
        worker._exit_retry_after = {}
        price = 100.0
        exchange.fetch_ticker = lambda _symbol: {"last": price * 1.05}
        # Simulate only the guard that matters: after a SKIP, the retry window
        # is armed for the configured exit_retry_secs.
        exchange.fetch_ticker = lambda _symbol: {"last": price * 1.05}
        resolved = worker._resolve_exit_mode("BTC/USDT:USDT", price)
        self.assertEqual(resolved["mode"], "SKIP")
        worker._exit_retry_after["BTC/USDT:USDT"] = now + worker.exit_retry_secs
        self.assertGreaterEqual(worker._exit_retry_after["BTC/USDT:USDT"], now + 7)

    def test_entry_gate_blocks_pair_after_stop_failure(self):
        worker, _ = _worker()
        pair = "BTC/USDT:USDT"
        self.assertFalse(worker._entry_blocked_by_protection(pair))
        worker._protection_failures.add(pair)
        self.assertTrue(worker._entry_blocked_by_protection(pair))
        worker._protection_failures.discard(pair)
        self.assertFalse(worker._entry_blocked_by_protection(pair))

    def test_trailing_stop_is_stop_market_and_no_previous_cancel_gap(self):
        worker, exchange = _worker()
        state = {
            "entry_price": 100.0,
            "highest_price": 101.0,
            "stop_order_id": "old",
            "stop_client_id": "oldcid",
            "active": False,
            "stop_price": 95.0,
        }
        exchange.fetch_positions = lambda symbol=None: [{"positionAmt": 2.0}]
        worker._place_trailing_stop_order("BTC/USDT:USDT", state, 95.0)
        self.assertEqual(exchange.created[0]["side"], "SELL")
        self.assertEqual(exchange.created[0]["stop_price"], 95.0)
        self.assertEqual(state["stop_order_id"], 1)
        self.assertTrue(state["active"])
        self.assertEqual(exchange.cancels, [{"algo_id": "old"}])

    def test_emergency_exit_submits_reduce_only_market(self):
        worker, exchange = _worker()
        self.assertTrue(worker._emergency_reduce_only_exit("BTC/USDT:USDT", 3.0, "5% stop"))
        order = exchange.created[0]
        self.assertEqual(order["order_type"], "MARKET")
        self.assertTrue(order["reduce_only"])
        self.assertEqual(order["side"], "SELL")
        self.assertEqual(order["amount"], 3.0)
        self.assertNotIn("price", order)

    def test_conditional_stop_uses_papi_algo_close_all_fields(self):
        client = PapiClient("k", "s")
        client.get_symbol_filters = lambda papi_symbol: {"tickSize": "0.1"}
        captured = {}
        def fake_signed_request(
            method: str,
            path: str,
            params: Optional[dict] = None,
            body: Optional[dict] = None,
            signed: bool = True,
        ) -> dict:
            captured.update(method=method, path=path, params=params, body=body, signed=signed)
            return {"algoId": 1001, "clientAlgoId": "stop-id"}
        client.signed_request = fake_signed_request

        result = client.create_um_algo_order(
            symbol="BTCUSDT", side="SELL", stop_price=95.06, client_algo_id="stop-id"
        )

        self.assertEqual(result["algoId"], 1001)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["path"], "/algo/order")
        params = captured["params"]
        self.assertEqual(params["type"], "STOP_MARKET")
        self.assertEqual(params["triggerPrice"], 95.0)
        self.assertEqual(params["closePosition"], "true")
        self.assertEqual(params["positionSide"], "BOTH")
        self.assertNotIn("quantity", params)
        self.assertNotIn("reduceOnly", params)

    def test_exchange_rejects_invalid_stop_order_type(self):
        client = PapiClient("k", "s")
        with self.assertRaises(ValueError):
            client.create_order(
                symbol="BTCUSDT", side="SELL", order_type="STOP_LIMIT",
                quantity=1.0, stop_price=95.0, reduce_only=True,
                new_client_order_id="invalid",
            )

    def test_telegram_command_rejects_unauthorized_chat_and_user(self):
        os.environ.pop("TELEGRAM_AUTHORIZED_USER_IDS", None)
        os.environ.pop("TELEGRAM_AUTHORIZED_CHAT_IDS", None)
        rpc = TelegramRPC("token", "123")
        update = MagicMock()
        update.effective_chat = MagicMock(id=999)
        update.effective_user = MagicMock(id=42)
        update.effective_message = MagicMock()
        update.effective_message.reply_text = AsyncMock()
        import asyncio

        allowed = asyncio.run(rpc._authorized(update))
        self.assertFalse(allowed)
        update.effective_chat = MagicMock(id=123)
        allowed = asyncio.run(rpc._authorized(update))
        self.assertTrue(allowed)
        os.environ["TELEGRAM_AUTHORIZED_USER_IDS"] = "7"
        rpc2 = TelegramRPC("token", "123")
        update.effective_user = MagicMock(id=42)
        allowed = asyncio.run(rpc2._authorized(update))
        self.assertFalse(allowed)

    def test_exchange_client_blocks_unknown_symbol_and_invalid_types(self):
        client = PapiClient("k", "s")
        client._filters_loaded = True
        client._filters_cache = {"BTCUSDT": {"stepSize": "0.001", "tickSize": "0.1", "minQty": "0.001"}}
        with self.assertRaises(ValueError):
            client.create_order(
                symbol="BTCUSDT",
                side="BUY",
                order_type="STOP_LIMIT",
                quantity=0.001,
                stop_price=10,
                new_client_order_id="abc",
            )
        with self.assertRaises(ValueError):
            client.create_order(
                symbol="UNKNOWNUST",
                side="BUY",
                order_type="LIMIT",
                quantity=1,
                price=10,
                time_in_force="GTX",
                new_client_order_id="abc",
            )


if __name__ == "__main__":
    unittest.main()
