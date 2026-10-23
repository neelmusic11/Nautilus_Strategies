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
- Expose the calculated state, candle-open timestamp, target leverage, data health, and venue-confirmation result in logs and strategy-level NUI metadata.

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
- a deterministic classifier accepting the existing pandas `DataFrame` input and returning the existing `(state, long_mult, short_mult)` contract.

S6 will retain and re-export its current constants and a compatibility wrapper named `compute_regime_state`, so existing imports and tests remain valid. The wrapper delegates to the shared implementation with S6's existing logger. Its startup/month-boundary cadence, pandas input contract, insufficient-history fallbacks, exception behavior, return values, logger identity, log levels/order/text, state multipliers, and equality boundaries (`close == SMA` is bear; `ATR rank == 0.40` is chaotic) must remain unchanged. Characterization tests will capture those behaviors before extraction and verify the wrapper and shared implementation remain identical.

S8 owns input validation for minimum history, strict timestamp ordering, duplicate timestamps, finite OHLC values, contiguity, and candle freshness. Those stricter live-safety checks do not alter S6 behavior.

### S8 regime tracker

Add a pure `S8RegimeTracker` with an injected UTC clock and PostgreSQL candle loader. It owns the last accepted 500-row BTC 6-hour window and a snapshot with these fields:

- `state: "A" | "B" | "C" | "D"`
- `target_leverage: 1 | 2 | 3`
- `source_open_ts: datetime | None`
- `calculated_at: datetime`
- `data_status: "healthy" | "grace" | "missing" | "invalid" | "stale"`
- `detail: str`

The leverage mapping is immutable: A=3, B=3, C=2, D=1. Invalid or unavailable evidence produces a fail-safe D/1x snapshot; it does not activate the shared REG-V11 entry-size gate.

PostgreSQL `candles.ts` is the UTC interval-open timestamp. At time `now`, the newest eligible row is the interval whose open is `floor_6h(now) - 6h`. The PostgreSQL query requests only rows at or before that timestamp. Defense in depth is strict: if the injected loader nevertheless returns a row with a later open, the refresh is invalid rather than silently filtering it. The tracker requires exactly 500 eligible rows, strictly increasing unique timestamps, a 6-hour delta between every adjacent row, and finite, strictly positive OHLC values. Every row must also satisfy `high >= low` and both `open` and `close` must lie inside `[low, high]`.

The freshness grace applies only when the newest row is exactly one 6-hour interval behind the expected eligible row and `now` is within `regime_leverage_stale_grace_s` after a UTC 00/06/12/18 boundary. During that grace window, the tracker retains the prior healthy snapshot and target, marks it `grace`, and permits an entry only after the retained target is confirmed at the venue. If there is no prior healthy snapshot, grace produces fail-safe D/1x. A row more than one interval behind is stale immediately; a row one interval behind becomes stale when grace expires. Older or amended rows replace the matching timestamp only when the next full PostgreSQL refresh is read; there is no separate live-bar buffer.

The tracker refreshes from canonical PostgreSQL at startup, on the existing three-minute heartbeat, and immediately before an entry whenever the cached snapshot is not healthy for the current expected interval. Each PostgreSQL query has a two-second timeout. This polling design removes the PostgreSQL/live-subscription race and recovers automatically after startup database failure or updater interruption.

### S8 venue leverage controller

Add an `S8LeverageController` with injected clock and futures-risk client. For each symbol it stores distinct `desired`, `last_attempted`, and `last_confirmed` records containing leverage, margin type, timestamp, and error/status.

Confirmation is authoritative Binance read-back, not the existing process-local idempotency cache. Extend the shared futures-risk client with backward-compatible APIs that:

1. query the symbol's current leverage and margin type from Binance;
2. bypass the existing `(symbol, leverage, margin_type)` success cache when a read-back shows external drift;
3. apply `ISOLATED` plus the target leverage;
4. query again and return a structured result confirming both fields.

The synchronous pre-entry confirmation covers one symbol and has a three-second total deadline. Open-position reconciliation runs in a single background worker so venue latency cannot block five-minute bar processing or exits. Only one reconciliation job may run at a time. Each job starts with one batched account/config read-back, handles at most ten unique S8-owned open symbols, and has a ten-second total budget; unfinished symbols carry to the next heartbeat. The worker receives immutable work items containing symbol, target leverage, margin type, and a monotonically increasing desired-target generation from the strategy thread, then returns structured results under a lock; it must not call Nautilus strategy, cache, clock, or order APIs.

Background and synchronous work share a per-symbol mutex. A pre-entry request records priority and the latest generation before trying to acquire that mutex. The worker rechecks priority and generation immediately before every mutation and after every response; it suppresses the remaining work as soon as its item is stale. If an older mutation is already in flight, pre-entry either acquires the mutex and authoritatively applies/confirms the latest target before allowing the order, or exhausts its deadline and blocks the entry. Once a latest-generation pre-entry confirmation succeeds, an older worker cannot subsequently overwrite it.

Existing futures-risk APIs retain their current timeout and bounded-retry defaults for existing callers. The new deadline-aware APIs instead cap every request timeout to the remaining caller budget, begin no retry that cannot fit within that budget, and leave no request or worker thread running after the synchronous method returns. If margin succeeds but leverage fails, or a POST succeeds but read-back disagrees, the result is unconfirmed. An unconfirmed symbol remains retryable even when the regime target has not changed. No secret or signed request material may appear in the result or logs.

### S8 state and configuration

Add explicit S8 configuration fields:

- `regime_leverage_enabled: bool = false`
- `regime_leverage_stale_grace_s: int = 900` (valid range 60..3600)

The mapping and `ISOLATED` requirement are constants, not operator-tunable parameters. The dataclass default is deliberately `false` so backtests, smoke harnesses, and existing callers preserve current behavior unless they opt in. The deployed S8 YAML explicitly sets it to `true`. When `regime_leverage_enabled=false`, S8 does not load regime candles, configure the futures-risk client, change leverage, or add any leverage-based entry block; existing behavior is preserved.

When enabled, `FUTURES_DEFAULT_MARGIN_TYPE` must resolve to `ISOLATED`. `CROSS`, `CROSSED`, or unset is a failed precondition: S8 continues exits and position management but uses a D/1x desired state and blocks new entries until the precondition and venue confirmation are healthy. The runner's account-wide margin enforcement remains the first layer; S8's read-back is the entry-time proof.

### Data flow

At startup S8 will:

1. Verify the isolated-margin runner precondition.
2. Configure the signed Binance futures-risk client from mounted secrets.
3. Load and validate the latest 500 eligible BTC 6-hour candles from canonical PostgreSQL market data.
4. Invoke the shared S6 classifier; invalid or unavailable input produces fail-safe State D/1x.
5. Publish the strategy-level metadata snapshot.
6. After startup reconciliation, perform a best-effort immediate scan of visible S8-owned open positions and enqueue them for background leverage reconciliation; the heartbeat scan catches positions restored later.

The existing heartbeat refreshes the tracker and scans unique instruments returned by `cache.positions_open(strategy_id=self.id)`. This scan is repeated every heartbeat, so positions restored or reconciled after `on_start` are eventually included. Pending entries are not part of the eager scan because every entry follows the mandatory pre-entry confirmation path. For each owned open symbol, the controller ensures the current desired leverage if the target changed, the symbol is unconfirmed, or authoritative read-back shows external drift. Venue work for existing positions is queued to the bounded background worker described above.

Before a new entry, S8 refreshes stale/non-current regime evidence and performs authoritative venue read-back. It applies the intended isolated-margin leverage if necessary and reads back again. A failed or unconfirmed result blocks the entry and emits a structured warning. S8's existing quantity formula is unchanged.

Strategy-level NUI metadata is updated on every tracker transition and leverage attempt using: `regime_state` (string), `regime_source_open_ts` (ISO-8601 UTC string or null), `regime_calculated_at` (ISO-8601 UTC string), `regime_target_leverage` (integer), `regime_data_status` (status enum), `regime_last_confirmed_at` (latest successful confirmation across any S8 symbol as ISO-8601 UTC or null), `regime_unconfirmed_symbols` (deterministically sorted JSON array of venue-symbol strings), and `regime_last_error` (most recent tracker/controller error or null). `regime_last_error` clears only after the tracker is healthy and all currently owned symbols are confirmed. Per-symbol confirmation details remain internal and are emitted through structured logs; position metadata is unchanged and no new persistence table is introduced.

## Shared-Account Conflict

Binance futures leverage is scoped to account and symbol, not Nautilus strategy. Independent S8 operation can therefore change leverage for an S6, S3, S4, or S5 position on the same symbol. The operator-approved policy is **proceed and warn**: S8 does not block merely because another strategy may own the same symbol. Every change log must identify the independent S8 regime and target and warn that the setting is account-symbol scoped.

Separate strategy containers cannot reliably infer all ownership from local Nautilus caches. Runtime therefore makes no claim of complete overlap detection. Deployment verification uses PostgreSQL open `live_trades` grouped by symbol and strategy plus Binance position/config read-back as the authoritative operational overlap check. This design does not claim strategy-level leverage isolation; a future account-wide coordinator is required if conflicting targets must be prohibited.

## Failure Behavior

- Missing credentials or invalid isolated-margin precondition: desired state is D/1x; continue exits and position management; block new entries because venue confirmation is unavailable.
- Invalid, missing, stale, future, incomplete, gappy, duplicate, unordered, or non-finite market data: publish D/1x with the specific data status; confirm 1x before allowing an otherwise valid signal.
- PostgreSQL unavailable at startup or later: D/1x; heartbeat and pre-entry refresh keep retrying recovery.
- Classifier exception or output outside A/B/C/D: D/1x and a high-visibility error; do not propagate the exception into the strategy event loop.
- Binance rejection, read-back disagreement, or timeout: retain the prior `last_confirmed` record, mark the desired target unconfirmed, log the failure, and block the affected new entry.
- Partial margin/leverage success: treat as unconfirmed, block entry, and retry with authoritative read-back on the next heartbeat and pre-entry attempt.
- A PostgreSQL or venue deadline expiry returns control to the event loop within its stated budget. A timed-out or unfinished background reconciliation remains queued for the next heartbeat.
- Failure while updating an existing open symbol: do not submit corrective orders or close the position automatically; alert and retry every heartbeat even if the target is unchanged.
- CROSS-to-ISOLATED refusal on an existing position: leave the position untouched, report it unconfirmed, and retry after the venue permits conversion.
- Entering fail-safe D immediately sets desired leverage to 1x and attempts 1x on all S8-owned open symbols during that heartbeat.

## Testing Strategy

Tests will be written and observed failing before implementation.

1. Characterize the existing S6 A/B/C/D outputs, insufficient-history and ATR-history fallbacks, equality boundaries, exceptions, exported constants, pandas input, and exact logs before extraction; require exact wrapper/shared parity afterward.
2. Tracker accepts 500 contiguous completed UTC 6-hour rows and rejects insufficient, stale, future, incomplete, gappy, duplicated, unordered, non-finite, non-positive, inverted-range, and out-of-range open/close data.
3. Boundary/grace tests use an injected clock around UTC 00/06/12/18; grace is allowed only for exactly one missing interval, retains a prior healthy target when present, falls back to D/1x without one, and transitions automatically to stale D/1x when PostgreSQL stalls beyond grace.
4. Exact immutable leverage mapping and `regime_leverage_stale_grace_s` bounds.
5. S6 keeps its startup/month-boundary refresh cadence and tuple/import API after extraction.
6. S8 startup/heartbeat/pre-entry refresh recovers from an initial PostgreSQL failure without enabling `reg_v11_enabled`; the disabled default performs none of the new I/O or entry blocking.
7. The startup and repeated ownership scans catch positions visible immediately and positions restored later, and deduplicate instruments from `cache.positions_open(strategy_id=self.id)`.
8. Every entry performs authoritative read-back; an external leverage change after a cached success is detected and corrected.
9. Unchanged targets with failed or partial application remain retryable; margin success plus leverage failure is unconfirmed.
10. Conflicting `FUTURES_DEFAULT_MARGIN_TYPE`, read-back disagreement, and CROSS-to-ISOLATED refusal block entry without changing quantity or signal behavior.
11. Fail-safe D attempts 1x on owned open symbols; existing-position failures alert without forced close.
12. Structured logs and the eight strategy-level NUI metadata fields use the specified aggregate, UTC, null, and deterministic-JSON serialization semantics and reflect desired versus confirmed state without exposing secrets.
13. PostgreSQL, pre-entry, and background-worker timeout tests prove event-loop work returns within the specified budgets with no lingering synchronous request; background reconciliation is single-flight, capped at ten symbols, and carries unfinished work forward.
14. A race test overlaps an older 3x background reconciliation with a transition and pre-entry confirmation to 1x; the entry either observes confirmed 1x or is blocked, and the stale worker cannot overwrite a successful latest-generation confirmation.
15. Same-symbol cross-strategy behavior follows proceed-and-warn, and rollout verification detects overlaps from `live_trades` plus Binance read-back.
16. Existing S6, S8, futures-risk, shared-service, regression, and smoke suites remain green.

## Verification and Rollout Boundary

Implementation verification is limited to unit/integration tests, static checks, and a read-only fresh calculation against canonical PostgreSQL candles. Real signed Binance mutations are forbidden during implementation verification: all futures-risk application tests use fake or mocked HTTP clients. Deployment and any real signed margin/leverage request require separate operator authorization. After an authorized rebuild/restart, verification must include S8 health, BTC 6-hour freshness, logged regime inputs, target leverage, Binance symbol configuration, open-position ownership overlap, and absence of repeated REST failures.
