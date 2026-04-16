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

- [ ] Every `self._pg.log_trade_open(...)` call passes a positive-float `qty`:
  - Live path: `qty=float(event.last_qty)` from the fill event.
  - Dry-run path: `qty=size_usdt / entry_price` (not `0.0`).
  `PgDualWriter.log_trade_open()` raises `ValueError` on None/≤0 since 2026-04-16.
- [ ] If the strategy mints structured ClientOrderIds (`{PREFIX}-{sym}-{seq}`), set `seq_recovery_enabled: true` in YAML so `_order_seq` is rehydrated from the NT cache on restart (G1 / K-07). Strategies using NT-auto CIDs leave it off.
- [ ] `nt.capabilities` in YAML includes `external_order_claims` when the strategy needs per-strategy attribution on venue-reconciled positions.

## Restart semantics

- [ ] `on_start()` clears or rehydrates any in-memory pending-order tracking (`_exit_pending`, `_pending_entries`, `_pending_closes`) from the NT cache or PG. Empty dicts after restart cause deadlocks on stale venue positions.
- [ ] `on_order_canceled()` / `on_order_rejected()` handlers release the per-symbol exit-in-flight lock. The NT default no-op handler will deadlock the exit gate after a cancellation.
- [ ] Recovery handler is named `_recover_open_positions_from_cache` (canonical name — see `shared/position_recovery.py`).

## Equity and risk state

- [ ] Heartbeat / on-stop events emit a **real** equity number (or `null`), never `0.0`. Telegram / NUI treat `0.0` as a legitimate zero.
- [ ] Drawdown circuit-breaker uses `shared/risk_state.py` for HWM persistence if `risk_state_persistence_enabled: true`. Redis outage must be non-fatal (helper returns caller's fallback).
- [ ] Futures strategies with `margin_gate_enabled: true` call `shared.futures_risk.margin_ratio_ok()` before every futures entry. Watch `[MARGIN] entry blocked: …` lines under calm markets; rare = correct.

## Post-deploy sanity

- [ ] Container reaches `healthy` within 60s.
- [ ] `docker logs` shows no `ValueError`, no `AttributeError`, no `Traceback` in the first 2 minutes.
- [ ] First entry (when it fires) persists to `live_trades` with non-null `qty` and, if `external_order_claims` is on, a non-null `nt_position_id`.
- [ ] NUI heartbeat row updates within one `nui.heartbeat_interval_m` window.
