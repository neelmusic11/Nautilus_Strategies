# Order ID Namespacing + Journal Hardening Tickets

Date: 2026-07-15
Scope: Nautilus_Strategies live runner, strategy configs, bridge notifications, and tests.

## Evidence Summary

- Live order IDs collided across separate strategy containers because NT core assigns `order_id_tag=000` inside each single-strategy process when no explicit tag is configured.
- S8 corruption evidence at 2026-07-14 14:15 UTC:
  - S8 created LA orders `O-20260714-141500-NT-000-1` and `O-20260714-141500-NT-000-2`.
  - S8 then received NEAR and UNI execution reports with the same client order IDs.
  - S8 booked external UNI qty into `S8-ELLIOT-LAUSDT-PERP-1-LONG`, producing one durable LA row with `qty=726.2` and about `-39.76 USDT` uPnL.
- Postgres duplicate query since 2026-07-13 20:00 UTC found repeated cross-strategy/cross-instrument IDs including:
  - `O-20260714-141500-NT-000-2`: 3 strategies, 2 instruments, 557 rows.
  - `O-20260714-141500-NT-000-1`: 3 strategies, 2 instruments, 11 rows.
- Current `main` includes the Phase E.5 StrategyId CI guard, but that guard is explicitly "no live change" and does not make client order IDs unique across containers.
- Prior EXTERNAL position-notification guard commits exist on `fix/bridge-external-position-notify-guard`, but are not ancestors of `main`, so live bridge code still emits Telegram `TRADE_ENTRY` / `TRADE_EXIT` for bare external positions.
- S8 dynamic universe has `universe: []`, and `strategy_instrument_claims` is empty, so the runner derived no reconciliation scope and live startup logged:
  - `config.reconciliation_instrument_ids=None`
  - `config.filter_unclaimed_external_orders=False`
  - `config.position_check_interval_secs=None`

## Binance / NT Constraints

- Binance futures `newClientOrderId` supports custom client IDs; current IDs such as `O-20260714-141500-NT-000-2` are accepted.
- The fix must keep IDs short, ASCII, and deterministic enough for journaling.
- NT core builds client order IDs from `TraderId.get_tag()` + `StrategyId.get_tag()` + count.
- In the current NT core, the strategy tag is the `order_id_tag`; therefore setting a unique `order_id_tag` is the narrowest fix.
- Do not switch to UUID client order IDs unless deterministic strategy attribution becomes impossible; UUIDs would reduce operator readability and weaken long-term journal scans.

## Ticket Checklist

### T1 - Per-Strategy Client Order ID Namespace

- [x] Add a fleet-level mapping from NUI strategy ID / config path to a short order ID tag.
- [x] Use stable, readable tags:
  - S3: `S3`
  - S4: `S4`
  - S5: `S5`
  - S8: `S8`
  - NS4DCA: `N4`
  - AT-V11: `AT`
  - S17 and future strategies: derive from leading slot token when present.
- [x] Inject `strategy_config_dict["order_id_tag"]` only when the strategy config did not explicitly define one.
- [x] Do not inject `strategy_id`; the existing Phase E.5 guard remains valid.
- [x] Add a CI test proving all runnable live strategies resolve to unique non-`000` order ID tags.
- [x] Add a test proving S8 effective config gets `order_id_tag="S8"`.
- [x] Acceptance: new live order IDs should look like `O-YYYYMMDD-HHMMSS-NT-S8-1`, not `O-...-NT-000-1`.

### T2 - Config and Journal Compatibility

- [x] Validate the generated tags fit NT/Binance client order ID constraints.
- [x] Add a test that tags are uppercase alphanumeric and short.
- [x] Confirm `live_trades.opening_order_id` and `order_events.client_order_id` can store the new IDs without schema changes.
- [x] Acceptance: no DB migration is needed for the new ID format.

### T3 - Restore EXTERNAL Position Notification Guard

- [x] Add/restore tests for `_on_position_event` so EXTERNAL `PositionOpened`, `PositionClosed`, and `PositionAdjusted` do not emit strategy-scoped Telegram notifications or funding writes.
- [x] Reapply the guard from the audited branch into current `main` code.
- [x] Keep owned/claimed non-external position events emitting normally.
- [x] Acceptance: one real fill produces one owning-strategy notification, not one notification per running strategy.

### T4 - Durable Journal Boundary

- [x] Keep durable `live_trades` writes on the fill/finalize path only.
- [x] Ensure bridge Telegram notifications are treated as display events, not journal authority.
- [x] Add or adjust tests so bare venue position IDs do not masquerade as per-strategy trade journal entries.
- [x] Acceptance: Telegram count can never be used as durable trade count without matching `live_trades` rows.

### T5 - Reconciliation Scope for Dynamic Universes

- [x] Preserve current behavior that avoids broad all-account position reconciliation storms.
- [x] Add a ticketed guard or runtime warning when a live strategy has `external_order_claims` capability, dynamic `universe: []`, empty `strategy_instrument_claims`, and position checks disabled.
- [x] Decide whether to fail closed or warn loudly for dynamic-universe strategies with no claim scope. Initial implementation should prefer loud warning over boot failure unless tests reveal a safe deterministic claim source.
- [x] Acceptance: operators can see when a strategy has no continuous position-check protection.

### T6 - Verification and Deployment Notes

- [x] Run targeted unit tests for runner config and bridge guard.
- [x] Run broader existing command-lifecycle/fleet tests if runtime permits.
- [x] Operator later requested fresh deployment/reset; strategy containers were stopped, rebuilt, recreated, and restarted from the patched image.
- [x] Produce a deployment note listing containers that were rebuilt/restarted to activate new client order ID tags.
- [x] Acceptance: final report includes exact tests run, exact failures if any, and remaining live deployment steps.

### T7 - Second-Pass Ownership Firewall (Static Universe Is Not Ownership)

- [x] Evidence gathered: post-UID-fix order IDs were unique and readable, for example `O-20260715-084500-NT-S3-1`, `O-20260715-084500-NT-S8-1`, and later S8 IDs such as `O-20260715-090500-NT-S8-14`.
- [x] Misfunction found: the UID format itself was working, but `external_order_claims` still let a strategy claim another strategy's tagged orders by instrument when the claimant had a broad static universe.
- [x] Concrete duplicate evidence before this second-pass fix:
  - `O-20260715-085000-NT-S8-3` was journaled under both `ElliotV5HO_NT-S8` and `AdaptiveTrendV11_NTStrategy-AT` at 2026-07-15 08:50:00 UTC.
  - `O-20260715-085001-NT-S8-4` was journaled under both `ElliotV5HO_NT-S8` and `AdaptiveTrendV11_NTStrategy-AT` at 2026-07-15 08:50:01 UTC.
- [x] Fix boundary: no NT core code was changed. The fix is entirely in the strategy runner and bridge layer.
- [x] Runner fix: `strategy.universe` is no longer a StrategyConfig `external_order_claims` ownership source. It remains available only for `reconciliation_instrument_ids`, so position-check scope is preserved without granting cross-strategy order ownership.
- [x] Bridge fix: before journaling an order event or emitting a position-entry Telegram notification, parse `-NT-<TAG>-` from `client_order_id` / `opening_order_id` and drop the event when the parsed owner tag is a different live strategy tag.
- [x] Legacy behavior preserved: numeric fallback tags such as `NT-000` and manual/untagged IDs are treated as legacy/unknown, not foreign, so the new firewall does not silently delete historical/manual events.
- [x] Active fleet tag map used by the bridge: `AT`, `N4`, `S3`, `S4`, `S5`, `S8`; future `sNN_...` strategy IDs derive `SNN`.
- [x] 2x2/adversarial tests added:
  - foreign tagged order on a claimed instrument is dropped before journal insert.
  - own tagged order on a claimed instrument still journals.
  - legacy/manual untagged order still journals.
  - foreign tagged `PositionOpened` is dropped before Telegram `TRADE_ENTRY`.
  - own tagged `PositionOpened` still emits one `TRADE_ENTRY`.
- [x] Post-deploy evidence at 2026-07-15 09:14:50 UTC restart:
  - duplicate `client_order_id` rows across distinct strategies since deploy: 0.
  - `order_events.client_order_id LIKE '%-NT-000-%'` since deploy: 0.
  - live S8 container imports `/app/strategies/shared/nui_bridge_actor.py` and parses `S3` / `S8` tags while returning `None` for legacy `NT-000`.

## Deployment Execution - 2026-07-15

- Runtime reset backup: `/home/neelesh/NT-V3/backups/manual_runtime_reset_20260715T075640Z.dump`.
- Stopped strategy containers and Telegram relay before clearing runtime state:
  - `nt-v3-at-v11-ho`
  - `nt-v3-ns4dca-ctl`
  - `nt-v3-s3-machete-v8b`
  - `nt-v3-s4-ralli-v1`
  - `nt-v3-s5-elliot-v5ho-30m`
  - `nt-v3-s8-elliotv5ho-5m`
  - `nt-v3-telegram-relay`
- Cleared runtime journal/state tables for a fresh run: `live_trades`, `order_events`, `notification_events`, `equity_snapshots`, `funding_adjustments`, `position_snapshots`, `quote_snapshots`, `portfolio_stats`, `reconciliation_log`, `nui_commands`, `risk_state`, `strategy_state`, `pair_locks`, and `events`.
- Preserved `__system__` metadata and Telegram relay offset.
- Cleared Redis `trader-*:nautilus_msgbus` keys.
- Rebuilt `nt-v3-nautilus-runner:latest` with local NT core; image manifest `sha256:466fa43766c5e4e59c0904d0d6f6a31526ba1b2357ba5b56a1abdeb3d162e967`.
- Recreated and restarted active strategy containers with rate-aware spacing; all six reached healthy and passed import checks.
- Restarted `nt-v3-telegram-relay`; relay reached healthy.
- Post-deploy database evidence:
  - `live_trades`: 0 rows.
  - `order_events`: 0 rows.
  - `nui_commands`: 0 rows.
  - `order_events.client_order_id LIKE '%-NT-000-%'`: 0 rows.
  - `metadata.config_order_id_tag`: `AT`, `N4`, `S3`, `S4`, `S5`, `S8`.
- Correct manager host port is `8096` from `.env`; `NT_V3_MANAGER_PORT=8096 ./scripts/smoke-test.sh` passed 8/8 checks.

## Out of Scope For This Pass

- Changing NT core client order ID generator.
- Switching fleet to UUID client order IDs.
- Backfilling historical corrupted order IDs.
- Auto-closing or reconciling existing S8 LA/NEAR/UNI corrupted runtime state; the operator-requested fresh reset deleted prior runtime journal/state rows instead.
