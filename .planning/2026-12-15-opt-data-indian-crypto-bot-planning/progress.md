# Progress Log

## Session: 2026-12-15

### Current Status
- **Phase:** 1 - Requirements & Discovery
- **Started:** 2026-12-15

### Actions Taken
-

### Test Results
| Test | Expected | Actual | Status |
|------|----------|--------|--------|

### Errors
| Error | Resolution |
|-------|------------|

## 2026-12-15 — strategy audit (continued)

### Deployed
- `a0b8778` — strategy/execution fixes (TP, ADX, trailing floor, closed-bar ATR,
  restart-safe entry guard, risk persistence, config wiring). CI green.
- `5945abc` — take-profit must not fire on a position it cannot size
  (`entered_here` + `min_stop_pct` floor + protect-before-exit ordering). CI green.
- `0317b64` — materialise the risk-state file on boot. CI green.
- Coolify persistent storage `bg5vip79utvoc9zhhbzvok2k-risk-state` →
  `/app/persistence` (without it the state file died with the container).

### Verified live
- Strategy params load from config (`tp_r`, `sl_atr_mult`, ... logged at boot).
- Risk state persists across a container swap: `Risk state restored: daily_pnl=...`.
- No `Error processing`, no tracebacks, no emergency exits.
- 134 tests passing locally; CI green on all three commits.

### Incident (reported to user)
Deploy `a0b8778` closed the inherited TRX position at +2.17% (+0.414 USDT) via the
new take-profit. Cause: on restart there was no recorded R, so R was recomputed
from that day's ATR (0.48%) and the 4R target became 1.93%. Fixed in `5945abc`:
no TP without a recorded entry R, and R is floored at `min_stop_pct` (2%).

### Remaining (deliberate, needs user decision)
- Short side not implemented (long-only is a design choice, not a bug).
- No backtest harness (`backtest/` is empty) — the strategy's edge is unmeasured.
  This is the largest outstanding gap: none of these fixes has been validated
  against historical round-trip costs.

## 2026-12-15 — short side added (`cb037fc`)

Scope: strategy signals + every directional assumption in the execution path.

- Strategy: `enter_short` below the lower band, `exit_short` above the upper band.
- Worker: direction derived from the position sign (`positionAmt`), never assumed.
  - Protective stop: BUY/above entry for a short, SELL/below for a long (incl. the
    restore-after-failed-replacement path).
  - Trailing: tracks the favourable extreme, ratchets up for longs and DOWN for
    shorts, breakeven floor mirrored (a short cannot lock in a loss either).
  - Take-profit + emergency exits BUY back a short, reduce-only.
  - P&L signs (gain, loss, TP target) computed per direction.
  - Exit signals matched to the open side (a lower break exits a long but is a
    short's ENTRY, so it is ignored while short).
  - Net positions: entry refused while the pair holds a position (no accidental flip).
  - `custom_stoploss` hook stays long-only (its sign convention is long).
  - `/trade_now` takes the newest signal on either side.
- Config: `trading.allow_shorts` (default true).

Tests: 160 passing (+26). Includes an end-to-end pass through `_process_locked`:
down-breakout → SELL entry → filled short → BUY stop above entry.

Deployed `cb037fc`, app healthy, risk state restored, no errors. No live short yet
— a short entry needs a qualifying down-breakout on a closed 2h candle, so the
production path is proven by the loop test, not yet by a live fill.

### Still outstanding
- No backtest harness (`backtest/` empty) and no fee/slippage model. The short side
  doubles the number of untested-in-production paths.

## 2026-12-15 — 2-year backtest (`e085b29`)

Built the harness that never existed: `backtest/{fetch_data,engine,run_backtest,verify_trades}.py`.
Signals come from the real strategy class; 254,069 bars; 29 pairs; 2024-12-15 → 2026-12-15.

Window was a deep bear: BTC -55%, ETH -64%, SOL -74%, equal-weight basket -80% (median -88.6%).

Verdict: **the strategy is not viable.** 19 variants, every one -83% to -100%, best PF 0.95.

- Live config: 4,376 trades, 41.0% win, PF 0.88, -100%. Fee = 0.063R/trade vs gross edge
  +0.021R/trade → -0.042R net per trade, 6.06 trades/day.
- Zero-fee counterfactual: still -69.4% (PF 0.97, 58.5% win) — the raw signal has no edge
  in this window, so friction only accelerates the loss rather than creating it.
- Shorts (PF 0.96) beat longs (PF 0.77) but still lost; a side that cannot profit from an
  80% market decline has no directional edge.
- Nothing rescued it: TP 2R/3R/4R, trail on/off, ADX>=25, 200-SMA regime filter, maker
  fees, 1%-risk sizing, limit entries. Best (H, S) PF 0.95, -99.8%.

Engine verified independently: 13/13 sampled trades re-derived from raw candles
(`verify_trades.py`), no look-ahead (signal at bar close, fill next bar).

Recommendation: halt live trading of this strategy; it has negative expectancy at any size.

## 2026-12-15 — archetype search with IS/OOS discipline (`c898c32`)

Question: is the *premise* wrong, or just the parameters? Tested the Donchian breakout
family the backtesting standard rates viable, on the same data/engine/friction, with
year 1 = in-sample and year 2 = out-of-sample reported independently.

**4H is dead out-of-sample**: all 17 variants PF 0.68-1.00 (IS looked great at 1.2-1.4 —
a textbook in-sample mirage). The live bot trades 2h, one step worse.

**1D holds up.** Full 2 years, continuous:
- top5 momentum whitelist: 55 trades, 58.2% win, PF 2.82, +84.7%, DD 11.9%, expR +0.611
- top10: 78 trades, 50.0% win, PF 1.72, +57.5%, DD 19.3%, expR +0.333
- both sides profitable in a bear market (top10 long PF 1.79 / short PF 1.62)

**Parameter-stable out-of-sample**: 19/19 neighbouring configs positive
(donchian 15/20/25/30 → PF 1.80-2.08; vol 1.0/1.2/1.5 → 1.82-2.34; tp 2/2.5/4R →
1.50-3.26; sl 1.2/1.5/2.5 ATR → 1.70-2.22; hold 5/10/20 → 1.70-2.08).

Verified independently: 6/6 sampled trades re-derived from raw candles (breakout level,
volume ≥1.2×MA20, SMA200 alignment, limit = signal close, limit traded inside fill bar).

Config: 1D, Donchian 20 + vol ≥1.2× MA20 + close vs SMA200, SL 1.5×ATR, TP 2.5R,
time exit 10 bars, max 2 concurrent, 2% risk, no trailing stop, limit entries.

Caveats recorded: year 1 flat (PF 1.00, 25 trades) so the edge is regime-dependent;
55-78 trades is a small sample; top 5 trades = 46-59% of profit; DD 12-19%.

Harness bug caught: tp_r/sl_atr_mult/max_hold_bars are ENGINE params — passing them via
strategy.params silently did nothing and produced identical rows. Rewired before trusting
the sensitivity table.

No live changes made. Live bot still running ATR_CHANNEL_2H (recommend halting).
