"""Portfolio backtester for ATR_CHANNEL_2H under live-equivalent friction.

Design notes (all deliberate, all conservative):

* Signals come from the REAL strategy class (`populate_indicators` /
  `populate_entry_trend` / `populate_exit_trend`), not a reimplementation, so the
  backtest cannot drift from what the bot trades.
* Entry is taken at the OPEN of the bar after the signal. The live bot places a
  post-only LIMIT at the signal close; using the next open is strictly worse
  (breakouts continue) and avoids assuming a pullback fill that may never come.
* Fees are charged on both legs at taker + slippage (0.05% + 0.02% per side,
  0.14% round trip) even though live entries are maker. That over-charges the
  strategy by ~0.03% per trade, on purpose.
* When a bar's range contains both the stop and the target, the STOP is assumed
  to hit first. Intrabar order is unknowable from OHLC, so we take the worse case.
* R (the stop distance) is fixed at entry from the signal bar's ATR and clamped
  to [min_stop_pct, max_position_loss_pct] exactly like the worker's
  `_atr_stop_pct`. The take-profit is tp_r * R, fixed at entry.
* Sizing mirrors the live engine: use_full_balance, `max_open_trades` slots,
  `leverage`, margin = equity / max_open_trades per slot, entries skipped when
  free margin is exhausted.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

TAKER_FEE = 0.0005
MAKER_FEE = 0.0002
SLIPPAGE = 0.0002


@dataclass
class Params:
    tp_r: float = 4.0
    sl_atr_mult: float = 1.0
    min_stop_pct: float = 2.0
    max_position_loss_pct: float = 5.0
    trail_activation_pct: float = 1.0
    trail_distance_pct: float = 1.5
    trail_breakeven_buffer_pct: float = 0.1
    max_hold_bars: int = 120
    max_open_trades: int = 4
    leverage: float = 5.0
    allow_shorts: bool = True
    min_adx: float = 0.0
    # 'full_balance' mirrors the live worker (notional = equity/slots*leverage).
    # 'fixed_risk' sizes from the stop distance so each loss costs risk_pct of
    # equity — used to separate "no edge" from "ruinous sizing".
    sizing: str = "full_balance"
    risk_pct: float = 1.0
    # Trend regime gate: longs only above this SMA, shorts only below (0 = off).
    regime_sma: int = 0
    # 'next_open' fills at the following bar's open (conservative on price).
    # 'limit_pullback' reproduces the live bot: a post-only limit at the signal
    # close, filled only if the next bar trades back through it, else cancelled.
    entry_mode: str = "next_open"
    # In-sample / out-of-sample windows (ms epoch). Indicators are still computed
    # on the full series so the window does not lose its warm-up.
    start_ms: int = 0
    end_ms: int = 0
    # friction
    entry_fee: float = TAKER_FEE + SLIPPAGE
    exit_fee: float = TAKER_FEE + SLIPPAGE


@dataclass
class Position:
    pair: str
    direction: str          # 'long' | 'short'
    entry: float
    qty: float
    notional: float
    stop: float
    tp: float
    stop_pct: float
    entry_ts: int
    bars: int = 0
    best: float = 0.0
    trailing: bool = False


@dataclass
class Trade:
    pair: str
    direction: str
    entry_ts: int
    exit_ts: int
    entry: float
    exit: float
    stop_pct: float
    tp_pct: float
    bars: int
    r_multiple: float
    gross: float = 0.0       # pre-fee P&L
    fees: float = 0.0        # both legs
    notional: float = 0.0
    pnl: float = 0.0
    pnl_pct: float = 0.0     # of equity at entry
    reason: str = ""


@dataclass
class Result:
    name: str
    trades: list[Trade] = field(default_factory=list)
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    initial_equity: float = 100.0
    equity: float = 100.0
    skipped_no_margin: int = 0

    # ---- metrics -------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        n = len(self.trades)
        if not n:
            return {"trades": 0}
        wins = [t for t in self.trades if t.pnl > 0]
        losses = [t for t in self.trades if t.pnl <= 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = -sum(t.pnl for t in losses)
        eq = [e for _, e in self.equity_curve] + [self.equity]
        peak, max_dd = eq[0], 0.0
        for v in eq:
            peak = max(peak, v)
            if peak > 0:
                max_dd = max(max_dd, (peak - v) / peak * 100.0)
        longs = [t for t in self.trades if t.direction == "long"]
        shorts = [t for t in self.trades if t.direction == "short"]

        def sub(ts: list[Trade]) -> dict[str, Any]:
            if not ts:
                return {"n": 0}
            w = [t for t in ts if t.pnl > 0]
            gl = -sum(t.pnl for t in ts if t.pnl <= 0)
            return {
                "n": len(ts),
                "win_rate": len(w) / len(ts) * 100.0,
                "pnl": sum(t.pnl for t in ts),
                "pf": (sum(t.pnl for t in w) / gl) if gl > 0 else float("inf"),
            }

        return {
            "trades": n,
            "win_rate": len(wins) / n * 100.0,
            "pf": (gross_win / gross_loss) if gross_loss > 0 else float("inf"),
            "net_pct": (self.equity / self.initial_equity - 1.0) * 100.0,
            "max_dd_pct": max_dd,
            "expectancy_r": sum(t.r_multiple for t in self.trades) / n,
            "avg_r_win": (sum(t.r_multiple for t in wins) / len(wins)) if wins else 0.0,
            "avg_r_loss": (sum(t.r_multiple for t in losses) / len(losses)) if losses else 0.0,
            "avg_bars": sum(t.bars for t in self.trades) / n,
            "gross_win": gross_win,
            "gross_loss": gross_loss,
            "long": sub(longs),
            "short": sub(shorts),
            "skipped_no_margin": self.skipped_no_margin,
            "reasons": _reason_counts(self.trades),
        }


def _reason_counts(trades: list[Trade]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in trades:
        out[t.reason] = out.get(t.reason, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def load_pair(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["ts"] = df["ts"].astype("int64")
    return df[["ts", "open", "high", "low", "close", "volume"]].reset_index(drop=True)


def prepare(
    df: pd.DataFrame,
    strategy,
    min_adx: float = 0.0,
    regime_sma: int = 0,
) -> pd.DataFrame:
    """Attach indicators and signals using the live strategy implementation."""
    meta = {"pair": "BT/PAIR"}
    out = strategy.populate_indicators(df.copy(), meta)
    out["enter_long"] = 0
    out["enter_short"] = 0
    out["exit_long"] = 0
    out["exit_short"] = 0
    out = strategy.populate_entry_trend(out, meta)
    out = strategy.populate_exit_trend(out, meta)
    if regime_sma > 0:
        out["sma_regime"] = out["close"].rolling(window=regime_sma).mean()
    if min_adx > 0:
        weak = out["adx"].fillna(0.0) < min_adx
        out.loc[weak, ["enter_long", "enter_short"]] = 0
    return out


def _arrays(df: pd.DataFrame) -> dict[str, Any]:
    """Column arrays + ts->row map. Row-wise .iloc over ~250k bars is too slow."""
    return {
        "ts": df["ts"].to_numpy(dtype="int64"),
        "open": df["open"].to_numpy(dtype="float64"),
        "high": df["high"].to_numpy(dtype="float64"),
        "low": df["low"].to_numpy(dtype="float64"),
        "close": df["close"].to_numpy(dtype="float64"),
        "atr": df["atr"].fillna(0.0).to_numpy(dtype="float64"),
        "enter_long": df["enter_long"].fillna(0).to_numpy(dtype="int8"),
        "enter_short": df["enter_short"].fillna(0).to_numpy(dtype="int8"),
        "exit_long": df["exit_long"].fillna(0).to_numpy(dtype="int8"),
        "exit_short": df["exit_short"].fillna(0).to_numpy(dtype="int8"),
        "sma_regime": (df["sma_regime"].to_numpy(dtype="float64")
                       if "sma_regime" in df else None),
        "row_of": {int(ts): i for i, ts in enumerate(df["ts"].values)},
    }


def run(
    data: dict[str, pd.DataFrame],
    strategy,
    params: Params,
    name: str = "run",
    initial_equity: float = 100.0,
) -> Result:
    prepared = {
        pair: prepare(df, strategy, params.min_adx, params.regime_sma)
        for pair, df in data.items()
    }
    arrs = {pair: _arrays(df) for pair, df in prepared.items()}
    timeline = sorted({int(ts) for a in arrs.values() for ts in a["ts"]})
    if params.start_ms:
        timeline = [ts for ts in timeline if ts >= params.start_ms]
    if params.end_ms:
        timeline = [ts for ts in timeline if ts <= params.end_ms]
    if not timeline:
        raise SystemExit("empty window: check BT_START/BT_END against the data range")

    res = Result(name=name, initial_equity=initial_equity, equity=initial_equity)
    equity = initial_equity
    positions: dict[str, Position] = {}
    pending: dict[str, tuple[str, float]] = {}   # pair -> (direction, stop_pct)
    used_margin = 0.0

    for ts in timeline:
        # ── 1) fill entries scheduled on the previous bar ──
        for pair in list(pending):
            a = arrs[pair]
            i = a["row_of"].get(ts)
            if i is None:
                continue
            direction, stop_pct = pending.pop(pair)
            price = float(a["open"][i])
            if params.entry_mode == "limit_pullback":
                limit_px = float(a["_limit"].pop(pair, 0.0)) if "_limit" in a else 0.0
                hi, lo = float(a["high"][i]), float(a["low"][i])
                if limit_px <= 0 or not (lo <= limit_px <= hi):
                    continue          # never traded back to the limit: no fill
                price = limit_px
            if len(positions) >= params.max_open_trades:
                continue
            if price <= 0:
                continue
            if params.sizing == "fixed_risk":
                risk_amt = equity * params.risk_pct / 100.0
                notional = risk_amt / (stop_pct / 100.0)
                notional = min(notional, equity * params.leverage * 0.95)
                margin = notional / params.leverage
            else:
                margin = equity / params.max_open_trades
                notional = margin * params.leverage
            if used_margin + margin > equity:
                res.skipped_no_margin += 1
                continue
            qty = notional / price
            r_mult = 1.0 if direction == "long" else -1.0
            positions[pair] = Position(
                pair=pair,
                direction=direction,
                entry=price,
                qty=qty,
                notional=notional,
                stop=price * (1 - r_mult * stop_pct / 100.0),
                tp=price * (1 + r_mult * params.tp_r * stop_pct / 100.0)
                if params.tp_r > 0 else 0.0,
                stop_pct=stop_pct,
                entry_ts=ts,
                best=price,
            )
            used_margin += margin

        # ── 2) manage open positions on this bar ──
        for pair in list(positions):
            a = arrs[pair]
            i = a["row_of"].get(ts)
            if i is None:
                continue
            p = positions[pair]
            o, h, l, c = (float(a["open"][i]), float(a["high"][i]),
                          float(a["low"][i]), float(a["close"][i]))
            p.bars += 1
            is_long = p.direction == "long"
            exit_price, reason = None, ""

            if is_long:
                if l <= p.stop:
                    exit_price, reason = min(o, p.stop), "stop"
                elif p.tp > 0 and h >= p.tp:
                    exit_price, reason = max(o, p.tp), "take_profit"
                elif int(a["exit_long"][i]) == 1:
                    exit_price, reason = c, "crossover_exit"
                elif p.bars >= params.max_hold_bars:
                    exit_price, reason = c, "max_hold"
                else:
                    p.best = max(p.best, h)
            else:
                if h >= p.stop:
                    exit_price, reason = max(o, p.stop), "stop"
                elif p.tp > 0 and l <= p.tp:
                    exit_price, reason = min(o, p.tp), "take_profit"
                elif int(a["exit_short"][i]) == 1:
                    exit_price, reason = c, "crossover_exit"
                elif p.bars >= params.max_hold_bars:
                    exit_price, reason = c, "max_hold"
                else:
                    p.best = min(p.best, l)

            if exit_price is None and params.trail_distance_pct > 0:
                # mirror the worker: activate, tighten toward the best price,
                # never loosen, breakeven floor covering round-trip fees
                gain = ((p.best - p.entry) / p.entry if is_long
                        else (p.entry - p.best) / p.entry) * 100.0
                if gain >= params.trail_activation_pct:
                    if is_long:
                        cand = p.best * (1 - params.trail_distance_pct / 100.0)
                        cand = max(cand, p.entry * (1 + params.trail_breakeven_buffer_pct / 100.0))
                        p.stop = max(p.stop, cand)
                    else:
                        cand = p.best * (1 + params.trail_distance_pct / 100.0)
                        cand = min(cand, p.entry * (1 - params.trail_breakeven_buffer_pct / 100.0))
                        p.stop = min(p.stop, cand)
                    p.trailing = True

            if exit_price is None:
                continue

            r_mult = 1.0 if is_long else -1.0
            gross = (exit_price - p.entry) / p.entry * r_mult * p.notional
            fees = (p.notional * params.entry_fee
                    + abs(exit_price * p.qty) * params.exit_fee)
            pnl = gross - fees
            equity += pnl
            used_margin -= p.notional / params.leverage
            res.trades.append(
                Trade(
                    pair=pair,
                    direction=p.direction,
                    entry_ts=p.entry_ts,
                    exit_ts=ts,
                    entry=p.entry,
                    exit=exit_price,
                    stop_pct=p.stop_pct,
                    tp_pct=params.tp_r * p.stop_pct if params.tp_r > 0 else 0.0,
                    bars=p.bars,
                    r_multiple=(gross / (p.notional * p.stop_pct / 100.0))
                    if p.stop_pct > 0 else 0.0,
                    gross=gross,
                    fees=fees,
                    notional=p.notional,
                    pnl=pnl,
                    pnl_pct=pnl / max(equity - pnl, 1e-9) * 100.0,
                    reason=reason,
                )
            )
            del positions[pair]

        # ── 3) mark to market, then look for new signals at this close ──
        mtm = equity
        for pair, p in positions.items():
            i = arrs[pair]["row_of"].get(ts)
            if i is None:
                continue
            c = float(arrs[pair]["close"][i])
            r_mult = 1.0 if p.direction == "long" else -1.0
            mtm += (c - p.entry) / p.entry * r_mult * p.notional
        res.equity_curve.append((ts, mtm))

        for pair, a in arrs.items():
            i = a["row_of"].get(ts)
            if i is None:
                continue
            if pair in positions or pair in pending:
                continue
            if len(positions) + len(pending) >= params.max_open_trades:
                continue
            atr = float(a["atr"][i])
            close = float(a["close"][i])
            if atr <= 0 or close <= 0:
                continue
            stop_pct = _clamp(
                atr * params.sl_atr_mult / close * 100.0,
                params.min_stop_pct,
                params.max_position_loss_pct,
            )
            regime = None
            if a["sma_regime"] is not None:
                regime = a["sma_regime"][i]
                if not (regime == regime) or regime <= 0:   # NaN guard
                    continue
            if int(a["enter_long"][i]) == 1:
                if regime is not None and close <= regime:
                    continue
                pending[pair] = ("long", stop_pct)
                a.setdefault("_limit", {})[pair] = close
            elif params.allow_shorts and int(a["enter_short"][i]) == 1:
                if regime is not None and close >= regime:
                    continue
                pending[pair] = ("short", stop_pct)
                a.setdefault("_limit", {})[pair] = close

    res.equity = equity
    return res


def monthly_returns(res: Result) -> pd.DataFrame:
    """Month-by-month equity change from the mark-to-market curve."""
    if not res.equity_curve:
        return pd.DataFrame()
    df = pd.DataFrame(res.equity_curve, columns=["ts", "equity"])
    df["dt"] = pd.to_datetime(df["ts"], unit="ms")
    df["month"] = df["dt"].dt.strftime("%Y-%m")
    g = df.groupby("month")["equity"].last()
    prev = g.shift(1)
    prev.iloc[0] = res.initial_equity
    out = pd.DataFrame({"equity": g, "ret_pct": (g / prev - 1.0) * 100.0})
    return out