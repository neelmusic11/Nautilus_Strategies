# Strategy checklist

Run through this before first live (or demo) deployment of a new strategy, and again after any structural refactor. Each item links to the incident that motivated it.

## Naming and module resolution

- [ ] Strategy module file is bare-named (no `S<N>_` or `Copy_` prefix). Folder carries the `S<N>_` number.
- [ ] `config.yaml` `strategy_path` and `config_path` resolve to the same module (module name **without `.py`**) and class-name pair. Verified by `tests/test_s<N>_*_regressions.py`.
- [ ] Any previous `Copy_*.py` or sibling modules are moved to `<slot>/archived/`, not deleted.

## Config defaults

- [ ] `initial_equity` (or `notional_usdt` for dual-account strategies) in the `StrategyConfig` class **equals** the deployed YAML value. Drift is guarded by `test_runtime_config_visibility.py` (BUG-CONFIG-VIS-001).
- [ ] Mapping-typed config fields default to `None` (handled with `or {}` in strategy code), not `{}` or `dataclasses.field(default_factory=dict)`. `StrategyConfig` is msgspec, not a dataclass — a `Field` object would leak into runtime.
- [ ] `nui_*` fields are only set via the `nui:` YAML block, never inside `strategy:`. The runner flattens them.

## Order persistence and reconciliation

- [ ] Trade-open persistence routes through `strategies.shared.trade_logging.record_open()` — **never** call `self._pg.log_trade_open(...)` directly. The wrapper:
  - Live path: pass `qty=float(event.last_qty)` from the fill event.
  - Dry-run path: pass `size_usdt=...` and `entry_price=...`; the wrapper computes `qty = size_usdt / entry_price`.
  - Treats `pg=None` as a silent no-op so callers can drop the `if self._pg:` guard.
  Backstopped by `tests/test_no_legacy_log_trade_open.py` (greps every active strategy module) and `tests/test_shared_trade_logging.py` (locks the wrapper contract). `PgDualWriter.log_trade_open()` raises `ValueError` on None/≤0 since 2026-04-16.
- [ ] If the strategy mints structured ClientOrderIds (`{PREFIX}-{sym}-{seq}`), set `seq_recovery_enabled: true` in YAML so `_order_seq` is rehydrated from the NT cache on restart (G1 / K-07). Strategies using NT-auto CIDs leave it off.
- [ ] Effective `order_id_tag` is unique before deploy. The active six deployed strategies are verified as `AT`, `N4`, `S3`, `S4`, `S5`, and `S8`; future `sNN_...` strategies may derive the tag from the leading slot token, but nonstandard strategy ids must be checked for a unique explicit or derived tag before deployment.
- [ ] `nt.capabilities` in YAML includes `external_order_claims` when the strategy needs per-strategy attribution on venue-reconciled positions.
- [ ] Spot strategies that submit their own exits/reductions bind the managed NT `position_id` on those SELLs. Never special-case away `position_id` on spot while keeping it on futures; that creates phantom cache-side SHORTs which NT core can later flatten with `MARKET_EXIT`.
- [ ] Shared reconciliation is enabled for live/demo strategies that depend on operator retry/reduce/exit. The bridge must be allowed to auto-adopt `CACHE_MISSING` managed futures positions and purge `NT_ONLY_PHANTOM` cache positions; do not replace this with strategy-local cache patching.

## Restart semantics

- [ ] `on_start()` clears or rehydrates any in-memory pending-order tracking (`_exit_pending`, `_pending_entries`, `_pending_closes`) from the NT cache or PG. Empty dicts after restart cause deadlocks on stale venue positions.
- [ ] `on_order_canceled()` / `on_order_rejected()` handlers release the per-symbol exit-in-flight lock. The NT default no-op handler will deadlock the exit gate after a cancellation.
- [ ] Position recovery on restart is wired to one of three legitimate patterns — pick the one that matches the strategy's persistence model, do **not** force a single canonical name:
  - **Recover** (S6 `AdaptiveTrendV11`): `_recover_open_positions_from_cache()` rebuilds full in-memory `_open_positions` from NT cache + PG trades on `on_start()`. Use when the strategy holds rich per-position state (entry stop, bar buffers, theta/alpha) that must survive restart.
  - **Defer to `on_load`** (S1 `VisionDonchianV1C` / `VisionDonchianV1_2`): no separate recovery method; rehydration happens lazily inside `on_load(state)` via NT's standard state-snapshot pathway. Use when per-position state is small enough to round-trip through NT's strategy state pickle.
  - **Reconcile** (S11 `Newstrategy4dcaCTL`): `_reconcile_open_positions()` audits/cleans drift between NT cache, PG `live_trades`, and the dynamic universe — semantically different from "recover" because it can *close* stale rows, not just rebuild them. Use when the universe rotates and orphaned rows are a real failure mode.
  - All three live under or beside `shared/position_recovery.py`; the helper module is opt-in.

## Equity and risk state

- [ ] Heartbeat / on-stop events emit a **real** equity number (or `null`), never `0.0`. Telegram / NUI treat `0.0` as a legitimate zero.
- [ ] Drawdown circuit-breaker uses `shared/risk_state.py` for HWM persistence if `risk_state_persistence_enabled: true`. Redis outage must be non-fatal (helper returns caller's fallback).
- [ ] Futures strategies with `margin_gate_enabled: true` call `shared.futures_risk.margin_ratio_ok()` before every futures entry. Watch `[MARGIN] entry blocked: …` lines under calm markets; rare = correct.

## Post-deploy sanity

- [ ] Container reaches `healthy` within 60s.
- [ ] `docker logs` shows no `ValueError`, no `AttributeError`, no `Traceback` in the first 2 minutes.
- [ ] First entry (when it fires) persists to `live_trades` with non-null `qty` and, if `external_order_claims` is on, a non-null `nt_position_id`.
- [ ] NUI heartbeat row updates within one `nui.heartbeat_interval_m` window.
