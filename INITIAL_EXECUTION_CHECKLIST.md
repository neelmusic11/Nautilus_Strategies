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
- [x] Focused S8/shared/regime/futures/signing suite passed: 274 tests
- [ ] Full plan test command green (274 passed; 4 unrelated hard-coded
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
- [ ] Authorized `PAUSE_ENTRIES` / restart / venue verification /
      `RESUME_ENTRIES` rollout sequence executed
- [ ] Authorized pause-first disable/restart/venue-normalization rollback
      sequence executed
- [ ] Durable pause acknowledgement and external cumulative affected-symbol
      manifest captured and read back by authorized operations
- [ ] Non-persisted resume incident containment/recovery procedure exercised by
      authorized operations (not required during offline verification)
- [ ] Deployment separately authorized
