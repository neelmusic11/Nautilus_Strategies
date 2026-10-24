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
- [x] Static compilation completed with `python3` (the plan's literal `python`
      executable is absent from this shell)
- [x] Documentation diff check passed
- [x] Focused S8/shared/regime/futures/signing suite passed: 249 tests
- [ ] Full plan test command green (249 passed; 4 unrelated hard-coded
      `user_data` worktree-path failures; with an in-memory namespace shim, the
      two symbol tests pass and two pre-existing S6 calibration tests fail on
      `KeyError: 'date'`)
- [ ] Repository regression suite green (`pytest -q` stops at 6 collection
      errors; `pytest -q tests` reports 860 passed, 147 failed, 15 errors,
      35 skipped, 1 xfailed, primarily retired/path/external-repository drift)
- [x] Read-only PostgreSQL regime calculation captured at
      `2026-10-24T11:26:36.055012Z`: expected/source open
      `2026-10-24T00:00:00Z`, `healthy`, State C, target 2x; DSN not printed
- [x] No signed Binance request, image rebuild, service restart, or deployment
      performed during implementation verification
- [ ] Authorized `PAUSE_ENTRIES` / restart / venue verification /
      `RESUME_ENTRIES` rollout sequence executed
- [ ] Authorized pause-first disable/restart/venue-normalization rollback
      sequence executed
- [ ] Deployment separately authorized
