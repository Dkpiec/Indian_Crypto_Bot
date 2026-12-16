"""Donchian breakout archetype — the family the backtesting standard rates viable.

Implements the benchmarked 4H/1D breakout template rather than the channel
crossover that failed: a Donchian N-bar breakout, a volume expansion filter, a
trend-regime filter, wide ATR stops and asymmetric 2.5-3R targets. Tight trailing
stops and capped targets are deliberately absent — both are documented failure
modes in crypto trend following.
"""
from __future__ import annotations

import logging
from typing import Optional

import numpy as np
import pandas as pd
from pandas import DataFrame

from strategy.interface import IStrategy

logger = logging.getLogger(__name__)


class DONCHIAN_BREAKOUT(IStrategy):
    name = "DONCHIAN_BREAKOUT"
    timeframe = "4h"
    max_open_trades = 2
    stake_currency = "USDT"
    stoploss = -0.05
    minimal_roi = {"0": 100}

    params = {
        "donchian_n": 20,
        "exit_donchian_n": 10,
        "vol_ma": 20,
        "vol_mult": 1.2,
        "atr_period": 14,
        "sl_atr_mult": 1.5,
        "tp_r": 3.0,
        "max_hold_bars": 30,
        "trend_sma": 200,
        "trend_fast": 20,
        "trend_slow": 50,
        "trend_mode": "sma200",     # sma200 | ema_cross | both | none
        "exit_mode": "donchian",    # donchian | none
    }

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        p = self.params
        high, low, close = dataframe["high"], dataframe["low"], dataframe["close"]

        prev_close = close.shift(1)
        true_range = pd.concat([
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ], axis=1).max(axis=1)
        dataframe["atr"] = true_range.rolling(window=int(p["atr_period"])).mean()

        # Donchian channel over the PRECEDING n bars (shifted: the current bar's
        # own high must not be part of the level it is breaking).
        n = int(p["donchian_n"])
        dataframe["dc_high"] = high.rolling(window=n).max().shift(1)
        dataframe["dc_low"] = low.rolling(window=n).min().shift(1)
        nx = int(p.get("exit_donchian_n", 10) or 0)
        if nx > 0:
            dataframe["dc_exit_high"] = high.rolling(window=nx).max().shift(1)
            dataframe["dc_exit_low"] = low.rolling(window=nx).min().shift(1)

        # Volume expansion vs its own average.
        dataframe["vol_ma"] = dataframe["volume"].rolling(window=int(p["vol_ma"])).mean()

        # Trend regime.
        dataframe["sma_trend"] = close.rolling(window=int(p["trend_sma"])).mean()
        dataframe["ema_fast"] = close.ewm(span=int(p["trend_fast"]), adjust=False).mean()
        dataframe["ema_slow"] = close.ewm(span=int(p["trend_slow"]), adjust=False).mean()

        # ADX, kept for optional regime filtering / parity with the old engine.
        up_move, down_move = high.diff(), -low.diff()
        plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
        minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
        alpha = 1.0 / max(1, int(p["atr_period"]))
        str_ = true_range.ewm(alpha=alpha, adjust=False, min_periods=int(p["atr_period"])).mean()
        plus_di = 100.0 * (plus_dm.ewm(alpha=alpha, adjust=False).mean() / str_.replace(0.0, np.nan))
        minus_di = 100.0 * (minus_dm.ewm(alpha=alpha, adjust=False).mean() / str_.replace(0.0, np.nan))
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
        dataframe["adx"] = dx.ewm(alpha=alpha, adjust=False).mean()
        return dataframe

    def _trend_ok(self, dataframe: DataFrame, long_side: bool) -> pd.Series:
        mode = str(self.params.get("trend_mode", "sma200"))
        close = dataframe["close"]
        if mode == "none":
            return pd.Series(True, index=dataframe.index)
        sma_ok = close > dataframe["sma_trend"] if long_side else close < dataframe["sma_trend"]
        ema_ok = (
            dataframe["ema_fast"] > dataframe["ema_slow"] if long_side
            else dataframe["ema_fast"] < dataframe["ema_slow"]
        )
        if mode == "sma200":
            return sma_ok
        if mode == "ema_cross":
            return ema_ok
        return sma_ok & ema_ok          # both

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        p = self.params
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = ""

        vol_ok = dataframe["volume"] >= float(p["vol_mult"]) * dataframe["vol_ma"]
        vol_ok = vol_ok.fillna(False)

        long_cond = (dataframe["close"] > dataframe["dc_high"]) & vol_ok
        short_cond = (dataframe["close"] < dataframe["dc_low"]) & vol_ok
        long_cond &= self._trend_ok(dataframe, True)
        short_cond &= self._trend_ok(dataframe, False)

        dataframe.loc[long_cond, "enter_long"] = 1
        dataframe.loc[long_cond, "enter_tag"] = "donchian_break_up"
        dataframe.loc[short_cond, "enter_short"] = 1
        dataframe.loc[short_cond & ~long_cond, "enter_tag"] = "donchian_break_down"
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        dataframe["exit_tag"] = ""
        if str(self.params.get("exit_mode", "donchian")) == "none":
            return dataframe
        if "dc_exit_low" not in dataframe:
            return dataframe
        exit_long = dataframe["close"] < dataframe["dc_exit_low"]
        exit_short = dataframe["close"] > dataframe["dc_exit_high"]
        dataframe.loc[exit_long, "exit_long"] = 1
        dataframe.loc[exit_long, "exit_tag"] = "donchian_exit_down"
        dataframe.loc[exit_short, "exit_short"] = 1
        dataframe.loc[exit_short & ~exit_long, "exit_tag"] = "donchian_exit_up"
        return dataframe