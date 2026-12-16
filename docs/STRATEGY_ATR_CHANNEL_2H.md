> **SUPERSEDED — no longer the live strategy.**
> Replaced by `DONCHIAN_1D` (see `docs/STRATEGY_DONCHIAN_1D.md`). This document is
> retained as the accurate record of what ran, and as the reference for the
> measured reason it was retired: negative expectancy in 19/19 backtested
> configurations, and -69% with all fees removed.

# Strategy Specification — ATR_CHANNEL_2H (as deployed)

**Status:** live on Binance Portfolio Margin via Coolify (app `bg5vip79utvoc9zhhbzvok2k`)
**Document scope:** the rules the bot actually executes, read from source. Where the code and
the commented intent disagree, the code is documented and the divergence is flagged.
**Backtest verdict:** negative expectancy in 19/19 tested configurations — see §12. This
document describes what runs, not what works.

---

## 1. Identity

| | |
|---|---|
| Strategy class | `ATR_CHANNEL_2H` (`strategies/ATR_CHANNEL_2H.py`) |
| Execution engine | custom worker, `bot/worker.py` (not Freqtrade) |
| Venue | Binance Portfolio Margin (PAPI), USDⓈ-M perpetuals |
| Position mode | one-way (`positionSide: BOTH`), net positions |
| Timeframe | **2h** candles; signals act on the last **closed** bar |
| Universe | 29 pairs (config `pairlists[0].pairs`) |
| Loop interval | 5 s (`internals.process_throttle_secs`) |
| Heartbeat | 60 s |

Universe: BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX, DOT, LINK, POL, UNI, ATOM, LTC, FIL, APT,
ARB, OP, NEAR, SUI, TRX, WIF, FET, RENDER, INJ, TIA, SEI, JUP, PENDLE — all `…/USDT:USDT`.

---

## 2. Indicators

Computed on the closed series; the worker reads `iloc[-2]`, i.e. the last **completed** candle,
never the forming one.

| Indicator | Definition | Period |
|---|---|---|
| ATR | `SMA(true_range, 14)`, `TR = max(H−L, |H−prevC|, |L−prevC|)` | 14 |
| mid | `SMA(close, 40)` | 40 |
| upper | `mid + atr_mult × ATR` | atr_mult = 1.5 |
| lower | `mid − atr_mult × ATR` | atr_mult = 1.5 |
| ADX | Wilder, 14 | computed, **gate disabled** (§9) |

---

## 3. Entry signal

Evaluated on each closed 2h candle, per pair:

- **Long:** `close > upper` **and** `prev_close ≤ prev_upper` (upward channel breakout)
- **Short:** `close < lower` **and** `prev_close ≥ prev_lower` (downward channel breakout)

Crossover semantics — the previous candle must have been inside the band, so a price that simply
sits outside the channel does not re-trigger. If a candle sets both (impossible in practice) the
signal is discarded with a warning.

There is **no volume condition in the strategy**. An earlier `volume > 0` clause was removed
because every real candle satisfies it; liquidity is instead gated at the worker (§9).

---

## 4. Exit rules

Four paths, checked in this order on every tick:

| # | Exit | Trigger | Order |
|---|---|---|---|
| 1 | **Protective stop** | price reaches the resting stop | exchange-side `STOP_MARKET`, `closePosition=true` |
| 2 | **Take-profit** | favourable move ≥ `tp_r × R` (§8) | `MARKET` `reduceOnly` |
| 3 | **Channel exit** | **long:** close crosses below `lower`; **short:** close crosses above `upper` | `LIMIT` GTX `reduceOnly`, 5 s retry, 1800 s TTL |
| 4 | **Time exit** | 120 closed 2h candles held (= 10 days) | `MARKET` |
| — | **Emergency** | adverse move ≥ 5% with no exchange stop on the book | `MARKET` `reduceOnly` |

The channel exit is honoured **only if it matches the open side**: a break below the channel is a
long's exit but a short's *entry*, so it is ignored while short (and vice versa).

The protective stop is placed **before** the take-profit is evaluated, so a position is never
unprotected while an exit decision is being made.

---

## 5. Position sizing

`trading.use_full_balance: true`:

```
margin_per_slot = free_USDT / max_open_trades          (max_open_trades = 4)
notional        = margin_per_slot × leverage           (leverage = 5)
quantity        = notional / entry_price
```

Free balance is used rather than total, to avoid the Binance `-2019` margin rejection when all
four slots are filled. **Max 4 concurrent positions.** An entry is refused outright when the pair
already holds a position — these are net positions, so an opposite entry would flip the trade
rather than open a second one.

---

## 6. Order execution

**Entry** — post-only limit, never a market order:

- `LIMIT`, `timeInForce=GTX` (post-only) at the signal candle's close
- Skipped when `|live − signal| / signal > entry_max_deviation_pct` (1.0%). If the live price
  cannot be read the entry is **skipped**, not market-bought — the gate exists to avoid chasing.
- TTL 1800 s; if unfilled it expires and the next signal may re-place it
- Duplicate protection (all three must pass): per-candle mark, no resting order with client-order
  prefix `l`/`s` on the book, and no open position on the pair. The resting-order check **fails
  closed** — an unreadable book is treated as "already resting".

**Protective stop** — resting on the exchange so it survives a process death:

```
POST /algo/order
  algoType      = CONDITIONAL
  type          = STOP_MARKET
  triggerPrice  = <stop level, tick-rounded>
  workingType   = MARK_PRICE
  closePosition = true
  positionSide  = BOTH
  side          = SELL (long)  |  BUY (short)
```

**Take-profit / emergency / time exit** — `MARKET`, `reduceOnly=true`, side = opposite of the
position.

**Exchange constraint that shapes the design:** Binance permits only **one** `closePosition=true`
algo order per symbol+direction (error `-4130`). That slot is spent on the protective stop, so
the take-profit cannot be a resting order and is implemented as a market exit instead.

`STOP_LIMIT` is not used: PAPI rejects it (`-1116 Invalid orderType`).

---

## 7. Protective stop and trailing

**Stop distance (R), fixed at entry:**

```
R = clamp( sl_atr_mult × ATR(last closed bar) / entry_price × 100 ,  min_stop_pct ,  max_position_loss_pct )
  = clamp( 1.0 × ATR / price × 100 ,  2.0% ,  5.0% )
```

The 2% floor exists because a 1×ATR stop on a 2h chart of a low-priced coin can be a fraction of
a percent — inside noise and fees — and the take-profit is sized from R, so a tiny R produces a
target one wiggle reaches. The 5% ceiling bounds the loss per trade.

initial stop = `entry × (1 − R)` for a long, `entry × (1 + R)` for a short.

**Trailing** (only once in profit):

| Rule | Value |
|---|---|
| Activation | +1.0% favourable move |
| Trail distance | 1.5% behind the most favourable price |
| Breakeven floor | `entry × (1 + 0.1%)` long / `entry × (1 − 0.1%)` short |
| Direction | ratchets one way only — up for longs, **down** for shorts |
| Replacement | place the new stop **first**, then cancel the old one |

The floor exists because activation (1.0%) is smaller than the trail distance (1.5%): without it
the first trail stop lands *below* entry and the position is stopped out at a loss the moment
trailing engages. The buffer covers round-trip taker fees. Replacement order (new before cancel)
means a failed replacement never leaves the position naked.

**Restart behaviour:** if the stored stop is gone from the exchange it is re-placed from the
recorded price; if the exchange already holds an adopted stop for a position this process did not
open, that stop is trusted and trailing is suppressed for it rather than double-placing.

---

## 8. Take-profit

```
target_pct = tp_r × R        (tp_r = 4.0, R ∈ [2%, 5%])  →  8% – 20% price move
```

Applied as a `reduceOnly MARKET` when the favourable move reaches the target, guarded by a 30 s
in-flight window and one attempt per position.

**Trap that was fixed and must not regress:** the target is computed only for positions this
process opened (`entered_here`). For an inherited position there is no entry-time R, and deriving
one from *today's* ATR produced a fabricated 1.93% "4R target" that closed a live TRX position at
+2.17% — an exit nobody chose. Inherited positions therefore get the stop and trail, and no
take-profit.

---

## 9. Risk gates

| Gate | Value | Effect |
|---|---|---|
| Daily loss | 5% of balance | circuit breaker until UTC midnight |
| Consecutive losses | 3 | circuit breaker |
| ADX (`min_adx_for_entry`) | **0 — disabled** | column is computed but the gate is off |
| Spread | ≤ 0.5% | entry rejected when wider |
| 24h quote volume | ≥ 100,000 USDT | entry rejected below; `None` (unreadable) skips the check rather than blocking |
| Protection gate | — | no entry while the pair's stop is missing or unconfirmed |

Breaker state (daily PnL, consecutive losses, flag) **persists** to
`/app/persistence/risk_state.json` (Coolify persistent volume) and is materialised on boot, so a
losing streak survives a deploy. The daily reset clears the consecutive-loss counter too —
otherwise three losses on one day would latch the breaker permanently.

---

## 10. Direction handling

Direction is **derived from the position's sign** (`positionAmt`), never assumed:

| | Long | Short |
|---|---|---|
| Entry side | BUY | SELL |
| Closing side (stop / TP / emergency / exit) | SELL | BUY |
| Stop position | below entry | **above** entry |
| Stop ratchet | up | **down** |
| Gain | `(price − entry) / entry` | `(entry − price) / entry` |
| Loss | `(entry − price) / entry` | `(price − entry) / entry` |

`trading.allow_shorts: true` enables the short side; `false` reverts to a long-only book.
Client-order prefixes: `l` long entry, `s` short entry, `x` signal exit, `ts` trailing stop,
`tp` take-profit, `risk` emergency.

The `custom_stoploss` hook is consulted for **longs only** — it returns a stop as a negative
fraction of the current rate (a long convention), which is meaningless for a short and would park
a short's stop below the market where it can never trigger.

---

## 11. Effective configuration

Override via environment variable in `entrypoint.sh` / Coolify.

### trading
| Key | Value | Env |
|---|---|---|
| `leverage` | 5 | `LEVERAGE` |
| `use_full_balance` | true | — |
| `allow_shorts` | true | `ALLOW_SHORTS` |
| `min_stop_pct` | 2.0 | `MIN_STOP_PCT` |
| `trail_activation_pct` | 1.0 | `TRAIL_ACTIVATION_PCT` |
| `trail_distance_pct` | 1.5 | `TRAIL_DISTANCE_PCT` |
| `trail_breakeven_buffer_pct` | 0.1 | `TRAIL_BREAKEVEN_BUFFER_PCT` |
| `entry_max_deviation_pct` | 1.0 | `ENTRY_MAX_DEVIATION_PCT` |
| `entry_limit_expires_secs` | 1800 | — |
| `exit_limit_expires_secs` / `exit_retry_secs` | 1800 / 5 | — |
| `force_exit_order_type` | MARKET | — |

### strategy
| Key | Value |
|---|---|
| `atr_period` / `atr_mult` / `chan_lookback` | 14 / 1.5 / 40 |
| `sl_atr_mult` | 1.0 |
| `tp_r` | 4.0 |
| `max_hold_bars` | 120 (10 days on 2h) |
| `max_open_trades` | 4 |
| `max_position_loss_pct` | 5.0 |
| `stoploss` | −0.05 (used only as the fallback for `max_position_loss_pct`) |

### risk
`max_daily_loss_pct` 5.0 · `max_consecutive_losses` 3 · `min_adx_for_entry` 0 ·
`max_spread_pct` 0.5 · `min_volume_usdt` 100000 · `state_path` `/app/persistence/risk_state.json`

---

## 12. Backtested performance — and why this strategy should be stopped

2 years (2024-12-15 → 2026-12-15), 29 pairs, 254,069 bars, 0.14% round-trip friction.

| | Live config |
|---|---|
| Trades | 4,376 (6.06/day) |
| Win rate | 41.0% |
| Profit factor | 0.88 |
| Net | **−100%** |
| Gross edge / trade | +0.021R |
| Friction / trade | **0.063R** |
| Zero-fee counterfactual | **−69.4%** (PF 0.97) |

- **19 of 19 configurations lose 83–100%** (TP 2/2.5/3/4R, trail on/off, ADX ≥ 25, 200-SMA
  filter, maker fees, 1%-risk sizing, limit entries). Best PF reached: 0.95.
- **97.7% of exits are the trailing stop**, at an average of −0.012R (breakeven minus fees).
  The 4R target fires 44 times in 4,376 trades (1.0%).
- Friction is ~3× the gross edge, so net expectancy is −0.042R per trade at any position size —
  sizing only changes how fast the account is consumed.
- Shorts (PF 0.96) beat longs (PF 0.77) but still lost, in a market that fell 80%.

Full report: `backtest/results/REPORT.html`. A viable alternative archetype (1-day Donchian
breakout, PF 1.72–2.82, parameter-stable out-of-sample) is documented there and is **not** wired
into this bot.

---

## 13. Defect history (fixed — do not regress)

| Fix | Why it mattered |
|---|---|
| `tp_r` actually enforced | It was read and never used: the advertised 4R take-profit did not exist |
| Short side implemented end-to-end | Closing orders were hardcoded SELL; a short would have been "protected" by selling more |
| `min_stop_pct` floor (2%) | A sub-1% R made the R-sized target reachable by noise |
| Breakeven floor on the trail | Activation < trail distance put the first stop below entry |
| ATR from the closed bar | The forming candle's ATR was read, so the stop moved with an incomplete bar |
| Take-profit requires entry-time R | An R from today's ATR closed a live position against a fabricated target |
| Risk state persisted | Every deploy silently reset the daily-loss and streak breakers |
| Duplicate-entry guards | Restart lost the in-memory marks; the exchange-side check fails closed |
| `entry_min_deviation_pct` removed | Documented and accepted but read by no code path |

---

## 14. Code map

| Rule | Location |
|---|---|
| Indicators, entry/exit signals | `strategies/ATR_CHANNEL_2H.py` |
| Config → strategy params | `bot/main.py::apply_config_to_strategy` |
| Tick loop, entries, exits, sizing | `bot/worker.py::_process_locked` |
| Stop distance and trailing | `bot/worker.py::_atr_stop_pct`, `_update_trailing_stop` |
| Take-profit | `bot/worker.py::_tp_target_pct`, `_take_profit_exit` |
| Duplicate guards | `bot/worker.py::_has_resting_entry_order`, `_pair_has_open_position` |
| Risk gates and persistence | `utils/risk_manager.py` |
| Algo stop construction | `exchange/papi_client.py::create_um_algo_order` |
| Effective config | `entrypoint.sh`, `config.yaml` |
| Backtest harness | `backtest/engine.py`, `run_backtest.py`, `verify_trades.py` |
| Tests (160) | `tests/` — `test_short_side.py`, `test_short_entry_path.py`, `test_strategy_audit.py` |
