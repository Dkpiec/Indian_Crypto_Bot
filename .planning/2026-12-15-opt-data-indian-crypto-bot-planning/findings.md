# Findings & Decisions

## Requirements
- Deep audit of the ATR_CHANNEL_2H strategy logic; fix every bug, logic error and
  bad rule found.
- Live account holds a real position: no change may close or disturb it
  unnecessarily; every fix ships behind tests and a verified deploy.

## Research Findings

Scope: `strategies/ATR_CHANNEL_2H.py`, `bot/worker.py`, `utils/risk_manager.py`,
config plumbing (`bot/main.py`, `config/loader.py`, `entrypoint.sh`, `config.yaml`).

Severity: **B** = breaks/distorts live behaviour, **D** = declared rule that does
not exist (dead knob), **R** = risk/robustness defect.

### Strategy logic
- **S1 (B) No take-profit exists.** `params["tp_r"] = 4.0` is read into
  `worker.tp_r` and never referenced (`grep 'self\.tp_r'` → only the assignment).
  The declared 4R target is imaginary; the signal-monitor script prints a "TP~"
  level the engine never places.
- **S2 (B) The exit rule gives back the entire move.** Entry is a close above
  `mid + 1.5*ATR`; the only profit exit is a close below `mid - 1.5*ATR`. A
  winner must round-trip the midline and 1.5 ATR beyond it before booking, while
  losers had no stop (`stoploss = -0.99`). Structurally negative expectancy —
  the mechanical cause of "losses only".
- **S3 (D) `stoploss = -0.99`, `minimal_roi = {"0": 100}`.** Disabled
  placeholders; `minimal_roi` is never read. `stoploss` is copied onto the
  strategy by `main.py` but never consulted when placing orders.
- **S4 (R) No ADX is ever computed.** The worker reads `last_closed["adx"]` and
  passes `None` when absent, so `check_regime_filter` always passes;
  `min_adx_for_entry: 25.0` is dead in production.
- **S5 (D) `volume > 0`** in both entry and exit conditions is trivially true.
- **S6 (D) Parameters cannot be overridden via config.** The file claims
  "defaults, overridable via config", but `main.py` only copies `timeframe`,
  `max_open_trades`, `stake_currency`, `stoploss`. No `config → strategy.params`
  wiring exists; the override test mutates the strategy object directly.
- **S7 (minor) `numpy as np` imported unused.**
- **S8 (design, not a bug) Long-only** — `populate_entry_trend` sets only
  `enter_long`, so down-breakouts are never traded.

### Execution
- **W1 (B) The trailing rule can lock in a loss.** `trail_activation_pct: 1.0`
  with `trail_distance_pct: 1.5`: the first trail stop is `high * 0.985`, and at
  activation `high ≈ entry * 1.01`, so the stop lands at `≈ entry * 0.9949` —
  below entry. The position is stopped at a small loss the moment trailing
  activates, however healthy the trend.
- **W2 (B) The initial stop's ATR comes from the forming candle.**
  `fetch_ohlcv(...)[-1]` is the still-open bar (the signal path correctly uses
  `df.iloc[-2]`), so the stop distance is computed from an incomplete bar.
- **W3 (D) The worker calls `strategy.custom_stoploss`** every tick while the
  strategy file states the worker never calls it. Base class returns `None`, so
  it is a no-op — two files disagreeing about one contract.
- **W4 (R) Risk state is in-memory.** `_daily_pnl` / `_consecutive_losses` live
  only in the `RiskManager` instance, so every deploy resets both breakers. This
  is why entries were not blocked after today's -2.78 USDT loss.
- **W5 (R) Entry dedup is in-memory.** `_last_entry_candle_ms` is lost on
  restart, so the same closed candle can be re-entered after a restart.
- **W6 (R) No fee/slippage model, and `backtest/` is empty** (only
  `__init__.py`) — there is no backtest capability at all despite the plan
  claiming freqtrade parity. Any implemented target must be judged against
  round-trip cost.
- **W7 (D) No `risk:` config section is ever provided**, so every risk value
  silently uses a `RiskManager` default; `entry_min_deviation_pct` is generated
  into the config but never read.

### Verified correct (no change)
- Signals use the last **closed** bar (`df.iloc[-2]`) — no look-ahead there.
- `_open_position_count()` fails closed when positions can't be read.
- Entry sizing uses free equity / slots (avoids the -2019 margin storm); the
  min-qty guard skips guaranteed rejections.
- `_candle_ms` handles m/h/d/w and defaults to 2h.

## Technical Decisions
| Decision | Rationale |
|----------|-----------|
| Implement the declared 4R take-profit rather than delete `tp_r` | The design (and the signal monitor) both declare a TP level; a missing TP is the core reason winners round-trip into losses. Delete would leave the strategy with no profit exit at all. |
| Implement ADX so the regime gate is real, but default `min_adx_for_entry` to 0 (off) | A dead gate is a lie; silently switching it on at 25 would choke most entries without the operator choosing it. Off-by-default is explicit. |
| Add a breakeven floor to the trailing stop | Fixes W1 without changing activation/distance semantics. |
| Do NOT add short entries | Long-only is a design choice, not a bug. Adding a short side changes the strategy's character and risk profile — needs explicit sign-off. |

## Issues Encountered
| Issue | Resolution |
|-------|------------|
| `.planning/findings.md` write blocked as stale | Read the template first, then wrote; template content preserved under these headings. |

## Resources
- Live app: Coolify `bg5vip79utvoc9zhhbzvok2k` (indian-crypto-bot)
- Repo: Dkpiec/Indian_Crypto_Bot, branch `main`
- Test runner: `/opt/data/.venv/bin/python3 -m pytest tests/ -q`
