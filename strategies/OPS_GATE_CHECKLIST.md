# OPS Gate Checklist — Production Hardening

> **Owner**: Operations · **Applies to**: every strategy container before live-money cutover · **Referenced from**: per-strategy `STRATEGY.md` · **Source**: `NT-V3/docs/STRATEGY_DEPLOYMENT.md:461-482`, distilled in `docs/SLBT_GATE3_REMEDIATION_2026-05-15.md` §6.5

This is the canonical pre-live operational checklist for any strategy container deploying to NT-V3 production. It is **separate** from the per-strategy Gate-3 code-correctness checklist in each `STRATEGY.md`. Both gates must pass before `dry_run: false`.

Use as a literal checkbox list — paste into the deployment PR description for that strategy and tick items as evidence accumulates.

---

## The 10 items

### 1. Testnet / paper-mode soak — zero CrashLoopBackoff for 48 hours

- [ ] Strategy container has been running in `BINANCE_MODE=testnet` (or `dry_run: true`) for ≥ 48 hours (2 days).
- [ ] `docker compose ps` shows the container in `Up` state without restart count > 0 across the window.
- [ ] No CrashLoopBackoff events in `docker events --filter container=nt-v3-<alias>`.
- [ ] No SIGKILL / OOM events in `dmesg` or container logs.

**Evidence to paste**: `docker inspect nt-v3-<alias> --format '{{.RestartCount}} {{.State.StartedAt}}'`

### 2. Heartbeat freshness < 90s sustained for 24h

- [ ] `SELECT EXTRACT(EPOCH FROM (now() - last_heartbeat)) AS staleness FROM strategies WHERE id = '<id>'` returns < 90 across 24h sampling.
- [ ] No heartbeat-stale alerts in `health-monitor` log over the window.
- [ ] SDK heartbeat config matches: `heartbeat_interval_secs ≤ 60`, `heartbeat_timeout_secs ≥ 60`, `heartbeat_startup_grace_secs ≥ 300`.

**Evidence to paste**: PromQL or psql sample showing `max(staleness) < 90` over 24h.

### 3. Force-exit round-trip from dashboard

- [ ] Operator clicked "Force Exit" on a real open position in the dashboard.
- [ ] `nui_commands` row inserted, `live_trades.status` flipped to `closed` within < 30 seconds.
- [ ] Telegram alert received with `TRADE_EXIT` envelope.
- [ ] `cancel_hard_floor_stop` fired before the close SELL (verify in strategy log).
- [ ] No phantom-SHORT position appeared in NT cache or `live_trades` post-close.

**Evidence to paste**: timestamped log excerpt showing the round-trip.

### 4. Telegram `/status` returns expected open positions

- [ ] Send `/status` to the Telegram bot.
- [ ] Response lists all open positions matching `SELECT * FROM live_trades WHERE strategy_id = '<id>' AND status = 'open'`.
- [ ] Counts agree with NT cache: `len(cache.positions_open(strategy_id=<id>))`.

**Evidence to paste**: Telegram screenshot or copy of bot response + matching SQL output.

### 5. Resource limits profiled — not template defaults

- [ ] Compose overlay's `deploy.resources.limits.{cpus,memory}` is sized to the strategy's observed peak + 30% headroom.
- [ ] Memory: peak observed via `docker stats` over the 48-hour soak (item 1).
- [ ] CPU: P99 observed via `docker stats` over the same window.
- [ ] Not using the template defaults from `STRATEGY_DEPLOYMENT.md` (e.g., not the generic `cpus: "1.5"` from `s4-ralli-v1.yml.example`).

**Evidence to paste**: `docker stats --no-stream nt-v3-<alias>` snapshot + peak from a Prometheus query over soak window.

### 6. Healthcheck TTL matches bar period × 2

- [ ] Compose overlay's `healthcheck.test` reads `/tmp/<id>_health`.
- [ ] TTL in the healthcheck shell command = bar-period-in-seconds × 2:
  - 5m bars → TTL 600
  - 30m bars → TTL 3600
  - 1h bars → TTL 7200
  - 8h bars → TTL 57600
- [ ] `interval`, `start_period`, `timeout`, `retries` set appropriately (no template defaults).

**Evidence to paste**: snippet from compose overlay showing the healthcheck block.

### 7. `read_only: true` + `cap_drop: [ALL]` enabled

- [ ] Compose overlay declares `read_only: true` at service level.
- [ ] Compose overlay declares `cap_drop: [ALL]` (no `cap_add` unless justified).
- [ ] `security_opt: [no-new-privileges:true]` set.
- [ ] `tmpfs` mounts cover any write paths the strategy needs (`/tmp`, `/app/nui_db`).

**Evidence to paste**: snippet from compose overlay showing the security block.

### 8. Risk-state command tested (halt → resume cycle via dashboard)

- [ ] Operator issued "Halt" command from dashboard.
- [ ] Strategy stopped opening new positions within 1 heartbeat cycle.
- [ ] `risk_state` table shows `halted=TRUE`.
- [ ] PG NOTIFY emitted `CIRCUIT_BREAKER` to `nautilus_events`.
- [ ] Operator issued "Resume" command.
- [ ] Strategy resumed opening new positions.
- [ ] `risk_state` shows `halted=FALSE`; NOTIFY `CIRCUIT_BREAKER_RECOVERED`.

**Evidence to paste**: timestamps for halt-emitted, halt-confirmed, resume-emitted, resume-confirmed.

### 9. Position-recovery tested (kill mid-trade, restart, verify reconcile)

- [ ] Strategy had ≥ 1 open position at the time of the test.
- [ ] Container `docker kill nt-v3-<alias>` (NOT graceful stop — simulates crash).
- [ ] Container restarted via `docker compose up -d <alias>`.
- [ ] After restart, NUIBridgeActor's venue-truth orphan-close pass closes any stale `live_trades` open rows once NT-core's `ExecutionMassStatus` confirms the venue state (~5 min cold-start grace). [Plan 14 S6: the former `_reconcile_open_pg_against_canonical` was removed with the CDC projection.]
- [ ] Open positions present in NT cache match `live_trades` WHERE `status='open'`.
- [ ] Hard-floor stops on the exchange match `live_trades` open rows.
- [ ] No `closed_orphan` rows generated by the recovery.

**Evidence to paste**: timestamped log excerpt showing reconciliation pass.

### 10. Off-host backup of `${STRATEGIES_DIR}` current

- [ ] `${STRATEGIES_DIR}` (the bind-mounted strategies tree) backed up to off-host storage within last 24h.
- [ ] Backup contains the strategy's current branch commit hash.
- [ ] Restore tested in last 30 days (DR drill).
- [ ] `data/postgres/` covered by Tier A backup chain (see `NT-V3/docs/sys_docs/STORAGE_TIERING.md`).

**Evidence to paste**: `ls -la <backup-location>/strategies-$(date +%Y-%m-%d)*` + `git rev-parse HEAD` from the backup.

---

## Sign-off

| Item | Status | Verified by | Date | Evidence link |
|---|---|---|---|---|
| 1. Testnet soak | ☐ | | | |
| 2. Heartbeat | ☐ | | | |
| 3. Force-exit | ☐ | | | |
| 4. Telegram `/status` | ☐ | | | |
| 5. Resource limits | ☐ | | | |
| 6. Healthcheck TTL | ☐ | | | |
| 7. read_only + cap_drop | ☐ | | | |
| 8. Risk-state | ☐ | | | |
| 9. Recovery | ☐ | | | |
| 10. Off-host backup | ☐ | | | |

All 10 must be ☑ before flipping `dry_run: false` in the strategy's `strategy_config.yaml` for live cutover.

---

## Per-strategy STRATEGY.md reference

Each strategy's `STRATEGY.md` "Pre-live gates" subsection should end with:

```markdown
### Operations gate

Run through `strategies/OPS_GATE_CHECKLIST.md` and paste the signed-off table
into the deployment PR description. All 10 items must pass before live cutover.
```

---

## When this changes

- `STRATEGY_DEPLOYMENT.md` updates the canonical 10-item list → update here and bump version below.
- New venue / exchange added → add venue-specific items if any.
- Incident retro identifies a new pre-live check → add as item 11+.

**Version**: 1.0 (2026-05-15) — initial extraction from `STRATEGY_DEPLOYMENT.md:461-482`.
