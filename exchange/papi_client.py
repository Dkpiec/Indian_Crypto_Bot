"""
Native Binance HTTP client with dual-endpoint routing.
- Authenticated trading/account endpoints → https://papi.binance.com/papi/v1/*
- Public market data (klines, ticker) → https://fapi.binance.com/fapi/v1/*

The papi gateway only serves portfolio-margin account/order endpoints.
Public market data does NOT exist on papi and must stay on fapi.
"""

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional
from urllib.parse import urlencode

import requests

logger = logging.getLogger(__name__)

# Binance error codes that are transient / rate-limit related and worth a retry.
RETRYABLE_STATUS = {429, 418, 500, 502, 503, 504}


def _mask_signature(query_string: str) -> str:
    """Remove signature/timestamp from a signed query string for logging.

    The signed URL must never be written to logs verbatim: it carries the
    HMAC signature and API key context, which are secrets.
    """
    import re
    # Drop the signature value but keep a placeholder so param presence is visible
    masked = re.sub(r"(signature=)[^&]*", r"\1<redacted>", query_string)
    return masked


def _binance_error_detail(resp: requests.Response) -> str:
    """Extract Binance's {code, msg} body from an error response when present."""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            code = payload.get("code")
            msg = payload.get("msg")
            if code is not None or msg is not None:
                return f" binance_code={code} binance_msg={msg!r}"
    except Exception:
        pass
    return ""


class PapiClient:
    """
    Dual-endpoint HTTP client for Binance.

    - Authenticated calls (account, positionRisk, order, openOrders) → papi
    - Public market data (klines, ticker/price) → fapi (no auth required)

    Signed requests sync their timestamp against the exchange server
    (see sync_server_time) to absorb host clock skew — the most common
    cause of 100% order rejection (-1021 timestamp outside recvWindow).
    """

    PAPI_BASE = "https://papi.binance.com/papi/v1"
    # USDT-M futures under portfolio margin use /papi/v1/um/* sub-path
    PAPI_UM_BASE = "https://papi.binance.com/papi/v1/um"
    FAPI_BASE = "https://fapi.binance.com/fapi/v1"

    # Endpoints routed to papi root (/papi/v1/*) — account-level queries
    PAPI_ROOT_PATHS = {
        "/account",
        "/time",
    }

    # Endpoints routed to papi UM sub-path (/papi/v1/um/*) — USDT-M futures trading
    PAPI_UM_PATHS = {
        "/order",
        "/openOrders",
        "/positionRisk",
        "/algo/order",
    }

    # Endpoints that exist ONLY on fapi (public market data)
    FAPI_ONLY_PATHS = {
        "/klines",
        "/ticker/price",
        "/ticker/24hr",
    }

    # Endpoints that don't exist on papi for portfolio margin accounts — mock them
    MOCK_ENDPOINTS = {
        "/positionSide/dual": {"dualSidePosition": False},
        "/multiAssetsMargin": {"multiAssetsMargin": False},
        "/leverageBracket": [],
    }

    def __init__(self, api_key: str, secret_key: str, recv_window: int = 30000):
        self.api_key = api_key
        self.secret_key = secret_key.encode("utf-8")
        self.recv_window = recv_window
        self.session = requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": api_key})
        self._last_request_time = 0.0
        self._min_interval = 0.1
        # Offset between local clock and exchange server (ms), set by sync_server_time().
        # time_offset_ms is kept (not offset_ms) for compatibility with callers.
        self.time_offset_ms = 0
        self._server_time_warned = False
        # Cache of exchange_info filters per symbol, populated lazily so that
        # quantity/price can be rounded to the LOT_SIZE / PRICE_TICK step.
        # Without this, a raw float like 0.5364058424702716 is rejected with
        # -1111 "Precision is over the maximum defined for this asset".
        self._filters_cache: dict = {}
        self._filters_loaded = False

    # ── Exchange-info / lot-size helpers ──

    def _load_exchange_info_filters(self) -> dict:
        """Load per-symbol LOT_SIZE / PRICE_TICK filters from a LOCAL data file.

        The papi gateway exposes no public market-data endpoints (/exchangeInfo,
        /klines, /ticker all 404 there), and this application must use papi
        only — no fapi. So the filters ship as a static file
        (data/papi_filters.json), captured once and refreshed by a manual
        step, not a live network call. Missing/unknown symbols yield no
        rounding (safe: the exchange rejects a bad-precision order, same as
        before) so order placement is never blocked.
        """
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "papi_filters.json")
        index: dict = {}
        try:
            with open(path, "r") as fh:
                index = json.load(fh)
            if not isinstance(index, dict):
                index = {}
            self._filters_loaded = True
        except FileNotFoundError:
            logger.warning(f"No local papi filters file at {path}; skipping precision rounding.")
        except Exception as e:
            logger.warning(f"Failed to load papi filters from {path}: {e}")
        return index

    def get_symbol_filters(self, papi_symbol: str) -> dict:
        """Return {stepSize, tickSize, minQty, maxQty} for a papi symbol.

        Lazily loads the LOCAL filter file once, then looks up the exact
        symbol. Returns {} (no rounding) when the symbol has no known
        filters or the load failed — order placement is never blocked.
        """
        if papi_symbol in self._filters_cache:
            return self._filters_cache[papi_symbol]
        if not self._filters_loaded:
            self._filters_cache = self._load_exchange_info_filters()
        return self._filters_cache.get(papi_symbol, {})

    @staticmethod
    def round_step(value: float, step: str) -> float:
        """Round *value* down to the nearest multiple of *step*.

        Uses decimal arithmetic so stepSize values like '0.00010000' (8
        decimals) are handled exactly — float math would round-trip and
        leave spurious digits. Returns value unchanged if step is empty.
        """
        if value is None or not step:
            return value
        try:
            from decimal import Decimal, ROUND_DOWN
            d = Decimal(str(value))
            s = Decimal(str(step))
            return float((d / s).quantize(Decimal("1"), rounding=ROUND_DOWN) * s)
        except Exception:
            return value


    # ── Time sync (clock skew protection) ──

    def sync_server_time(self, max_skew_ms: int = 25000) -> int:
        """Sync local timestamp offset against the exchange server.

        Host clock drift (NTP out, container host with wrong date, etc.) is
        the classic root cause of every signed order failing with 400
        (-1021 timestamp outside recvWindow). We fetch /time (unsigned, free)
        from fapi, compute the skew, and apply it to every signed request's
        timestamp so orders are stamped with *server* time, not host time.

        Returns the measured skew in milliseconds (server - local), positive
        meaning the host clock is behind. Logs a loud warning when the skew
        is large enough to matter.
        """
        try:
            local_ms = int(time.time() * 1000)
            resp = self.session.get(f"{self.FAPI_BASE}/time", timeout=10)
            resp.raise_for_status()
            server_ms = int(resp.json()["serverTime"])
            skew = server_ms - local_ms
            self.time_offset_ms = skew
            if abs(skew) > max_skew_ms:
                logger.warning(
                    f"CLOCK SKEW: exchange server is {skew:+d} ms vs host clock "
                    f"(server={server_ms}, local={local_ms}). Signed requests are "
                    f"now stamped with server time. Fix NTP on the host: date is off."
                )
            else:
                logger.debug(f"Server time synced, skew={skew:+d} ms")
            return skew
        except Exception as e:
            logger.warning(f"Could not sync exchange server time: {e}")
            self.time_offset_ms = 0
            return 0

    @property
    def offset_ms(self) -> int:
        return self.time_offset_ms

    def _now_ms(self) -> int:
        """Current time in ms, adjusted by the measured server offset."""
        return int(time.time() * 1000) + self.time_offset_ms

    def _route_base_url(self, path: str) -> str:
        """Route to correct base URL based on endpoint type."""
        if path in self.PAPI_UM_PATHS:
            return self.PAPI_UM_BASE
        if path in self.PAPI_ROOT_PATHS:
            return self.PAPI_BASE
        if path in self.FAPI_ONLY_PATHS:
            return self.FAPI_BASE
        # Default: papi root for unknown authenticated endpoints
        return self.PAPI_BASE

    def signed_request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        signed: bool = True,
        max_retries: int = 2,
    ) -> Any:
        """
        Make a request to the correct base URL with optional HMAC signing.

        Retries only transient failures (network errors, 429/418/5xx) with
        backoff. A 4xx from a signed POST is a *rejected order* — retrying it
        blindly can double-fill, so non-rate-limit 4xx is NOT retried.

        Args:
            method: HTTP method (GET, POST, DELETE)
            path: Endpoint path (e.g., "/account", "/klines")
            params: Query parameters
            body: JSON body for POST requests
            signed: Whether to sign the request (False for public endpoints)
            max_retries: Number of retries for transient failures
        """
        # Check if this endpoint should be mocked
        if path in self.MOCK_ENDPOINTS:
            logger.debug(f"Returning mock response for {path}")
            return self.MOCK_ENDPOINTS[path]

        # Rate limiting
        elapsed = time.time() - self._last_request_time
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)

        base_url = self._route_base_url(path)
        params = dict(params or {})

        if signed:
            params["timestamp"] = str(self._now_ms())
            params["recvWindow"] = str(self.recv_window)
            query_string = urlencode(params)
            signature = hmac.new(
                self.secret_key, query_string.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            params["signature"] = signature
            # Keep a copy of the signed query string for safe logging (mask signature)
            safe_qs = _mask_signature(query_string + "&" + urlencode({"signature": "***"})) if signed else ""

        url = f"{base_url}{path}"

        safe_qs = ""
        attempt = 0
        while True:
            attempt += 1
            try:
                if method.upper() == "GET":
                    resp = self.session.get(url, params=params, timeout=30)
                elif method.upper() == "POST":
                    resp = self.session.post(url, params=params, json=body, timeout=30)
                elif method.upper() == "DELETE":
                    resp = self.session.delete(url, params=params, timeout=30)
                else:
                    raise ValueError(f"Unsupported HTTP method: {method}")

                self._last_request_time = time.time()

                if resp.ok:
                    return resp.json()

                status = resp.status_code
                detail = _binance_error_detail(resp)
                if signed and status == 400 and detail and ("-1021" in detail or "-2018" in detail):
                    # Timestamp or signature rejection — likely clock skew we
                    # haven't caught yet. Re-sync once and retry without
                    # re-signing the same timestamp.
                    if not self._server_time_warned and attempt == 1:
                        logger.warning(
                            "Timestamp/signature rejected (-1021/-2018); "
                            "re-syncing server time before retrying."
                        )
                        self._server_time_warned = True
                        self.sync_server_time()
                        params["timestamp"] = str(self._now_ms())
                        q2 = urlencode(params)
                        s2 = hmac.new(
                            self.secret_key, q2.encode("utf-8"), hashlib.sha256
                        ).hexdigest()
                        params["signature"] = s2
                        continue
                    logger.error(
                        f"Request failed: {method} {path} status={status}{detail} "
                        f"(params: {safe_qs if signed else params})"
                    )
                    resp.raise_for_status()

                # Decide retry on transient codes only
                if status in RETRYABLE_STATUS and attempt <= max_retries:
                    wait = 2 ** (attempt - 1)
                    logger.warning(
                        f"Transient {status} on {method} {path}{detail}; retrying in {wait}s "
                        f"(attempt {attempt}/{max_retries})"
                    )
                    time.sleep(wait)
                    continue

                logger.error(
                    f"Request failed: {method} {path} status={status}{detail} "
                    f"(params: {safe_qs if signed else params})"
                )
                resp.raise_for_status()

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                detail = _binance_error_detail(e.response) if e.response is not None else ""
                if status in RETRYABLE_STATUS and attempt <= max_retries:
                    wait = 2 ** (attempt - 1)
                    logger.warning(
                        f"HTTP {status} transient on {method} {path}; retry in {wait}s "
                        f"(attempt {attempt}/{max_retries}){detail}"
                    )
                    time.sleep(wait)
                    continue
                logger.error(f"Request failed: {method} {path} status={status}{detail}")
                raise
            except requests.exceptions.RequestException as e:
                if attempt <= max_retries:
                    wait = 2 ** (attempt - 1)
                    logger.warning(
                        f"Network error on {method} {path}: {e}; retry in {wait}s "
                        f"(attempt {attempt}/{max_retries})"
                    )
                    time.sleep(wait)
                    continue
                logger.error(f"Request error: {method} {path}: {e}")
                raise

    def get_account(self) -> dict:
        """GET /account (papi, signed) — returns account equity, margin, status."""
        return self.signed_request("GET", "/account", signed=True)

    def get_position_risk(self, symbol: Optional[str] = None) -> list:
        """GET /um/positionRisk (papi UM sub-path, signed) — returns open USDT-M positions.
        Portfolio Margin accounts store positions under /papi/v1/um/*, not /papi/v1/*.
        Failures propagate (no silent empty list) so callers can distinguish
        'no positions' from 'auth broken / network down'."""
        params = {"symbol": symbol} if symbol else {}
        return self.signed_request("GET", "/positionRisk", params=params, signed=True)

    def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 500,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> list:
        """GET /klines (fapi, unsigned) — returns OHLCV candle data."""
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return self.signed_request("GET", "/klines", params=params, signed=False)

    def get_ticker_price(self, symbol: Optional[str] = None) -> Any:
        """GET /ticker/price (fapi, unsigned) — returns latest price(s)."""
        params = {"symbol": symbol} if symbol else {}
        return self.signed_request("GET", "/ticker/price", params=params, signed=False)

    def get_ticker_24hr(self, symbol: Optional[str] = None) -> Any:
        """GET /ticker/24hr (fapi, unsigned) — 24h stats incl. quoteVolume.

        Free public market data; routes to fapi like /klines. The entry
        liquidity gate needs quoteVolume and papi exposes no market data.
        """
        params = {"symbol": symbol} if symbol else {}
        return self.signed_request("GET", "/ticker/24hr", params=params, signed=False)

    def create_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        quantity: float,
        price: Optional[float] = None,
        time_in_force: Optional[str] = None,
        stop_price: Optional[float] = None,
        reduce_only: bool = False,
        new_client_order_id: Optional[str] = None,
    ) -> dict:
        """POST /order (papi, signed) — place a new order.
        Binance Portfolio Margin API requires positionSide=BOTH for
        accounts with hedge mode disabled (the default for most papi accounts).
        Always pass new_client_order_id so retries are idempotent.
        Quantity/price are rounded to the symbol's LOT_SIZE stepSize and
        PRICE_TICK tickSize (fetched + cached from /exchangeInfo) so the
        order is not rejected with -1111 precision errors.
        """
        allowed_types = {"LIMIT", "MARKET", "STOP_MARKET"}
        if order_type.upper() not in allowed_types:
            raise ValueError(f"Unsupported order type {order_type!r}")
        # Never submit raw values if symbol metadata is absent or invalid.
        filters = self.get_symbol_filters(symbol)
        if reduce_only and order_type.upper() in {"MARKET", "STOP_MARKET"}:
            # Emergency closes must remain possible if metadata is missing.
            if filters.get("stepSize"):
                quantity = self.round_step(quantity, filters["stepSize"])
            if quantity <= 0:
                raise ValueError(f"Invalid reduce-only close quantity for {symbol}")
        else:
            required = ("stepSize", "tickSize", "minQty")
            if any(not filters.get(key) for key in required):
                raise ValueError(f"Incomplete exchange filters for {symbol}; refusing live order")
            quantity = self.round_step(quantity, filters["stepSize"])
            if price is not None:
                price = self.round_step(price, filters["tickSize"])
            if quantity <= 0 or quantity < float(filters["minQty"]):
                raise ValueError(f"Order quantity {quantity} is below minQty for {symbol}")
            if filters.get("maxQty") and quantity > float(filters["maxQty"]):
                raise ValueError(f"Order quantity {quantity} exceeds maxQty for {symbol}")
        allowed_types = {"LIMIT", "MARKET", "STOP_MARKET"}
        if order_type.upper() not in allowed_types:
            raise ValueError(f"Unsupported order type {order_type!r}")
        if order_type.upper() == "LIMIT" and (price is None or not time_in_force):
            raise ValueError("LIMIT order requires price and time_in_force")
        if order_type.upper() == "STOP_MARKET" and stop_price is None:
            raise ValueError("STOP_MARKET order requires stop_price")
        if order_type.upper() != "LIMIT" and time_in_force:
            raise ValueError(f"time_in_force is invalid for {order_type.upper()}")
        if order_type.upper() == "STOP_MARKET" and not reduce_only:
            raise ValueError("STOP_MARKET entries are disabled; protective stops must be reduce-only")
        if order_type.upper() == "STOP_MARKET" and price is not None:
            raise ValueError("STOP_MARKET order must not specify price")
        if reduce_only and not new_client_order_id:
            raise ValueError("reduce-only order requires a client order id")
        if not reduce_only and not new_client_order_id:
            raise ValueError("Order requires a client order id")
        if order_type.upper() == "STOP_MARKET" and stop_price is not None:
            if not filters.get("tickSize"):
                raise ValueError(f"Missing tickSize for protective stop on {symbol}")
            stop_price = self.round_step(stop_price, filters["tickSize"])
            if side.upper() == "SELL" and stop_price >= float(filters.get("markPrice", float("inf"))):
                logger.warning("Protective stop for %s is at/above mark; exchange may reject or trigger immediately", symbol)
        if order_type.upper() == "MARKET" and price is not None:
            raise ValueError("MARKET order must not specify price")
        params = {
            "symbol": symbol,
            "side": side.upper(),
            "type": order_type.upper(),
            "quantity": quantity,
            "positionSide": "BOTH",
        }
        if price is not None:
            params["price"] = price
        if time_in_force:
            params["timeInForce"] = time_in_force
        if stop_price is not None:
            params["stopPrice"] = stop_price
        if reduce_only:
            params["reduceOnly"] = "true"
        if new_client_order_id:
            params["newClientOrderId"] = new_client_order_id
        return self.signed_request("POST", "/order", params=params, signed=True)

    def create_um_algo_order(
        self,
        symbol: str,
        side: str,
        stop_price: float,
        client_algo_id: str,
    ) -> dict:
        """Place a close-all conditional UM stop-market algo order via PAPI."""
        filters = self.get_symbol_filters(symbol)
        if not filters.get("tickSize"):
            raise ValueError(f"Missing tickSize for conditional order {symbol}")
        stop_price = self.round_step(stop_price, filters["tickSize"])
        if stop_price <= 0:
            raise ValueError(f"Invalid trigger price for conditional order {symbol}")
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": side.upper(),
            "type": "STOP_MARKET",
            "triggerPrice": stop_price,
            "workingType": "MARK_PRICE",
            "closePosition": "true",
            "positionSide": "BOTH",
            "clientAlgoId": client_algo_id,
        }
        return self.signed_request("POST", "/algo/order", params=params, signed=True)

    def cancel_um_algo_order(
        self, symbol: str, algo_id: Optional[int] = None,
        client_algo_id: Optional[str] = None,
    ) -> dict:
        """Cancel a conditional UM algo order."""
        if algo_id is None and not client_algo_id:
            raise ValueError("algo_id or client_algo_id is required")
        params: dict[str, Any] = {"symbol": symbol}
        if algo_id is not None:
            params["algoId"] = str(algo_id)
        if client_algo_id:
            params["clientAlgoId"] = client_algo_id
        return self.signed_request("DELETE", "/algo/order", params=params, signed=True)

    def cancel_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict:
        """DELETE /order (papi, signed) — cancel an open order."""
        params = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if orig_client_order_id:
            params["origClientOrderId"] = orig_client_order_id
        return self.signed_request("DELETE", "/order", params=params, signed=True)

    def get_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict:
        """GET /order (papi, signed) — query order status."""
        params = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if orig_client_order_id:
            params["origClientOrderId"] = orig_client_order_id
        return self.signed_request("GET", "/order", params=params, signed=True)

    def get_open_orders(self, symbol: Optional[str] = None) -> list:
        """GET /openOrders (papi, signed) — list open orders."""
        params = {"symbol": symbol} if symbol else {}
        return self.signed_request("GET", "/openOrders", params=params, signed=True)

    def get_server_time(self) -> int:
        """GET /time (fapi, unsigned) — exchange server time in ms."""
        resp = self.session.get(f"{self.FAPI_BASE}/time", timeout=10)
        resp.raise_for_status()
        return int(resp.json()["serverTime"])

    def ping(self) -> dict:
        """GET /ping (fapi, unsigned) — test connectivity."""
        resp = self.session.get(f"{self.FAPI_BASE}/ping", timeout=10)
        resp.raise_for_status()
        return resp.json()

    def close(self):
        """Close the underlying HTTP session."""
        self.session.close()
