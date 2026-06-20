# `retired/` — legacy v1 mixin subsystem (reference only)

**Status: RETIRED 2026-06-20 (BP-004). Not on the live import path. Not collected by CI.**

This directory preserves the **v1 strategy-mixin subsystem** that the fleet
migrated off during Phase B (B-006 / B-007) and BP-003. It is kept purely as
**legacy reference** — for understanding the pre-migration behaviour, or as a
starting point if a shelved strategy is ever rebuilt. Nothing in the live system
imports it, and `conftest.py` excludes it from test collection
(`collect_ignore = ["retired"]`).

> ⚠ The files here keep their **original import paths** (`from
> strategies.shared.<mixin> import …`) for historical fidelity. Those paths no
> longer resolve from the live tree (the modules moved here), so this code is
> **not runnable as-is** — it is a frozen snapshot, not a maintained package.

## What's here and why it was retired

| Path | What | Why retired |
|---|---|---|
| `strategies/shared/{sl_gate_mixin,position_metadata_mixin,order_lifecycle_mixin,daily_pnl_kill_mixin}.py` | The 4 v1 mixins | The live fleet uses `strategies/shared/services/` (composed services) + the service-binding forwarder mixins instead. No live strategy inherits these. |
| `strategies/S*/.../_*_v1_frozen.py` (8) | Frozen v1 parity oracles | Each was the pre-migration byte-snapshot used by an LD-22 parity gate to prove its migration was faithful. Those gates passed (see the proof log) and are retired with the v1 code. |
| `strategies/S2/` · `strategies/S7/` | Shelved strategies (ZvwapStrategy, VisionDonchianChand) | Last two v1-mixin holdouts; both shelved (`.yml.shelved`), not deployed. S2 is rebuildable from here if desired. |
| `strategies/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py` (+ its config yaml) | Legacy S11 duplicate | The live S11 is `Newstrategy4dcaCTL_NT.py` (spot); this futures variant was a dead duplicate. |
| `tests/test_daily_pnl_kill_mixin.py`, `tests/test_sl_gate_mixin_g2_fail_closed.py`, `tests/test_sl_gate_percentile_cache.py` | v1-behaviour unit tests | They exercised the retired mixins directly. The live equivalent behaviour is covered by the composed-service tests + each strategy's own tests. |

## Proof the migrations were faithful (the parity gates' final word)

`FINAL_PARITY_PASS_2026-06-20.txt` is the captured green run of all 9 LD-22
v1-vs-v2 parity gates + the mixin-signature snapshot, taken immediately before
this retirement (NS `origin/main` 1afd8bb / NT-V3 54fd5fc). Every migrated
strategy's v1-frozen oracle and v2 composed-service version produced
byte-identical entries / exits / PnL (≤1 bp). The git history of PRs B-006,
B-007 (#42–#47), and BP-003 (#49/#50/#83/#84) carries the per-strategy parity
evidence. The NT-V3 side of these oracles + the parity tests live in
`NT-V3/retired/tests/migration/`.

## Resurrection guard

The CI lint **NT004** (`NT-V3/tools/ruff_rules/nt004_no_v1_imports.py`) blocks
any new live-tree code from importing `strategies.shared.{sl_gate_mixin,
position_metadata_mixin,order_lifecycle_mixin,daily_pnl_kill_mixin}`. New /
migrated strategies use the composed services + forwarder mixins (see
`NT-V3/docs/STRATEGY_AUTHORING_GUIDE.md` §6). `BaseEntryMetadata` (formerly in
`position_metadata_mixin`) now lives in the non-deprecated
`strategies/shared/entry_metadata.py`.
