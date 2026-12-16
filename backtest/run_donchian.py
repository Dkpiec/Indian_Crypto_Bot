"""Sweep the Donchian archetype with a strict in-sample / out-of-sample split.

Selection discipline: a configuration is only a candidate if it clears the bar in
BOTH halves independently. Anything that works only in-sample is overfitting, and
that is the failure mode a parameter sweep invites.
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from backtest.engine import Params, load_pair, run                       # noqa: E402
from backtest.strategies_donchian import DONCHIAN_BREAKOUT               # noqa: E402

DATA = os.path.join(HERE, "data")
OUT = os.path.join(HERE, "results")

# 2024-12-16 .. 2026-12-15 split at the midpoint
FULL_START = int(pd.Timestamp("2024-12-16", tz="UTC").timestamp() * 1000)
MID = int(pd.Timestamp("2025-12-15", tz="UTC").timestamp() * 1000)
FULL_END = int(pd.Timestamp("2026-12-15", tz="UTC").timestamp() * 1000)

WHITELISTS = {
    "top5_momentum": ["NEAR/USDT:USDT", "ADA/USDT:USDT", "ETH/USDT:USDT",
                      "UNI/USDT:USDT", "LINK/USDT:USDT"],
    "top10": ["NEAR/USDT:USDT", "ADA/USDT:USDT", "ETH/USDT:USDT", "UNI/USDT:USDT",
              "LINK/USDT:USDT", "SOL/USDT:USDT", "INJ/USDT:USDT", "DOT/USDT:USDT",
              "AVAX/USDT:USDT", "APT/USDT:USDT"],
}

FRICTION = 0.0007          # taker + slippage per side (market exits)


def load(symbol: str, interval: str) -> pd.DataFrame | None:
    path = os.path.join(DATA, f"{symbol}_2h.csv".replace("2h", interval))
    if not os.path.exists(path):
        return None
    df = load_pair(path)
    return df if len(df) > 300 else None


def sym(pair: str) -> str:
    return pair.split("/")[0] + pair.split("/")[1].split(":")[0]


def universe(pairs: list[str], interval: str) -> dict[str, pd.DataFrame]:
    out = {}
    for pair in pairs:
        df = load(sym(pair), interval)
        if df is not None:
            out[pair] = df
    return out


def base_params(interval: str) -> Params:
    return Params(
        tp_r=3.0 if interval == "4h" else 2.5,
        sl_atr_mult=1.5,
        min_stop_pct=0.0,               # let ATR decide; no artificial floor
        max_position_loss_pct=100.0,    # nor ceiling — wide stops are the design
        trail_activation_pct=0.0,
        trail_distance_pct=0.0,         # tight trails are a documented failure mode
        max_hold_bars=30 if interval == "4h" else 10,   # 5 days / 10 days
        max_open_trades=2,              # matches the small-equity concurrency cap
        leverage=5.0,
        allow_shorts=True,
        sizing="fixed_risk",
        risk_pct=2.0,
        entry_fee=FRICTION,
        exit_fee=FRICTION,
        entry_mode="limit_pullback",
    )


def sweep(interval: str) -> list[dict]:
    allpairs = [p for p in pd.read_csv(os.path.join(DATA, "manifest.json"))] if False else None
    from backtest.run_backtest import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    pairs = cfg["pairlists"][0]["pairs"]
    data_all = universe(pairs, interval)
    data_top10 = {k: v for k, v in data_all.items() if k in WHITELISTS["top10"]}
    data_top5 = {k: v for k, v in data_all.items() if k in WHITELISTS["top5_momentum"]}

    base = base_params(interval)
    n_bars = 30 if interval == "4h" else 10

    grid: list[tuple[str, dict, dict]] = []
    for uni_name, uni in (("all29", data_all), ("top10", data_top10), ("top5", data_top5)):
        grid.append((f"{uni_name} | base 4H Donchian20 +SMA200 +vol1.2",
                     uni, {}))
    # one factor at a time off the base, on the top10 universe
    for label, sp, pp in [
        ("both sides vs long-only", {"allow_shorts": False}, {}),
        ("trend: none", {}, {"trend_mode": "none"}),
        ("trend: ema_cross", {}, {"trend_mode": "ema_cross"}),
        ("trend: both", {}, {"trend_mode": "both"}),
        ("donchian 40", {}, {"donchian_n": 40}),
        ("donchian 10", {}, {"donchian_n": 10}),
        ("vol 1.0x", {}, {"vol_mult": 1.0}),
        ("vol 1.5x", {}, {"vol_mult": 1.5}),
        ("no channel exit", {}, {"exit_mode": "none"}),
        ("tp 2.0R", {"tp_r": 2.0}, {}),
        ("tp 4.0R", {"tp_r": 4.0}, {}),
        ("sl 2.0 ATR", {"sl_atr_mult": 2.0}, {}),
        ("sl 3.0 ATR", {"sl_atr_mult": 3.0}, {}),
        ("hold 10 bars", {"max_hold_bars": 10}, {}),
        ("full-balance sizing", {"sizing": "full_balance"}, {}),
    ]:
        grid.append((f"top10 | {label}", data_top10,
                     {"params": sp, "sparams": pp}))

    rows = []
    for label, uni, over in grid:
        sparams = over.get("sparams", {})
        pparams = over.get("params", {})
        for window, (start, end) in (("IS", (FULL_START, MID)), ("OOS", (MID, FULL_END))):
            strat = DONCHIAN_BREAKOUT()
            strat.params = {**DONCHIAN_BREAKOUT.params, **sparams}
            prm = replace(base, start_ms=start, end_ms=end, **pparams)
            try:
                res = run(uni, strat, prm, name=f"{label}|{window}")
            except SystemExit:
                continue
            s = res.stats()
            rows.append({
                "config": label, "window": window,
                "trades": s.get("trades", 0),
                "win": round(s.get("win_rate", 0), 1),
                "pf": round(s.get("pf", 0), 2) if s.get("trades") else 0,
                "net": round(s.get("net_pct", 0), 1),
                "dd": round(s.get("max_dd_pct", 0), 1),
                "expR": round(s.get("expectancy_r", 0), 3),
            })
    return rows


def table(rows: list[dict], interval: str) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    piv = df.pivot_table(index="config", columns="window",
                         values=["trades", "win", "pf", "net", "dd"],
                         aggfunc="first")
    piv.columns = [f"{w}_{m}" for m, w in piv.columns]
    cols = [c for c in ("IS_trades", "IS_win", "IS_pf", "IS_net", "IS_dd",
                        "OOS_trades", "OOS_win", "OOS_pf", "OOS_net", "OOS_dd")
            if c in piv.columns]
    piv = piv[cols]
    piv.insert(0, "tf", interval)
    # a candidate must clear the bar on BOTH halves
    piv["candidate"] = (piv.get("IS_pf", 0) > 1.1) & (piv.get("OOS_pf", 0) > 1.1)
    return piv.sort_values("OOS_pf", ascending=False)


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    all_rows = []
    for interval in ("4h", "1d"):
        print(f"\n{'='*108}\n{interval.upper()} Donchian sweep\n{'='*108}")
        t0 = time.time()
        rows = sweep(interval)
        all_rows.extend(rows)
        df = table(rows, interval)
        with pd.option_context("display.width", 200, "display.max_columns", 30):
            print(df.to_string(float_format=lambda v: f"{v:,.2f}"))
        print(f"({time.time()-t0:.0f}s)")

    with open(os.path.join(OUT, "donchian_sweep.json"), "w") as fh:
        json.dump(all_rows, fh, indent=1)
    print(f"\nwrote {OUT}/donchian_sweep.json")


if __name__ == "__main__":
    main()