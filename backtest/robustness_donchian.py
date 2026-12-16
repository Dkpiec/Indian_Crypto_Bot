"""Robustness checks on the 1D Donchian candidate.

An out-of-sample PF of 3.45 on 40 trades is not proof of anything on its own. This
asks the questions that kill fragile backtests: does it survive neighbouring
parameters, is the profit concentrated in a handful of trades, which side earned
it, and what does the full 2-year path look like as one continuous run?
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import replace

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from backtest.engine import Params, run                                    # noqa: E402
from backtest.run_donchian import (FULL_END, FULL_START, MID, WHITELISTS,  # noqa: E402
                                   base_params, universe)
from backtest.strategies_donchian import DONCHIAN_BREAKOUT                 # noqa: E402
from backtest.run_backtest import load_config                             # noqa: E402

OUT = os.path.join(HERE, "results")


def build(sparams: dict, pparams: dict, interval: str = "1d") -> tuple:
    strat = DONCHIAN_BREAKOUT()
    strat.params = {**DONCHIAN_BREAKOUT.params, **sparams}
    return strat, replace(base_params(interval), **pparams)


def go(uni, sparams, pparams, start=None, end=None):
    strat, prm = build(sparams, pparams)
    prm = replace(prm, start_ms=start or FULL_START, end_ms=end or FULL_END)
    return run(uni, strat, prm, name="x")


def main() -> None:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    pairs = cfg["pairlists"][0]["pairs"]
    data = universe(pairs, "1d")
    top10 = {k: v for k, v in data.items() if k in WHITELISTS["top10"]}
    top5 = {k: v for k, v in data.items() if k in WHITELISTS["top5_momentum"]}

    print("=" * 96)
    print("1) FULL 2-YEAR CONTINUOUS (no split) — top10 and top5, base params + trend:none")
    print("=" * 96)
    for name, uni, sp in (("top10 base", top10, {}),
                          ("top5  base", top5, {}),
                          ("top10 trend:none", top10, {"trend_mode": "none"}),
                          ("top5  trend:none", top5, {"trend_mode": "none"})):
        r = go(uni, sp, {})
        s = r.stats()
        print(f"  {name:18s} n={s['trades']:3d} win={s['win_rate']:5.1f}% PF={s['pf']:.2f} "
              f"net={s['net_pct']:+7.1f}% DD={s['max_dd_pct']:5.1f}% "
              f"expR={s['expectancy_r']:+.3f} longPF={s['long'].get('pf',0):.2f} "
              f"shortPF={s['short'].get('pf',0):.2f}")

    print("\n" + "=" * 96)
    print("2) PARAMETER SENSITIVITY on OOS year only (top10) — neighbours must also work")
    print("=" * 96)
    # NOTE: tp_r / sl_atr_mult / max_hold_bars are ENGINE parameters; the
    # strategy only owns donchian_n, vol_mult, trend_mode and exit_mode. Passing
    # an engine knob into strategy.params silently does nothing (it produced
    # identical rows across "different" tp/sl settings the first time round).
    grid = [
        ("donchian 15", {"donchian_n": 15}, {}),
        ("donchian 20 (base)", {}, {}),
        ("donchian 25", {"donchian_n": 25}, {}),
        ("donchian 30", {"donchian_n": 30}, {}),
        ("vol 1.0x", {"vol_mult": 1.0}, {}),
        ("vol 1.2x (base)", {}, {}),
        ("vol 1.5x", {"vol_mult": 1.5}, {}),
        ("trend sma200 (base)", {}, {}),
        ("trend none", {"trend_mode": "none"}, {}),
        ("tp 2.0R", {}, {"tp_r": 2.0}),
        ("tp 2.5R (base)", {}, {}),
        ("tp 4.0R", {}, {"tp_r": 4.0}),
        ("sl 1.2 ATR", {}, {"sl_atr_mult": 1.2}),
        ("sl 1.5 ATR (base)", {}, {}),
        ("sl 2.5 ATR", {}, {"sl_atr_mult": 2.5}),
        ("hold 5 bars", {}, {"max_hold_bars": 5}),
        ("hold 10 (base)", {}, {}),
        ("hold 20 bars", {}, {"max_hold_bars": 20}),
        ("no channel exit", {"exit_mode": "none"}, {}),
    ]
    print(f"  {'variant':22s} {'IS n':>4s} {'IS PF':>6s} {'IS net':>8s} "
          f"{'OOS n':>5s} {'OOS PF':>7s} {'OOS net':>8s} {'OOS DD':>7s}")
    for label, sp_over, pp_over in grid:
        sp = {"vol_mult": 1.2, **sp_over}
        ri = go(top10, sp, pp_over, start=FULL_START, end=MID)
        ro = go(top10, sp, pp_over, start=MID, end=FULL_END)
        si, so = ri.stats(), ro.stats()
        print(f"  {label:22s} {si.get('trades',0):4d} {si.get('pf',0):6.2f} "
              f"{si.get('net_pct',0):+7.1f}% {so.get('trades',0):5d} {so.get('pf',0):7.2f} "
              f"{so.get('net_pct',0):+7.1f}% {so.get('max_dd_pct',0):6.1f}%")

    print("\n" + "=" * 96)
    print("3) CONCENTRATION — best config, OOS year: how much rides on the top few trades?")
    print("=" * 96)
    r = go(top10, {"vol_mult": 1.2}, {}, start=MID)
    tr = sorted(r.trades, key=lambda t: -t.pnl)
    total = sum(t.pnl for t in tr)
    print(f"  {len(tr)} trades, total pnl {total:+.2f}")
    for k in (1, 3, 5):
        share = sum(t.pnl for t in tr[:k]) / total * 100 if total else 0
        print(f"    top {k} trades = {share:5.1f}% of total profit")
    print("  best 5:", [(t.pair.split('/')[0], t.direction, round(t.pnl, 2)) for t in tr[:5]])
    print("  worst 5:", [(t.pair.split('/')[0], t.direction, round(t.pnl, 2)) for t in tr[-5:]])
    print(f"  exit reasons: {r.stats()['reasons']}")
    print(f"  longs: n={r.stats()['long'].get('n',0)} pnl={r.stats()['long'].get('pnl',0):+.2f} | "
          f"shorts: n={r.stats()['short'].get('n',0)} pnl={r.stats()['short'].get('pnl',0):+.2f}")

    print("\n" + "=" * 96)
    print("4) CONCENTRATION on the HIGH-PF variant (top5 base) — is PF 3.45 one lucky trade?")
    print("=" * 96)
    r5 = go(top5, {}, {})
    tr5 = sorted(r5.trades, key=lambda t: -t.pnl)
    tot5 = sum(t.pnl for t in tr5)
    print(f"  {len(tr5)} trades, total {tot5:+.2f}")
    for k in (1, 3, 5):
        print(f"    top {k} = {sum(t.pnl for t in tr5[:k])/tot5*100:5.1f}% of profit")
    print("  best:", [(t.pair.split('/')[0], t.direction, round(t.pnl, 1)) for t in tr5[:4]])

    # persist equity curves for the chart
    curves = {}
    for name, uni, sp in (("top10 full 2y", top10, {}),
                          ("top10 trend:none 2y", top10, {"trend_mode": "none"}),
                          ("top5 full 2y", top5, {})):
        rr = go(uni, sp, {})
        curves[name] = [(int(ts), float(e)) for ts, e in rr.equity_curve]
    with open(os.path.join(OUT, "donchian_curves.json"), "w") as fh:
        json.dump(curves, fh)
    print(f"\nwrote {OUT}/donchian_curves.json")


if __name__ == "__main__":
    main()