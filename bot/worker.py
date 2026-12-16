"""
Main trading loop worker for Indian_Crypto_Bot.
Runs the throttle cycle: fetch candles → run strategy → risk check → execute signals → update wallets.
"""

import logging
import os
import signal
import time
import uuid
from typing import Optional

import pandas as pd

from utils.risk_manager import RiskManager

logger = logging.getLogger(__name__)


def _client_order_id(prefix: str, symbol: str) -> str:
    """Build a Binance-valid newClientOrderId: 1-36 chars, alnum only.

    Binance rejects -4015 if the id exceeds 36 characters. The old format
    embedded a 13-digit millisecond candle timestamp, pushing long symbols
    (e.g. PENDLEUSDT) over the limit. This keeps a short, human-readable
    prefix + a truncated symbol tag + 8 hex of uuid4 — well under 36, still
    effectively collision-free for idempotent retries.
    """
    tag = symbol.replace("/", "").replace(":", "").replace(" ", "")[:8]
    uid = uuid.uuid4().hex[:10]
    oid = f"{prefix}{tag}{uid}"
    return oid[:36]


def _candle_ms(timeframe: str) -> int:
    """Timeframe string → candle duration in milliseconds (for max_hold_bars)."""
    import re
    m = re.match(r"(\d+)([mhdw])", timeframe)
    if not m:
        return 2 * 3600 * 1000  # default 2h
    n, unit = int(m.group(1)), m.group(2)
    factor_ms = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}[unit]
    return n * factor_ms


LONG = "long"
SHORT = "short"


def _entry_side(direction: str) -> str:
    """Order side that OPENS a position in `direction`."""
    return "SELL" if direction == SHORT else "BUY"


def _close_side(direction: str) -> str:
    """Order side that CLOSES a position in `direction`.

    A protective stop, a take-profit and an emergency exit are all "close"
    orders, so they must be BUY for a short — a SELL against a short increases
    it instead of protecting it.
    """
    return "BUY" if direction == SHORT else "SELL"


def _direction_from_position_amt(position_amt: float) -> Optional[str]:
    """Map a signed position size to a direction (None when flat)."""
    if position_amt > 0:
        return LONG
    if position_amt < 0:
        return SHORT
    return None


class BotWorker:
    """Core trading loop with state machine and heartbeat."""

    def __init__(self, config: dict, exchange, strategy, wallets, rpc_manager=None):
        self.config = config
        self.exchange = exchange
        self.strategy = strategy
        self.wallets = wallets
        self.rpc_manager = rpc_manager
        risk_conf = config.get("risk", {}) or {}
        # Breaker state is persisted only when a path is configured (risk.state_path
        # or RISK_STATE_PATH). Explicit beats implicit: a hardcoded default would
        # make every process — including test runs — share one file.
        risk_state_path = risk_conf.get("state_path") or os.environ.get("RISK_STATE_PATH")
        if risk_state_path:
            logger.info(f"Risk state persistence: {risk_state_path}")
        else:
            logger.warning(
                "No risk.state_path configured: daily-loss and consecutive-loss "
                "breakers will reset on restart"
            )
        self.risk_manager = RiskManager(
            max_daily_loss_pct=risk_conf.get("max_daily_loss_pct", 5.0),
            max_consecutive_losses=risk_conf.get("max_consecutive_losses", 3),
            # 0 (default) disables the ADX gate. It is explicit rather than
            # silently dead: the strategy now computes ADX, so a non-zero value
            # actually takes effect.
            min_adx_for_entry=risk_conf.get("min_adx_for_entry", 0.0),
            min_volume_usdt=risk_conf.get("min_volume_usdt", 100000.0),
            max_spread_pct=risk_conf.get("max_spread_pct", 0.5),
            state_path=risk_state_path,
        )

        self.state = "STOPPED"  # STOPPED | RUNNING
        self.throttle_secs = config.get("internals", {}).get("process_throttle_secs", 5)
        self.heartbeat_interval = config.get("internals", {}).get("heartbeat_interval", 60)
        self._last_heartbeat = 0.0
        self._running = False
        # Supervisor restart flag: when True the main-loop supervisor stops
        # restarting the worker thread instead of backing off forever.
        self._stop_forever = False
        # Set True by _handle_signal on SIGTERM/SIGINT. bot.main's supervisor
        # polls this to know it must release the Telegram token (cancel the
        # RPC) before the process exits, so the next container's start does
        # not hit a 409 Conflict against a still-polling old instance.
        self._stop_requested = False
        # Backoff between failed loop ticks — prevents a crash-loop when a
        # transient error (network, exchange 5xx) repeats every throttle second.
        self._error_backoff = 0

        # Signal dedup: a strategy signal lives on a *closed* candle. The same
        # candle must only ever be acted on once, otherwise the loop re-fires
        # the same entry every tick for up to 2h (the original bug: 144
        # duplicate attempts on UNI in 33 minutes).
        self._last_entry_candle_ms: dict[str, int] = {}
        self._last_exit_candle_ms: dict[str, int] = {}
        self._last_processed_exit_ms: dict[str, int] = {}
        # Per-pair cooldowns after a failed order: a failing pair stops
        # alerting + re-ordering for this many seconds instead of hammering
        # the exchange and Telegram every throttle tick.
        self._entry_cooldown_until: dict[str, float] = {}
        self._exit_cooldown_until: dict[str, float] = {}
        self._order_cooldown_secs = 300.0

        # Pairs from config
        pairlists = config.get("pairlists", [])
        self.pairs = []
        for pl in pairlists:
            if pl.get("method") == "StaticPairList":
                self.pairs.extend(pl.get("pairs", []))
        if not self.pairs:
            self.pairs = ["TRX/USDT:USDT"]

        # Position-sizing knobs. max_open_trades caps how many concurrent
        # positions the bot holds; when use_full_balance is set we split the
        # equity across that many equal slots instead of putting the whole
        # equity into every signal (the -2019 margin storm).
        trading_conf = config.get("trading", {})
        strategy_conf = config.get("strategy", {})
        self.max_open_trades = int(
            trading_conf.get("max_open_trades",
                             strategy_conf.get("max_open_trades", 4))
        )

        # Entry price-gate + limit-order knobs. On a closed-candle entry
        # signal the market has usually moved; we ALWAYS place a LIMIT at
        # the signal price (GTX) when the live price is within the max
        # deviation. If the live price has moved beyond entry_max_deviation_pct,
        # we SKIP the entry entirely. A resting GTX limit auto-cancels after
        # entry_limit_expires_secs and the next tick re-evaluates.
        self.entry_max_deviation_pct = float(
            trading_conf.get("entry_max_deviation_pct", 1.0)
        )
        self.entry_limit_expires_secs = int(
            trading_conf.get("entry_limit_expires_secs", 1800)
        )
        # Exit price-gate + limit-order knobs. Same logic for exits:
        # dev <= exit_max_deviation_pct -> LIMIT at exit signal price (GTX)
        # dev  > exit_max_deviation_pct -> SKIP the exit
        # A resting exit limit auto-cancels after exit_limit_expires_secs.
        self.exit_max_deviation_pct = float(
            trading_conf.get("exit_max_deviation_pct", 1.0)
        )
        self.exit_limit_expires_secs = int(
            trading_conf.get("exit_limit_expires_secs", 1800)
        )
        # Trailing stop-loss knobs. Uses STOP_LIMIT on Binance futures:
        # - trail_activation_pct: price must move favorably by this % before
        #   the trailing stop activates
        # - trail_distance_pct: once active, stop trails at this % below the
        #   highest price (for longs). 0 or negative = disabled.
        # - trail_limit_expires_secs: TTL for the STOP_LIMIT order (GTX).
        self.trail_activation_pct = float(
            trading_conf.get("trail_activation_pct", 1.0)
        )
        self.trail_distance_pct = float(
            trading_conf.get("trail_distance_pct", 1.5)
        )
        self.trail_limit_expires_secs = int(
            trading_conf.get("trail_limit_expires_secs", 3600)
        )
        self.exit_retry_secs = max(1, int(trading_conf.get("exit_retry_secs", 5)))
        # Breakeven floor for the trailing stop. Activation (1%) is smaller than
        # the trail distance (1.5%), so the first trail stop lands BELOW entry
        # and would stop a healthy winner out at a loss. The floor pins the
        # trail stop at (or above) entry plus this buffer, which also covers
        # round-trip taker fees (~0.05% per side).
        self.trail_breakeven_buffer_pct = float(
            trading_conf.get("trail_breakeven_buffer_pct", 0.1)
        )
        # Floor for the ATR-derived stop distance (R). A 1xATR stop on a 2h chart
        # can be a fraction of a percent — noise-level, and the take-profit is
        # sized from R, so a tiny R produces a target one wiggle reaches.
        self.min_stop_pct = float(trading_conf.get("min_stop_pct", 2.0))
        # Short side. Enabled by default because the strategy now emits
        # enter_short: an unhedged long-only book in a downtrend is just a slow
        # bleed. Set trading.allow_shorts: false to keep the book long-only.
        self.allow_shorts = bool(trading_conf.get("allow_shorts", True))
        # Hard stop distance as a percentage below entry. This is the single
        # source of truth for "how far may a position fall before we exit":
        # strategy.max_position_loss_pct when set, otherwise derived from the
        # strategy's own `stoploss`. A stoploss at/near -1.0 means "disabled"
        # in freqtrade terms and must not silently become a 99% stop.
        if strategy_conf.get("max_position_loss_pct") is not None:
            self.max_position_loss_pct = float(strategy_conf["max_position_loss_pct"])
        else:
            sl = getattr(strategy, "stoploss", None)
            sl_val = abs(float(sl)) * 100.0 if sl is not None else None
            if sl_val is not None and 0.0 < sl_val < 50.0:
                self.max_position_loss_pct = sl_val
            else:
                self.max_position_loss_pct = 5.0
                logger.warning(
                    "strategy.stoploss=%s is effectively disabled; using "
                    "max_position_loss_pct=%.2f%%",
                    sl,
                    self.max_position_loss_pct,
                )
        if not 0 < self.max_position_loss_pct < 100:
            raise ValueError("strategy.max_position_loss_pct must be between 0 and 100")
        self._exit_retry_after: dict[str, float] = {}
        self._risk_exit_inflight_until: dict[str, float] = {}
        self._protection_failures: set[str] = set()
        # Last risk-block reason we alerted on. The breaker is a state, not an
        # event: alerting whenever an entry is blocked meant one Telegram message
        # per pair, per candle, for as long as it stayed latched. None = not
        # currently blocked.
        self._breaker_alert_reason: str | None = None
        # Candle a stuck exit was last alerted for. The exit-skip branch re-runs
        # every exit_retry_secs while the exit cannot be placed; without this it
        # re-notified on every attempt.
        self._exit_skip_notified_ms: dict[str, int] = {}
        # Pairs whose take-profit exit has already been submitted for the
        # current position, so a slow fill is not submitted again every tick.
        self._tp_exit_submitted: set[str] = set()
        self._position_entry_prices: dict[str, float] = {}
        self._position_entry_ts: dict[str, int] = {}  # candle ms at entry, for max_hold_bars
        # Strategy params: read from the active strategy so config overrides
        # propagate. Used for the time-based exit and regime gating below.
        self.tp_r = float(getattr(strategy, "params", {}).get("tp_r", 4.0))
        self.max_hold_bars = int(getattr(strategy, "params", {}).get("max_hold_bars", 120))
        self.sl_atr_mult = float(getattr(strategy, "params", {}).get("sl_atr_mult", 1.0))
        self.atr_period = int(getattr(strategy, "params", {}).get("atr_period", 14))
        # Track signal limit orders so we can stop re-firing a still-resting
        # (unfilled) limit on the same candle — dedupe on the candle it was
        # placed for.
        self._open_signal_limit_ms: dict[str, int] = {}
        # The client_order_id of the currently-resting signal limit per pair,
        # so a later tick can verify via fetch_open_orders whether it is
        # still on the book (resting) or has filled / been cancelled.
        self._open_signal_limit_client_id: dict[str, str] = {}
        self._open_signal_limit_since: dict[str, float] = {}
        # Track resting exit limits for the same dedupe/verify logic.
        self._open_exit_limit_ms: dict[str, int] = {}
        self._open_exit_limit_client_id: dict[str, str] = {}
        self._open_exit_limit_since: dict[str, float] = {}
        # Trailing stop state per pair:
        #   entry_price: price at which position was opened
        #   highest_price: highest price since entry (for trailing)
        #   stop_order_id: exchange order ID of the STOP_LIMIT order
        #   stop_client_id: client order ID of the STOP_LIMIT order
        #   active: whether trailing stop has been activated
        self._trail_state: dict[str, dict] = {}

        # Signal handlers for graceful shutdown
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum, frame):
        # SIGTERM/SIGINT (Coolify restart, container kill, /stop). Set the
        # shutdown flag so BOTH the worker loop AND bot.main's supervisor
        # observe it. bot.main polls _stop_requested and, on seeing it,
        # cancels the Telegram RPC (releasing the polling token) BEFORE the
        # process exits — this is what prevents the next container's 409
        # Conflict on the shared Telegram bot token.
        logger.info(f"Received signal {signum}, shutting down gracefully")
        self._running = False
        self.state = "STOPPED"
        self._stop_requested = True

    def _open_position_count(self) -> int:
        """Number of currently open positions with non-zero contract size.

        Reads the exchange's positionRisk; on any failure returns a large
        number so we fail *closed* (no new entries) rather than open blind
        when we can't see current exposure.
        """
        try:
            positions = self.exchange.fetch_positions()
            count = 0
            for p in positions:
                try:
                    size = abs(float(p.get("positionAmt", 0) or 0))
                    if size > 0:
                        count += 1
                except (TypeError, ValueError):
                    continue
            return count
        except Exception as e:
            logger.warning(f"Could not read open positions ({e}); failing closed.")
            return 10**6

    # ------------------------------------------------------------------
    # Entry execution: live-price gate + market/limit selection
    # ------------------------------------------------------------------
    def _resolve_entry_mode(self, pair: str, signal_price: float) -> dict:
        """Pick how to enter at the signal price, using the live last price.

        Returns a dict:
          live_price : float  — latest last price (0.0 if unavailable)
          deviation  : float  — |live - signal| / signal, in percent
          mode       : str    — "LIMIT" | "SKIP"

        Decision (defaults from the trading config, see __init__):
          dev <= entry_max_deviation_pct    -> LIMIT at the signal price (GTX)
          dev  > entry_max_deviation_pct    -> SKIP (price moved too far)
        If the live price can't be read we SKIP the entry: the whole point of
        the gate is to avoid a blind MARKET fill when the price has moved, so
        a flaky ticker should fail toward *waiting* (retry on the next tick),
        not toward market-buying into a moved price.
        """
        try:
            ticker = self.exchange.fetch_ticker(pair)
            live_price = float(ticker.get("last", 0.0))
        except Exception as e:
            logger.warning(
                f"Could not read live price for {pair}; SKIPPING entry "
                f"(will retry on the next tick) to avoid a blind MARKET "
                f"fill: {e}"
            )
            live_price = 0.0

        if live_price <= 0.0:
            return {
                "live_price": 0.0,
                "deviation": 0.0,
                "mode": "SKIP",
            }

        deviation = (abs(live_price - signal_price) / signal_price) * 100.0

        if deviation <= self.entry_max_deviation_pct:
            mode = "LIMIT"
        else:
            mode = "SKIP"

        return {
            "live_price": live_price,
            "deviation": deviation,
            "mode": mode,
        }

    def _resolve_exit_mode(self, pair: str, signal_price: float) -> dict:
        """Pick how to exit at the signal price, using the live last price.

        Returns a dict:
          live_price : float  — latest last price (0.0 if unavailable)
          deviation  : float  — |live - signal| / signal, in percent
          mode       : str    — "LIMIT" | "SKIP"

        Decision (defaults from the trading config, see __init__):
          dev <= exit_max_deviation_pct    -> LIMIT at the exit signal price (GTX)
          dev  > exit_max_deviation_pct    -> SKIP (price moved too far)
        If the live price can't be read we SKIP the exit and retry on the next
        tick — better to wait than to market-sell into a moved price.
        """
        try:
            ticker = self.exchange.fetch_ticker(pair)
            live_price = float(ticker.get("last", 0.0))
        except Exception as e:
            logger.warning(
                f"Could not read live price for {pair}; SKIPPING exit "
                f"(will retry on the next tick) to avoid a blind MARKET "
                f"fill: {e}"
            )
            live_price = 0.0

        if live_price <= 0.0:
            return {
                "live_price": 0.0,
                "deviation": 0.0,
                "mode": "SKIP",
            }

        deviation = (abs(live_price - signal_price) / signal_price) * 100.0

        if deviation <= self.exit_max_deviation_pct:
            mode = "LIMIT"
        else:
            mode = "SKIP"

        return {
            "live_price": live_price,
            "deviation": deviation,
            "mode": mode,
        }

    # ------------------------------------------------------------------
    # Trailing Stop-Loss (STOP_LIMIT on Binance futures)
    # ------------------------------------------------------------------
    def _init_trailing_stop(
        self,
        pair: str,
        entry_price: float,
        entry_candle_ms: int | None = None,
        initial_stop_pct: float | None = None,
        direction: str = LONG,
    ) -> None:
        """Initialize trailing stop state for a newly opened position.

        entry_candle_ms is the timestamp of the closed signal candle, used
        later to enforce the strategy's max_hold_bars time-based exit.
        initial_stop_pct is the ATR-derived stop distance (percent); when
        omitted the config-level max_position_loss_pct applies.
        direction is LONG or SHORT; it decides the side of every closing order
        and which way the trailing stop ratchets.
        """
        if self.trail_distance_pct <= 0:
            return
        self._trail_state[pair] = {
            "entry_price": entry_price,
            # The most FAVOURABLE price seen: the high for a long, the low for a
            # short. (Name kept for compatibility; `direction` disambiguates.)
            "highest_price": entry_price,
            "direction": direction,
            "stop_order_id": None,
            "stop_client_id": None,
            "active": False,
            "initial_stop_pct": initial_stop_pct,
            "exchange_stop_assumed": False,
            # True only when we know the entry candle, i.e. this process opened
            # the position. Inherited positions (seen for the first time after a
            # restart) have no recorded R, and a R invented from today's ATR
            # would fabricate a take-profit target for an old trade.
            "entered_here": entry_candle_ms is not None,
        }
        self._position_entry_prices[pair] = entry_price
        if entry_candle_ms is not None:
            self._position_entry_ts[pair] = entry_candle_ms
        logger.info(
            f"Trailing stop initialized for {pair} ({direction}) @ entry={entry_price:.6f}, "
            f"activation={self.trail_activation_pct}%, distance={self.trail_distance_pct}%"
        )

    def _has_resting_entry_order(self, pair: str) -> bool:
        """True when an entry limit for this pair is already resting.

        Entry limits use the "l" (long) or "s" (short) client-order-id prefix.
        This check is what makes duplicate-entry protection survive a restart:
        the in-memory dedupe maps are empty in a fresh process, but the order is
        still on the book.

        Fails CLOSED — an unverifiable book means "assume it is resting", since
        placing a second limit would double the position.
        """
        try:
            open_orders = self.exchange.fetch_open_orders(pair) or []
        except Exception as exc:
            logger.warning(
                f"Could not verify resting entry orders for {pair} "
                f"(assuming one is resting): {exc}"
            )
            return True
        for order in open_orders:
            cid = str(order.get("clientOrderId") or "")
            if cid.startswith(("l", "s")):
                return True
        return False

    def _pair_has_open_position(self, pair: str) -> bool:
        """True when this pair already holds a non-zero net position.

        Positions on PAPI are net, so an opposite-side entry would silently flip
        the trade rather than open a second one. Fails CLOSED: an unreadable
        book is treated as "already open" rather than risking a flip.
        """
        try:
            positions = self.exchange.fetch_positions(pair) or []
        except Exception as exc:
            logger.warning(
                f"Could not read the position for {pair} (assuming open): {exc}"
            )
            return True
        return any(
            abs(float(p.get("positionAmt", 0) or 0)) > 0 for p in positions
        )

    def _atr_stop_pct(self, pair: str, entry_price: float) -> float:
        """ATR-derived initial stop distance in percent, clamped to sane bounds.

        Reads the last CLOSED bar (iloc[-2]). The final row returned by
        fetch_ohlcv is the still-forming candle: its ATR is incomplete, so using
        it made the protective stop's distance jump around and disagree with the
        ATR the signal itself was computed from (also iloc[-2]).

        The result is floored at `min_stop_pct` because a 1xATR stop on a 2h
        chart of a low-priced coin is a fraction of a percent — inside ordinary
        bar noise and round-trip fees. That R is what the take-profit is sized
        from, so a noise-level R produces a "target" a single wiggle reaches.
        """
        if entry_price <= 0:
            return self.max_position_loss_pct
        atr = None
        try:
            candles = self.exchange.fetch_ohlcv(
                pair, self.strategy.timeframe, limit=self.atr_period + 3
            )
            if candles and len(candles) >= self.atr_period + 2:
                s_df = pd.DataFrame(
                    candles,
                    columns=["timestamp", "open", "high", "low", "close", "volume"],
                )
                s_df = self.strategy.populate_indicators(s_df, {"pair": pair})
                if "atr" in s_df.columns:
                    atr_val = s_df["atr"].iloc[-2]
                    if pd.notna(atr_val) and float(atr_val) > 0:
                        atr = float(atr_val)
        except Exception as exc:
            logger.debug(f"ATR stop unavailable for {pair}: {exc}")
            atr = None
        if not atr:
            return self.max_position_loss_pct
        raw_pct = (atr * self.sl_atr_mult) / entry_price * 100.0
        return min(self.max_position_loss_pct, max(self.min_stop_pct, raw_pct))

    def _update_trailing_stop(self, pair: str, current_price: float) -> None:
        """Update trailing stop for an open position.

        Logic:
        - If not active: check if price has moved up by trail_activation_pct
          from entry; if so, activate and place initial STOP_LIMIT.
        - If active: check if price has made a new high; if so, calculate new
          stop price (highest * (1 - trail_distance_pct/100)) and update the
          STOP_LIMIT order if the new stop is higher than the old one.
        - Only moves UP (never down) — true trailing.
        """
        if self.trail_distance_pct <= 0:
            return

        state = self._trail_state.get(pair)
        if not state:
            return

        direction = state.get("direction", LONG)
        is_short = direction == SHORT

        # Update the most favourable price: the high for a long, the low for a
        # short. Everything downstream (trail distance, breakeven floor, "only
        # moves in the favourable direction") follows from this one value.
        if is_short:
            if current_price < state["highest_price"]:
                state["highest_price"] = current_price
        elif current_price > state["highest_price"]:
            state["highest_price"] = current_price

        # 1) No stop yet: place the protective stop immediately so the
        #    position is protected from its first tick. The stop distance
        #    comes from the strategy's ATR when the signal bar has one
        #    (sl_atr_mult), otherwise we fall back to the config-level
        #    max_position_loss_pct.
        if not state.get("stop_order_id") and not state.get("exchange_stop_assumed"):
            stop_pct = state.get("initial_stop_pct")
            if stop_pct is None:
                stop_pct = self.max_position_loss_pct
            if is_short:
                hard_stop = state["entry_price"] * (1.0 + stop_pct / 100.0)
            else:
                hard_stop = state["entry_price"] * (1.0 - stop_pct / 100.0)
            self._place_trailing_stop_order(pair, state, hard_stop)
            state["active"] = bool(state.get("stop_order_id"))
            return

        # An adopted exchange stop cannot be identified, so it cannot be
        # replaced. Leave it in place and stop re-attempting on every tick.
        if state.get("exchange_stop_assumed"):
            state["active"] = True
            return

        # 2) Trailing phase (enabled once trail_activation_pct profit is reached):
        #    the stop trails trail_distance_pct behind the most favourable price
        #    and only ever moves in the favourable direction — up for a long,
        #    DOWN for a short. The existing stop is kept until a strictly better
        #    trail stop is accepted (new order first, then cancel of the old one
        #    inside _place_trailing_stop_order), so a failed replacement never
        #    leaves the position unprotected.
        if is_short:
            gain_pct = (state["entry_price"] - state["highest_price"]) / state["entry_price"] * 100.0
        else:
            gain_pct = (state["highest_price"] - state["entry_price"]) / state["entry_price"] * 100.0
        if gain_pct < self.trail_activation_pct:
            state["active"] = bool(state.get("stop_order_id"))
            return

        if is_short:
            trail_stop = state["highest_price"] * (1.0 + self.trail_distance_pct / 100.0)
            # Breakeven floor (mirrored): the stop must not sit ABOVE entry once
            # trailing engages, or a healthy short would be stopped out at a loss
            # the moment it activated. The buffer covers round-trip taker fees.
            breakeven_stop = state["entry_price"] * (
                1.0 - self.trail_breakeven_buffer_pct / 100.0
            )
            if trail_stop > breakeven_stop:
                trail_stop = breakeven_stop
        else:
            trail_stop = state["highest_price"] * (1.0 - self.trail_distance_pct / 100.0)
            # Breakeven floor. With activation (1.0%) smaller than the trail
            # distance (1.5%), `highest * 0.985` sits BELOW entry right after
            # activation — the position would be stopped out at a loss the moment
            # trailing engaged, however strong the trend. Pin the trail stop at
            # entry plus a buffer that covers round-trip taker fees.
            breakeven_stop = state["entry_price"] * (
                1.0 + self.trail_breakeven_buffer_pct / 100.0
            )
            if trail_stop < breakeven_stop:
                trail_stop = breakeven_stop
        current_stop = state.get("stop_price")

        # 2b. Strategy custom_stoploss hook: give the active strategy a
        # chance to tighten the stop on every tick. The hook returns a
        # stoploss fraction relative to current_rate (negative, e.g. -0.02
        # = stop 2% below current rate) — the LONG convention. It is therefore
        # only consulted for longs; a short's stop sits above the rate and the
        # hook's sign would have to be guessed, so it is skipped rather than
        # misapplied.
        hook_stop = None
        if not is_short:
            try:
                hook_pct = self.strategy.custom_stoploss(
                    pair,
                    state,
                    int(time.time() * 1000),
                    current_price,
                )
                if hook_pct is not None and current_price > 0:
                    candidate = current_price * (1.0 + float(hook_pct))
                    # A valid hook stop sits BELOW the current rate (hook_pct is
                    # negative); reject candidates at/above the rate or <= 0.
                    if 0 < candidate < current_price:
                        hook_stop = candidate
            except Exception as hook_exc:
                logger.debug(f"custom_stoploss hook skipped for {pair}: {hook_exc}")

        # Strictly better only: a pullback that re-tests the same extreme must
        # NOT replace the stop (trail_stop == current_stop). Without this, every
        # tick at the prior extreme re-places an identical stop.
        if is_short:
            target_stop = min(trail_stop, hook_stop) if hook_stop is not None else trail_stop
            improve = current_stop is None or target_stop < float(current_stop) - 1e-9
        else:
            target_stop = max(trail_stop, hook_stop) if hook_stop is not None else trail_stop
            improve = current_stop is None or target_stop > float(current_stop) + 1e-9
        if improve:
            logger.info(
                f"Trailing stop for {pair} moving "
                f"{'DOWN' if is_short else 'UP'}: {target_stop:.6f} "
                f"(prev {current_stop}, best {state['highest_price']:.6f})"
            )
            self._place_trailing_stop_order(pair, state, target_stop)
        state["active"] = bool(state.get("stop_order_id"))

    def _place_trailing_stop_order(
        self, pair: str, state: dict, stop_price: float | None = None
    ) -> None:
        """Place or update the position's protective stop order.

        On Binance Portfolio Margin the stop is a conditional (algo)
        STOP_MARKET order with closePosition=true, placed via
        create_conditional_stop_order. STOP_LIMIT is NOT usable here:
        PAPI rejects it with -1116 "Invalid orderType", which is why the
        previous implementation left every position unprotected.
        """
        direction = state.get("direction", LONG)
        if stop_price is None:
            if direction == SHORT:
                stop_price = state["highest_price"] * (1.0 + self.trail_distance_pct / 100.0)
            else:
                stop_price = state["highest_price"] * (1.0 - self.trail_distance_pct / 100.0)

        # Get position size (abs: a short's positionAmt is negative)
        try:
            positions = self.exchange.fetch_positions(pair)
            pos_qty = 0.0
            for p in positions:
                pos_qty += abs(float(p.get("positionAmt", 0) or 0))
            if pos_qty <= 0:
                return
        except Exception as e:
            logger.warning(f"Could not fetch position for trailing stop {pair}: {e}")
            return

        # A closePosition=true conditional stop is EXCLUSIVE per symbol +
        # direction: Binance rejects a second one with -4130 ("An open stop or
        # take profit order with GTE and closePosition in the direction is
        # existing"). The existing stop must therefore be cancelled BEFORE the
        # replacement is placed — the "place new, then cancel old" pattern that
        # works for ordinary orders can never succeed for this order type.
        previous_stop_id = state.get("stop_order_id")
        previous_stop_price = state.get("stop_price")
        if previous_stop_id:
            try:
                self.exchange.cancel_conditional_stop_order(
                    pair, algo_id=previous_stop_id
                )
            except Exception as cancel_exc:
                logger.warning(
                    "Could not cancel previous protective stop for %s before "
                    "replacement: %s",
                    pair,
                    cancel_exc,
                )
            state["stop_order_id"] = None

        try:
            client_order_id = _client_order_id("ts", pair)
            order = self.exchange.create_conditional_stop_order(
                symbol=pair,
                # A protective stop always CLOSES: BUY for a short, SELL for a long.
                side=_close_side(direction),
                stop_price=stop_price,
                client_algo_id=client_order_id,
            )
            new_stop_id = order.get("algoId")
            if new_stop_id is None:
                raise RuntimeError("exchange accepted stop without returning algoId")
            state["stop_order_id"] = new_stop_id
            state["stop_client_id"] = client_order_id
            state["stop_price"] = stop_price
            state["active"] = True
            state["exchange_stop_assumed"] = False
            self._protection_failures.discard(pair)
            logger.info(
                f"Protective STOP_MARKET placed for {pair}: stop={stop_price:.6f}, qty={pos_qty:.4f}"
            )
            if self.rpc_manager:
                self.rpc_manager.send_message(
                    f"📉 *Trailing SL Activated* `{pair}`\n"
                    f"Stop: `{stop_price:.6f}`\n"
                    f"Qty: `{pos_qty:.4f}`\n"
                    f"High: `{state['highest_price']:.6f}`"
                )
        except Exception as e:
            msg = str(e)
            if "-4130" in msg or "closePosition" in msg:
                # An unidentified stop already occupies the exclusive slot.
                # This is the normal state right after a restart (stop state is
                # in-memory) and the position IS protected, so adopt it: do not
                # flag a protection failure and do not let the loss fallback
                # close a position that already has a stop.
                state["stop_order_id"] = None
                state["exchange_stop_assumed"] = True
                state["active"] = True
                self._protection_failures.discard(pair)
                logger.warning(
                    "Protective stop for %s already exists on the exchange "
                    "(-4130); adopting it. Trailing will not ratchet this "
                    "position, and it stays protected until it closes.",
                    pair,
                )
                return
            # The replacement failed after the old stop was cancelled: restore
            # the previous stop so the position is not left unprotected.
            if previous_stop_price:
                try:
                    restored = self.exchange.create_conditional_stop_order(
                        symbol=pair,
                        side=_close_side(state.get("direction", LONG)),
                        stop_price=previous_stop_price,
                        client_algo_id=_client_order_id("ts", pair),
                    )
                    state["stop_order_id"] = restored.get("algoId")
                    state["stop_price"] = previous_stop_price
                    state["active"] = state["stop_order_id"] is not None
                    logger.warning(
                        "Replacement stop failed for %s; restored the previous "
                        "stop at %.6f",
                        pair,
                        previous_stop_price,
                    )
                    return
                except Exception as restore_exc:
                    logger.critical(
                        "Replacement AND restore both failed for %s: %s",
                        pair,
                        restore_exc,
                    )
            logger.critical("Failed to place protective STOP_MARKET for %s: %s", pair, e, exc_info=True)
            state["stop_order_id"] = None
            state["active"] = False
            self._protection_failures.add(pair)
            if self.rpc_manager:
                self.rpc_manager.send_message(
                    f"🚨 Protective stop placement failed for `{pair}`. No automatic close was submitted; verify the live position immediately."
                )

    def _min_notional(self, pair: str) -> float:
        """Minimum order notional (USDT) for a symbol.

        Binance rejects orders below the symbol's MIN_NOTIONAL filter. Prefer the
        exchange's own value when it exposes one, else fall back to the floor
        documented for USDT-M perpetuals (5 USDT). This matters for risk-based
        sizing: on a small balance the computed notional can legitimately land
        under the floor, and every such entry would be rejected at the API with
        no clear reason in the log.
        """
        try:
            getter = getattr(self.exchange, "get_min_notional", None)
            if callable(getter):
                value = getter(pair)
                if value:
                    return float(value)
        except Exception as exc:                      # never fail the entry path
            logger.debug("minNotional lookup failed for %s: %s", pair, exc)
        return 5.0

    def _entry_blocked_by_protection(self, pair: str) -> bool:
        return pair in self._protection_failures

    def _emergency_reduce_only_exit(
        self, pair: str, quantity: float, reason: str, direction: str = LONG
    ) -> bool:
        """Close a position immediately with reduce-only MARKET, failing closed."""
        if time.time() < self._risk_exit_inflight_until.get(pair, 0.0):
            return True
        try:
            order = self.exchange.create_order(
                symbol=pair,
                order_type="MARKET",
                side=_close_side(direction),
                amount=quantity,
                reduce_only=True,
                client_order_id=_client_order_id("risk", pair),
            )
            self._risk_exit_inflight_until[pair] = time.time() + 30.0
            logger.critical("Emergency reduce-only exit submitted for %s (%s): %s", pair, reason, order)
            if self.rpc_manager:
                self.rpc_manager.send_message(
                    f"🚨 *Risk exit submitted* `{pair}`\nReason: `{reason}`\n"
                    "Reduce-only market order sent; verify fill in exchange positions."
                )
            return True
        except Exception as exc:
            logger.critical("Emergency exit FAILED for %s (%s): %s", pair, reason, exc, exc_info=True)
            if self.rpc_manager:
                self.rpc_manager.send_message(f"🚨 *RISK EXIT FAILED* `{pair}`: `{str(exc)[:200]}`")
            return False

    def _tp_target_pct(self, pair: str) -> float:
        """Take-profit distance in percent, or 0.0 when disabled.

        Target = tp_r * R, where R is the position's initial stop distance in
        percent, so the target scales with volatility instead of being a fixed
        percentage that means different things on BTC and on a small-cap.
        """
        if not self.tp_r or self.tp_r <= 0:
            return 0.0
        state = self._trail_state.get(pair) or {}
        # No take-profit for a position we did not open: its R was never recorded
        # at entry, so any target would be invented from current volatility.
        if not state.get("entered_here"):
            return 0.0
        r_pct = float(state.get("initial_stop_pct") or self.max_position_loss_pct)
        if r_pct <= 0:
            return 0.0
        return self.tp_r * r_pct

    def _take_profit_exit(
        self, pair: str, quantity: float, reason: str, direction: str = LONG
    ) -> bool:
        """Close a long at the strategy's declared take-profit (reduce-only).

        The take-profit is enforced here rather than as a resting exchange order
        because Binance permits only ONE closePosition=true conditional order per
        symbol+direction (-4130), and that slot is held by the protective stop.
        The exchange stop still protects the position if this process dies.
        """
        if time.time() < self._risk_exit_inflight_until.get(pair, 0.0):
            return True
        try:
            order = self.exchange.create_order(
                symbol=pair,
                order_type="MARKET",
                side=_close_side(direction),
                amount=quantity,
                reduce_only=True,
                client_order_id=_client_order_id("tp", pair),
            )
            self._risk_exit_inflight_until[pair] = time.time() + 30.0
            self._tp_exit_submitted.add(pair)
            logger.info("TAKE-PROFIT exit submitted for %s (%s): %s", pair, reason, order)
            if self.rpc_manager:
                self.rpc_manager.send_message(
                    f"🎯 *Take-profit* `{pair}`\nReason: `{reason}`\n"
                    "Reduce-only market order sent; verify the fill in exchange positions."
                )
            return True
        except Exception as exc:
            logger.error(
                "Take-profit exit FAILED for %s (%s): %s", pair, reason, exc, exc_info=True
            )
            if self.rpc_manager:
                self.rpc_manager.send_message(
                    f"⚠️ *Take-profit exit failed* `{pair}`: `{str(exc)[:200]}`"
                )
            return False

    def _clear_trailing_stop(self, pair: str) -> None:
        """Clear trailing stop state for a closed position."""
        state = self._trail_state.pop(pair, None)
        if state and state.get("stop_order_id"):
            try:
                self.exchange.cancel_order(state["stop_order_id"], pair)
                logger.info(f"Cancelled trailing stop for {pair}")
            except Exception:
                pass

    def start(self) -> None:
        """Start the trading loop."""
        self._running = True
        self.state = "RUNNING"
        self.exchange.startup()
        self.strategy.on_start()
        self.wallets.update()

        logger.info(
            f"Bot started: pairs={self.pairs}, timeframe={self.strategy.timeframe}, "
            f"throttle={self.throttle_secs}s, dry_run={self.config.get('dry_run', False)}"
        )

        if self.rpc_manager:
            self.rpc_manager.send_message(
                f"🟢 *Bot Started*\n"
                f"Exchange: `{self.exchange.name}`\n"
                f"Strategy: `{self.strategy.name}`\n"
                f"Pairs: `{', '.join(self.pairs)}`\n"
                f"Timeframe: `{self.strategy.timeframe}`\n"
                f"Dry Run: `{self.config.get('dry_run', False)}`"
            )

        try:
            while self._running:
                if self.state == "RUNNING":
                    try:
                        self._process()
                        # Success — clear backoff
                        self._error_backoff = 0
                    except Exception as e:
                        logger.error(f"Error in process loop: {e}", exc_info=True)
                        if self.rpc_manager:
                            self.rpc_manager.send_message(f"⚠️ *Error:* `{str(e)[:200]}`")
                        # Back off on failure so a broken exchange connection
                        # does not hammer the API every throttle second.
                        self._error_backoff = min(60, 5 * (self._error_backoff + 1))
                        time.sleep(self._error_backoff)

                # Heartbeat
                now = time.time()
                if now - self._last_heartbeat >= self.heartbeat_interval:
                    logger.info(
                        f"Heartbeat: state={self.state}, "
                        f"balance={self.wallets.get_total('USDT'):.4f} USDT"
                    )
                    self._last_heartbeat = now

                time.sleep(self.throttle_secs)

        finally:
            self.strategy.on_stop()
            self.exchange.close()
            logger.info("Bot stopped")
            if self.rpc_manager:
                self.rpc_manager.send_message("🔴 *Bot Stopped*")

    def stop(self) -> None:
        """Stop the trading loop permanently (supervisor will not restart)."""
        self._running = False
        self.state = "STOPPED"
        self._stop_forever = True

    def trade_now(self) -> dict:
        """Find the most recent entry signal across all pairs and execute it.

        Considers both sides: the most recent breakout (up or down) is taken in
        its own direction. Returns a dict with the result for Telegram.
        """
        import pandas as pd

        best_pair = None
        best_price = None
        best_signal_time = 0
        best_tag = ""
        best_direction = LONG

        for pair in self.pairs:
            try:
                candles = self.exchange.fetch_ohlcv(pair, self.strategy.timeframe, limit=200)
                if not candles or len(candles) < 50:
                    continue
                df = pd.DataFrame(
                    candles, columns=["timestamp", "open", "high", "low", "close", "volume"]
                )
                metadata = {"pair": pair}
                df = self.strategy.populate_indicators(df, metadata)
                df = self.strategy.populate_entry_trend(df, metadata)

                # Most recent LONG or SHORT entry bar, whichever is newer.
                candidates = []
                long_bars = df[df["enter_long"] == 1]
                if not long_bars.empty:
                    candidates.append((int(long_bars.iloc[-1]["timestamp"]), LONG, long_bars.iloc[-1]))
                if self.allow_shorts:
                    short_bars = df[df["enter_short"] == 1]
                    if not short_bars.empty:
                        candidates.append((int(short_bars.iloc[-1]["timestamp"]), SHORT, short_bars.iloc[-1]))
                if not candidates:
                    continue
                sig_time, direction, last_entry = max(candidates, key=lambda c: c[0])
                if sig_time > best_signal_time:
                    best_signal_time = sig_time
                    best_pair = pair
                    best_price = float(last_entry["close"])
                    best_tag = last_entry.get("enter_tag", "manual")
                    best_direction = direction
            except Exception as e:
                logger.warning(f"trade_now: error scanning {pair}: {e}")
                continue

        if best_pair is None:
            return {"success": False, "reason": "No recent entry signals found across any pair"}

        # /trade_now is an operator override but must still respect the
        # exchange's max_open_trades cap — a manual 4× full-equity burst
        # against the same pair is how the original duplicate storm happened.
        balance = self.wallets.get_total("USDT")
        allowed, reason = self.risk_manager.can_open_trade(balance)
        if not allowed:
            return {"success": False, "reason": f"Risk manager blocked: {reason}", "pair": best_pair}

        # Execute market buy. Full-balance mode splits equity across the
        # max_open_trades slots; the position cap is enforced before ordering.
        trading_conf = self.config.get("trading", {})
        leverage = trading_conf.get("leverage", 5)
        if trading_conf.get("use_full_balance", False):
            # Size from FREE equity, not total. Total reports free + used
            # margin; a manual burst at total/slot cannot be filled while the
            # slots already hold margin (-2019 storm, /trade_now variant).
            slots = max(1, self.max_open_trades)
            margin_usdt = self.wallets.get_free("USDT") / slots
        else:
            margin_usdt = trading_conf.get("margin_per_trade", 20.0)

        open_pos = self._open_position_count()
        if open_pos >= self.max_open_trades:
            return {
                "success": False,
                "reason": f"At max_open_trades ({open_pos} open >= {self.max_open_trades}); no new entry",
                "pair": best_pair,
            }

        quantity = (margin_usdt * leverage) / best_price

        try:
            client_order_id = _client_order_id("m", best_pair)
            order = self.exchange.create_order(
                symbol=best_pair,
                order_type="MARKET",
                side=_entry_side(best_direction),
                amount=quantity,
                reduce_only=False,
                client_order_id=client_order_id,
            )
            logger.info(
                f"TRADE_NOW executed: {best_pair} ({best_direction}) qty={quantity:.4f}"
            )
            return {
                "success": True,
                "pair": best_pair,
                "price": best_price,
                "quantity": quantity,
                "margin_usdt": margin_usdt,
                "leverage": leverage,
                "tag": best_tag,
                "order": order,
            }
        except Exception as e:
            logger.error(f"TRADE_NOW order failed on {best_pair}: {e}", exc_info=True)
            return {"success": False, "reason": str(e), "pair": best_pair}

    def _process(self) -> None:
        """One full iteration of the trading loop.

        Runs under the shared state lock so /reload_conf cannot swap
        strategy/config/pairs mid-tick."""
        lock = self.rpc_manager.state_lock if self.rpc_manager else None
        if lock is None:
            self._process_locked()
        else:
            with lock:
                self._process_locked()

    def _expire_signal_orders(self, pair: str) -> None:
        """Cancel tracked GTX signal orders after their configured local TTL."""
        now = time.time()
        for kind, since_map, cid_map, ttl in (
            ("entry", self._open_signal_limit_since, self._open_signal_limit_client_id, self.entry_limit_expires_secs),
            ("exit", self._open_exit_limit_since, self._open_exit_limit_client_id, self.exit_limit_expires_secs),
        ):
            placed = since_map.get(pair)
            if placed is None or now - placed < ttl:
                continue
            client_id = cid_map.get(pair)
            if not client_id:
                logger.error("Cannot expire %s order for %s: missing client id", kind, pair)
                continue
            try:
                orders = self.exchange.fetch_open_orders(pair)
                order = next((o for o in orders if str(o.get("clientOrderId", "")) == client_id), None)
                if order:
                    order_id = order.get("id")
                    if order_id is None:
                        logger.error("Cannot expire %s order for %s: missing exchange order id", kind, pair)
                        continue
                    self.exchange.cancel_order(order_id, pair)
                    logger.warning("Expired %s limit order for %s after %ss", kind, pair, ttl)
                since_map.pop(pair, None)
                if kind == "entry":
                    self._open_signal_limit_ms.pop(pair, None)
                    self._last_entry_candle_ms.pop(pair, None)
                else:
                    self._open_exit_limit_ms.pop(pair, None)
                cid_map.pop(pair, None)
                since_map.pop(pair, None)
            except Exception as exc:
                logger.error("Failed to expire %s order for %s; retain tracking: %s", kind, pair, exc)

    def _process_locked(self) -> None:
        """Body of one loop iteration; must be called with the state lock held."""
        for pair in self.pairs:
            try:
                self._expire_signal_orders(pair)
                # 1. Fetch OHLCV candles
                candles = self.exchange.fetch_ohlcv(
                    pair, self.strategy.timeframe, limit=200
                )
                if not candles or len(candles) < 50:
                    logger.warning(f"Insufficient candle data for {pair}: {len(candles)} bars")
                    continue

                # 2. Build DataFrame
                df = pd.DataFrame(
                    candles, columns=["timestamp", "open", "high", "low", "close", "volume"]
                )
                df["date"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)

                # 3. Run strategy indicators
                metadata = {"pair": pair}
                df = self.strategy.populate_indicators(df, metadata)

                # 4. Generate entry/exit signals
                df = self.strategy.populate_entry_trend(df, metadata)
                df = self.strategy.populate_exit_trend(df, metadata)

                # 5. Check latest bar for signals
                # Signal-dedup guard: a strategy signal lives on the *closed*
                # candle (iloc[-2] is the last closed bar; iloc[-1] is still
                # forming in real-time feeds — acting on it is what caused
                # the same entry to re-fire every tick). Act on the last
                # closed bar and remember its timestamp so the same candle
                # is never executed twice.
                last_closed = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
                candle_ms = int(last_closed["timestamp"])
                entry_long_signal = int(last_closed.get("enter_long", 0) or 0) == 1
                entry_short_signal = (
                    self.allow_shorts
                    and int(last_closed.get("enter_short", 0) or 0) == 1
                )
                # A candle can only break one side, but guard the impossible
                # combination explicitly rather than silently preferring long.
                if entry_long_signal and entry_short_signal:
                    logger.warning(
                        f"{pair}: both enter_long and enter_short set on candle "
                        f"{int(last_closed['timestamp'])}; ignoring the signal."
                    )
                    entry_long_signal = entry_short_signal = False
                entry_direction = (
                    LONG if entry_long_signal else (SHORT if entry_short_signal else None)
                )
                entry_signal = entry_direction is not None

                exit_long_signal = int(last_closed.get("exit_long", 0) or 0) == 1
                exit_short_signal = int(last_closed.get("exit_short", 0) or 0) == 1
                exit_signal = exit_long_signal or exit_short_signal
                force_exit = False

                # 5b. Optional exit on max_hold_bars (time-based exit from the
                # strategy's params). If the position was opened self.max_hold_bars
                # closed bars ago, force the exit signal so it is not left
                # running indefinitely.
                if not exit_signal and self.max_hold_bars > 0:
                    entry_ts = self._position_entry_ts.get(pair)
                    if entry_ts:
                        bars_held = (candle_ms - entry_ts) // _candle_ms(self.strategy.timeframe)
                        if bars_held >= self.max_hold_bars:
                            exit_signal = True
                            force_exit = True
                            last_closed["exit_tag"] = f"max_hold_{self.max_hold_bars}bars"
                            logger.info(
                                f"TIME EXIT on {pair}: held {bars_held} bars >= {self.max_hold_bars}"
                            )

                # 6. Regime + liquidity gate before acting on signals.
                # The regime filter uses the strategy's ADX (when computed);
                # the liquidity filter uses 24h volume. Either can veto an
                # entry.
                adx_val = float(last_closed.get("adx", 0) or 0) if "adx" in last_closed else None
                regime_ok, regime_reason = self.risk_manager.check_regime_filter(adx=adx_val)
                # NOTE: the liquidity gate is evaluated inside the entry branch
                # below, not here. The 24h volume needs an exchange request, and
                # this block runs on every tick for every pair — an eager call
                # would be hundreds of requests a minute for a gate that only
                # matters at the moment of entry.

                if entry_signal and self._last_entry_candle_ms.get(pair) == candle_ms:
                    logger.debug(f"ENTRY signal on {pair} already acted on candle {candle_ms}; skipping duplicate")
                if exit_signal and self._last_exit_candle_ms.get(pair) == candle_ms:
                    logger.debug(f"EXIT signal on {pair} already acted on candle {candle_ms}; skipping duplicate")
                    exit_signal = False

                # Per-pair cooldown: a pair whose last order failed stays quiet
                # for _order_cooldown_secs so it does not alert + re-order on
                # every throttle tick. A NEW closed candle still re-triggers.
                if time.time() < self._entry_cooldown_until.get(pair, 0):
                    if entry_signal:
                        logger.debug(f"ENTRY on {pair} in post-failure cooldown; skipping")
                    entry_signal = False

                if entry_signal and self._last_entry_candle_ms.get(pair) != candle_ms:
                    # `entry_signal` is defined as "one of the directions fired",
                    # so this cannot be None; the guard makes that explicit for
                    # the type checker and for anyone reading the order path.
                    if entry_direction is None:
                        continue
                    # Risk check before acting on signal
                    balance = self.wallets.get_total("USDT")
                    allowed, reason = self.risk_manager.can_open_trade(balance)
                    if not allowed:
                        logger.warning(f"ENTRY blocked by risk manager on {pair}: {reason}")
                        # Edge-triggered alert. The breaker is a STATE, not an
                        # event: alerting per pair per candle meant one message
                        # per pair for as long as it stayed latched (the reported
                        # Telegram flood). Alert once when it latches, stay quiet
                        # while it holds, and announce the clear once.
                        if self.rpc_manager and self._breaker_alert_reason is None:
                            self.rpc_manager.send_message(f"⚠️ *Entry Blocked* `{pair}`\n{reason}")
                        # Always keep the LATEST reason: it is carried in the
                        # clear message. The alert itself is edge-triggered on
                        # the transition into blocked, because the reason string
                        # mutates while latched (the consecutive-loss check trips
                        # the circuit-breaker flag, which reports a different
                        # reason on the next tick) and keying off the text
                        # re-alerted mid-episode.
                        self._breaker_alert_reason = reason
                        # Mark the candle as handled. The breaker cannot clear
                        # mid-candle (it resets at UTC midnight or via
                        # /reset_breaker), so retrying on every tick achieved
                        # nothing.
                        self._last_entry_candle_ms[pair] = candle_ms
                        continue
                    if self._breaker_alert_reason is not None:
                        # Breaker just cleared — say so once, so the operator
                        # knows entries resumed without watching the log.
                        logger.info("Risk breaker cleared: %s", self._breaker_alert_reason)
                        if self.rpc_manager:
                            self.rpc_manager.send_message(
                                f"✅ *Entry block cleared* ({self._breaker_alert_reason})\n"
                                f"Trading resumed."
                            )
                        self._breaker_alert_reason = None

                    # Regime + liquidity gates (wired RiskManager checks).
                    # A weak-trend or illiquid market vetoes the entry; the
                    # signal re-fires naturally on a future candle.
                    if not regime_ok:
                        logger.info(f"ENTRY on {pair} vetoed by regime filter: {regime_reason}")
                        self._last_entry_candle_ms[pair] = candle_ms
                        continue

                    # Liquidity gate: fetch 24h quote volume only now that an
                    # entry is actually about to be placed. None (unmeasurable)
                    # skips the gate; 0 would block every entry, which is the
                    # bug this replaced.
                    try:
                        vol_usdt = self.exchange.fetch_24h_volume(pair)
                    except Exception as exc:
                        logger.warning(
                            f"Liquidity gate skipped for {pair} (volume unavailable): {exc}"
                        )
                        vol_usdt = None
                    liq_ok, liq_reason = self.risk_manager.check_liquidity(
                        spread_pct=None, volume_usdt=vol_usdt
                    )
                    if not liq_ok:
                        logger.info(f"ENTRY on {pair} vetoed by liquidity filter: {liq_reason}")
                        self._last_entry_candle_ms[pair] = candle_ms
                        continue

                    price = float(last_closed["close"])
                    trading_conf = self.config.get("trading", {})
                    leverage = trading_conf.get("leverage", 5)
                    use_full_balance = trading_conf.get("use_full_balance", False)
                    if use_full_balance:
                        # Split the equity across max_open_trades equal slots
                        # instead of concentrating it into every signal — that
                        # was the -2019 margin-insufficient storm.
                        slots = max(1, self.max_open_trades)
                        # Size from FREE equity only. get_total() reports
                        # account equity (free + used margin). Sizing from
                        # total while other slots hold margin makes Binance
                        # reject every entry with -2019 "Margin is
                        # insufficient" — the account cannot cover 4 full
                        # slots of equity at once. Free is the margin
                        # actually available to allocate to a new position.
                        margin_usdt = self.wallets.get_free("USDT") / slots
                    else:
                        margin_usdt = trading_conf.get("margin_per_trade", 20.0)

                    # ── Risk-normalised sizing (`sizing_mode: risk`) ──
                    # Set the notional so that R — the stop distance the worker
                    # will actually place, from the same _atr_stop_pct used at
                    # position init — equals `risk_pct` of equity.
                    #
                    # Why this exists: the 1D Donchian is validated at 2% risk
                    # per trade (maxDD 11.9%). Sized on full_balance instead
                    # (equity/slots x leverage) the SAME signal produced 80-88%
                    # drawdowns, because a daily ATR stop is 8-12% of notional
                    # rather than the ~2% the 2h channel ran. Risk per trade is
                    # what makes the live equity curve comparable to the
                    # backtest; without it the leverage silently multiplies the
                    # stop distance.
                    sizing_mode = str(
                        trading_conf.get("sizing_mode", "full_balance")
                    ).lower()
                    sizing_detail = ""
                    if sizing_mode == "risk":
                        risk_pct = float(trading_conf.get("risk_pct", 2.0))
                        stop_pct = self._atr_stop_pct(pair, price)
                        equity_now = self.wallets.get_total("USDT")
                        risk_amount = equity_now * risk_pct / 100.0
                        target_notional = risk_amount / max(stop_pct, 1e-9) * 100.0
                        free_margin = self.wallets.get_free("USDT")
                        # Never allocate more margin than is actually free.
                        margin_usdt = min(target_notional / leverage, free_margin)
                        sizing_detail = (
                            f" | risk={risk_pct:.2f}% equity={equity_now:.2f} "
                            f"stop={stop_pct:.2f}% notional={target_notional:.2f}"
                        )
                        # Binance rejects orders under MIN_NOTIONAL. With risk
                        # sizing on a small balance this is a live possibility,
                        # so skip the signal with an explicit reason instead of
                        # firing an order that is guaranteed to be rejected.
                        min_notional = self._min_notional(pair)
                        if margin_usdt * leverage < min_notional:
                            logger.info(
                                f"ENTRY on {pair} skipped: notional "
                                f"{margin_usdt * leverage:.2f} USDT < minNotional "
                                f"{min_notional:.2f} (risk-based sizing on a small "
                                f"balance; raise trading.risk_pct)."
                            )
                            self._last_entry_candle_ms[pair] = candle_ms
                            continue

                    # Enforce the concurrent-position cap. When the slot is
                    # already full, skip this entry (the signal will not be
                    # retried on the same candle; it may re-fire next close).
                    open_pos = self._open_position_count()
                    if open_pos >= self.max_open_trades:
                        logger.info(
                            f"ENTRY on {pair} skipped: at max_open_trades "
                            f"({open_pos} open >= {self.max_open_trades})."
                        )
                        continue

                    quantity = (margin_usdt * leverage) / price
                    max_qty = trading_conf.get("max_quantity_per_order")  # optional cap
                    if max_qty is not None and quantity > max_qty:
                        quantity = max_qty

                    # Floor guard: if the computed order is below the
                    # symbol's minimum quantity, log and skip instead of
                    # firing a guaranteed rejection. Free-margin sizing
                    # makes this likely on a small account (TRXUSDT
                    # minQty=1 → 1 USDT notional at price 0.0224).
                    min_qty = self.exchange.get_min_quantity(pair)
                    if min_qty and quantity < min_qty:
                        logger.info(
                            f"ENTRY on {pair} skipped: quantity {quantity:.4f} "
                            f"< minQty {min_qty} (free={self.wallets.get_free('USDT'):.2f})."
                        )
                        continue

                    logger.info(
                        f"ENTRY signal on {pair}: {last_closed.get('enter_tag', 'unknown')} "
                        f"| margin={margin_usdt} USDT | qty={quantity:.4f} | candle={candle_ms}"
                    )

                    # Price gate + limit-order selection. The entry signal is
                    # on a *closed* candle, but by the time we act on it the
                    # live last price has usually moved. We ALWAYS place a
                    # LIMIT at the signal price (GTX) when the live price is
                    # within entry_max_deviation_pct; otherwise we SKIP.
                    if open_pos >= self.max_open_trades:
                        logger.info("ENTRY on %s skipped: open-position cap reached", pair)
                        continue
                    if self._entry_blocked_by_protection(pair):
                        logger.critical("ENTRY on %s blocked: protective stop previously failed", pair)
                        # Same reasoning as the risk block: this is not a transient
                        # condition to retry every tick, and a CRITICAL log line
                        # repeating every 5s buries the signal it is reporting.
                        self._last_entry_candle_ms[pair] = candle_ms
                        continue
                    entry = self._resolve_entry_mode(pair, price)
                    entry_mode = entry["mode"]
                    dev_pct = entry["deviation"]
                    live_price = entry["live_price"]

                    if entry_mode == "SKIP":
                        live_price_display = (
                            f"{live_price:.6f}" if live_price > 0 else "unavailable"
                        )
                        logger.info(
                            f"ENTRY on {pair} SKIPPED: live {live_price_display} "
                            f"is {dev_pct:.3f}% from signal {price:.6f} "
                            f"(max {self.entry_max_deviation_pct}%, or ticker "
                            f"unavailable); price moved."
                        )
                        if self.rpc_manager:
                            self.rpc_manager.send_message(
                                f"\u26a0\ufe0f *Entry skipped* `{pair}`\n"
                                f"Live `{live_price_display}` is `{dev_pct:.3f}%` from "
                                f"signal `{price:.6f}` "
                                f"(> {self.entry_max_deviation_pct}% max deviation, or "
                                f"ticker unavailable); no fill."
                            )
                        # Mark this candle acted-on so it is never re-tried on
                        # a later tick of the SAME candle. Without this, a
                        # ticker blip or a price that wiggles back within the
                        # max would let a *new* limit fire on a stale signal
                        # (Bug: limit placed above the original intended
                        # entry). The signal re-fires cleanly on the NEXT
                        # close with a fresh candle close as the new price
                        # reference.
                        self._last_entry_candle_ms[pair] = candle_ms
                        # Also clear both resting-limit marks for this pair so
                        # the SKIP is definitive. A limit that was placed
                        # earlier on this same candle (before the price ran
                        # past the max) is no longer valid; it will auto-
                        # cancel at its GTX expiry. Both marks must be cleared
                        # (not just the ms one) or the next tick's verify
                        # block matches a dead clientOrderId and incorrectly
                        # holds instead of re-placing.
                        self._open_signal_limit_ms.pop(pair, None)
                        self._open_signal_limit_client_id.pop(pair, None)
                        continue

                    # A still-resting, unfilled signal limit on this same
                    # candle must not be re-fired — it's already on the book.
                    # Verify it is *actually* still resting (a GTX limit
                    # auto-cancels after its expiry, or fills early); if it
                    # has disappeared from the book, clear the dedupe mark
                    # so a fresh limit can be placed for this same candle.
                    if self._open_signal_limit_ms.get(pair) == candle_ms:
                        cid = self._open_signal_limit_client_id.get(pair, "")
                        still_resting = False
                        try:
                            open_orders = self.exchange.fetch_open_orders(pair)
                            if cid:
                                still_resting = any(
                                    str(o.get("clientOrderId", "")) == cid
                                    for o in open_orders
                                )
                            else:
                                # ms mark set but client_id missing (crash
                                # between the two assignments, or a stale
                                # in-memory state). We cannot confirm the
                                # limit is on the book — assume it may be
                                # resting to avoid double-placing, but log
                                # so the inconsistency is visible.
                                logger.warning(
                                    f"ENTRY on {pair}: signal limit ms mark "
                                    f"set for candle {candle_ms} but no "
                                    f"client_id recorded; cannot verify — "
                                    f"holding this tick."
                                )
                                still_resting = True
                        except Exception as e:
                            # Can't verify — assume still resting to avoid
                            # double-placing; the next tick re-checks.
                            logger.warning(
                                f"fetch_open_orders failed for {pair} "
                                f"(limit verify); holding: {e}"
                            )
                            still_resting = True
                        if still_resting:
                            logger.debug(
                                f"ENTRY on {pair}: signal limit still resting "
                                f"for candle {candle_ms}; holding."
                            )
                            continue
                        # Limit has filled or been cancelled — clear the mark
                        # so we can place a fresh one on this same candle.
                        logger.info(
                            f"ENTRY on {pair}: signal limit for candle "
                            f"{candle_ms} no longer on the book (filled or "
                            f"cancelled); clearing dedupe to allow re-place."
                        )
                        self._open_signal_limit_ms.pop(pair, None)
                        self._open_signal_limit_client_id.pop(pair, None)

                    # Mark the candle acted on BEFORE placing the order so a
                    # mid-order crash/restart cannot re-fire the same signal.
                    self._last_entry_candle_ms[pair] = candle_ms

                    try:
                        # LIMIT at the signal price, GTX with a short TTL
                        # Re-check the min-qty floor against the LIVE
                        # price, not just the signal close: a limit that
                        # fills below the symbol's minQty would be
                        # rejected with -1111. If the live price has
                        # moved such that the notional falls under the
                        # floor, skip this tick and re-evaluate next.
                        live_qty = (margin_usdt * leverage) / live_price if live_price > 0 else quantity
                        min_qty_live = self.exchange.get_min_quantity(pair)
                        if min_qty_live and live_qty < min_qty_live:
                            logger.info(
                                f"ENTRY (LIMIT) on {pair} skipped: live "
                                f"qty {live_qty:.4f} < minQty {min_qty_live} "
                                f"at live price {live_price:.6f}."
                            )
                            self._last_entry_candle_ms.pop(pair, None)
                            continue
                        # Restart-safe duplicate guard: the in-memory dedupe marks
                        # die with the process, so after a restart the same closed
                        # candle could be re-entered while its original limit is
                        # still resting on the book. The exchange is the source of
                        # truth. Fails CLOSED (skip) if it cannot be verified.
                        if self._has_resting_entry_order(pair):
                            logger.info(
                                f"ENTRY on {pair} skipped: an entry limit is already "
                                f"resting on the book (duplicate guard)."
                            )
                            self._last_entry_candle_ms[pair] = candle_ms
                            continue
                        # One position per pair: these are net positions, so an
                        # opposite entry would flip the trade instead of opening
                        # a second one. Refuse to stack.
                        if self._pair_has_open_position(pair):
                            logger.info(
                                f"ENTRY on {pair} skipped: a position is already open "
                                f"on this pair."
                            )
                            self._last_entry_candle_ms[pair] = candle_ms
                            continue
                        client_order_id = _client_order_id(
                            "s" if entry_direction == SHORT else "l", pair
                        )
                        order = self.exchange.create_order(
                            symbol=pair,
                            order_type="LIMIT",
                            side=_entry_side(entry_direction),
                            amount=quantity,
                            price=price,
                            time_in_force="GTX",
                            reduce_only=False,
                            client_order_id=client_order_id,
                        )
                        # Track the candle this limit was placed for so we
                        # don't keep re-firing a still-resting, unfilled
                        # order; after it fills or its GTX expiry cancels
                        # it, the live price is re-checked on the next tick.
                        self._open_signal_limit_ms[pair] = candle_ms
                        self._open_signal_limit_client_id[pair] = client_order_id
                        self._open_signal_limit_since[pair] = time.time()
                        logger.info(
                            f"ENTRY (LIMIT, {entry_direction}) on {pair} @ {price:.6f} "
                            f"qty={quantity:.4f} dev={dev_pct:.3f}% "
                            f"GTX ttl={self.entry_limit_expires_secs}s {order}"
                        )

                        if self.rpc_manager:
                            self.rpc_manager.send_message(
                                f"📨 *ENTRY ORDER SUBMITTED* `{pair}`\n"
                                f"Price: `{price:.6f}`\n"
                                f"Qty: `{quantity:.4f}`\n"
                                f"Type: `{entry_mode}` (dev {dev_pct:.3f}%)\n"
                                f"Margin: `{margin_usdt} USDT`\n"
                                f"Leverage: `{leverage}x`\n"
                                f"Tag: `{last_closed.get('enter_tag', '')}`\n"
                                "Fill is not confirmed; check `/trades`."
                            )
                    except Exception as e:
                        # A resting LIMIT that failed to place is not yet on
                        # the book — clear both marks so the next tick can
                        # retry.
                        self._open_signal_limit_ms.pop(pair, None)
                        self._open_signal_limit_client_id.pop(pair, None)
                        # Keep the dedup mark so the same candle is not
                        # re-fired. Add a per-pair cooldown so a failing pair
                        # stops alerting for a few minutes instead of
                        # hammering the exchange + Telegram every tick.
                        self._entry_cooldown_until[pair] = time.time() + 300
                        logger.error(
                            f"ORDER FAILED on {pair}: {e} "
                            f"(dedup kept; retrying only on next candle close)"
                        )
                        if self.rpc_manager:
                            self.rpc_manager.send_message(f"\u274c *Order Failed* `{pair}`\n`{str(e)[:200]}`")

                if exit_signal and time.time() < self._exit_cooldown_until.get(pair, 0):
                    logger.debug(f"EXIT on {pair} in post-failure cooldown; skipping")
                    exit_signal = False

                if exit_signal and self._last_exit_candle_ms.get(pair) != candle_ms:
                    price = float(last_closed["close"])

                    # ── Open position FIRST ────────────────────────────────
                    # The position check used to sit at the BOTTOM of this
                    # block, behind the price-deviation branch. So any pair whose
                    # exit signal was more than exit_max_deviation_pct from the
                    # live price emitted "Exit skipped" AND "still pending" to
                    # Telegram every exit_retry_secs, forever, for a position the
                    # bot did not even hold. WIF/USDT produced ~700 such messages
                    # in one evening with the account flat, and the "No open
                    # position to exit" branch that would have silenced it was
                    # unreachable behind the earlier continue.
                    try:
                        positions = self.exchange.fetch_positions(pair)
                    except Exception as e:
                        logger.warning(
                            f"fetch_positions failed for {pair} (exit gate); "
                            f"holding this tick: {e}"
                        )
                        continue
                    pos_qty = 0.0
                    direction = None
                    for p in positions:
                        amt = float(p.get("positionAmt", 0) or 0)
                        if amt != 0:
                            pos_qty += abs(amt)
                            direction = LONG if amt > 0 else SHORT

                    if pos_qty <= 0 or direction is None:
                        # Nothing to close: consume the signal silently. The
                        # mark is what stops this re-evaluating every tick.
                        logger.debug(
                            f"EXIT signal on {pair} ignored: no open position."
                        )
                        self._last_exit_candle_ms[pair] = candle_ms
                        continue

                    # The exit signal must match the position it is closing.
                    # A break BELOW the channel is an exit for a long, but it
                    # is the short's ENTRY — acting on it while short would
                    # close the trade at the worst possible moment.
                    if not force_exit:
                        wants_exit = (
                            exit_long_signal if direction == LONG else exit_short_signal
                        )
                        if not wants_exit:
                            logger.debug(
                                f"EXIT on {pair} ignored: candle breaks against "
                                f"the open {direction} position."
                            )
                            self._last_exit_candle_ms[pair] = candle_ms
                            continue

                    logger.info(f"EXIT signal on {pair}: {last_closed.get('exit_tag', 'unknown')} | candle={candle_ms}")

                    # A closed-candle exit remains pending until it can be
                    # placed. Never consume the signal merely because price has
                    # moved; retry at a bounded interval and fail closed on no ticker.
                    if time.time() < self._exit_retry_after.get(pair, 0.0):
                        continue
                    exit = self._resolve_exit_mode(pair, price)
                    exit_mode = exit["mode"]
                    dev_pct = exit["deviation"]
                    live_price = exit["live_price"]

                    if exit_mode == "SKIP":
                        live_price_display = (
                            f"{live_price:.6f}" if live_price > 0 else "unavailable"
                        )
                        logger.info(
                            f"EXIT on {pair} SKIPPED: live {live_price_display} "
                            f"is {dev_pct:.3f}% from signal {price:.6f} "
                            f"(max {self.exit_max_deviation_pct}%, or ticker "
                            f"unavailable); price moved."
                        )
                        # One alert per candle, not per retry. This branch runs
                        # every exit_retry_secs while the exit stays unplaceable,
                        # and it used to send TWO messages per attempt ("Exit
                        # skipped" plus "still pending"), so a single stuck exit
                        # produced a message roughly every 2.5s indefinitely.
                        if (
                            self.rpc_manager
                            and self._exit_skip_notified_ms.get(pair) != candle_ms
                        ):
                            self._exit_skip_notified_ms[pair] = candle_ms
                            self.rpc_manager.send_message(
                                f"⚠️ *Exit pending* `{pair}`\n"
                                f"Signal exit at `{price:.6f}` but live is "
                                f"`{live_price_display}` (`{dev_pct:.3f}%`, max "
                                f"`{self.exit_max_deviation_pct}%`).\n"
                                f"Retrying while the position is open; no further "
                                f"alerts for this candle."
                            )
                        self._exit_retry_after[pair] = time.time() + self.exit_retry_secs
                        continue

                    # A still-resting, unfilled exit limit on this same
                    # candle must not be re-fired — it's already on the book.
                    if self._open_exit_limit_ms.get(pair) == candle_ms:
                        cid = self._open_exit_limit_client_id.get(pair, "")
                        still_resting = False
                        try:
                            open_orders = self.exchange.fetch_open_orders(pair)
                            if cid:
                                still_resting = any(
                                    str(o.get("clientOrderId", "")) == cid
                                    for o in open_orders
                                )
                            else:
                                logger.warning(
                                    f"EXIT on {pair}: exit limit ms mark "
                                    f"set for candle {candle_ms} but no "
                                    f"client_id recorded; cannot verify — "
                                    f"holding this tick."
                                )
                                still_resting = True
                        except Exception as e:
                            logger.warning(
                                f"fetch_open_orders failed for {pair} "
                                f"(exit limit verify); holding: {e}"
                            )
                            still_resting = True
                        if still_resting:
                            logger.debug(
                                f"EXIT on {pair}: exit limit still resting "
                                f"for candle {candle_ms}; holding."
                            )
                            continue
                        # Limit has filled or been cancelled — clear the mark.
                        logger.info(
                            f"EXIT on {pair}: exit limit for candle "
                            f"{candle_ms} no longer on the book (filled or "
                            f"cancelled); clearing dedupe to allow re-place."
                        )
                        self._open_exit_limit_ms.pop(pair, None)
                        self._open_exit_limit_client_id.pop(pair, None)

                    # Mark the candle acted on BEFORE placing the order.
                    self._last_exit_candle_ms[pair] = candle_ms

                    # pos_qty / direction were resolved by the gate at the top of
                    # this block, so the position is not fetched twice per exit.
                    try:
                        if pos_qty > 0 and direction is not None:
                            # LIMIT at the exit signal price, GTX, reduce_only
                            client_order_id = _client_order_id("x", pair)
                            order = self.exchange.create_order(
                                symbol=pair,
                                order_type="LIMIT",
                                side=_close_side(direction),
                                amount=pos_qty,
                                price=price,
                                time_in_force="GTX",
                                reduce_only=True,
                                client_order_id=client_order_id,
                            )
                            # Track the candle this exit limit was placed for.
                            self._open_exit_limit_ms[pair] = candle_ms
                            self._open_exit_limit_client_id[pair] = client_order_id
                            self._open_exit_limit_since[pair] = time.time()
                            logger.info(
                                f"EXIT (LIMIT) on {pair} @ {price:.6f} "
                                f"qty={pos_qty:.4f} dev={dev_pct:.3f}% "
                                f"GTX ttl={self.exit_limit_expires_secs}s {order}"
                            )
                            if self.rpc_manager:
                                self.rpc_manager.send_message(
                                    f"📨 *EXIT ORDER SUBMITTED* `{pair}`\n"
                                    f"Price: `{price:.6f}`\n"
                                    f"Qty: `{pos_qty:.4f}`\n"
                                    f"Type: `{exit_mode}` (dev {dev_pct:.3f}%)\n"
                                    f"Tag: `{last_closed.get('exit_tag', '')}`\n"
                                    "Fill is not confirmed; check `/trades`."
                                )
                        else:
                            # Unreachable: the gate at the top of the block only
                            # lets a real, direction-matching position through.
                            self._last_exit_candle_ms[pair] = candle_ms
                    except Exception as e:
                        # A resting LIMIT that failed to place is not yet on
                        # the book — clear both marks so the next tick can
                        # retry.
                        self._open_exit_limit_ms.pop(pair, None)
                        self._open_exit_limit_client_id.pop(pair, None)
                        # Keep the dedup mark on a failed exit too: re-firing a
                        # reduce-only sell on the same candle is pure spam and
                        # risks double-close. Retry only on the next close.
                        self._exit_cooldown_until[pair] = time.time() + 300
                        logger.error(f"EXIT ORDER FAILED on {pair}: {e} (dedup kept; retrying on next candle close)", exc_info=True)
                        if self.rpc_manager:
                            self.rpc_manager.send_message(f"\u274c *Exit Failed* `{pair}`\n`{str(e)[:200]}`")

            except Exception as e:
                logger.error(f"Error processing {pair}: {e}", exc_info=True)

            # --- Trailing stop update for open positions ---
            try:
                positions = self.exchange.fetch_positions(pair)
                pos_qty = 0.0
                direction = None
                for p in positions:
                    amt = float(p.get("positionAmt", 0) or 0)
                    if amt != 0:
                        pos_qty += abs(amt)
                        direction = LONG if amt > 0 else SHORT
                if pos_qty > 0 and direction is not None:
                    # Use exchange-reported entryPrice; a ticker snapshot is not a valid
                    # substitute and can miss an immediate adverse move after a fill.
                    entry_ref = next(
                        (float(p.get("entryPrice", 0) or 0) for p in positions
                         if abs(float(p.get("positionAmt", 0) or 0)) > 0), 0.0
                    )
                    ticker = self.exchange.fetch_ticker(pair)
                    current_price = float(ticker.get("last", 0.0) or 0.0)
                    if entry_ref > 0 and current_price > 0:
                        self._position_entry_prices[pair] = entry_ref
                        if pair not in self._trail_state:
                            stop_pct = self._atr_stop_pct(pair, entry_ref)
                            self._init_trailing_stop(
                                pair, entry_ref,
                                entry_candle_ms=self._last_entry_candle_ms.get(pair),
                                initial_stop_pct=stop_pct,
                                direction=direction,
                            )
                        elif self._trail_state[pair].get("direction") != direction:
                            # Net position flipped (or the state is from a prior
                            # trade): re-key the state to the position actually
                            # open, otherwise every stop/target is mirrored.
                            logger.warning(
                                f"{pair}: position is now {direction} but trail state "
                                f"said {self._trail_state[pair].get('direction')}; resetting."
                            )
                            self._clear_trailing_stop(pair)
                            stop_pct = self._atr_stop_pct(pair, entry_ref)
                            self._init_trailing_stop(
                                pair, entry_ref,
                                entry_candle_ms=self._last_entry_candle_ms.get(pair),
                                initial_stop_pct=stop_pct,
                                direction=direction,
                            )
                        # Capture the position's live unrealized PnL in ABSOLUTE
                        # USDT. The risk manager divides _daily_pnl by balance to
                        # derive a percentage, so feeding it a percentage would
                        # falsely trip the daily-loss breaker. This is the last
                        # live value before the position closes; it is recorded
                        # by the close branch below.
                        try:
                            state_ref = self._trail_state.get(pair)
                            if state_ref is not None:
                                state_ref["last_unrealized_usdt"] = sum(
                                    float(p.get("unRealizedProfit", 0) or 0)
                                    for p in positions
                                )
                        except (TypeError, ValueError):
                            pass

                        is_short_pos = direction == SHORT

                        # ── 1) Protect first ──
                        # Place/refresh the protective stop (and trail it) BEFORE
                        # any exit decision, so a position is never left
                        # unprotected while the take-profit is being evaluated.
                        if is_short_pos:
                            loss_pct = (current_price - entry_ref) / entry_ref * 100.0
                        else:
                            loss_pct = (entry_ref - current_price) / entry_ref * 100.0
                        if loss_pct >= self.max_position_loss_pct:
                            _st = self._trail_state[pair]
                            if not _st.get("stop_order_id") and not _st.get("exchange_stop_assumed"):
                                self._emergency_reduce_only_exit(
                                    pair,
                                    pos_qty,
                                    f"{self.max_position_loss_pct:g}% position-loss stop "
                                    f"without exchange stop",
                                    direction=direction,
                                )
                        else:
                            self._update_trailing_stop(pair, current_price)

                        # ── 2) Declared take-profit (params.tp_r), measured in R ──
                        # R is the position's stop distance recorded at entry, so
                        # the target scales with the volatility the entry was sized
                        # for. `_tp_target_pct` returns 0 for a position this process
                        # did not open: inventing an R from today's ATR once closed a
                        # live position against a fabricated 0.48% R.
                        tp_pct = self._tp_target_pct(pair)
                        if tp_pct > 0 and pair not in self._tp_exit_submitted:
                            if is_short_pos:
                                gain_pct = (entry_ref - current_price) / entry_ref * 100.0
                            else:
                                gain_pct = (current_price - entry_ref) / entry_ref * 100.0
                            if gain_pct >= tp_pct:
                                logger.info(
                                    f"TAKE-PROFIT hit on {pair} ({direction}): "
                                    f"+{gain_pct:.2f}% >= {tp_pct:.2f}% ({self.tp_r:g}R)"
                                )
                                self._take_profit_exit(
                                    pair,
                                    pos_qty,
                                    f"{self.tp_r:g}R target (+{gain_pct:.2f}%)",
                                    direction=direction,
                                )
                else:
                    # Position just closed: feed the realized result into the
                    # risk manager's circuit breaker. Without this the
                    # consecutive-loss counter never increments and the
                    # breaker can never trip on a losing streak.
                    state = self._trail_state.get(pair)
                    if state and state.get("entry_price"):
                        try:
                            ticker = self.exchange.fetch_ticker(pair)
                            last_px = float(ticker.get("last", 0.0) or 0.0)
                            entry_px = float(state["entry_price"])
                            if last_px > 0 and entry_px > 0:
                                pnl_usdt = state.get("last_unrealized_usdt")
                                if pnl_usdt is None:
                                    # Never record 0.0 blindly: a non-negative
                                    # value would RESET the consecutive-loss
                                    # counter, silently disarming the breaker.
                                    logger.warning(
                                        f"Closed trade on {pair}: no live unrealized "
                                        f"PnL captured before the close; skipping "
                                        f"risk-manager recording for this trade."
                                    )
                                else:
                                    pnl_pct = (last_px - entry_px) / entry_px * 100.0
                                    self.risk_manager.record_trade_result(
                                        float(pnl_usdt)
                                    )
                                    logger.info(
                                        f"Closed trade on {pair}: pnl≈{float(pnl_usdt):.4f} USDT "
                                        f"({pnl_pct:.2f}%; entry={entry_px:.6f}, "
                                        f"last={last_px:.6f}); risk status={self.risk_manager.status}"
                                    )
                        except Exception as pnl_exc:
                            logger.warning(
                                f"Could not record trade result for {pair}: {pnl_exc}"
                            )
                    if pair in self._trail_state:
                        self._clear_trailing_stop(pair)
                    self._tp_exit_submitted.discard(pair)
                    self._position_entry_prices.pop(pair, None)
                    self._exit_retry_after.pop(pair, None)
                    self._open_signal_limit_ms.pop(pair, None)
                    self._open_signal_limit_client_id.pop(pair, None)
                    self._open_signal_limit_since.pop(pair, None)
                    self._open_exit_limit_ms.pop(pair, None)
                    self._open_exit_limit_client_id.pop(pair, None)
                    self._open_exit_limit_since.pop(pair, None)
                    self._risk_exit_inflight_until.pop(pair, None)
            except Exception as e:
                logger.debug(f"Trailing stop update skipped for {pair}: {e}")

        # Update wallet balances
        self.wallets.update()