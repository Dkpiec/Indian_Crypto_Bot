"""DONCHIAN_1D — Donchian breakout, 1-day timeframe. THE LIVE STRATEGY.

Replaces ATR_CHANNEL_2H, which measured negative expectancy in 19/19 backtested
configurations (-83% to -100%), including with all fees removed (-69%).

Rules (mirror-symmetric, both sides):
  LONG  entry : close > highest high of the preceding `donchian_n` bars
  SHORT entry : close < lowest  low  of the preceding `donchian_n` bars
  filter      : volume >= `vol_mult` x its `vol_ma`-bar average
  filter      : close above SMA200 (long) / below SMA200 (short)
  LONG  exit  : close < lowest low of the preceding `exit_donchian_n` bars
  SHORT exit  : close > highest high of the preceding `exit_donchian_n` bars
  stop        : `sl_atr_mult` x ATR from entry (resting on the exchange)
  target      : `tp_r` x R (reduce-only market, worker-side)
  time exit   : `max_hold_bars` bars (worker-side)

Deliberately absent: a trailing stop and a capped target. Both are documented
failure modes in crypto trend following — the trail scratches the tail of the
distribution that pays for the system, and a tight cap forfeits it outright.

The channel is SHIFTED by one bar: a bar's own high must not be part of the
level it is breaking, or every new high would be its own breakout signal.

Backtest (2 years, 29 pairs, 0.14% round-trip friction, out-of-sample validated):
  top-5 momentum whitelist ... 55 trades, 58.2% win, PF 2.82, +84.7%, maxDD 11.9%
  top-10 .............. 78 trades, 50.0% win, PF 1.72, +57.5%, maxDD 19.3%
  Parameter-stable: 19/19 neighbouring configs positive out-of-sample.
  Flat in year 1 (PF 1.00) — the edge is regime-dependent, not constant.

Sizing note: those figures require `sizing_mode: risk` at `risk_pct: 2.0`. Sized
on full_balance instead, the same signal produced 80-88% drawdowns, because a
daily ATR stop is 8-12% of notional rather than the ~2% the old 2h strategy used.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from pandas import DataFrame

from strategy.interface import IStrategy

logger = logging.getLogger(__name__)


class DONCHIAN_1D(IStrategy):
    name = "DONCHIAN_1D"
    timeframe = "1d"
    max_open_trades = 2
    stake_currency = "USDT"
    # Fallback only: the worker's max_position_loss_pct is the operative cap and
    # is set to 100 for this strategy so the wide ATR stop is not truncated.
    stoploss = -0.12
    minimal_roi = {"0": 100}

    params = {
        "donchian_n": 20,
        "exit_donchian_n": 10,
        "vol_ma": 20,
        "vol_mult": 1.2,
        "atr_period": 14,
        "sl_atr_mult": 1.5,
        "tp_r": 2.5,
        "max_hold_bars": 10,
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

        # Shifted: the current bar's own high must not be part of the level it breaks.
        n = int(p["donchian_n"])
        dataframe["dc_high"] = high.rolling(window=n).max().shift(1)
        dataframe["dc_low"] = low.rolling(window=n).min().shift(1)
        nx = int(p.get("exit_donchian_n", 10) or 0)
        if nx > 0:
            dataframe["dc_exit_high"] = high.rolling(window=nx).max().shift(1)
            dataframe["dc_exit_low"] = low.rolling(window=nx).min().shift(1)

        dataframe["vol_ma"] = dataframe["volume"].rolling(window=int(p["vol_ma"])).mean()
        dataframe["sma_trend"] = close.rolling(window=int(p["trend_sma"])).mean()
        dataframe["ema_fast"] = close.ewm(span=int(p["trend_fast"]), adjust=False).mean()
        dataframe["ema_slow"] = close.ewm(span=int(p["trend_slow"]), adjust=False).mean()

        up_move, down_move = high.diff(), -low.diff()
        plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
        minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
        alpha = 1.0 / max(1, int(p["atr_period"]))
        str_ = true_range.ewm(alpha=alpha, adjust=False,
                              min_periods=int(p["atr_period"])).mean()
        plus_di = 100.0 * (plus_dm.ewm(alpha=alpha, adjust=False).mean()
                           / str_.replace(0.0, np.nan))
        minus_di = 100.0 * (minus_dm.ewm(alpha=alpha, adjust=False).mean()
                            / str_.replace(0.0, np.nan))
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
        return sma_ok & ema_ok

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        p = self.params
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = ""

        vol_ok = (dataframe["volume"] >= float(p["vol_mult"]) * dataframe["vol_ma"]).fillna(False)

        long_cond = (dataframe["close"] > dataframe["dc_high"]) & vol_ok
        short_cond = (dataframe["close"] < dataframe["dc_low"]) & vol_ok
        long_cond = long_cond & self._trend_ok(dataframe, True)
        short_cond = short_cond & self._trend_ok(dataframe, False)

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
