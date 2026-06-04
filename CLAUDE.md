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

Read NT-V3/CLAUDE.md before starting any meaningful change here.
