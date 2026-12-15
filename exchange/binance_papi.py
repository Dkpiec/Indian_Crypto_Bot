"""
High-level Binance papi exchange interface.
Wraps PapiClient with standardized method signatures.
All methods speak papi natively — no CCXT, no fapi.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from .papi_client import PapiClient

logger = logging.getLogger(__name__)


class BinancePapiExchange:
    """Exchange interface compatible with Indian_Crypto_Bot trading loop."""

    def __init__(self, api_key: str, secret_key: str, dry_run: bool = False):
        self.dry_run = dry_run
        self._client = PapiClient(api_key, secret_key) if not dry_run else None
        self._time_offset_ms = 0

    @property
    def name(self) -> str:
        return "binance_papi"

    def startup(self) -> None:
        """Sync time offset with exchange server, then verify connectivity.

        sync_server_time absorbs host clock skew — the #1 cause of 100%
        signed-order rejection (-1021 timestamp outside recvWindow).
        """
        if self.dry_run or self._client is None:
            return
        try:
            self._client.sync_server_time()
        except Exception as e:
            logger.warning(f"Server time sync failed (will use host clock): {e}")
        try:
            self._client.ping()
            logger.info("Papi connectivity verified")
        except Exception as e:
            logger.warning(f"Papi ping failed (non-fatal): {e}")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    # ── Market Data ──

    def fetch_ohlcv(
        self, symbol: str, timeframe: str, limit: int = 500
    ) -> list[list]:
        """
        Fetch OHLCV candles. Returns [[timestamp, open, high, low, close, volume], ...].
        Symbol format: TRXUSDT (no slash, no :USDT suffix for papi).
        """
        if self._client is None:
            return []
        papi_symbol = self._to_papi_symbol(symbol)
        interval = self._to_papi_interval(timeframe)
        raw = self._client.get_klines(papi_symbol, interval, limit=limit)
        return [
            [
                int(c[0]),       # timestamp ms
                float(c[1]),     # open
                float(c[2]),     # high
                float(c[3]),     # low
                float(c[4]),     # close
                float(c[5]),     # volume
            ]
            for c in raw
        ]

    def fetch_ticker(self, symbol: str) -> dict:
        """Fetch latest ticker price.

        Includes 24h changePercent when the exchange provides it (used by
        RiskManager.check_regime_filter as a trend gate).

        NOTE: this endpoint carries no volume field — use fetch_24h_volume()
        for the liquidity gate. Reading quoteVolume off this dict silently
        yields 0 and vetoes every entry.
        """
        if self._client is None:
            return {"symbol": symbol, "last": 0.0, "changePercent": 0.0}
        papi_symbol = self._to_papi_symbol(symbol)
        data = self._client.get_ticker_price(papi_symbol)
        if isinstance(data, list):
            data = data[0] if data else {}
        last = float(data.get("price", 0))
        change = float(data.get("priceChangePercent", 0) or data.get("changePercent", 0) or 0)
        return {"symbol": symbol, "last": last, "changePercent": change}

    def fetch_24h_volume(self, symbol: str) -> float | None:
        """Return 24h USDT quote volume for *symbol*, or None if unknown.

        None means "could not be measured" and the liquidity gate skips it.
        Returning 0 instead would veto every entry — which is exactly what
        happened while this data was read from the price-only ticker.
        """
        if self._client is None:
            return None
        try:
            papi_symbol = self._to_papi_symbol(symbol)
            data = self._client.get_ticker_24hr(papi_symbol)
            if isinstance(data, list):
                data = data[0] if data else {}
            raw = (data or {}).get("quoteVolume")
            if raw is None:
                return None
            return float(raw)
        except Exception as exc:
            logger.warning(f"24h volume unavailable for {symbol}: {exc}")
            return None

    # ── Account & Balance ──

    def fetch_balance(self) -> dict:
        """
        Fetch account balance from papi /account endpoint.
        Returns CCXT-compatible balance dict with USDT keys.
        """
        if self.dry_run or self._client is None:
            return {"USDT": {"free": 1000.0, "used": 0.0, "total": 1000.0}}

        account = self._client.get_account()
        equity = float(account.get("accountEquity", 0))
        used = float(account.get("accountInitialMargin", 0))
        free = equity - used

        logger.debug(f"Balance: equity={equity}, used={used}, free={free}")
        return {
            "info": account,
            "USDT": {"free": free, "used": used, "total": equity},
            "free": {"USDT": free},
            "used": {"USDT": used},
            "total": {"USDT": equity},
        }

    def fetch_positions(self, symbol: Optional[str] = None) -> list[dict]:
        """Fetch open positions from papi /positionRisk.

        Raises on failure — the worker distinguishes 'no positions' from
        'position query broken' by catching here. (Previously the silent
        [] made /positions and exits report false negatives when auth
        was down.)"""
        if self.dry_run or self._client is None:
            return []
        papi_symbol = self._to_papi_symbol(symbol) if symbol else None
        return self._client.get_position_risk(papi_symbol)

    # ── Order Management ──

    def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: Optional[float] = None,
        time_in_force: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id: Optional[str] = None,
        stop_price: Optional[float] = None,
    ) -> dict:
        """Place an order on papi.

        ``client_order_id`` is forwarded as newClientOrderId so retries of
        the same logical order are idempotent on the exchange side."""
        if self.dry_run or self._client is None:
            logger.info(f"[DRY RUN] {side} {amount} {symbol} @ {price}")
            return {"id": "dry_run", "status": "simulated"}

        papi_symbol = self._to_papi_symbol(symbol)
        return self._client.create_order(
            symbol=papi_symbol,
            side=side,
            order_type=order_type,
            quantity=amount,
            price=price,
            time_in_force=time_in_force,
            stop_price=stop_price,
            reduce_only=reduce_only,
            new_client_order_id=client_order_id,
        )

    def create_conditional_stop_order(
        self,
        symbol: str,
        side: str,
        stop_price: float,
        client_algo_id: Optional[str] = None,
    ) -> dict:
        """Place a conditional UM stop-market order through PAPI."""
        if self.dry_run or self._client is None:
            logger.info(f"[DRY RUN] {side} stop-market {quantity} {symbol} @ {stop_price}")
            return {"algoId": "dry_run", "status": "simulated"}
        papi_symbol = self._to_papi_symbol(symbol)
        return self._client.create_um_algo_order(
            symbol=papi_symbol,
            side=side,
            stop_price=stop_price,
            client_algo_id=client_algo_id or "",
        )

    def cancel_conditional_stop_order(
        self,
        symbol: str,
        algo_id: Optional[int] = None,
        client_algo_id: Optional[str] = None,
    ) -> dict:
        """Cancel a conditional UM stop-market order through PAPI."""
        if self.dry_run or self._client is None:
            return {"algoId": algo_id or "dry_run", "status": "cancelled_simulated"}
        return self._client.cancel_um_algo_order(
            symbol=self._to_papi_symbol(symbol),
            algo_id=algo_id,
            client_algo_id=client_algo_id,
        )

    def cancel_order(self, order_id: int, symbol: str) -> dict:
        """Cancel an open order."""
        if self.dry_run or self._client is None:
            return {"id": order_id, "status": "cancelled_simulated"}
        papi_symbol = self._to_papi_symbol(symbol)
        return self._client.cancel_order(papi_symbol, order_id=order_id)

    def fetch_order(self, order_id: int, symbol: str) -> dict:
        """Query order status."""
        if self.dry_run or self._client is None:
            return {"id": order_id, "status": "simulated"}
        papi_symbol = self._to_papi_symbol(symbol)
        return self._client.get_order(papi_symbol, order_id=order_id)

    def fetch_open_orders(self, symbol: Optional[str] = None) -> list[dict]:
        """List all open orders."""
        if self.dry_run or self._client is None:
            return []
        papi_symbol = self._to_papi_symbol(symbol) if symbol else None
        return self._client.get_open_orders(papi_symbol)

    # ── Helpers ──

    def get_symbol_filters(self, symbol: str) -> dict:
        """Per-symbol LOT_SIZE / PRICE_TICK filters via the papi client.

        Keys: stepSize, tickSize, minQty, maxQty. Empty dict when the
        symbol has no known filters or the local filter file is absent.
        """
        if self._client is None:
            return {}
        papi_symbol = self._to_papi_symbol(symbol)
        return self._client.get_symbol_filters(papi_symbol)

    def get_min_quantity(self, symbol: str) -> Optional[float]:
        """Minimum order quantity for a symbol, or None when unknown."""
        f = self.get_symbol_filters(symbol)
        if f.get("minQty"):
            return float(f["minQty"])
        return None

    @staticmethod
    def _to_papi_symbol(symbol: str) -> str:
        """Convert 'TRX/USDT:USDT' → 'TRXUSDT' for papi API calls."""
        return symbol.replace("/", "").replace(":USDT", "").replace(":BTC", "")

    @staticmethod
    def _to_papi_interval(timeframe: str) -> str:
        """Convert timeframe strings to papi kline intervals."""
        mapping = {
            "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m",
            "30m": "30m", "1h": "1h", "2h": "2h", "4h": "4h",
            "6h": "6h", "8h": "8h", "12h": "12h", "1d": "1d",
            "3d": "3d", "1w": "1w", "1M": "1M",
        }
        return mapping.get(timeframe, timeframe)