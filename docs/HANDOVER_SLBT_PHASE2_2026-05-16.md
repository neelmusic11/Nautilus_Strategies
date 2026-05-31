# Handover Prompt — SLBT Gate-3 Remediation, Phase 2+ (paste into new session)

> **Status as of 2026-05-16:** Phase 1 COMPLETE — 6 L2/L3 shared modules shipped on `feature/slbt-port` (Nautilus_Strategies) + cross-repo `feature/slbt-overlay` on NT-V3. 203/203 tests passing. Ready for Phase 2 (NEW-1 PG migration) + Phase 3 (per-strategy retrofits). One CRITICAL int(None) carry-over fix to apply first.

---

## Paste-verbatim handover for a new Claude Code session

```
You are resuming the SLBT Gate-3 Remediation workstream for the
Nautilus_Strategies repo. Phase 1 (6 L2/L3 shared modules) is COMPLETE.
Next: a 1-line CRITICAL fix carry-over, then Phase 2 (PG migration) or
Phase 3 (per-strategy retrofits).

## Canonical source of truth (READ FIRST, in this order)

1. ~/.claude/projects/-home-neelesh/memory/project_slbt_phase1_complete.md
   — Phase 1 ship summary + all audit findings (real + dismissed) + carry-
   over fixes + Phase 2/3 sequencing + DON'T list. ENTRY POINT.

2. /home/neelesh/Nautilus_Strategies/strategies/STRATEGY_ARCHITECTURE.md
   — Living 1170-LoC architecture reference. §3 = L2 modules (3.1
   fill_handlers, 3.2 daily_kill, 3.3 boot_checks, 3.4 pg_cold_start_
   preload). §4 = L3 nui_pg_wiring. §7 = per-phase audit history. §1 =
   three-layer L1/L2/L3 ASCII overview.

3. /home/neelesh/Nautilus_Strategies/docs/STRATEGY_DEVELOPMENT_GUIDE.md
   — Living 810-LoC "build a new SLBT-port strategy" recipe. Steps 1-9
   active (Phase 1.1-1.6 deliverables). Steps 10-12 (compose overlay,
   pre-live gates) reference existing docs.

4. /home/neelesh/Nautilus_Strategies/docs/SLBT_GATE3_REMEDIATION_2026-05-15.md
   — Original 1145-LoC unified plan. §4 design contracts LOCKED. Do
   NOT re-audit. Use it for §5 per-strategy checklists in Phase 3.

5. /home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md §11
   — Platform-side pointer back to strategies-repo docs. Cross-repo
   commit 171d18c on feature/slbt-overlay branch.

## Operating rules in force (non-negotiable)

~/.claude/projects/-home-neelesh/memory/MEMORY.md indexes 15 feedback
rules. Most-relevant for SLBT:
  - feedback_verify_audit_findings_at_source.md — every audit finding
    verified at file:line BEFORE acting. 36+ audit findings have been
    dismissed across 6 phases by this discipline; only proceed if you
    can cite the file:line.
  - feedback_nt_v3_operating_standards.md — cite file:line, no mock
    data, tests-first, one commit per item, sequential only.
  - feedback_verify_before_implement.md — confirm NT-core + Binance
    support before coding.
  - feedback_multi_round_audits.md — ≥2 rounds for new write paths /
    persistence / SQL predicates.
  - feedback_backtest_before_indicator_swap.md — 95% threshold for
    signal/indicator changes.

## What's already landed (Phase 1, branch feature/slbt-port)

git log --oneline -12 shows:
  070f93a docs: backfill Phase 1.6 commit hash — PHASE 1 COMPLETE
  de3ecb2 feat(shared): nui_pg_wiring L3 — SDK bootstrap collapse (§4.5+Q1)
  647932b docs: backfill Phase 1.5 commit hash
  61a5208 feat(shared): pg_cold_start_preload — SQLite→PG warmup drop-in
  f9dc470 docs: backfill Phase 1.4 commit hash
  4ba3a4b feat(shared): boot_checks + L2 auto-wiring (HI-5)
  ee23e25 docs: STRATEGY_ARCHITECTURE.md + STRATEGY_DEVELOPMENT_GUIDE.md
  e9625ae feat(shared): daily_kill helper (§4.4)
  421a416 feat(shared): L2 unified fill_handlers + StrategyStub (§4.2+§4.3)
  7cb9b51 feat(shared): OrderEvent + Position fixtures for L2 TDD
  731824c docs(slbt): OPS_GATE_CHECKLIST.md
  dac5b7c docs(slbt): unified evidence-based plan

Working tree has 3 unrelated untracked files (NS4DCA NT_Futures pair
from 2026-05-01 + 0-byte S4 test_gates.py stub). LEAVE THEM ALONE.

## Carry-over fixes from Phase 1 closeout audit

Apply at the start of Phase 2 (single tidy commit, ~10 minutes):

1. **CRITICAL — strategies/shared/nui_pg_wiring.py:111**
   Guard `int(trade_id_or_all)` against None. Scenario: operator sends
   force_exit payload `{"symbol": "BTCUSDT"}` (no tradeid, no
   trade_row_id) — current impl crashes with `TypeError: int()
   argument must be a string or number, not 'NoneType'`. Fix: add
   `if trade_id_or_all is None: strategy.log.error("force_exit missing
   tradeid/trade_row_id: payload=%s", payload); return` before
   `int(trade_id_or_all)`. Add test_force_exit_callback_handles_
   missing_tradeid_logs_and_returns to test_nui_pg_wiring.py.

2. **TRIVIAL — strategies/shared/fill_handlers.py:156**
   Remove redundant `or 0.0` from `getattr(strategy.cfg, "hard_floor_
   pct", 0.0) or 0.0`. getattr already returns 0.0 on missing attr.

3. **OPTIONAL test quality — strategies/shared/tests/test_daily_kill.py
   :70-75**: `_now_utc` monkeypatch test only asserts on result, not
   that the mock was called. Strengthen with `mock.call_count >= 1`.

4. **OPTIONAL coverage — strategies/shared/tests/test_fill_handlers.py**:
   Add test_handle_exit_fill_pnl_pct_equity_minus_pnl_zero_falls_through
   pinning the equity==pnl boundary.

## Phase 2 (infra, ~half-day)

NEW-1 PG unique partial index — race-condition belt-and-braces for
nui_bridge_actor.py:3080 cache-projection INSERT.

  • postgres/init/36_live_trades_unique_open.sql (new):
      CREATE UNIQUE INDEX IF NOT EXISTS uniq_live_trades_open
      ON live_trades (strategy_id, symbol, pos_dir)
      WHERE status = 'open';

  • Convert nui_bridge_actor.py:3080 INSERT to ON CONFLICT DO UPDATE
    (qty/recon_status update on conflict).

  • Cross-repo: NT-V3 side (postgres/init + nui_bridge_actor.py).

Reference: SLBT_GATE3_REMEDIATION_2026-05-15.md §6.1 NEW-1.

## Phase 3 (per-strategy retrofits)

Wire L2/L3 into 5 strategies sequentially. Per-strategy:
  1. Update on_start to use L2/L3 stack (per STRATEGY_DEVELOPMENT_
     GUIDE.md Step 4 + 9).
  2. Update event hooks to delegate to fill_handlers (Step 5).
  3. Update cfg dataclass with required fields (Step 7 + 8).
  4. Run all 203 shared tests + per-strategy tests.
  5. Update MIXIN_ORDER.md per-strategy registry + test_mixin_mro.py.
  6. 1-week paper-mode soak per OPS_GATE_CHECKLIST.md item 1.
  7. Per-strategy commit; live cutover only after both gates pass.

Recommended order:
  • SL-11 (ElliotV5HO_30m) first — simplest signal logic + OLM/MRO
    already wired in Phase 1 (commit 7c2791c).
  • SL-08 (RalliV1) second — same setup as SL-11.
  • SL-05, SL-06, SL-16 (not-yet-ported) third — bake L2/L3 in from
    day one (STRATEGY_DEVELOPMENT_GUIDE.md is the recipe).

Each retrofit is ~1 day of impl + tests + ~1 week of paper soak.

## Bundled doc workflow (established Phase 1.4+)

Every phase commit bundles impl + tests + audit fixes + STRATEGY_
ARCHITECTURE.md update + STRATEGY_DEVELOPMENT_GUIDE.md update in ONE
commit. After the bundled commit, a one-line tidy commit backfills the
<pending> commit-hash placeholders in docs. Continue this pattern in
Phase 2 + 3.

## Audit discipline (3-lens-per-phase, mandatory)

Every Phase commit ran 3 parallel adversarial Explore lenses before
landing. Pattern:
  Phase impl (RED → GREEN) → 3-lens audit → verify findings at source
  → remediate REAL findings → dismiss MISCALLS at source → commit

Track record across 6 phases: 20 legit fixes / 36 dismissed (incl. 9
CRITICAL bugs caught at audit time). Never skip the audit step.

## DO NOT

- Re-audit any LOCKED §4 design contracts in SLBT_GATE3_REMEDIATION_
  2026-05-15.md or any of the 36 dismissed audit findings (see
  STRATEGY_ARCHITECTURE.md §7 + project_slbt_phase1_complete.md).
- Delete or move OrderLifecycleMixin from MRO, _pending_entry_ctx /
  _pending_exit_ctx from PositionMetadataMixin, or check_commission_
  currency_on_first_fill call from fill_handlers.handle_entry_fill.
- Use the Write tool to create new Python files — use touch → Read →
  Edit per CLAUDE.md.
- Commit changes to live-strategy code (S1, S6, S11) without explicit
  user approval. G7 is a separate workstream.
- Modify the 3 unrelated untracked files in the working tree (NS4DCA
  NT_Futures pair, S4 test_gates.py 0-byte stub).

## Start here

1. Read project_slbt_phase1_complete.md in memory.
2. Verify state:
     cd /home/neelesh/Nautilus_Strategies
     git log --oneline -5
     git status --short
     python3 -m pytest strategies/shared/tests/ 2>&1 | tail -5
   Expect: 070f93a at top, working tree has 3 unrelated untracked files,
   203/203 passing.
3. Ask user: "Apply the 4 carry-over fixes first, or jump straight to
   Phase 2 (NEW-1) or Phase 3 (SL-11 retrofit)?"

## Optional cross-references

- Existing per-strategy STRATEGY.md files at strategies/SX/SX_*/STRATEGY.md
- Per-strategy OPS gate: strategies/OPS_GATE_CHECKLIST.md
- Compose overlay reference: NT-V3/strategies.d/s4-ralli-v1.yml.example
```

---

## What this handover covers

- Pointers to the 5 canonical docs (memory entry + STRATEGY_ARCHITECTURE + STRATEGY_DEVELOPMENT_GUIDE + unified plan + NT-V3 §11)
- 6 phase commit IDs + the 4 docs/tidy commits
- Carry-over fixes (1 CRITICAL + 3 nits) with file:line locations
- Phase 2 + 3 next-step sequencing
- 5 operating rules from MEMORY.md feedback files
- Audit discipline (3-lens-per-phase)
- DON'T list (verified miscalls, locked contracts, untracked files)
- Start-here verification commands

## What the next session should NOT need to re-derive

- Three-layer L1/L2/L3 architecture (see STRATEGY_ARCHITECTURE.md §1)
- §4.3 hybrid PnL contract (see STRATEGY_ARCHITECTURE.md §3.1.4)
- daily_kill canonical SQL with `pnl_usdt` + `IN ('closed', 'reconciled_closed')` (see STRATEGY_ARCHITECTURE.md §3.2.3)
- §4.5 SDK ordering invariant (set_command_callback BEFORE register) (see STRATEGY_ARCHITECTURE.md §4.4)
- pg_cold_start_preload ↔ SQLite parity (see STRATEGY_ARCHITECTURE.md §3.4.4)
- boot_checks Binance error envelope detection (see STRATEGY_ARCHITECTURE.md §3.3 + commit `4ba3a4b`)
- 36 audit findings already dismissed at source (per-phase rows in STRATEGY_ARCHITECTURE.md §7)
