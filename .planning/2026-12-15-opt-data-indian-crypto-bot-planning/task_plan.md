# Task Plan: ATR_CHANNEL_2H strategy & execution audit

## Goal
Every defect in the audit findings is either fixed with a regression test or
explicitly recorded as a deliberate non-change, shipped to `main`, deployed, and
verified live without disturbing the open TRX position.

## Next Step
Phase 3: implement the strategy fixes (take-profit, ADX, trivial volume guard).

## Current Phase
Phase 3

## Phases

### Phase 1: Requirements & Discovery
- [x] Understand user intent (deep audit + fix every bug/logic/bad rule)
- [x] Identify constraints (live account, open position, no forced closes)
- [x] Document in findings.md (S1–S8, W1–W7)
- **Status:** complete

### Phase 2: Planning & Structure
- [x] Define approach: fix correctness defects, keep design choices explicit
- [x] Map each finding to a fix or a documented non-change
- **Status:** complete

### Phase 3: Implementation
- [x] S1: implement the declared 4R take-profit (`tp_r` becomes real)
- [x] S2/S5: remove the trivially-true `volume > 0` guard
- [x] S4: compute ADX so the regime filter is real (default off, explicit)
- [x] S6: wire `config.strategy.params` into the strategy
- [x] S3: make `stoploss` meaningful (derive the worker stop from it)
- [x] W2: use the last closed bar's ATR for the initial protective stop
- [x] W1: add a breakeven floor so the trail cannot lock in a loss
- [x] W3: settle the `custom_stoploss` contract (one owner)
- [x] W4: persist risk state across restarts
- **Status:** in_progress

### Phase 4: Testing & Verification
- [ ] Regression tests for every fix (fail before, pass after)
- [ ] Full suite green locally
- [ ] CI green on GitHub
- [ ] Deployed build healthy, TRX untouched
- **Status:** pending

### Phase 5: Delivery
- [ ] Report fixes, deliberate non-changes, and remaining decisions
- **Status:** pending

## Decisions Made
| Decision | Rationale |
|----------|-----------|
| Implement the declared TP instead of deleting `tp_r` | The design and signal monitor both declare a TP; its absence is why winners round-trip into losses. |
| ADX implemented, `min_adx_for_entry` default 0 (off) | Removes a dead gate without silently choking entries; operator opts in. |
| Breakeven floor on the trail | Fixes the lock-in-a-loss rule without changing activation/distance. |
| No short side added | Long-only is a design choice, not a bug; changing it alters risk profile and needs sign-off. |
| No behaviour change to the exit crossover | It is the declared design; the TP supplies the profit exit it lacked. |

## Errors Encountered
| Error | Resolution |
|-------|------------|
| `findings.md` write refused as stale | Read the template first, then wrote. |
