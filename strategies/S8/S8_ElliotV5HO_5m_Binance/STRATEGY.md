# SL-04 ElliotV5HO-5m — Strategy Reference

Last updated: 2026-10-24

---

## 0. Operational Status

- Slot: **S8**; container: **`s8-elliotv5ho-5m`**; PositionId prefix: **`S8-ELLIOT-`**
- Source path: `strategies/S8/S8_ElliotV5HO_5m_Binance/`
- Compose overlay: `NT-V3/strategies.d/s8-elliotv5ho-5m.yml`
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. Long-only.
- Phase status: **Phase C1 port complete + Dynamic Universe applied (2026-05-18)**. Pre-live gates pending (T12 smoke, Gate-3 sign-off).
- Independent BTC 6-hour regime leverage is implemented in source and enabled in
  the deployed-config YAML. This document does **not** assert that an image was
  rebuilt, a service was restarted, or the setting was confirmed live.
- Note: This is the **5m original** (pure 5m EWO). The 30m Neel variant (with dynamic `low_offset_dyn` + 1h trend filter) is in slot S5.

---

## 1. Overview

**ElliotV5HO-5m** is an EWO (Elliott Wave Oscillator) dip-buy with EMA offset, Freqtrade ROI table, and trailing profit stop.
Two entry paths (Entry 1: EWO high, Entry 2: EWO low / deep capitulation). Trailing stop activates at +3% profit.

Look-ahead audit: **DISMISSED** (2026-05-17). NT port uses only 5m closed bars; the 1h informative declared in the Freqtrade source is NOT used in NT entry/exit logic. See `SL_DRIFT_FIX_LOG_2026-04-09.md`.

**Source backtest:** `research_NTC/strategy_league/strategies/ElliotV5HO_NT.py`.

**Runtime shape:** `ElliotV5HO_NT` inherits directly from `Strategy` and owns
composed order-log, position-metadata, SL-gate, and daily-kill services. Thin
compatibility shims preserve the established call sites and fill-handler
surface.

---

## 2. Signal Logic (5m bars)

EWO = `(EMA(50) - EMA(200)) / close × 100`

Entry signals:

- **Entry 1**: `close < EMA(17) × 0.978 AND EWO > 3.34 AND RSI(14) < 60`
- **Entry 2**: `close < EMA(17) × 0.978 AND EWO < -17.457`

Exit:

- Signal exit: `close > EMA(39) × 1.011`
- Hard stop: -18.9% from entry
- ROI table: `{0: 21.5%, 40: 13.2%, 87: 8.6%, 201: 3.0%}` by minutes held; skipped while a buy signal is live when `ignore_roi_if_buy_signal: true`
- Trailing: activates at +3% profit, trails at 0.5%

---

## 3. Risk controls

| Control | Value / Status |
| --- | --- |
| Hard stop | 18.9% (`cfg.stoploss`) |
| ROI tier exits | `cfg.roi_*` = 21.5 / 13.2 / 8.6 / 3.0% at 0 / 40 / 87 / 201 minutes |
| Trailing stop | +3% activate, 0.5% trail |
| Daily PnL kill | `daily_kill_threshold = 0.08` |
| Hard-floor | 12% via `shared.hard_floor_stop` |
| G1 BTC SMA | `g1_enabled: false` — universally disabled by operator ruling; code path remains but is inactive in YAML |
| G9 volume | `min_daily_notional_usdt: 5_000_000` ($5M/day, ~185 symbols) — ON |
| G7 signal sort | `g7_volume_sort: true` — signals sorted by `close × volume` desc per bar; also updates `self._peak[sym]` when executing from queue |
| REG-V11 | `reg_v11_enabled: false` — disabled until BTC 365d 1h backfill + REG-V11 seeding are validated |
| Independent regime leverage | Python default `regime_leverage_enabled = false`; this strategy's YAML opts in with `true` and a 900-second ingestion grace |
| Margin precondition | `FUTURES_DEFAULT_MARGIN_TYPE` must resolve to exactly `ISOLATED` while independent leverage is enabled |
| Venue leverage | BTC 6h state A/B = 3x, C = 2x, D = 1x; account-symbol configuration only |
| RC1 history | `rc1_enabled: false` — DEFERRED (instrument_listing_dates table not ready) |
| Universe | `universe: []` — dynamic, PG-discovered via `shared/universe_discovery.py` |

### 3.1 ROI Exit Evidence

- Live strategy code defines the Freqtrade ROI table in `ElliotV5HO_5m_NT.py`: `roi_0=0.215`, `roi_40=0.132`, `roi_87=0.086`, `roi_201=0.03`, with `ignore_roi_if_buy_signal=True`.
- The live exit path checks the ROI threshold after hard/custom stop handling and before later bookkeeping/signal handling; matching positions close with `reason="roi"`.
- Decision evidence is commit `c664dc2` on 2026-06-14: "faithful freqtrade port -- ROI table + gated custom-SL". The commit message records the operator decision to keep S8 as the faithful plain-5m variant, add Freqtrade `minimal_roi {0:0.215,40:0.132,87:0.086,201:0.03}`, and notes "Re-backtest: ROI near-neutral (faithfulness fix); per-window mean OOS ~1.5 Sharpe, HOLDOUT 1.28."
- The older `research/strategy_league/logs/SL-04_ElliotV5HO.md` and `strategies/strategy_league/ElliotV5HO_NT.py` are stale for this decision: they document the earlier missing-ROI/wrong-source state rather than the 2026-06-14 live S8 correction.

**Bug fixed 2026-05-18:** `_sl_on_btc_bar` call site was passing 4 args `(high, low, volume, ts_event)`. Mixin signature takes only `(self, high, low)`. Fixed at `ElliotV5HO_5m_NT.py:307`.

### 3.2 Independent BTC 6-hour regime leverage

This control reuses S6's classifier math, not S6's cached state or refresh
schedule. S6 retains its startup/month-boundary cadence. S8 independently reads
the 500 newest eligible Binance BTC 6-hour candles from canonical PostgreSQL at
startup and on each three-minute heartbeat. Immediately before a new entry, S8
refreshes again whenever its cached snapshot is not healthy for the currently
expected completed interval. The latest eligible open is
`floor_6h(now_utc) - 6h`; an in-progress 6-hour candle is never evidence.

| Regime | Meaning | Required exchange leverage |
| --- | --- | ---: |
| A | Bull + stable | 3x |
| B | Bull + chaotic | 3x |
| C | Bear + stable | 2x |
| D | Bear + chaotic | 1x |

The target changes Binance margin/leverage configuration for a symbol. It does
not multiply S8 quantity, capital allocation, or order notional. Signal logic,
position limits, stops, ROI behavior, long-only direction, and
`reg_v11_enabled: false` are unchanged.

The tracker requires exactly 500 strictly ordered, unique, contiguous UTC
6-hour rows with finite, positive, internally consistent OHLC values. Missing,
invalid, future, incomplete, or stale evidence fails safe to D/1x. During the
configured grace immediately after a UTC 00/06/12/18 boundary, exactly one
missing interval may retain the last healthy target; without a matching healthy
snapshot it remains D/1x. State D is not an entry bypass: the symbol must still
be authoritatively confirmed as `ISOLATED` at 1x before an entry can proceed.

Every genuinely new entry performs a Binance read-back and applies/reads back
`ISOLATED` plus the current target when needed. An unavailable client, timeout,
rejection, partial mutation, read-back mismatch, invalid grace setting, or
non-`ISOLATED` runner precondition blocks that entry. Existing exits and
position management remain active. S8-owned open symbols discovered through
`cache.positions_open(strategy_id=self.id)` are sorted/deduplicated and retried
by a single bounded background worker at startup and every heartbeat; failures
alert and retry but do not force-close the position.

Binance leverage is scoped to the account and venue symbol, not to a Nautilus
strategy. S8 therefore follows a **proceed-and-warn** policy: it does not block
solely because S6, S3, S4, or S5 may hold the same symbol. A change made for S8
can change the effective leverage of another strategy on that account. Local
container caches cannot prove complete overlap. An authorized rollout must
group open PostgreSQL `live_trades` by symbol and strategy, then compare those
rows with authoritative Binance position/config read-back before permitting
entries.

Strategy-level NUI metadata is published after startup, heartbeat refreshes,
and confirmation attempts:

- `regime_state`
- `regime_source_open_ts`
- `regime_calculated_at`
- `regime_target_leverage`
- `regime_data_status` (`healthy`, `grace`, `missing`, `invalid`, or `stale`)
- `regime_last_confirmed_at`
- `regime_unconfirmed_symbols` (sorted compact JSON array of venue symbols)
- `regime_last_error`

UTC timestamps use ISO-8601 `Z`; nullable values are written as JSON `null`
semantics. Structured `[S8-REGIME]` logs identify independent S8 state/target,
confirmation outcome, and account-symbol scope without emitting credentials or
signed request material.

#### Operator verification and rollback boundary

No verification command in this repository is authorization to rebuild,
restart, deploy, or send a signed Binance request. For a separately authorized
rollout, use this order:

1. Issue the existing S8 `PAUSE_ENTRIES` command before any config change,
   rebuild, restart, or universe refresh. Require its durable acknowledgement
   (`persisted=true`, or an equivalent committed-and-read-back acknowledgement).
   Explicitly abort on `paused (in-memory only; persistence failed)`: process-
   local `_nui_client.is_paused` alone never authorizes a restart. This gate
   blocks new entries and discards/halts queued entry signals; normal exits and
   position management remain enabled.
2. Before first enable, and before every later restart or universe refresh while
   enabled, resolve the complete effective S8 universe (PG discovery, optional
   RC1, blacklist, and ticker mapping included). Authoritatively read the
   baseline Binance `symbolConfig` margin type and leverage for every resolved
   venue symbol. Atomically append this snapshot to an operator-controlled,
   durable change manifest outside the process and worktree, then read it back.
   Each immutable record must contain UTC timestamp, strategy id, deployment
   commit/image and config identity, universe inputs/result and venue mapping,
   per-symbol baseline read-back plus result/error, previous-record id/hash, and
   the cumulative union of all current and historical affected venue symbols.
   Treat signed `symbolConfig` leverage 0 as an authoritative unconfigured
   sentinel and use conservative `ISOLATED`/1x as its post-disable baseline.
   A PG symbol absent from both signed `symbolConfig` and Demo `exchangeInfo`
   must remain in the evidence as `affected=false` but is excluded from the
   rollback union; presence in `exchangeInfo` with no `symbolConfig` row is an
   abort. Accept only if every supported-symbol read and unsupported-symbol
   dual-absence check succeeds, persistence and re-read succeed, and the union
   equals the prior union plus the current supported universe. Never delete a
   flat or removed historical affected symbol. Abort enable/restart/resume on
   any failure.
3. Confirm `FUTURES_DEFAULT_MARGIN_TYPE=ISOLATED`, YAML opt-in is `true`, grace
   is within 60..3600 seconds, and `reg_v11_enabled` remains `false`. Review
   PostgreSQL open `live_trades`, grouped by symbol and strategy, for
   shared-account overlap; coordinate manifest baselines and intended changes
   with every owner sharing the account/symbol.
4. Perform the controlled rebuild/restart only under separate operator
   authorization. After restart, reconfirm a durable persisted pause before
   verification; a heartbeat, status label, or `_nui_client.is_paused` alone is
   insufficient.
5. While entries remain paused, confirm the newest canonical BTC 6-hour source
   open equals the expected completed open and metadata reports `healthy` (or an
   explicitly accepted boundary `grace`) with the intended A/B/C/D target.
   Confirm startup/heartbeat logs have no repeated PostgreSQL, deadline,
   read-back, or reconciliation errors.
6. Authoritatively read back Binance margin type and leverage for every S8-owned
   venue symbol, including shared-account overlaps. Require `ISOLATED`, the
   current target, `regime_unconfirmed_symbols == []`, and
   `regime_last_error == null`; durably append and re-read the verification
   result in the external manifest before resuming entries.
7. Only after all checks pass, issue `RESUME_ENTRIES`. Rollout is complete only
   when its acknowledgement reports `persisted=true` (or equivalent committed
   proof). Before sending it, a failed prerequisite leaves entries paused while
   exits remain enabled. After sending it, handle any non-persisted resume using
   the active-entry incident procedure below; never describe that state as
   paused.

For rollback, first issue `PAUSE_ENTRIES` and require the same durable
`persisted=true` (or equivalent) acknowledgement; abort on `paused (in-memory
only; persistence failed)` and do not change config or restart based on
`_nui_client.is_paused`. Load and verify the external manifest's cumulative
union before disabling. Then set `strategy.regime_leverage_enabled: false` and
perform the controlled rebuild/restart only under separate authorization.
Reconfirm the durable pause after restart. Disabled mode performs none of the
new candle I/O, client setup, reconciliation, metadata writes, or leverage entry
blocking, but it does **not** restore prior Binance settings. While paused,
coordinate shared-account ownership and deliberately normalize **every symbol
in the cumulative union** to the approved post-disable `ISOLATED` margin type
and leverage using authorized tooling; current open positions, current universe,
or controller memory are not an affected-symbol inventory. Authoritatively read
back every result, atomically append the per-symbol outcome/errors and approved
baseline to the durable manifest, and verify that record by re-read. Do not send
`RESUME_ENTRIES` until all symbols and ordinary strategy health are confirmed;
a failed prerequisite before that command leaves entries paused with exits
enabled. Rollback completion requires the persisted resume acknowledgement and
incident handling below. This runbook describes those separately authorized
live actions; this documentation change performed none of them.

For **both rollout and rollback**, `resumed (in-memory only; persistence
failed)` means the mounted SDK has already set `_paused=False`: entry signals
are active for this process even though durable resume persistence failed. Treat
that acknowledgement as an active-entry window, not a safely paused failure.
Immediately issue `PAUSE_ENTRIES` and verify the live process-local pause is
effective; do **not** restart. If that immediate live pause cannot be confirmed,
activate the existing external emergency/upstream entry block or stop signal
delivery according to the site procedure—this runbook does not assert an
automatic mechanism—while allowing exits and position management to continue.
Repair pause persistence without restarting, issue `PAUSE_ENTRIES` again, and
obtain a durable `persisted=true` pause acknowledgement. Then revalidate the
regime evidence, overlap decisions, manifest, and authoritative venue state
before retrying `RESUME_ENTRIES`. Durably record the failed resume, the active-
entry exposure interval, emergency control if used, live and durable pause
recovery, safety revalidation, and retry outcome. Resume completion requires a
final `persisted=true` acknowledgement; otherwise repeat incident containment
and do not claim rollout or rollback complete.

---

## 4. Pre-live gates (Gate 3 checklist)

- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] `universe: []` (dynamic — PG-discovered); verify non-empty at startup log
- [ ] `initial_equity` baked into `strategy_config.yaml`
- [ ] NUI bridge logs trade open + close events (`nui_strategy_id = s8_elliotv5ho_5m_binance_nt`)
- [ ] PG `live_trades` row written on open + close
- [ ] Trailing stop behaviour smoke-validated (NT native trailing vs soft in-bar)
- [ ] `dry_run: false`

---

## 5. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md) and paste
the signed-off table into the deployment PR description.

---

## 6. Validation log

| Date | Phase | Outcome |
| --- | --- | --- |
| 2026-05-17 | C1 port | Production wiring applied; look-ahead audit DISMISSED |
| 2026-05-18 | Dynamic Universe | G9($5M)/G1/G7/REG-V11 code wired; `universe:[]`→PG-discovered; `_sl_on_btc_bar` 4-arg bug fixed; `_peak[sym]` updated in `_flush_signal_queue` |
| 2026-06-14 | Faithful 5m correction | ROI table and gated custom-SL added by commit `c664dc2`; ROI re-backtest recorded as near-neutral with per-window mean OOS ~1.5 Sharpe and HOLDOUT 1.28 |
| 2026-07-17 | Gate config audit | G1 documented as universally disabled; REG-V11 documented disabled in current YAML |
| 2026-10-24 | Independent regime leverage documentation | Source/config contract and rollout boundary documented; no deployment, restart, or live venue confirmation claimed |
| _TBD_ | T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 | operator sign-off |
