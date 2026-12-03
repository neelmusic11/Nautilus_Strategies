# Initial Execution Checklist

- [x] Startup state reported explicitly
- [x] Gate mode confirmed
- [x] Project type confirmed
- [x] Risk level confirmed
- [x] Repo state confirmed
- [x] Correct downstream workflow selected
- [x] Required startup artifacts created
- [x] Known assumptions stated
- [x] Immediate next step identified
- [x] Implementation permission status stated
- [x] Leverage-only scope selected
- [x] Independent regime source selected
- [x] Written specification reviewed
- [x] Implementation plan approved
- [ ] Failing tests observed before implementation (not retroactively marked;
      no persisted pre-implementation failure capture was available to Task 6)
- [x] S8 independent-regime operational documentation updated from source
- [x] Rollout/rollback runbook documents mandatory `PAUSE_ENTRIES` before
      config/restart, exits-stay-enabled behavior, post-restart verification,
      authoritative venue normalization/read-back, and verify-then-resume order
- [x] Runbook requires durable `persisted=true` (or equivalent) pause evidence,
      aborts on `paused (in-memory only; persistence failed)`, rejects process-
      local `is_paused` as restart authority, and reconfirms pause after restart
- [x] Runbook defines the durable external, atomic affected-symbol manifest,
      authoritative per-symbol baseline, append-only cumulative union,
      shared-account coordination, acceptance/abort criteria, and union-wide
      post-disable normalization/read-back evidence
- [x] Runbook treats non-persisted `RESUME_ENTRIES` as an active-entry incident,
      requires immediate live re-pause or the existing site emergency/upstream
      entry block, prohibits restart during recovery, records failure/recovery
      durably, revalidates safety, and requires `persisted=true` for completion
- [x] Static compilation completed with `python3` (the plan's literal `python`
      executable is absent from this shell)
- [x] Documentation diff check passed
- [x] Focused S8/shared/regime/futures/signing suite passed: 277 tests
- [ ] Full plan test command green (277 passed; 4 unrelated hard-coded
      `user_data` worktree-path failures; with an in-memory namespace shim, the
      two symbol tests pass and two pre-existing S6 calibration tests fail on
      `KeyError: 'date'`)
- [ ] Repository regression suite green (`pytest -q` stops at 6 collection
      errors; `pytest -q tests` reports 860 passed, 147 failed, 15 errors,
      35 skipped, 1 xfailed, primarily retired/path/external-repository drift)
- [x] Read-only PostgreSQL regime calculation captured at
      `2026-10-24T11:26:36.055012Z`: expected/source open
      `2026-10-24T00:00:00Z`, `healthy`, State C, target 2x; DSN not printed
- [x] Offline implementation verification performed no signed Binance request,
      image rebuild, service restart, or deployment
- [x] Authorized rollout preflight began at `2026-10-25T03:42:06Z`: S8 was
      durably paused (`metadata.paused=1`) and a read-only signed Binance Demo
      `symbolConfig` batch returned 743 rows (567 configured, 176 venue-reported
      unconfigured `leverage=0` rows). No venue POST had been sent at this gate.
- [x] The rollout-only `leverage=0` response exposed a request-vs-observation
      validation bug; a test-first fix now accepts zero only as an observed
      unconfigured sentinel while requested/final leverage remains 1..125.
- [x] External pre-enable manifest atomically persisted and re-read at
      `/home/neelesh/.local/state/nt-v3/s8-regime-leverage/manifest-20261025T034642Z-3c1612e87911.json`
      (record `17b9b6b6-6999-4e1f-9c8b-e25f4b216c9d`, SHA-256
      `3c1612e87911894d009f3fcb1af93097c42563bec0c5dd65d478345349bc4762`):
      516 resolved symbols, 479 Demo-supported/affected, 37 proven absent from
      both `symbolConfig` and `exchangeInfo`, 447 configured, 32 unconfigured
      zero sentinels, and the `RLC` S5/S8 overlap recorded. File mode is 0600;
      secret-label scan passed.
- [x] Authorized `PAUSE_ENTRIES` / restart / venue verification /
      `RESUME_ENTRIES` rollout sequence executed in Binance Demo mode. Pause
      command 2 completed durably; resume command 4 completed at
      `2026-10-25T04:07:55Z` with persisted `paused=0` and strategy status
      `online`.
- [ ] Authorized pause-first disable/restart/venue-normalization rollback
      sequence executed
- [x] Durable pause acknowledgement and external cumulative affected-symbol
      manifest captured and read back by authorized operations
- [ ] Non-persisted resume incident containment/recovery procedure exercised by
      authorized operations (not required during offline verification)
- [x] Deployment separately authorized and completed for S8 on the mounted live
      strategy tree at merge commit `9131f44`; the S8 container is healthy and
      running the independent regime-leverage implementation.
- [x] Live cold-start defect fixed under the durable pause: leverage-only drift
      no longer sends a redundant margin-type POST, and the owned-symbol scope
      now unions Nautilus cache positions with strategy-scoped PostgreSQL open
      rows. Focused verification increased to 277 passing tests.
- [x] Final live regime evidence: State C, target 2x, healthy completed BTC 6h
      source open `2026-10-24T18:00:00Z`, all eight regime metadata fields
      populated, `regime_unconfirmed_symbols=[]`, and
      `regime_last_error=null`.
- [x] Final signed Binance Demo read-back confirmed all 13 current S8 open
      account-symbols at `ISOLATED/2x`, including the recorded S5/S8 `RLC`
      overlap. Pre-resume evidence is stored at
      `/home/neelesh/.local/state/nt-v3/s8-regime-leverage/verification-20261025T040513Z-3ebd11b551d3.json`
      (SHA-256 record hash
      `3ebd11b551d34a6b180648c29ddd57d29f819ecb2d4ce10304cc4ccb189dc7c9`).
- [x] Post-resume evidence is stored at
      `/home/neelesh/.local/state/nt-v3/s8-regime-leverage/verification-20261025T040822Z-b3ac44a70816.json`
      (SHA-256 record hash
      `b3ac44a70816e4a8f430ea19477a8d96b8bbe43d5b7c68d62e9e619addd243bc`),
      file mode 0600, with online status, completed resume lifecycle, explicit
      `NOT_KILLED/1` terminal latch, 13 open rows, and 13/13 venue read-backs.
- [x] The missing terminal-latch baseline exposed by the first fail-closed
      resume was initialized only while `paused=1`, under a strategy-row lock,
      without overwriting any existing latch, and recorded in `nui_audit_log`.
      Trusted-writer remediation is committed in NT-V3 as `64fe936`; the
      running relay image was not rebuilt during this S8-only rollout.
