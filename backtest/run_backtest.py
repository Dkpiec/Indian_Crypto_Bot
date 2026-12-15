"""Run the ATR_CHANNEL_2H sweep over the cached 2h history and report.

Usage:  python3 backtest/run_backtest.py [config.yaml]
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

from backtest.engine import Params, load_pair, monthly_returns, run   # noqa: E402
from bot.main import apply_config_to_strategy                        # noqa: E402
from strategies.ATR_CHANNEL_2H import ATR_CHANNEL_2H                 # noqa: E402

DATA = os.path.join(HERE, "data")
OUT = os.path.join(HERE, "results")


def load_config(path: str) -> dict:
    import yaml

    with open(path) as fh:
        return yaml.safe_load(fh)


def load_data(config: dict) -> dict[str, pd.DataFrame]:
    pairs = config["pairlists"][0]["pairs"]
    data = {}
    missing = []
    for pair in pairs:
        sym = pair.split("/")[0] + pair.split("/")[1].split(":")[0]
        path = os.path.join(DATA, f"{sym}_2h.csv")
        if not os.path.exists(path):
            missing.append(sym)
            continue
        df = load_pair(path)
        if len(df) < 500:
            missing.append(sym)
            continue
        data[pair] = df
    if missing:
        print(f"  (no/short data, excluded: {', '.join(missing)})")
    return data


def params_from_config(config: dict) -> Params:
    strat_conf = config.get("strategy", {})
    tr = config.get("trading", {})
    sp = strat_conf.get("params", {})
    return Params(
        tp_r=float(sp.get("tp_r", 4.0)),
        sl_atr_mult=float(sp.get("sl_atr_mult", 1.0)),
        min_stop_pct=float(tr.get("min_stop_pct", 2.0)),
        max_position_loss_pct=float(strat_conf.get("max_position_loss_pct", 5.0)),
        trail_activation_pct=float(tr.get("trail_activation_pct", 1.0)),
        trail_distance_pct=float(tr.get("trail_distance_pct", 1.5)),
        trail_breakeven_buffer_pct=float(tr.get("trail_breakeven_buffer_pct", 0.1)),
        max_hold_bars=int(sp.get("max_hold_bars", 120)),
        max_open_trades=int(strat_conf.get("max_open_trades", 4)),
        leverage=float(tr.get("leverage", 5)),
        allow_shorts=bool(tr.get("allow_shorts", True)),
    )


def fmt_row(name: str, s: dict) -> str:
    return (
        f"{name:26s} {s.get('trades',0):5d} {s.get('win_rate',0):7.1f}% "
        f"{s.get('pf',0):6.2f} {s.get('net_pct',0):+9.1f}% "
        f"{s.get('max_dd_pct',0):6.1f}% {s.get('expectancy_r',0):+7.3f} "
        f"{s.get('avg_bars',0):6.1f}"
    )


def main() -> None:
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "config.yaml")
    config = load_config(cfg_path)
    os.makedirs(OUT, exist_ok=True)

    print("Loading cached 2h history ...")
    data = load_data(config)
    bars = sum(len(d) for d in data.values())
    span = (min(d["ts"].min() for d in data.values()),
            max(d["ts"].max() for d in data.values()))
    print(f"  {len(data)} pairs | {bars:,} bars | "
          f"{time.strftime('%Y-%m-%d', time.gmtime(span[0]/1000))} -> "
          f"{time.strftime('%Y-%m-%d', time.gmtime(span[1]/1000))}")

    base = params_from_config(config)

    variants: list[tuple[str, Params]] = [
        ("A: live config (both sides)", base),
        ("B: long-only", replace(base, allow_shorts=False)),
        ("C: no take-profit (as shipped)", replace(base, tp_r=0.0)),
        ("D: no trailing stop", replace(base, trail_distance_pct=0.0)),
        ("E: + ADX>=25 filter", replace(base, min_adx=25.0)),
        ("F: no TP + long-only (original)", replace(base, tp_r=0.0, allow_shorts=False)),
        ("G: TP 2R", replace(base, tp_r=2.0)),
        ("H: TP 2R + no trail", replace(base, tp_r=2.0, trail_distance_pct=0.0)),
        ("I: TP 3R + trail 3%/2%", replace(base, tp_r=3.0, trail_activation_pct=3.0,
                                           trail_distance_pct=2.0)),
        ("J: live cfg, 1% risk sizing", replace(base, sizing="fixed_risk", risk_pct=1.0)),
        ("K: TP 2R + no trail + 1% risk", replace(base, tp_r=2.0, trail_distance_pct=0.0,
                                                  sizing="fixed_risk", risk_pct=1.0)),
        ("L: + 200-SMA regime filter", replace(base, regime_sma=200)),
        ("M: 200-SMA + no trail", replace(base, regime_sma=200, trail_distance_pct=0.0)),
        ("N: 200-SMA + TP2R + no trail", replace(base, regime_sma=200, tp_r=2.0,
                                                 trail_distance_pct=0.0)),
        ("O: live cfg, maker fees",
         replace(base, entry_fee=0.0002 + 0.0001, exit_fee=0.0002 + 0.0001)),
        ("P: 200-SMA + maker fees",
         replace(base, regime_sma=200, entry_fee=0.0003, exit_fee=0.0003)),
        ("Q: live cfg, limit entries (as bot trades)",
         replace(base, entry_mode="limit_pullback", entry_fee=0.0002)),
        ("R: limit entries + maker exits",
         replace(base, entry_mode="limit_pullback", entry_fee=0.0002,
                 exit_fee=0.0003)),
        ("S: limit entries + TP2R + no trail",
         replace(base, entry_mode="limit_pullback", entry_fee=0.0002,
                 tp_r=2.0, trail_distance_pct=0.0)),
    ]

    results = {}
    print("\n" + "=" * 92)
    print(f"{'variant':26s} {'trades':>5s} {'win%':>7s} {'PF':>6s} "
          f"{'net%':>9s} {'maxDD':>6s} {'expR':>7s} {'bars':>6s}")
    print("=" * 92)
    for name, params in variants:
        strategy = ATR_CHANNEL_2H()
        apply_config_to_strategy(strategy, config.get("strategy", {}))
        t0 = time.time()
        res = run(data, strategy, params, name=name)
        s = res.stats()
        results[name] = (res, s, params)
        print(fmt_row(name, s), f"({time.time()-t0:.0f}s)")
    print("=" * 92)

    main_res, main_stats, main_params = results["A: live config (both sides)"]

    # ---- detail for the live config -------------------------------------
    print("\nExit reasons (live config):")
    for reason, count in main_stats["reasons"].items():
        subset = [t for t in main_res.trades if t.reason == reason]
        pnl = sum(t.pnl for t in subset)
        print(f"  {reason:16s} {count:5d}  pnl {pnl:+8.2f}  "
              f"avg R {sum(t.r_multiple for t in subset)/len(subset):+.3f}")

    print("\nBy side (live config):")
    for side in ("long", "short"):
        s = main_stats[side]
        if s.get("n"):
            print(f"  {side:5s} n={s['n']:4d}  win={s['win_rate']:5.1f}%  "
                  f"PF={s['pf']:.2f}  pnl={s['pnl']:+.2f}")

    print("\nBy year (live config):")
    trades = main_res.trades
    for year, label in (("2025", "2025"), ("2026", "2026")):
        subset = [t for t in trades
                  if time.gmtime(t.exit_ts / 1000).tm_year == int(year)]
        if not subset:
            continue
        wins = [t for t in subset if t.pnl > 0]
        gl = -sum(t.pnl for t in subset if t.pnl <= 0)
        gw = sum(t.pnl for t in wins)
        print(f"  {label}: n={len(subset):4d} win={len(wins)/len(subset)*100:5.1f}% "
              f"PF={gw/gl if gl else float('inf'):.2f} "
              f"pnl={sum(t.pnl for t in subset):+.2f}")

    print("\nTop / bottom pairs (live config):")
    per_pair = {}
    for t in trades:
        d = per_pair.setdefault(t.pair, {"n": 0, "pnl": 0.0})
        d["n"] += 1
        d["pnl"] += t.pnl
    ranked = sorted(per_pair.items(), key=lambda kv: -kv[1]["pnl"])
    for pair, d in ranked[:5]:
        print(f"  + {pair:22s} n={d['n']:3d} pnl={d['pnl']:+7.2f}")
    for pair, d in ranked[-5:]:
        print(f"  - {pair:22s} n={d['n']:3d} pnl={d['pnl']:+7.2f}")

    monthly = monthly_returns(main_res)
    if not monthly.empty:
        print("\nMonthly returns (live config, %):")
        row = []
        for month, r in monthly["ret_pct"].items():
            row.append(f"{month}:{r:+.1f}")
        for i in range(0, len(row), 6):
            print("  " + "  ".join(row[i:i + 6]))

    # ---- persist ---------------------------------------------------------
    payload = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "bars": bars,
        "pairs": len(data),
        "window": {
            "start": time.strftime("%Y-%m-%d", time.gmtime(span[0] / 1000)),
            "end": time.strftime("%Y-%m-%d", time.gmtime(span[1] / 1000)),
        },
        "friction": {
            "entry_fee_pct": base.entry_fee * 100,
            "exit_fee_pct": base.exit_fee * 100,
            "note": "taker + slippage both legs; live entries are maker",
        },
        "variants": {name: s for name, (_, s, _) in results.items()},
        "live_params": {
            "tp_r": main_params.tp_r,
            "min_stop_pct": main_params.min_stop_pct,
            "max_position_loss_pct": main_params.max_position_loss_pct,
            "trail_activation_pct": main_params.trail_activation_pct,
            "trail_distance_pct": main_params.trail_distance_pct,
            "max_hold_bars": main_params.max_hold_bars,
            "max_open_trades": main_params.max_open_trades,
            "leverage": main_params.leverage,
        },
        "monthly": monthly["ret_pct"].round(2).to_dict() if not monthly.empty else {},
    }
    with open(os.path.join(OUT, "summary.json"), "w") as fh:
        json.dump(payload, fh, indent=1, default=str)

    pd.DataFrame([{
        "pair": t.pair, "direction": t.direction, "reason": t.reason,
        "entry_ts": pd.to_datetime(t.entry_ts, unit="ms"),
        "exit_ts": pd.to_datetime(t.exit_ts, unit="ms"),
        "entry": t.entry, "exit": t.exit, "stop_pct": t.stop_pct,
        "tp_pct": t.tp_pct, "bars": t.bars, "r_multiple": round(t.r_multiple, 4),
        "pnl": round(t.pnl, 6),
    } for t in main_res.trades]).to_csv(os.path.join(OUT, "trades_live_config.csv"),
                                        index=False)

    try:
        make_chart(results, os.path.join(OUT, "equity_curves.png"))
        print(f"\nwrote {OUT}/summary.json, trades_live_config.csv, equity_curves.png")
    except Exception as exc:                                   # pragma: no cover
        print(f"\nchart skipped: {exc}")


def make_chart(results: dict, path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(13, 8.5),
                                   gridspec_kw={"height_ratios": [2.2, 1]})
    colors = ["#0B7285", "#C92A2A", "#E8590C", "#5F3DC4", "#2B8A3E", "#868E96"]
    for (name, (res, _, _)), color in zip(results.items(), colors):
        if not res.equity_curve:
            continue
        ts = pd.to_datetime([t for t, _ in res.equity_curve], unit="ms")
        eq = [e for _, e in res.equity_curve]
        ax1.plot(ts, eq, label=f"{name}  ({res.equity/100-1:+.1%})",
                 linewidth=1.3, color=color)
        peak = pd.Series(eq).cummax()
        dd = (pd.Series(eq) / peak - 1) * 100
        ax2.plot(ts, dd, linewidth=1.0, color=color, alpha=0.85)

    ax1.set_title("ATR_CHANNEL_2H · 2 years · 2h · Binance USDT-M "
                  "(0.14% round-trip friction)", fontsize=13, weight="bold")
    ax1.set_ylabel("Equity (start = 100)")
    ax1.legend(fontsize=8.5, loc="upper left")
    ax1.grid(alpha=0.25)
    ax2.set_ylabel("Drawdown %")
    ax2.grid(alpha=0.25)
    ax2.axhline(0, color="#333", linewidth=0.8)
    fig.tight_layout()
    fig.savefig(path, dpi=135)
    plt.close(fig)


if __name__ == "__main__":
    main()