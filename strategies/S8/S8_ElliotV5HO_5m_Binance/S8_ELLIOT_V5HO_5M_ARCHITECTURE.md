# S8 Elliot V5HO 5m Architecture

Source-evidence date: 2026-10-24. Historical runtime evidence below remains
dated 2026-06-06; the independent regime-leverage change has not been claimed as
rebuilt, restarted, deployed, or confirmed live by this document.

This document covers the NT-v3 service definition `s8-elliotv5ho-5m`, container
name `nt-v3-s8-elliotv5ho-5m`, and strategy id
`s8_elliotv5ho_5m_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s8-elliotv5ho-5m.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `ElliotV5HO_5m_NT.py`
- Independent regime modules: `core/regime_tracker.py`,
  `core/regime_leverage.py`, and shared `btc_regime.py` / `futures_risk.py`
- Other shared modules include `boot_checks`, `futures_risk`, `nui_pg_wiring`,
  position/order services, and risk-gate services.
- Docker state observed 2026-06-06: `nt-v3-s8-elliotv5ho-5m` was `Up 3 days (healthy)`

## Runtime Topology

```text
nt-v3-s8-elliotv5ho-5m
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S8/.../strategy_config.yaml
        |
        +-- Binance futures HEDGING clients
        +-- Redis MessageBus
        +-- NUIBridgeActor
        +-- ElliotV5HO_NT
```

## Config Contract

`strategy_path` is `ElliotV5HO_5m_NT:ElliotV5HO_NT`; `config_path` is `ElliotV5HO_5m_NT:ElliotV5HOConfig`; account is `futures`.

The strategy is the 5m original ElliotV5HO, long-only, using EWO dip-buy with EMA offset, Freqtrade ROI exits, and trailing stop. It differs from S5 by staying pure 5m and not using the 30m dynamic low-offset plus 1h trend filter variant. Configured controls include startup bars `79`, buy/sell EMA windows, low/high offsets, EWO high/low thresholds, RSI buy threshold, stoploss, ROI tiers, trailing stop, G1 disabled universally, G9/G7 enabled, REG-V11 disabled pending BTC 365d 1h backfill and seeding validation, hard floor, daily kill, position id prefix `S8-ELLIOT-`, and UPNL streaming enabled.

Independent regime leverage is a separate configuration surface:

- The Python config default is `regime_leverage_enabled: false`; disabled mode
  allocates no tracker, client, or worker and adds no leverage entry gate.
- S8's strategy YAML explicitly opts in with
  `regime_leverage_enabled: true` and
  `regime_leverage_stale_grace_s: 900`.
- Grace must be an integer from 60 through 3600 seconds.
- `FUTURES_DEFAULT_MARGIN_TYPE` must be exactly `ISOLATED`. Unset, `CROSS`, or
  `CROSSED` is a failed precondition.
- `reg_v11_enabled` remains `false`; the independent venue-leverage feature
  does not enable or seed the shared 1-hour REG-V11 sizing gate.

## Strategy Components

```text
ElliotV5HOConfig
_EntryMeta
_S5m
ElliotV5HO_NT
  -> Strategy
  owns DailyPnLKillService
  owns OrderLogService / OrderEventLogForwarder
  owns PositionMetadataService / PositionMetadataForwarder
  owns SLGateService / RiskGateForwarder
```

Main moving methods: `on_start`, `on_bar`, `_process_5m`, `_update_indicators`, `_open_position`, `_close_position`, `_g1_ok`, `_g9_ok`, `_flush_signal_queue`, `_rc1_ok`, `_load_first_bar_ts`, `_preload_from_db`, `on_mark_price`, and order callbacks.

Regime-leverage methods add `_setup_regime_leverage`, `_regime_heartbeat`,
`_reconcile_regime_positions`, `_publish_regime_metadata`, and
`_confirm_regime_before_entry`. `S8RegimeTracker` owns PostgreSQL evidence and
the fail-safe snapshot. `S8LeverageController` owns desired generations,
per-symbol authoritative confirmation, and bounded background reconciliation.

## Signal Flow

```text
5m bar
  |
  +--> _S5m buffers
  +--> _update_indicators
        |
        +-- EMA buy/sell
        +-- EWO
        +-- RSI
        +-- trailing state
  |
  +--> if open: stop/ROI/trail/signal exit
  +--> if flat:
        +-- G1 BTC SMA gate (code path present; YAML disabled)
        +-- G9 $5M/day gate
        +-- REG-V11 size/regime gate (YAML disabled)
        +-- G7 volume-sorted queue
        +-- max 10 positions
        +-- independent BTC 6h target + authoritative ISOLATED read-back
        +-- market BUY
```

Entry is the classic 5m EWO dip-buy: price below EMA buy offset with EWO/RSI thresholds. Exit includes stoploss, ROI tiers, trailing-positive/trailing-offset behavior, and signal close logic inside the strategy.

## Risk And Operations

- Daily PnL kill blocks new entries after configured drawdown.
- BNB burn preflight verifies fee/commission assumptions.
- `get_strategy_equity` is used for sizing/equity state.
- NUI/PG wiring registers force-exit and heartbeat.
- The composed `PositionMetadataService` tracks per-position entry metadata
  across fills through the compatibility forwarding surface.
- Independent leverage changes exchange margin/leverage configuration only. It
  does not multiply quantity, allocation, or notional.
- A new entry is blocked unless the latest desired `ISOLATED` leverage is
  confirmed by Binance read-back. Exit paths do not depend on that confirmation.
- Docker health checks `/tmp/elliotv5ho_5m_health` under 600 seconds. The
  file is touched during `on_start`, every `on_bar`, and each NUI heartbeat so
  the container does not depend on the first 5m bar before reporting healthy.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s8-elliotv5ho-5m.yml`, container `nt-v3-s8-elliotv5ho-5m`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, SQLite cold-start mount, PG/Binance/Telegram secrets, health file `/tmp/elliotv5ho_5m_health`.

Static source imports in `ElliotV5HO_5m_NT.py`:

```text
stdlib: logging, sqlite3, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: StrategyConfig, Bar, BarType, MarkPriceUpdate, BarAggregation,
          OrderSide, TimeInForce, InstrumentId, Strategy
shared: assert_bnb_burn_disabled, futures-risk client/equity helpers,
        init_nui_and_pg, register_force_exit_callback, composed position/order/
        risk services
S8 core: S8RegimeTracker, RegimeSnapshot, S8LeverageController
```

Config-key inventory: runner fields, all NT futures/Redis keys, `symbol_map.PEPE`, all 5m EWO signal/trailing/gate/runtime keys, and all NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

5m futures bar
  |
  +--> on_bar()
        |
        +-- _process_5m(canon, bar)
        +-- _update_indicators()
        |     +-- EMA buy/sell
        |     +-- EWO high/low
        |     +-- RSI buy
        |     +-- trailing/stop state
        |
        +-- if open:
        |     +-- stoploss
        |     +-- trailing_positive/trailing_offset
        |     +-- signal exit
        |     +-- _close_position()
        |
        +-- if flat:
              +-- close < EMA buy * low_offset
              +-- EWO/RSI thresholds
              +-- _g1_ok()
              +-- _g9_ok()
              +-- _rc1_ok()
              +-- _sl_entry_blocked()
              +-- _flush_signal_queue()
              +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- adopted-position and instrument guards
  +-- refresh non-current BTC 6h evidence
  +-- authoritative ISOLATED + target confirmation
  +-- existing equity/capacity/quantity calculation (unchanged)
  +-- market BUY
  +-- pending _EntryMeta
  +-- submit_order()
  +-- fill/reject/cancel callbacks update metadata and PG/NUI

_close_position()
  |
  +-- resolve open position
  +-- market SELL
  +-- submit_order()
  +-- fill closes metadata and reports PnL
```

## Diagram 1 - Strategy Logic Diagram

```text
+---------------------------+
| START on_start            |
+---------------------------+
             |
             v
+---------------------------+
| Subscribe pair 5m LAST    |
| Subscribe BTC 1h if gates |
| Preload startup+100 bars  |
+---------------------------+
             |
             v
+---------------------------+
| on_bar                    |
+---------------------------+
             |
             v
      +----------------+
      | BTC 1h bar?    |
      +----------------+
      |YES        |NO
      v           v
+----------------------+ +-----------------------+
| Append BTC close     | | _process_5m symbol    |
| SMA(4800) mean       | +-----------------------+
| bull=close>SMA       |             |
+----------------------+             v
      |                  +-----------------------+
      v                  | Update EMA17, EMA39, |
+----------+             | EMA50, EMA200         |
| END bar  |             | alpha=2/(n+1)         |
+----------+             | RSI14 Wilder          |
                         | vol_not=close*volume  |
                         +-----------------------+
                                      |
                                      v
                               +---------------+
                               | Preloading?   |
                               +---------------+
                               |YES       |NO
                               v          v
                            +------+ +----------------+
                            | END  | | bar_count>=79? |
                            +------+ +----------------+
                                     |NO       |YES
                                     v         v
                                  +------+ +----------------+
                                  | END  | | Position open? |
                                  +------+ +----------------+
                                           |YES        |NO
                                           v           v
+-------------------------------------+ +------------------------+
| Update peak=max(peak,close)         | | G1 YAML enabled + bear?|
| profit=(close-entry)/entry          | +------------------------+
+-------------------------------------+ |YES          |NO
              |                         v             v
              v                      +------+ +---------------------+
+----------------------------------+  | END  | | G9 daily notional? |
| close <= entry*(1-0.189)?        |  +------+ +---------------------+
+----------------------------------+           |NO        |YES
|YES          |NO                              v          v
v             v                             +------+ +----------------------+
+----------+ +------------------------------+ | END  | | Daily kill/SLGate?  |
| SELL     | | profit >= 0.03?              | +------+ +----------------------+
| hard_stop| +------------------------------+          |YES        |NO
+----------+ |NO        |YES                         v           v
             v          v                         +------+ +----------------------+
          +------+ +------------------------------+| END  | | Flat and indicators? |
          | hold | | close < peak*(1-0.005)?      |+------+ +----------------------+
          +------+ +------------------------------+         |NO        |YES
                   |YES        |NO                          v          v
                   v           v                         +------+ +-------------------------+
             +-----------+ +-----------------------------+ | END  | | EWO=(EMA50-EMA200)/C*100|
             | SELL      | | close > EMA39*1.011?        | +------+ +-------------------------+
             | trail_stop| +-----------------------------+                    |
             +-----------+ |YES         |NO                                  v
                           v            v                         +------------------------+
                       +--------+   +-------+                      | Signal 1?              |
                       | SELL   |   | hold  |                      | C < EMA17*0.978        |
                       | signal |   +-------+                      | EWO > 3.34             |
                       +--------+                                  | RSI14 < 60             |
                                                                   +------------------------+
                                                                   |YES        |NO
                                                                   v           v
                                                             +---------+ +------------------------+
                                                             | BUY tag | | Signal 2?              |
                                                             | sig1    | | C < EMA17*0.978        |
                                                             +---------+ | EWO < -17.457          |
                                                                  |      +------------------------+
                                                                  |      |YES        |NO
                                                                  |      v           v
                                                                  | +---------+ +---------+
                                                                  | | BUY tag | | END bar |
                                                                  | | sig2    | +---------+
                                                                  | +---------+
                                                                  +-----+
                                                                        |
                                                                        v
                                                               +------------------+
                                                               | RC1 and cap ok?  |
                                                               +------------------+
                                                               |NO        |YES
                                                               v          v
                                                            +------+ +------------------+
                                                            | END  | | BUY market IOC   |
                                                            +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT VALUES

+------------------------------+
| 5m indicators                |
| EMA17 close alpha=2/18       |
| EMA39 close alpha=2/40       |
| EMA50 close alpha=2/51       |
| EMA200 close alpha=2/201     |
| RSI14 Wilder                 |
| EWO=(EMA50-EMA200)/close*100 |
| vol_not=close*volume         |
+------------------------------+

+------------------------------+
| Entry signal 1 all AND       |
| flat in local and NT cache   |
| EMA17/EMA50/EMA200/RSI ready |
| close < EMA17 * 0.978        |
| EWO > 3.34                   |
| RSI14 < 60                   |
+------------------------------+

+------------------------------+
| Entry signal 2 all AND       |
| flat in local and NT cache   |
| EMA17/EMA50/EMA200/RSI ready |
| close < EMA17 * 0.978        |
| EWO < -17.457                |
+------------------------------+

+------------------------------+
| Exit priority when open      |
| 1 hard stop                  |
| close <= entry*(1-0.189)     |
| 2 trailing stop              |
| profit >= 0.03 arms trail    |
| peak=max(peak,close)         |
| trail_level=peak*(1-0.005)   |
| exit if close < trail_level  |
| ROI table before signal path |
| signal exit                  |
| close > EMA39 * 1.011        |
| all exits market SELL IOC    |
+------------------------------+

+------------------------------+
| Entry disqualifiers          |
| preloading true              |
| bar_count < 79               |
| G1 YAML enabled and BTC bear |
| G9 enabled and avg daily     |
| notional < 5000000           |
| daily kill threshold=0.08    |
| SLGate blocks                |
| RC1 fails if enabled         |
| open_count >= 10             |
+------------------------------+

+------------------------------+
| Position sizing              |
| qty_raw=(initial_equity/10)  |
| *(1-fee)/close               |
| qty_raw*=SLGate size mult    |
| instrument.make_qty          |
| entry=market IOC BUY         |
| exit=market IOC SELL reduce  |
| No take-profit order         |
| No partial exit logic        |
+------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ bars/marks +---------------+ routed data +-------------------+
| Binance USDT-M feed  | ---------> | NT DataEngine | ---------> | ElliotV5HO_5m     |
+----------------------+            +---------------+            +-------------------+
                                                                      |
                                                                      | OHLCV
                                                                      v
+----------------------+  preload   +----------------+          +-------------------+
| SQLite candles DB    | ---------> | Preload loop   | -------> | _S5m indicator    |
+----------------------+            +----------------+          | state/buffers     |
                                                                +-------------------+
                                                                      |
                                                                      | signal/order intent
                                                                      v
+----------------------+ positions +----------------+ sized order +----------------+
| NT Portfolio/cache   | --------> | Entry/exit     | ---------> | OrderFactory   |
+----------------------+           | gates/sizing   |            +----------------+
                                   +----------------+                   |
                                                                        | IOC order
                                                                        v
+----------------------+ events +-------------------+ API +------------------------+
| Fill/reject handlers | <---- | NT ExecutionEngine | --> | Binance execution     |
+----------------------+      +-------------------+     +------------------------+
          |                         |
          | metadata/logs           | position events
          v                         v
+----------------------+      +-------------------+
| PG/NUI state         |      | Metadata mixin    |
+----------------------+      +-------------------+
```

```text
SIGNAL FLOW EXTENSION - DATA AND ORDER FEEDBACK

+--------------------------+
| Raw data                 |
| Binance futures 5m bars  |
| optional BTC 1h gate     |
| SQLite preload bars      |
+--------------------------+
           |
           v
+--------------------------+
| Transformation           |
| map futures 1000* bases  |
| append 5m state          |
| update EMA/RSI/EWO       |
| no resampling            |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| market IOC BUY           |
| pending entry metadata   |
| submit_order             |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| market IOC SELL          |
| reduce_only=True         |
| pending exit metadata    |
+--------------------------+
           |
           v
+--------------------------+
| Fill feedback            |
| fill_handlers finalize   |
| entry/exit metadata      |
| PG/NUI reporting         |
| reject/cancel/expire     |
| cleans pending contexts  |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| preload rebuilds buffers |
| NT cache positions_open  |
| local _positions syncs   |
| if NT has position       |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m strategy bars, mark-price updates for UPNL,
  and independently polled BTC 6-hour regime evidence.
- Runtime sources: Binance live futures bars/marks, SQLite cold-start preload,
  PostgreSQL dynamic universe and BTC 6-hour candles, Redis MessageBus, PG/NUI
  reporting, and signed Binance symbol-configuration read-back when the feature
  is enabled.
- Consumer required cadence: 5m strategy loop plus 3 minute NUI heartbeat. The
  Docker health file is written by both paths and once at startup.
- The independent regime implementation accepts only completed UTC 6-hour
  candles. At `now`, the latest eligible open is `floor_6h(now) - 6h`.
- Runtime freshness and signed venue confirmation remain rollout evidence, not
  claims made by this source architecture document.

## Independent Regime-Leverage Architecture

### Classifier ownership and cadence

S6 and S8 call the same pure A/B/C/D classifier in
`strategies/shared/btc_regime.py`, preserving S6's SMA/ATR/rank math and equality
boundaries. They do not share a mutable snapshot or scheduler:

| Consumer | Source | Refresh cadence | State ownership |
| --- | --- | --- | --- |
| S6 | Its existing BTC 6h input path | Startup and S6 month-boundary calibration | S6 only |
| S8 | Canonical PostgreSQL `candles` | Startup, every three-minute heartbeat, and pre-entry when the cached snapshot is not current/healthy | S8 only |

Temporary S6/S8 disagreement is therefore expected and does not indicate a
classifier mismatch. S8's immutable venue mapping is:

| State | Market classification | Target |
| --- | --- | ---: |
| A | bull, stable | 3x |
| B | bull, chaotic | 3x |
| C | bear, stable | 2x |
| D | bear, chaotic | 1x |

These values configure Binance account-symbol leverage. They are not sizing
multipliers. `_open_position` calculates quantity only after confirmation and
retains the existing equity, maximum-trade, fee, and risk-size formula.

### Tracker evidence contract

`S8RegimeTracker` requests the newest 500 rows at or before the expected
completed open with a shared two-second connection/query deadline. It requires:

- exactly 500 rows from `venue='BINANCE'`, `symbol='BTC'`, `timeframe='6h'`;
- timezone-aware UTC timestamps, strictly increasing and unique;
- exactly six hours between each adjacent row;
- no row later than the query cutoff or expected completed open;
- finite, strictly positive OHLC values, `high >= low`, and open/close within
  `[low, high]`.

The resulting immutable snapshot contains `state`, `target_leverage`,
`source_open_ts`, `calculated_at`, `data_status`, and `detail`. Healthy evidence
is classified with the shared S6 math. Missing or unavailable data yields
`missing`; malformed data or classifier failure yields `invalid`; lag beyond
the permitted boundary yields `stale`. Each fail-safe state targets D/1x.

Grace is deliberately narrow. Only a newest row exactly one interval behind
the expected open, while still within the configured post-boundary window, can
produce `grace`. A matching prior healthy snapshot retains its state/target;
without one, grace is D/1x. Two or more missing intervals are immediately
stale, and a one-interval lag becomes stale when grace expires. A grace target
still requires authoritative venue confirmation before entry.

### Venue controller and concurrency

`S8LeverageController` records distinct desired, last-attempted, and
last-confirmed values per venue symbol. A target change increments a generation.
The shared futures-risk client performs an authoritative read/apply/read cycle
against Binance symbol configuration; its process-local idempotency cache is
not accepted as proof. Both `marginType == ISOLATED` and the requested leverage
must match the final read-back.

The synchronous new-entry path is serialized per symbol and limited to a
three-second total deadline. Background reconciliation uses one worker, one job
at a time, at most ten unique S8-owned open symbols per job, and a ten-second
budget. Background and foreground paths share the per-symbol mutex and check
target generation/priority around venue operations. Stale work stops; an older
generation cannot be published as confirmation for a newer target. Work left
unfinished or unconfirmed is retried on a later heartbeat.

Only immutable work items enter the background worker. The worker does not call
Nautilus strategy, cache, clock, or order APIs. Existing-position failures do
not create corrective orders or close the position.

## Lifecycle Flow

### Startup

When the feature is enabled, `on_start` performs this best-effort sequence after
the existing startup/preload/gate initialization:

1. Validate the 60..3600-second grace setting and exact `ISOLATED` environment
   precondition.
2. Obtain the configured shared futures-risk client.
3. Resolve the PostgreSQL DSN and create the S8 tracker.
4. Read/validate/classify 500 completed BTC 6-hour candles, or publish D/1x on
   untrusted evidence.
5. Set the controller target, publish the eight metadata fields, and log the
   independent S8 snapshot.
6. Scan `cache.positions_open(strategy_id=self.id)`, normalize/sort/deduplicate
   the venue symbols, and enqueue them for background reconciliation.

A setup failure does not abort exit or position-management startup. Missing
credentials/client or a failed margin precondition cannot be authoritatively
confirmed and therefore blocks new entries. Missing/invalid market evidence may
allow an otherwise valid entry only after the fail-safe 1x `ISOLATED` target is
authoritatively confirmed.

### Heartbeat

The existing three-minute NUI heartbeat first harvests completed background
results. It retries setup if dependencies were unavailable, rechecks the margin
precondition, refreshes PostgreSQL evidence, updates the desired target, scans
currently owned open symbols, queues the next bounded reconciliation, publishes
metadata, and then preserves the existing NUI `poll` call. Repeating the owned
scan is intentional: positions restored after `on_start` are picked up later.

### Entry

After adopted-position and missing-instrument guards, but before quantity or
order creation, `_open_position` calls `_confirm_regime_before_entry`:

1. Revalidate grace and `ISOLATED` preconditions.
2. Recover tracker/controller setup if possible.
3. Refresh PostgreSQL if the cached snapshot is not healthy for the expected
   completed interval.
4. Read the venue configuration; apply `ISOLATED` and the target if necessary;
   read back again.
5. Submit the unchanged S8 order only when the latest target is confirmed.

An unconfirmed result returns before pending-entry registration or order
submission. Existing close paths have no regime-confirmation dependency.

### Shutdown

`on_stop` closes the controller before clearing the existing signal queue. The
controller stops new submissions, waits for its bounded worker/foreground calls,
and does not cancel an already in-flight signed request.

## Observability Contract

Every tracker transition and leverage attempt is projected into structured
`[S8-REGIME]` logs. Snapshot logs include context, A/B/C/D state, target,
`data_status`, source open, and `independent_s8=true`. Per-symbol logs include
venue symbol, target, confirmation outcome, and
`account_symbol_scoped=true`. Errors are bounded and sensitive labeled values
are redacted; credentials, signatures, and signed query bodies must never be
logged.

The strategy publishes exactly these eight NUI metadata keys:

| Key | Contract |
| --- | --- |
| `regime_state` | `A`, `B`, `C`, or `D` |
| `regime_source_open_ts` | Source candle open as UTC ISO-8601 `Z`, or JSON-null semantics |
| `regime_calculated_at` | Snapshot calculation time as UTC ISO-8601 `Z` |
| `regime_target_leverage` | Integer 1, 2, or 3 |
| `regime_data_status` | `healthy`, `grace`, `missing`, `invalid`, or `stale` |
| `regime_last_confirmed_at` | Latest successful S8 symbol confirmation as UTC ISO-8601 `Z`, or JSON-null semantics |
| `regime_unconfirmed_symbols` | Deterministically sorted compact JSON array of venue-symbol strings |
| `regime_last_error` | Most recent tracker/controller error, or JSON-null semantics |

`regime_last_error` clears only when tracker evidence is healthy and all
currently owned symbols are confirmed. Per-symbol confirmation details stay in
structured logs; position metadata and database schemas are unchanged.

## Failure Matrix

| Condition | Desired state | Entry behavior | Existing positions/exits |
| --- | --- | --- | --- |
| Feature disabled | No regime target/client/tracker/worker | Existing S8 behavior; no new block | Existing behavior |
| Grace invalid or margin precondition not exactly `ISOLATED` | D/1x fail-safe | Block | Continue management/exits |
| Credentials/client unavailable | D/1x fail-safe, unconfirmed | Block | Continue; no signed work available |
| PostgreSQL unavailable or candle data missing/invalid/stale | D/1x (or retained healthy target only in valid grace) | Require authoritative target confirmation | Queue/retry owned-symbol target when controller exists |
| Venue timeout/rejection/partial success/read-back mismatch | Keep prior confirmed record; latest desired remains unconfirmed | Block affected new entry | Alert and retry; do not force-close |
| CROSS-to-ISOLATED refusal on an open symbol | Desired target remains `ISOLATED` and unconfirmed | Block affected new entry | Leave position untouched; retry |

Entering fail-safe D updates the desired target to 1x and causes S8-owned open
symbols to be queued for reconciliation. A failure to apply 1x is observable but
does not trigger a position close.

## Shared-Account Scope

Binance futures leverage belongs to the account and venue symbol, not the
strategy. Independent S8 operation can therefore change the leverage affecting
an S6, S3, S4, or S5 position on the same symbol. The approved behavior is
**proceed and warn**. Runtime does not claim complete overlap detection because
separate strategy containers do not share complete ownership caches.

Operational rollout must use both sources:

```sql
SELECT symbol,
       array_agg(DISTINCT strategy_id ORDER BY strategy_id) AS strategies,
       count(*) AS open_rows
FROM live_trades
WHERE status = 'open'
GROUP BY symbol
HAVING count(DISTINCT strategy_id) > 1
ORDER BY symbol;
```

Review that read-only result alongside authoritative Binance position and
symbol-configuration read-back. This query identifies ledger overlaps; it does
not provide strategy-level leverage isolation. Conflicting targets require a
future account-wide coordinator or separate accounts.

## Operational Verification and Disable Procedure

Implementation verification is offline/static plus a read-only PostgreSQL
calculation. It must not rebuild/restart a container, deploy, or contact a signed
Binance endpoint. Any real venue GET/POST and any service restart require
separate operator authorization.

### Durable control evidence

The restart gate is the durable pause acknowledgement emitted by the existing
command path: `persisted=true`, or equivalent proof that the pause metadata was
committed and read back. The acknowledgement `paused (in-memory only;
persistence failed)` is an explicit stop condition. `_nui_client.is_paused`, a
heartbeat, or a paused status label proves only current-process behavior and
must never be used by itself to authorize config change, rebuild, restart, or
universe refresh. Reconfirm the durable pause after every restart and before
any verification or resume attempt. Entries stay blocked while paused; exits
and position management remain enabled.

An operator-owned affected-symbol change manifest is also mandatory. It must be
stored durably outside both the strategy process and this worktree; the specific
site storage location is an operations decision. Before first enable, and before
every later restart or universe refresh while the feature is enabled, resolve
the complete effective S8 universe: configured symbols or PG discovery, optional
RC1 filtering, blacklist removal, and `_FM` ticker-to-Binance venue mapping.
Fetch an authoritative Binance `symbolConfig` margin/leverage baseline for every
resolved venue symbol. Then atomically append an immutable manifest record and
read the committed record back.

Binance Demo may represent a listed but not-yet-initialized account symbol as
`leverage=0`; record that authoritative sentinel as `unconfigured` and assign a
conservative post-disable baseline of `ISOLATED`/1x because zero is not a
writable leverage. A PG-discovered symbol which is absent from both the signed
`symbolConfig` batch and Demo `exchangeInfo` is authoritatively unsupported on
that venue: retain it in the resolved-universe evidence with both absence
checks, mark it `affected=false`, and exclude it from the affected-symbol
cumulative union. Any symbol present in `exchangeInfo` but missing from
`symbolConfig`, or any other read disagreement, is an abort condition. Runtime
entry confirmation for an unsupported symbol remains fail-closed.

Each record must include:

- schema version, unique record id, UTC timestamp, operation, and strategy id
  `s8_elliotv5ho_5m_binance_nt`;
- deployment commit and image/build identity, plus config version/checksum;
- universe source/cutoff/filter inputs, ordered canonical universe, and complete
  canonical-to-venue symbol mapping;
- authoritative read-back timestamp and, for every venue symbol, margin type,
  leverage, success/error, and shared-account ownership/overlap disposition;
- the approved post-disable `ISOLATED` margin/leverage baseline for that symbol;
- previous-record id/hash, current-universe set, and the cumulative union of all
  venue symbols ever affected by this feature; and
- atomic persistence acknowledgement plus committed record id/hash and re-read
  result.

The record is accepted only if all supported-symbol baseline reads and all
unsupported-symbol dual-absence checks succeed, the atomic append and re-read
succeed, its prior link is valid, and `cumulative_union` equals the prior union
plus the complete current supported venue universe. The union is append-only: a
flat symbol or one later removed from the universe remains in it. Failure to
resolve the universe, read any supported symbol, prove an unsupported symbol's
dual absence, persist/re-read the record, or preserve the union aborts
enable/restart/resume. This external record is the rollback inventory; open
positions, the current universe, and controller/process memory are not.

#### Non-persisted resume is an active-entry incident

The mounted SDK processes `RESUME_ENTRIES` by setting `_paused=False` before it
attempts to persist that state. Therefore `resumed (in-memory only; persistence
failed)` means entries are active in the running process; it does **not** leave
S8 safely paused. This procedure applies identically to rollout and rollback:

1. Treat the failed durable resume as an active-entry window. Immediately send
   `PAUSE_ENTRIES` and verify the running process's in-memory pause is effective.
   Do not rebuild or restart: until durable persistence is repaired, a restart
   can restore a different stale pause value.
2. If the immediate live pause cannot be confirmed, invoke the existing
   external emergency/upstream entry block or stop signal delivery under the
   site's incident procedure. This documentation does not invent or claim an
   automatic fallback. Keep exits and position management allowed.
3. Repair persistence without restarting. Send `PAUSE_ENTRIES` again and require
   its durable `persisted=true` (or equivalent committed-and-read-back)
   acknowledgement; process-local `_nui_client.is_paused` is enough to confirm
   immediate containment, but not enough to end the incident or authorize a
   restart.
4. Revalidate completed-6h regime freshness/status, overlap decisions, external
   manifest integrity, every required authoritative venue margin/leverage
   read-back, `regime_unconfirmed_symbols == []`, and
   `regime_last_error == null` before another resume attempt.
5. Atomically append and re-read a durable incident/recovery record containing
   the failed resume acknowledgement and timestamp, active-entry exposure
   interval, any external block used, live-pause confirmation, persistence
   repair, durable-pause acknowledgement, repeated safety evidence, operator or
   incident reference, and retry outcome.
6. Retry `RESUME_ENTRIES`. Completion requires `persisted=true`. If persistence
   fails again, entries are active again: repeat containment from step 1 and do
   not claim rollout or rollback complete.

For an authorized rollout:

1. Send S8 `PAUSE_ENTRIES` through the existing operator command path before any
   config change, rebuild, restart, or universe refresh. Require the durable
   acknowledgement defined above; abort on `paused (in-memory only; persistence
   failed)`. The guard blocks direct and queued entry paths; exit evaluation,
   exit order submission, and position management remain enabled.
2. Resolve and baseline the effective universe, atomically append the external
   manifest record, and verify it by re-read under the acceptance rules above.
   Coordinate every shared-account/same-symbol baseline and intended change with
   the other owners. Do not proceed on partial evidence.
3. Confirm the YAML opt-in and grace, exact `ISOLATED` environment value,
   mounted PostgreSQL/venue credentials, and `reg_v11_enabled: false`. Run a
   read-only tracker calculation and record current UTC time, expected completed
   open, source open, data status, state, and target without printing the DSN.
4. Review the open-`live_trades` overlap query above. Map exchange ticker aliases
   to Binance venue symbols before comparing with venue positions.
5. Rebuild/restart only under the separate rollout authorization. Immediately
   after restart, re-establish and read back the durable persisted pause; do not
   infer it from `_nui_client.is_paused`, heartbeat, or display status.
6. While paused, verify the startup snapshot and subsequent heartbeat. Evidence
   must be `healthy` for the expected completed BTC 6-hour open, or an explicitly
   accepted boundary `grace` retaining valid prior evidence. Require the intended
   A/B/C/D target and no repeated PostgreSQL, timeout, REST, or reconciliation
   errors.
7. Authoritatively read back `ISOLATED` and the expected leverage for every
   S8-owned venue symbol, including shared-account overlaps. Require
   `regime_unconfirmed_symbols == []` and `regime_last_error == null`. Atomically
   append the per-symbol verification outcomes to the external manifest and
   verify the committed record by re-read.
8. Only then send `RESUME_ENTRIES`. Rollout completion requires its
   `persisted=true` acknowledgement. A prerequisite failure before the command
   leaves entries paused with exits enabled; a non-persisted resume after the
   command activates entries and must follow the incident procedure above.

For an authorized disable/rollback:

1. Send `PAUSE_ENTRIES` before changing config and require the same durable
   acknowledgement. Abort on `paused (in-memory only; persistence failed)`;
   never restart based only on `_nui_client.is_paused`. Continue normal exits
   and position management.
2. Load and validate the external manifest chain and its cumulative union.
   Coordinate the approved post-disable settings for shared-account/same-symbol
   entries with every other owner. Abort if the manifest cannot be persisted,
   read back, linked, or shown complete.
3. Set `strategy.regime_leverage_enabled: false`, then use the separately
   authorized controlled rebuild/restart procedure. Immediately after restart,
   reconfirm the durable persisted pause before verification or normalization.
   Disabled mode stops S8 candle polling, futures-risk setup, reconciliation,
   metadata writes, and the leverage entry gate; it does not revert Binance
   account-symbol configuration.
4. Using separately authorized venue tooling, normalize **every venue symbol in
   the manifest's cumulative union** to its approved post-disable `ISOLATED`
   margin/leverage baseline and authoritatively read each one back. Do not use
   current open positions, current universe, controller memory, CROSS/CROSSED,
   cached state, or the now-disabled S8 metadata path as proof or scope.
5. Atomically append per-symbol requested value, authoritative result/error,
   timestamp, operator/change reference, and final union to the external
   manifest; verify the committed record by re-read. Any failure keeps entries
   paused and requires resolution.
6. Send `RESUME_ENTRIES` only after all union members, durable evidence, overlap
   coordination, and ordinary S8 health are confirmed. Rollback completion
   requires its `persisted=true` acknowledgement. A prerequisite failure before
   the command leaves entries paused with exits enabled; a non-persisted resume
   after the command activates entries and must follow the incident procedure
   above.

These steps define controls for separately authorized operations. Preparing or
verifying this documentation performed no signed venue action, config change,
rebuild, restart, deployment, or live pause/resume.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_open_position` completes the existing independent regime/leverage confirmation first. Only a confirmed entry then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before pending-entry registration and submit; a failed leverage confirmation creates neither intent nor pending entry. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow failures are diagnostic and do not change the existing `initial_equity / max_open_trades` submitted quantity. Exits/reductions remain unchanged. Exact fill/fee and complete isolated signed-leg funding evidence is emitted through the shared bridge without symbol/time guesses. The runner was not recreated and existing S8 remained unhealthy at the deployment checkpoint, so no active/soaked display or enforcement is claimed.
