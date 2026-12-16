# Strategy Specification — DONCHIAN_1D (live)

**Status:** live on Binance Portfolio Margin via Coolify (app `bg5vip79utvoc9zhhbzvok2k`)
**Replaced:** `ATR_CHANNEL_2H` — negative expectancy in 19/19 backtested configurations
(-83% to -100%), and still -69% with all fees removed. See
`docs/STRATEGY_ATR_CHANNEL_2H.md`.
**Class:** `strategies/DONCHIAN_1D.py` · **Engine:** `bot/worker.py` (unchanged execution path)

---

## 1. Why this replaced the previous strategy

The channel crossover was not mis-parameterised; the premise was wrong. 19
configurations (TP 2/2.5/3/4R, trail on/off, ADX ≥25, 200-SMA filter, maker fees,
1%-risk sizing, limit entries) all lost 83-100%, with a best profit factor of 0.95.
Critically, removing **all** fees still left -69%: friction (~0.063R/trade) was
accelerating a losing system, not hiding a winning one.

This strategy is the archetype that survived out-of-sample validation.

## 2. Rules

Timeframe **1 day**. Signals act on the last **closed** bar; the Donchian channel is
shifted one bar so a bar's own high cannot be part of the level it breaks.

| | Long | Short |
|---|---|---|
| Entry | `close > highest high of previous 20 bars` | `close < lowest low of previous 20 bars` |
| Filters | `volume ≥ 1.2 × SMA20(volume)` **and** `close > SMA200` | same volume filter **and** `close < SMA200` |
| Channel exit | `close < lowest low of previous 10 bars` | `close > highest high of previous 10 bars` |
| Stop | `1.5 × ATR(14)` below entry | `1.5 × ATR(14)` above entry |
| Target | `2.5 × R` (reduce-only market exit) | same |
| Time exit | 10 bars (10 days) | same |

**No trailing stop.** A tight trail scratches the small number of large winners
that pay for the whole system — a documented failure mode of this archetype. It is
disabled by `trading.trail_distance_pct: 0` (the worker treats ≤0 as "no trailing").
**No capped target** beyond the 2.5R take-profit, for the same reason.

## 3. Sizing — the part that is easy to get wrong

`trading.sizing_mode: risk`, `risk_pct: 4.0`:

```
notional = (equity × risk_pct / 100) ÷ (stop_pct / 100)
quantity = notional / price
margin   = notional / leverage        (capped at free balance)
```

`stop_pct` is the **same** `_atr_stop_pct` the worker will place, so R equals
`risk_pct` of equity by construction.

Sized on `full_balance` instead — the previous strategy's model — the identical
signal produced **80-88% drawdowns**, because a daily ATR stop is 8-12% of notional
where the 2h channel's was ~2%. Leverage multiplies the stop distance, not just the
position. This is why `use_full_balance` is `false` here.

**Current caveat:** at ~17 USDT equity, 2% risk yields a ~2.6 USDT order over a
~13% stop, under Binance's 5 USDT minimum notional, so only the lowest-volatility
pair would trade. `risk_pct` is therefore 4.0, which lets 18 of 29 pairs clear the
floor — but drawdown scales with the risk fraction, so ~4% implies roughly a 45%
drawdown against the backtest's 24.6% at 2%. **Return to 2.0 once equity clears ~50 USDT.**

## 4. Measured performance (2 years, 29 pairs, 0.14% round-trip friction)

| Universe | IS yr1 PF | OOS yr2 PF | Full 2y PF | Net | MaxDD | Trades |
|---|---|---|---|---|---|---|
| **all 29 (the live universe, unbiased)** | 1.10 | 1.19 | **1.14** | +18.2% | 24.6% | 111 |
| top-10 whitelist | 1.00 | 2.08 | 1.72 | +57.5% | 19.3% | 78 |
| top-5 whitelist | 1.32 | 3.45 | 2.82 | +84.7% | 11.9% | 55 |

**Read the first row.** The whitelists were chosen with hindsight — those coins
were picked because they trended best in this very window — so their figures are
selection-biased and must not be treated as expected returns. The unbiased estimate
is **PF 1.14, +18% over two years (~9%/yr), with a 24.6% drawdown at 2% risk**, and
it is positive in both halves independently.

Context: the same 2 years were a bear market (BTC -55%, ETH -64%, SOL -74%, equal-weight
basket -80%), and the previous strategy lost 100% in it.

Parameter stability, out-of-sample: 19 of 19 neighbouring configurations were
positive (donchian 15/20/25/30, vol 1.0/1.2/1.5×, TP 2/2.5/4R, SL 1.2/1.5/2.5 ATR,
hold 5/10/20 bars). A curve fit has one working cell; this has none failing.

**4H fails out-of-sample** (all 17 variants, PF 0.68-1.00, despite looking fine
in-sample). This must run on 1D.

## 5. Honest limitations

- **Weak edge.** PF 1.14 on 111 trades is a thin margin; the confidence interval is
  wide. This is not a money printer.
- **Flat for a year.** Year 1 was PF 1.10 / +3.8%. The edge is regime-dependent — a
  trending market pays, a chopping one bleeds. Expect long idle stretches.
- **Low frequency.** ~111 signals in 2 years across 29 pairs — roughly 2-3 entries a
  month, not the 6 a day the old strategy produced.
- **~45% drawdown** at the current 4% risk (24.6% at the validated 2%).
- `min_stop_pct: 0` and `max_position_loss_pct: 99` mean the exchange-side stop is the
  only protection against a large single loss, exactly as modelled. `99` rather than
  `100` because the worker validates `0 < max_position_loss_pct < 100`.
- The 29-pair universe was chosen for liquidity by the previous config; its
  survivorship is not tested.

## 6. Reverting

```
STRATEGY_NAME=ATR_CHANNEL_2H  STRATEGY_TIMEFRAME=2h  MAX_OPEN_TRADES=4 \
MIN_STOP_PCT=2.0  TRAIL_ACTIVATION_PCT=1.0  TRAIL_DISTANCE_PCT=1.5 \
SIZING_MODE=full_balance  MAX_POSITION_LOSS_PCT=5.0
```

## 7. Verification

- Live class signals verified **byte-identical** to the dated backtest class on the
  same data (entries and exits) before deployment.
- `backtest/strategies_donchian.py` now *imports* `strategies/DONCHIAN_1D.py`, so the
  backtest cannot measure a different rule set from the one that trades.
- 171 tests passing, including risk-sizing arithmetic (R = risk_pct of equity,
  invariance to leverage, margin cap, min-notional skip) and the alert-flood regression.
