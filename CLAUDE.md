# Nautilus_Strategies — project-level instructions for AI assistants

The canonical project-level rules for this codebase live at
`/home/neelesh/NT-V3/CLAUDE.md` (the platform repo). They apply to
all work in this repository because every per-strategy migration
either originates here or is cross-cut with NT-V3.

Specifically: **the 2 × 2 review discipline (2 rounds of code review
AND 2 rounds of adversarial audit, with all CRITICAL/HIGH fixes
applied before any `git push`) is MANDATORY for every per-strategy
migration in this repo (B.0.2.\* / D.0.2.\* boot-sequence migrations,
B.2 / B.3 composition migrations, etc.).** See NT-V3 CLAUDE.md §1
for the full rule and the reference incident (B.0.2.S6 production
deadlock, 2026-06-02) that gave rise to it.

> **2026-06-04 Phase D reclassification note.** The B.0 safety-first-boot
> endeavour (covering the shared `strategies/shared/b0_boot_phase.py`
> module + every per-strategy B.0.2.\* migration) was reclassified as
> Phase D on 2026-06-04 — sequenced AFTER Phase B+ completes.
> Per-strategy boot-sequence migrations resume only after Phase B+
> sign-off. The phase order is now A → B → B+ → D. See NT-V3 canonical
> plan §7 (Phase D) + memory `project_phase_d_safety_first_boot.md`.
> Sub-task IDs (B.0, B.0.1, B.0.2.\*) are preserved across git history
> and in this repo's file names + symbol names. **Naming convention
> for new work after 2026-06-04:** sub-task labels MAY use either
> `B.0.*` (preserved) or `D.0.*` form at author discretion; branch
> names RETAIN the `b0-2-<alias>` prefix per CLAUDE.md §1 git-history-
> continuity rule so the 2026-06-02 incident artifacts remain easy
> to grep against future work.

> **2026-06-06 Phase E added (parallel workstream).** Phase E —
> Chronic Zero-Trades Resolution — added as a NEW parallel workstream
> resolving a 4-layer root-cause stack discovered during P7-K session 4
> (2026-06-06): 6 of 10 fleet strategies have never produced a live
> trade since first deployment. Root causes: (H1) PG `candles` history
> depth ~6 months vs strategy filters requiring 12 months; (H2) in-memory
> `_paused: bool` flag with no PG/Redis persistence — kill_switch_daemon
> PAUSE_ENTRIES wave never RESUMEd, in-memory pause survives on
> containers running through it; (H3) Binance `-1003` rate limit on
> shared egress IP; (H4) per-strategy gates (S8 G1 BTC-bull, S6
> calibration, S5 warmup, S7 phantom noise) plus a discovered
> ElliotV5HO_NT-000 commingled strategy_id + live_trades writer-gap
> bug. Phase E has 5 sub-phases (E.1 PG backfill or filter relax,
> E.2 PAUSE/RESUME persistence, E.3 -1003 IP partitioning, E.4
> per-strategy gates, E.5 ElliotV5HO commingled + writer gap), all
> parallel-shippable. Sequencing: independent of A/B/B+/D + Track 1 +
> Track 2 — no gating in either direction. **Per-strategy migration
> ceremony in NT-V3/CLAUDE.md §4 applies to Phase E sub-phases that
> touch strategy code.** See NT-V3 canonical plan §7.6 (Phase E) +
> memory `project_phase_e_chronic_zero_trades.md` for the canonical
> Phase E doc with detailed scope, fix options, and dependencies.

> **2026-06-11 Anti-drift discipline + current operating state.** NT-V3
> CLAUDE.md now carries a mandatory **§5 anti-drift development & audit
> discipline** (ten enforced rules: Done = runtime-evidence artifact;
> single status source of truth = canonical plan §20 + tracker memory;
> CI-blocking gates; delete-in-the-same-PR; no abstraction before
> deletion; golden baseline + per-strategy preserve-vs-fix before
> migration; 8-step per-item loop; kill criterion; forensic capture
> before destructive runtime change; cross-repo changes are atomic) and a
> living **§6 operating-state** section. **Current state (LD-RD-1): FULL
> BLACKOUT — demo fleet out of active trading, hard feature/incident
> freeze, redesign queue only; forensic capture MUST precede any
> shutdown.** Per-strategy migrations in THIS repo (B.0.2.\* / B.2 / B.3 /
> Phase E strategy-touching work) are governed by §5 + the §4 ceremony +
> the §1 2×2 review. Tracker: memory `project_redesign_execution_plan_2026_06_10.md`.

Read NT-V3/CLAUDE.md (§1 2×2 review, §5 anti-drift discipline, §6 operating state) before starting any meaningful change here.
