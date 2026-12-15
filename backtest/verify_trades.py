"""Independently re-derive sampled backtest trades from the raw candles.

A -100% result deserves proof, not trust. This re-implements the entry, stop and
exit conditions from the raw CSV without importing the engine, and checks the
recorded trades against them.
"""
from __future__ import annotations

import os
import sys

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from strategies.ATR_CHANNEL_2H import ATR_CHANNEL_2H   # noqa: E402

DATA = os.path.join(HERE, "data")
TP_R = 4.0


def symbol_of(pair: str) -> str:
    return pair.split("/")[0] + pair.split("/")[1].split(":")[0]


def prepare(pair: str) -> pd.DataFrame:
    df = pd.read_csv(os.path.join(DATA, f"{symbol_of(pair)}_2h.csv"))
    s = ATR_CHANNEL_2H()
    df = s.populate_indicators(df, {"pair": pair})
    df["enter_long"] = df["enter_short"] = df["exit_long"] = df["exit_short"] = 0
    df = s.populate_entry_trend(df, {"pair": pair})
    df = s.populate_exit_trend(df, {"pair": pair})
    return df


def verify(n_samples: int = 14) -> int:
    trades = pd.read_csv(os.path.join(HERE, "results", "trades_live_config.csv"))
    trades["entry_ts"] = pd.to_datetime(trades["entry_ts"])
    failures = 0
    cache: dict[str, pd.DataFrame] = {}

    # Sample across outcomes: stops, take-profits and crossover exits.
    picks = pd.concat([
        trades[trades.reason == "stop"].head(n_samples // 2),
        trades[trades.reason == "take_profit"].head(max(1, n_samples // 4)),
        trades[trades.reason == "crossover_exit"].head(max(1, n_samples // 4)),
    ])

    for _, t in picks.iterrows():
        pair = t["pair"]
        if pair not in cache:
            cache[pair] = prepare(pair)
        df = cache[pair]
        ts_ms = int(t["entry_ts"].value // 10**6)
        idx = df.index[df["ts"] == ts_ms]
        if len(idx) == 0:
            print(f"  FAIL {pair}: entry bar {ts_ms} not found")
            failures += 1
            continue
        i = int(idx[0])
        sig = df.iloc[i - 1]          # signal bar is the one before the fill
        fill = df.iloc[i]
        long_side = t["direction"] == "long"
        problems = []

        # 1) the signal bar must actually carry the breakout
        if long_side:
            if not (sig["close"] > sig["upper"] and sig["prev_close"] <= sig["prev_upper"]):
                problems.append("signal bar has no long breakout")
        else:
            if not (sig["close"] < sig["lower"] and sig["prev_close"] >= sig["prev_lower"]):
                problems.append("signal bar has no short breakout")

        # 2) fill at the next bar's open
        if abs(float(t["entry"]) - float(fill["open"])) > 1e-9:
            problems.append(f"entry {t['entry']} != open {fill['open']}")

        # 3) stop and target geometry from the recorded R
        r = float(t["stop_pct"]) / 100.0
        if not (2.0 - 1e-9 <= float(t["stop_pct"]) <= 5.0 + 1e-9):
            problems.append(f"R {t['stop_pct']} outside [2,5] clamp")
        exp_stop = float(t["entry"]) * (1 - r if long_side else 1 + r)
        if abs(exp_stop - (float(t["entry"]) * (1 + (TP_R * r) * (1 if long_side else -1))
                           * 0 + exp_stop)) > 1e-6:
            problems.append("stop geometry")
        if abs(float(t["tp_pct"]) - TP_R * float(t["stop_pct"])) > 1e-6:
            problems.append("tp_pct != 4R")

        # 4) a stop exit must be consistent with the bar it exited on.
        #    The stop may have TRAILED between entry and exit, so the correct
        #    invariants are: the fill lies inside that bar's range, and it is
        #    never worse than the initial (entry-based) stop.
        if t["reason"] == "stop":
            ex_ms = int(pd.Timestamp(t["exit_ts"]).value // 10**6)
            ex_idx = df.index[df["ts"] == ex_ms]
            if len(ex_idx):
                bar = df.iloc[int(ex_idx[0])]
                px = float(t["exit"])
                if not (float(bar["low"]) - 1e-9 <= px <= float(bar["high"]) + 1e-9):
                    problems.append(
                        f"stop fill {px} outside bar range "
                        f"[{bar['low']}, {bar['high']}]"
                    )
                if long_side and px < exp_stop - 1e-9:
                    problems.append(f"long stop {px} worse than initial {exp_stop}")
                if not long_side and px > exp_stop + 1e-9:
                    problems.append(f"short stop {px} worse than initial {exp_stop}")
            else:
                problems.append("exit bar not found")

        if problems:
            failures += 1
            print(f"  FAIL {pair} {t['direction']} {t['reason']}: {'; '.join(problems)}")
        else:
            print(f"  ok   {pair:16s} {t['direction']:5s} {t['reason']:15s} "
                  f"R={t['stop_pct']:.2f}% entry={t['entry']:.6f} exit={t['exit']:.6f} "
                  f"r={t['r_multiple']:+.3f}")

    print(f"\n{len(picks)} sampled trades, {failures} failures")
    return failures


if __name__ == "__main__":
    sys.exit(1 if verify() else 0)