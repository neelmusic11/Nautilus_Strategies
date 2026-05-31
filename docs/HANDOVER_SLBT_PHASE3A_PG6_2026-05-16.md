# HANDOVER — SLBT Phase 3a SL-11 retrofit (PG-6 + remaining items)

**Date:** 2026-05-16 21:00 GMT+4
**Branch (NS):** `feature/slbt-port` @ `14da0a5`
**Branch (NT-V3):** `feature/slbt-overlay` @ `5214340`
**Status:** Phase 3a SL-11 retrofit 3 of 7 items shipped; PG-6 + boot_checks next.

Paste the block below verbatim into a fresh session.

---

## Paste-verbatim handover

```
You are resuming the SLBT Gate-3 Remediation workstream — specifically
Phase 3a (SL-11 ElliotV5HO_30m retrofit, items 4-7 of 7).

Branches:
  - Nautilus_Strategies: feature/slbt-port @ 14da0a5
  - NT-V3:               feature/slbt-overlay @ 5214340

## What's already landed this workstream

Phase 1 (L2/L3 shared modules + closeout):
  NS: 7cb9b51 / 421a416 / e9625ae / 4ba3a4b / 61a5208 / de3ecb2 / 070f93a / c6b750b / e547c1a

Phase 2 NEW-1 (PG unique partial index + bridge ON CONFLICT):
  NT-V3: 5c19031
  NS:    94c5103 (audit row)

Phase 2.5 (ON CONFLICT for 3 carry-over writers — pg_trade_writer
.log_trade_open, _update_live_trade_from_native_row, MISSED_INSERTED):
  NT-V3: f7d25c2
  NS:    414eafc (audit row)

Stage D — 8.5-day idle-in-tx leak incident response (success-path
tx-release fix on fetch_log_truth_keys, root cause of a 4-hour
manager healthz 503 lock-pileup during Phase 2 NEW-1 deploy):
  NS:    30d4737 (fix + 3 tests) + 60c2d4c (audit row)
  NT-V3: 5214340 (sibling fix; ships on next strategy-container image rebuild)
  Migration uniq_live_trades_open re-applied cleanly in 129ms after
  fix + container restart of s1-vd, s1-vd-v12-bidir, ns4dca-ctl.

Phase 3a SL-11 retrofit (items 1-3 of 7 done):
  NS: 23a45eb — PG-1 cfg fields (pg_dsn, pg_marketdata_dsn,
                nui_display_name, nui_version, heartbeat_interval_secs)
  NS: 6ae23ba — PG-2 PG-primary cold-start warmup with SQLite
                fallback for backtest point-in-time replay
  NS: 14da0a5 — PG-5+PG-7 L1 event hook dispatch (on_order_filled/
                rejected/canceled/expired → L2 fill_handlers)

Test surface: 89/89 SL-11 tests pass; full Nautilus_Strategies suite
green; zero regressions across the session.

## Canonical source of truth (READ FIRST, in this order)

1. ~/.claude/projects/-home-neelesh/memory/project_slbt_phase1_complete.md
   — Phase 1 entry point + audit history + API contracts. The §"What's
   NEXT" mentions Phase 3 retrofits.

2. /home/neelesh/Nautilus_Strategies/docs/SLBT_GATE3_REMEDIATION_2026-05-15.md
   — Master plan. §5.1 SL-08 checklist (PG-1..PG-13). §5.2 SL-11 inherits
   from §5.1 with: PG-2 specific SDK functions, PG-9 compose overlay
   path s5-elliot-v5ho-30m.yml.example, HI-8 backtest window W9 (2024H2).

3. /home/neelesh/Nautilus_Strategies/docs/STRATEGY_DEVELOPMENT_GUIDE.md
   — Canonical "build a new SLBT-port strategy" recipe. Steps 4 (on_start),
   7 (boot checks), 8 (PG cold-start warmup), 9 (L3 SDK wiring) are the
   active references for the remaining Phase 3a items.

4. /home/neelesh/Nautilus_Strategies/strategies/STRATEGY_ARCHITECTURE.md
   — §3 L2 deep-dives, §4 L3 wiring, §7 audit-history table (includes
   Stage D incident row at the bottom).

5. ~/.claude/projects/-home-neelesh/memory/feedback_pg_drain_check_before_ddl.md
   — Standing rule: drain-check pg_stat_activity for idle-in-tx > 60s
   before any live_trades DDL. Also: bash-kill of `docker exec psql`
   does NOT cancel the PG backend — use pg_cancel_backend(pid) server-side.

## What's NEXT — Phase 3a SL-11 items 4 to 7

### Item 4: PG-6 + boot_checks (next, biggest change)
Modifies on_start in
  strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py (line 222)
to wire:
  1. `assert_bnb_burn_disabled(...)` preflight (STRATEGY_DEVELOPMENT_GUIDE
     §7.1). Imports from strategies.shared.boot_checks. Requires cfg
     fields `allow_bnb_discount` (default False) + `settlement_currency`
     (default "USDT") — ADD THESE TO core/config.py if not yet present.
  2. `init_nui_and_pg(self)` from strategies.shared.nui_pg_wiring
     (STRATEGY_DEVELOPMENT_GUIDE §9.1). Creates self._pg / self._nui_client
     + registers force_exit callback + schedules heartbeat timer.
  3. `register_force_exit_callback(self)` AFTER init_nui_and_pg
     (STRATEGY_DEVELOPMENT_GUIDE §9.3). Uses default cancel_hard_floor_stop.
  4. Add `_nui_heartbeat(self, _)` method on the strategy — REQUIRED by
     init_nui_and_pg's wiring-time validation (Phase 1.6 CRITICAL fix).
     Typically calls `self._nui_client.poll(equity=..., open_pnl=..., ...)`.
     See STRATEGY_DEVELOPMENT_GUIDE §9.4 for the canonical heartbeat shape.

Tests-first per operating-standards rule 6. Use test_smoke_pipeline.py's
__new__ bypass pattern for the strategy stub. Mock the L3 helpers per
the pattern in tests/test_cold_start_preload_branch.py (commit 6ae23ba).

### Item 5: PG-8 — daily_kill helper
Replace `_realized_pnl_tally` field at every usage site with
`daily_kill.get_strategy_realized_pnl_today(self, self._pg)`. Current
usages: ElliotV5HO_30m_NT.py:190 (init), 694 (incremented at close).
After PG-6 lands, self._pg is set; daily_kill becomes PG-primary with
cache fallback (Phase 1.3 commit e9625ae).

### Item 6: PG-9 — NT-V3 compose overlay
Cross-repo to NT-V3. File: NT-V3/strategies.d/s5-elliot-v5ho-30m.yml.example.
Per plan §5.1 PG-9 checklist:
  - Add pg_marketdata_dsn / pg_dsn secrets to secrets: block
  - Confirm NAUTILUS_UI_STRATEGY_ID env matches cfg.nui_strategy_id
    ("s5_elliotv5ho_30m_binance_nt")
  - Confirm labels.nautilus.strategy_id matches
  - Confirm labels.nautilus.monitor: "true" present
  - Healthcheck TTL adjusted to 3600s (30m bars × 2 — plan §5.2 spec)
  - Verify NUIBridgeActor registration in TradingNodeConfig.actors[]

### Item 7: STRATEGY.md update
Append Gate-3 checklist subsection to
strategies/S5/S5_ElliotV5HO_30m_Binance/STRATEGY.md referencing
strategies/OPS_GATE_CHECKLIST.md (10 items).

## Carry-over to Phase 3b (NOT this session)

**Pending-state registration at submit sites** — flagged in commit
14da0a5. Currently `_open_position` (line 620-681) and `_close_position`
(line 683-718) submit orders without calling
`self.register_pending_entry(coid, S5EntryMetadata(...))` or
`self.register_pending_exit(coid, symbol)`. Until that lands, the L1
hooks shipped in 14da0a5 dispatch correctly but L2 helpers no-op on
the missing pending state (per fill_handlers.py:225-230 graceful
no-pending log). The retrofit is FUNCTIONALLY complete at the dispatch
layer; the real PG persistence of trades unlocks when this follow-up
ships.

Recommended sequencing: ship PG-6+boot_checks first (this session's
top item) — that wires self._pg which the registration migration
depends on. Then PG-8 (daily_kill). Then the pending-reg migration
as a clean separate commit. Then PG-9 + STRATEGY.md.

## Operating rules in force (non-negotiable)

  - feedback_nt_v3_operating_standards.md — cite file:line, no mock
    data, tests-first, one commit per item, sequential only.
  - feedback_verify_audit_findings_at_source.md — every audit finding
    verified at file:line before acting. 36+ findings dismissed in this
    workstream by this discipline.
  - feedback_long_term_fixes.md — choose the architecturally correct
    fix, not the patch.
  - feedback_pg_drain_check_before_ddl.md — drain-check before any
    live_trades DDL; bash-kill ≠ pg_cancel_backend.
  - CLAUDE.md — new Python files via `touch → Read → Edit`, NOT Write.

## Verification commands

Branch + state:
  cd /home/neelesh/Nautilus_Strategies
  git status --short
  git log --oneline -5
  # Expect 14da0a5 at top; 3 untracked unrelated files (NS4DCA pair +
  # S4 test_gates.py 0-byte stub).

Test green check:
  python3 -m pytest strategies/S5/S5_ElliotV5HO_30m_Binance/tests/
  # Expect 89 passed.

Cross-repo state:
  cd /home/neelesh/NT-V3
  git log --oneline -3
  # Expect 5214340 at top.

Production health (drain-check before any DDL):
  docker exec nt-v3-postgres psql -U nt_trading_ops -d nt_trading -c \
    "SELECT COUNT(*) FROM pg_stat_activity WHERE datname='nt_trading' \
     AND state='idle in transaction' AND NOW() - xact_start > interval '60 seconds';"
  # Expect 0.

uniq_live_trades_open verification:
  docker exec nt-v3-postgres psql -U nt_trading_ops -d nt_trading -c \
    "SELECT indexname FROM pg_indexes WHERE indexname = 'uniq_live_trades_open';"
  # Expect 1 row.

## DO NOT

  - Re-audit Phase 1.1-1.6 deliverables, Phase 2 NEW-1, Phase 2.5, or
    Stage D fix. All ship-complete with full audit history.
  - Skip the L3 wiring contract: `init_nui_and_pg` MUST run BEFORE
    `register_force_exit_callback`; `_nui_heartbeat` must exist on the
    strategy at wiring time (Phase 1.6 CRITICAL). Both validated by
    init_nui_and_pg at wiring time.
  - Modify the 3 unrelated untracked files in the working tree.
  - Touch live trading containers (s1-vd, s1-vd-v12-bidir, ns4dca-ctl,
    at-v11-ho) without explicit approval. SL-11 is a port, NOT live yet.
  - Commit changes to S1/S6/S11 live strategies — those are G7 workstream,
    separate from Phase 3a.
  - Skip tests-first per operating-standards rule 6. Every commit must
    show RED→GREEN at minimum.
  - Bundle multiple PG-N items into one commit. Rule 8: one commit per
    item.

## Recommended start
1. Read project_slbt_phase1_complete.md + the SL-11 §5.2 plan section.
2. Verify state with the commands above.
3. Read full ElliotV5HO_30m_NT.py + STRATEGY_DEVELOPMENT_GUIDE.md §7+§9
   (no skimming per rule 2).
4. Begin PG-6+boot_checks: TDD RED test for the on_start wiring + the
   _nui_heartbeat method. Then impl. Then commit.
```

---

## Optional: file references for the resuming session

- Strategy file (719 lines): `strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py`
- Config (already updated): `strategies/S5/S5_ElliotV5HO_30m_Binance/core/config.py`
- Existing SL-11 test layout: `strategies/S5/S5_ElliotV5HO_30m_Binance/tests/` (8 test files, 89 tests)
- L3 wiring helper: `strategies/shared/nui_pg_wiring.py`
- Boot checks: `strategies/shared/boot_checks.py`
- Daily-kill helper: `strategies/shared/daily_kill.py`

## Session totals (this session)

10 commits shipped:
- NS feature/slbt-port: c6b750b, e547c1a, 94c5103, 414eafc, 30d4737, 60c2d4c, 23a45eb, 6ae23ba, 14da0a5
- NT-V3 feature/slbt-overlay: 5c19031, f7d25c2, 5214340

Tests: 89/89 SL-11 + 206/206 shared modules + 16/16 race-guard, zero
regressions across the entire workstream.

Outstanding items (full picture in MEMORY.md):
- Phase 3a items 4-7: PG-6+boot_checks, PG-8, PG-9, STRATEGY.md
- Phase 3a follow-up: pending-state registration at submit sites
- Phase 3c: SL-08 retrofit (~1 day impl + 1 week paper soak)
- Phase 4: SL-05/06/16 new ports (bake L2/L3 in)
- G7 workstream: S1 V1C, S1 V1.2, S6 ATV11, S11 NS4DCA live retrofits
- HI-8 backtest replay (parallel, external)
- NEW-2 (ops runbook), NEW-3 (bridge isolation test) — LOW priority
- Carry-over: NT-V3 container image rebuild ships 5214340 log_truth fix
- Pre-existing: 35_audit_log_immutability rollback missing (out of scope)
