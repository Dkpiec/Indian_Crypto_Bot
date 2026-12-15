"""
ATR_CHANNEL_2H Strategy for Indian_Crypto_Bot.
ATR channel breakout strategy on 2h timeframe — trades BOTH sides.

Rules:
  LONG  entry : close crosses ABOVE mid + atr_mult * ATR  (upper channel break)
  LONG  exit  : close crosses BELOW mid - atr_mult * ATR  (lower channel break)
  SHORT entry : close crosses BELOW mid - atr_mult * ATR  (lower channel break)
  SHORT exit  : close crosses ABOVE mid + atr_mult * ATR  (upper channel break)
  stop  : sl_atr_mult * ATR from entry (enforced by the worker's resting stop;
          above entry for a short, below for a long)
  target: tp_r * R, where R is the same ATR-based stop distance (worker-side)

The crossover exit is deliberately kept as the declared design; it is a SLOW
exit, which is why the take-profit exists. Without tp_r being enforced, every
winner round-tripped through the midline before booking.
"""

import logging
from typing import Any, Optional

import numpy as np
import pandas as pd
from pandas import DataFrame

from strategy.interface import IStrategy

logger = logging.getLogger(__name__)


class ATR_CHANNEL_2H(IStrategy):
    """ATR Channel Breakout Strategy on 2h timeframe."""

    name = "ATR_CHANNEL_2H"
    timeframe = "2h"
    max_open_trades = 4
    stake_currency = "USDT"
    # Stop distance when nothing else is configured. The live stop is placed by
    # the worker from strategy.max_position_loss_pct (falling back to this
    # value), because -0.99/-1.0 here would mean "no stop at all".
    stoploss = -0.05
    # Not consumed by this engine (the worker enforces tp_r instead). Kept for
    # freqtrade-style interface compatibility.
    minimal_roi = {"0": 100}

    # Strategy parameters. These are DEFAULTS — `strategy.params` in the config
    # overrides them key-by-key (wired in bot/main.py).
    params = {
        "atr_period": 14,
        "atr_mult": 1.5,
        "chan_lookback": 40,
        "tp_r": 4.0,
        "sl_atr_mult": 1.0,
        "max_hold_bars": 120,
        "adx_period": 14,
    }

    def populate_indicators(
        self, dataframe: DataFrame, metadata: dict
    ) -> DataFrame:
        """Calculate ATR, channel boundaries and ADX."""
        period = self.params.get("atr_period", 14)
        mult = self.params.get("atr_mult", 1.5)
        lookback = self.params.get("chan_lookback", 40)
        adx_period = int(self.params.get("adx_period", period) or period)

        # True Range
        high = dataframe["high"]
        low = dataframe["low"]
        close = dataframe["close"]
        prev_close = close.shift(1)

        tr1 = high - low
        tr2 = (high - prev_close).abs()
        tr3 = (low - prev_close).abs()
        true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

        # ATR
        dataframe["atr"] = true_range.rolling(window=period).mean()

        # Channel midline (SMA of close)
        dataframe["mid"] = close.rolling(window=lookback).mean()

        # Channel upper/lower bands
        dataframe["upper"] = dataframe["mid"] + (dataframe["atr"] * mult)
        dataframe["lower"] = dataframe["mid"] - (dataframe["atr"] * mult)

        # Previous values for crossover detection
        dataframe["prev_close"] = prev_close
        dataframe["prev_upper"] = dataframe["upper"].shift(1)
        dataframe["prev_lower"] = dataframe["lower"].shift(1)

        # ── ADX (Wilder) ──
        # The worker's regime gate reads last_closed["adx"]. While this column
        # was missing, the gate silently passed on every single entry, so
        # risk.min_adx_for_entry had no effect at all.
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
        minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)

        alpha = 1.0 / max(1, adx_period)
        smoothed_tr = true_range.ewm(alpha=alpha, adjust=False, min_periods=adx_period).mean()
        plus_di = 100.0 * (
            plus_dm.ewm(alpha=alpha, adjust=False, min_periods=adx_period).mean()
            / smoothed_tr.replace(0.0, np.nan)
        )
        minus_di = 100.0 * (
            minus_dm.ewm(alpha=alpha, adjust=False, min_periods=adx_period).mean()
            / smoothed_tr.replace(0.0, np.nan)
        )
        di_sum = (plus_di + minus_di).replace(0.0, np.nan)
        dx = 100.0 * (plus_di - minus_di).abs() / di_sum
        dataframe["adx"] = dx.ewm(alpha=alpha, adjust=False, min_periods=adx_period).mean()

        return dataframe

    def populate_entry_trend(
        self, dataframe: DataFrame, metadata: dict
    ) -> DataFrame:
        """Generate long AND short entry signals on channel breakouts."""
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = ""

        # Long: close crosses above the upper channel band.
        # (The previous `volume > 0` clause was removed: every real candle has
        # positive volume, so it filtered nothing while implying it did.)
        long_condition = (dataframe["close"] > dataframe["upper"]) & (
            dataframe["prev_close"] <= dataframe["prev_upper"]
        )
        dataframe.loc[long_condition, "enter_long"] = 1
        dataframe.loc[long_condition, "enter_tag"] = "atr_channel_breakout_up"

        # Short: close crosses below the lower channel band. The exact mirror —
        # down-breakouts are the same edge in the other direction, and excluding
        # them meant sitting out every bearish leg.
        short_condition = (dataframe["close"] < dataframe["lower"]) & (
            dataframe["prev_close"] >= dataframe["prev_lower"]
        )
        dataframe.loc[short_condition, "enter_short"] = 1
        dataframe.loc[short_condition & ~long_condition, "enter_tag"] = (
            "atr_channel_breakout_down"
        )

        return dataframe

    def populate_exit_trend(
        self, dataframe: DataFrame, metadata: dict
    ) -> DataFrame:
        """Generate long and short exit signals (opposite channel breakouts)."""
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        dataframe["exit_tag"] = ""

        # Long exits when price crosses back below the lower band.
        long_exit = (dataframe["close"] < dataframe["lower"]) & (
            dataframe["prev_close"] >= dataframe["prev_lower"]
        )
        dataframe.loc[long_exit, "exit_long"] = 1
        dataframe.loc[long_exit, "exit_tag"] = "atr_channel_breakout_down"

        # Short exits when price crosses back above the upper band.
        short_exit = (dataframe["close"] > dataframe["upper"]) & (
            dataframe["prev_close"] <= dataframe["prev_upper"]
        )
        dataframe.loc[short_exit, "exit_short"] = 1
        dataframe.loc[short_exit & ~long_exit, "exit_tag"] = (
            "atr_channel_breakout_up"
        )

        return dataframe

    def custom_stoploss(
        self,
        pair: str,
        trade: Any,
        current_time: int,
        current_rate: float,
        **kwargs: Any,
    ) -> Optional[float]:
        """Optional per-tick stop hook — the worker DOES call this.

        Returns None, meaning "no opinion"; the worker's ATR/percentage stop and
        trailing logic stand. Override in a subclass to tighten a stop, e.g.::

            return -max(0.005, (atr * 1.5) / current_rate)

        The returned value is a fraction of the current rate (negative), and the
        worker only ever uses it to RAISE a stop — it can never lower one.
        """
        return None
