# S8 Independent Regime-Based Futures Leverage

## Status

Approved in conversation on 2026-10-23. This document defines implementation scope; it does not authorize deployment or restart of the running S8 container.

## Context

S8 ElliotV5HO-5m currently trades Binance USDT-M futures with an account-wide default of isolated margin but does not set exchange leverage from a market regime. Its shared `reg_v11_enabled` gate is intentionally disabled because that gate's 1-hour volatility history is not cold-start seeded and would block entries for about a year.

S6 has a separate four-state V11 classifier over BTC 6-hour candles. It maps regimes to exchange leverage as follows:

| State | Market description | Exchange leverage |
|---|---|---:|
| A | Bull + stable | 3x |
| B | Bull + chaotic | 3x |
| C | Bear + stable | 2x |
| D | Bear + chaotic | 1x |

S6 only refreshes its regime during startup and monthly calibration. The operator has chosen an independent S8 regime that refreshes on every completed BTC 6-hour candle, accepting that S8 can temporarily disagree with S6.

## Goals

- Compute S8's regime independently from fresh BTC 6-hour candles.
- Preserve exact classifier parity with S6 for identical candle input.
- Apply A/B/C/D leverage targets of 3x/3x/2x/1x using isolated margin.
- Apply the target to S8-owned open symbols after a regime change and confirm it before every new S8 entry.
- Fail safely to State D and 1x when regime evidence is not trustworthy.
- Expose the calculated state, candle timestamp, target leverage, and venue-application result in logs and strategy metadata.

## Non-Goals

- Do not enable `reg_v11_enabled` or any shared SL gate.
- Do not multiply S8 order quantity by leverage.
- Do not alter S8 signals, stops, ROI behavior, position limits, or long-only direction.
- Do not change S6's monthly refresh behavior.
- Do not build a centralized leverage coordinator.
- Do not deploy or restart any running container as part of implementation.

## Architecture

### Shared S6 regime module

Extract the existing S6 classifier from `AdaptiveTrendV11_NT.py` into a small shared pure-Python module containing:

- the S6-compatible constants: SMA 200 bars, ATR 14, ATR-rank window 168, and volatility threshold 0.40;
- the exact existing ATR and A/B/C/D calculation;
- a deterministic classifier accepting ordered BTC 6-hour OHLC candles and returning the existing `(state, long_mult, short_mult)` contract;
- optional diagnostics derived in the same pass for S8 logging, without changing the tuple compatibility surface used by S6.

S6 will retain a compatibility wrapper named `compute_regime_state` that delegates to the shared implementation, so existing imports and tests remain valid. Its startup/month-boundary cadence, fallback behavior, return values, log messages, and state multipliers must remain unchanged. Characterization tests will capture the pre-extraction A/B/C/D results and verify the wrapper and shared implementation remain identical.

S8 owns input validation for minimum history, strict timestamp ordering, duplicate timestamps, finite OHLC values, contiguity, and candle freshness. Those stricter live-safety checks do not alter S6 behavior.

### S8 state and configuration

Add explicit S8 configuration fields:

- `regime_leverage_enabled: bool = true`
- `regime_leverage_a: int = 3`
- `regime_leverage_b: int = 3`
- `regime_leverage_c: int = 2`
- `regime_leverage_d: int = 1`
- `regime_leverage_margin_type: str = "ISOLATED"`
- a bounded freshness allowance suitable for completed 6-hour candles

S8 holds the most recent validated regime result and applied target per symbol. This state is independent of `SLGateService` and does not participate in `_sl_size_mult`.

### Data flow

At startup S8 will:

1. Load 500 ordered BTC 6-hour candles from canonical PostgreSQL market data.
2. Reject missing, stale, gappy, duplicate, non-finite, or insufficient history.
3. Invoke the shared S6 classifier for the initial regime; otherwise select fail-safe State D/1x.
4. Configure the existing signed Binance futures-risk client from mounted secrets.
5. Subscribe to BTC 6-hour bars in addition to S8's existing 5-minute universe.
6. Apply the target to symbols with S8-owned open positions; other symbols are configured lazily before entry.

For each completed BTC 6-hour bar S8 will append or replace that timestamp in its bounded buffer, validate the window, invoke the shared classifier, and apply a changed target to S8-owned open symbols. Duplicate delivery of a candle is idempotent.

Before a new entry, S8 will synchronously ensure the intended isolated-margin leverage for that symbol. A failed or unconfirmed call blocks the entry and emits a structured warning. S8's existing quantity formula is unchanged.

## Shared-Account Conflict

Binance futures leverage is scoped to account and symbol, not Nautilus strategy. Independent S8 operation can therefore change leverage for an S6, S3, S4, or S5 position on the same symbol. The implementation must log an explicit warning whenever it changes a symbol's leverage and must identify the independent S8 regime and target.

This design does not claim strategy-level leverage isolation. A future account-wide coordinator is the correct solution if concurrent strategies must hold different leverage targets for the same contract.

## Failure Behavior

- Missing credentials: remain at fail-safe 1x; block new S8 entries that cannot confirm 1x.
- Invalid or stale market data: State D/1x and a high-visibility error.
- PostgreSQL unavailable at startup: State D/1x; continue managing existing positions; entry remains blocked until leverage confirmation succeeds.
- Binance rejection or timeout: retain the last confirmed value in internal state, log the rejection, and block the affected new entry.
- Failure while updating an existing open symbol: do not submit corrective orders or close the position automatically; alert and retry on the next completed BTC 6-hour bar.
- Duplicate BTC bar: replace by timestamp and recompute idempotently.

## Testing Strategy

Tests will be written and observed failing before implementation.

1. Characterize the existing S6 classifier for deterministic A, B, C, and D fixtures before extraction, then require exact wrapper/shared parity after extraction.
2. Validation failures for insufficient, stale, gappy, duplicated, unordered, and non-finite bars.
3. Exact leverage mapping and configuration bounds.
4. S6 keeps its existing startup/month-boundary refresh cadence and tuple API after extraction.
5. S8 startup cold-load computes and stores a regime without enabling `reg_v11_enabled`.
6. Completed 6-hour bar changes leverage; incomplete or duplicate delivery does not double-apply.
7. Only S8-owned open symbols are eagerly updated.
8. Every new entry confirms leverage before order submission.
9. Venue failure blocks the entry without changing order quantity or signal behavior.
10. Existing S6, S8, shared-service, regression, and smoke suites remain green.

## Verification and Rollout Boundary

Implementation verification is limited to unit/integration tests, static checks, and a fresh calculation against canonical PostgreSQL candles. Deployment requires separate operator authorization. After an authorized rebuild/restart, verification must include S8 health, BTC 6-hour freshness, logged regime inputs, target leverage, Binance symbol configuration, open-position ownership overlap, and absence of repeated REST failures.
