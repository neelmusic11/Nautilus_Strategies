# SLBT Gate-3 Remediation — Unified Plan

> **Status:** active workstream • **Doc version:** unified rewrite 2026-05-15 • **Supersedes:** prior §1-§18 (audit-evolution log, preserved compressed in Appendix A) • **Repos:** `/home/neelesh/Nautilus_Strategies/` (strategies) + `/home/neelesh/NT-V3/` (platform)

This is the single source of truth for the SLBT (Strategy League Backtest) port workstream into NT-V3 production. Every architectural claim is cited to a file:line that was read directly at writing time. Every task points to the file to be modified and the verified reuse source. The audit history (15 cross-cutting findings, 11 plan corrections, 4 audit miscalls, 3 verification rounds) is compressed in Appendix A.

---

## Table of Contents

1. [Architecture](#1-architecture)
2. [Strategy Fleet — current state](#2-strategy-fleet--current-state)
3. [Reuse Inventory](#3-reuse-inventory)
4. [Design Contracts](#4-design-contracts)
5. [Per-Strategy Plans](#5-per-strategy-plans)
6. [Cross-Cutting Tasks](#6-cross-cutting-tasks)
7. [Sequencing + Dependencies](#7-sequencing--dependencies)
8. [Operating Standards](#8-operating-standards)
9. [Evidence Index](#9-evidence-index)
10. [Appendix A — Findings Ledger](#appendix-a--findings-ledger)
11. [Appendix B — Glossary](#appendix-b--glossary)

---

## 1. Architecture

### 1.1 The two-writer model (canonical)

NT-V3 is the operational shell around N NautilusTrader strategy processes. The trading engine is NT-core; NT-V3 is the dashboard + persistence + monitoring layer. Two persistence writers coexist permanently — Phase 7 bridge retirement was formally cancelled 2026-05-03.

| Writer | Process | Schema | Tables | Source |
|---|---|---|---|---|
| **NUIBridgeActor** (in-process per strategy) | strategy container | WS-2 | `live_trades`, `order_events`, `reconciliation_log`, `equity_snapshots`, `portfolio_stats` | `ARCHITECTURE.md:562-568` |
| **CDC translator** (out-of-process, single instance) | `nt-v3-cdc-translator` | WS-3 canonical | `"order"`, `"order_event"`, `"position"`, `"trade"`, `"account"`, `"account_event"`, `"instrument"`, `"currency"`, `"trader"`, `"strategy"` | `ARCHITECTURE.md:574-585` |

**Truth source invariant** (`ARCHITECTURE.md:552-555`):

> NT Cache (in-memory, inside each strategy process) is the truth source for position state, fill history, and order linkage. PostgreSQL is downstream projection — never authoritative for strategy ownership decisions.

### 1.2 Event delivery — per-container isolation verified

NT-core's `MessageBus.publish_c` (`/home/neelesh/NT-V3/nautilus_core/nautilus_trader/common/component.pyx:2759-2791`):

```cython
cdef void publish_c(self, str topic, msg, bint external_pub = True):
    # 1) Local in-memory subscribers — synchronous dispatch
    cdef Subscription[:] subs = self._patterns.get(topic)  # line 2765
    for i in range(len(subs)):
        sub.handler(msg)  # line 2777 — in-process call
    # 2) THEN, separately, external fanout to Redis (cdc-translator stream)
    if external_pub and self._database is not None:
        self._database.publish(topic, payload_bytes)  # line 2788
```

- **Local subscribers** (including `NUIBridgeActor` in the same TradingNode) are dispatched synchronously from the in-memory `_patterns` dict. They never traverse Redis.
- **Redis backend** (`RedisMessageBusDatabase`) is a downstream fanout to a per-trader stream `trader-<TRADER_ID>:nautilus_msgbus` that the CDC translator consumes via `XREADGROUP cdc-translator`.
- **Per-container isolation is intact**: SL-08's `NUIBridgeActor` only sees events published in SL-08's own TradingNode.

### 1.3 Data flow ASCII (current state, [3.1.16] production)

```
┌─────────────────────────────────────────────────────────────────────┐
│ Strategy container (one per strategy)                               │
│   NT TradingNode                                                    │
│     └─ Strategy class (e.g. RalliV1_NTStrategy)                     │
│         ├─ inherits OrderLifecycleMixin, PositionMetadataMixin,     │
│         │   SLGateMixin, DailyPnLKillMixin, Strategy                │
│         ├─ overrides on_order_filled / on_order_* / on_mark_price   │
│         │   → calls L2 fill_handlers (TBD)                          │
│         ├─ self._nui_client.register(actor=self)  (mandatory at     │
│         │   on_start; wires force_exit/reduce/resubmit defaults +   │
│         │   advertises capability flags + queries pre-session PnL)  │
│         └─ self._pg = PgTradeWriter(...) — supplementary PG writer  │
│   NUIBridgeActor                                                    │
│     ├─ subscribes events.order.* + events.position.* (LOCAL ONLY,   │
│     │   per §1.2)                                                   │
│     ├─ writes WS-2: live_trades, order_events, etc.                 │
│     └─ runs _reconcile_open_pg_against_canonical every cycle        │
│         (3.1.15+; reads WS-3 canonical, projects to WS-2)           │
│   NT MessageBus (in-memory) ─ Redis MsgBus backend                  │
│                                       │                             │
└───────────────────────────────────────│─────────────────────────────┘
                                        │ XADD msgpack
                                        ▼
                       trader-<TRADER_ID>:nautilus_msgbus (Redis stream)
                                        │ XREADGROUP cdc-translator
                                        ▼
┌─────────────────────────────────────────────────────────────────────┐
│ nt-v3-cdc-translator container (single instance, shared)            │
│   Writes WS-3 canonical: "order"/"order_event"/"position"/"trade"   │
│   Idempotent INSERT ... ON CONFLICT (DO NOTHING | UPDATE)           │
└─────────────────────────────────────────────────────────────────────┘
        │
        ▼
   PostgreSQL 16 (nt-v3-postgres)
   - WS-2 (bridge writes) — production dashboard reads
   - WS-3 (translator writes) — observability + forensic
   - Manager-owned: strategies, equity_snapshots, nui_*
   - Marketdata: candles, candles_5m, funding_rates (binance-data-updater)
        │
        ▼ PG NOTIFY 'nautilus_events' (single channel, 6 trigger sources)
   Dashboard (nt-v3-manager, FastAPI) + telegram-relay (PG LISTEN)
```

### 1.4 Operational services (already running in production)

| Service | Path | Cadence | Heartbeat contract |
|---|---|---|---|
| `binance-data-updater` | `NT-V3/ops/binance-data-updater/` | **1h candles HOURLY at HH:10**, 6h candles 4×/day, funding 1×/day at 01:00 UTC, 5m candles HH:15 | `/tmp/data_updater_health` |
| `health-monitor` | `NT-V3/ops/health-monitor/` | Docker API poll + auto-discovery by `nautilus.monitor=true` label + `/tmp/{strategy}_health` heartbeat file | varies per strategy |
| `telegram-relay` | `NT-V3/ops/telegram-relay/` | PG LISTEN on `nautilus_events` → Telegram API | none |
| `cdc-translator` | `NT-V3/services/cdc-translator/` | continuous Redis XREADGROUP | `/tmp/cdc-translator_health` |
| `backup-scheduler` | `NT-V3/` | pgBackRest + hot-tier-trim cron | none |

### 1.5 Operator command flow (live_trades.id vs nt_position_id contract)

Per `ARCHITECTURE.md:251-353`:

| Key | Type | Use | Owner |
|---|---|---|---|
| `live_trades.id` | `BIGSERIAL` int | UI command routing key (dashboard click → manager resolves) | PG auto-assigned |
| `nt_position_id` | text e.g. `S4-RALLI-BTC-1-LONG` | NT execution ownership key (`position_id=` on submit_order) | strategy-minted via `build_hedging_position_id` |

Operator close flow:
```
Dashboard click → POST /api/v1/strategies/{sid}/forceexit {tradeid: <live_trades.id>}
  → nui_commands queue (PG INSERT)
  → SDK command poller (in NautilusUIClient, 5s interval per cmd_poll_interval_s)
  → _handle_force_exit_command callback (strategy-registered)
     │ pre-logic: cancel_hard_floor_stop
  → client.close_position(trade_id=<live_trades.id>)
  → _submit_close_via_pg (central; binds position_id=live_trades.nt_position_id)
  → actor.submit_order(order, position_id=PositionId(<nt_position_id>))
```

The invariant (`ARCHITECTURE.md:300-303`):

> PG `live_trades.nt_position_id` must be the NT `position_id` on both operator entries and operator exits/reductions.

### 1.6 What's already solved (no per-strategy code needed)

- **Marketdata bootstrap** (`ARCHITECTURE.md:608-627`): `initial_historical_backfill.py` runs once at data-updater container's first startup, seeds ~38M rows across 1d/6h/funding/1h/5m. New strategy ports inherit fresh data.
- **Cross-writer recon** (`ARCHITECTURE.md:654-690`): the bridge's `_reconcile_open_pg_against_canonical` self-heals WS-2 from WS-3 canonical every projection cycle. Stale-after-crash `live_trades` rows converge to `status='reconciled_closed'` without manual intervention.
- **Durability** (`ARCHITECTURE.md:1067-1144`): pg_dump hourly/daily/weekly + WAL archive every 5 min (`archive_timeout=300`). Tier B (pgBackRest) is in flight on a separate branch.
- **Redis MsgBus** (`ARCHITECTURE.md:735-776`): AOF persistence, `appendfsync everysec`, `noeviction`, `autotrim_mins=60`. Strategy publishers buffer on Redis crash via NT-core's mpsc channel.

---

## 2. Strategy Fleet — current state

Nine strategies. SLBT ports are the in-scope migration targets; live strategies are G7 retrofit scope.

| # | Strategy | Slot | Class | Container | Mode | Status |
|---|---|---|---|---|---|---|
| 1 | S1 VisionDonchian V1C | S1 | `VisionDonchianV1C_NTStrategy` | `s1-vd` | **live** | G7-1/2/3 done; G7-4/5 pending |
| 2 | S1 VisionDonchian V1.2 | S1 | `VisionDonchianV1_2_NTStrategy` | `s1-vd-v12-bidir` | **live** | G7-1/2/3 done; G7-4/5 pending |
| 3 | S6 AdaptiveTrend V11 HO | S6 | `AdaptiveTrendV11_NTStrategy` | `at-v11-ho` | **live** | G7-1/2/3 done; G7-4/5 pending |
| 4 | S11 NS4DCA CTL | S11 | `Newstrategy4dcaCTL_NTStrategy` | `ns4dca-ctl` | **live** | G7-1/2/3 done; G7-4/5 pending |
| 5 | SL-08 RalliV1 | S4 | `RalliV1_NTStrategy` | `s4-ralli-v1` (planned) | port (Phase C2 complete) | **active retrofit** |
| 6 | SL-11 ElliotV5HO 30m | S5 | `ElliotV5HO_30m_NTStrategy` | `s5-elliot-v5ho-30m` (planned) | port (Phase C1 complete) | **active retrofit** |
| 7 | SL-05 MacheteV8b | S3 | `MacheteV8b_NT` | `s3-machete-v8b` (planned) | **C1 port complete** (`298b8cf`) | demo-ready |
| 8 | SL-06 ZvwapStrategy | S2 | `ZvwapStrategy_NT` | `s2-zvwap-strategy` (planned) | **C1 port complete** (`298b8cf`) | demo-ready |
| 9 | SL-16 VisionDonchianChand | S7 | `VisionDonchianV1_2_Chand_NTStrategy` | `s7-visiondonchand` (planned) | **C1 port complete** (`298b8cf`) | demo-ready |
| 10 | SL-04 ElliotV5HO 5m | S8 | `ElliotV5HO_NT` | `s8-elliotv5ho-5m` (planned) | **C1 port complete** (`298b8cf`) | demo-ready; look-ahead DISMISSED |

### 2.1 Integration matrix (current vs target)

| # | Strategy | MRO | SQLite warmup | PG warmup | PgTradeWriter | client.register() | force-exit cb | health file | Risk-state persist | OLM in MRO |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | S1 V1C | `[OLM, PositionMetadataMixin, Strategy]` ✅ | ✅ | ⚠ partial | ✅ | ✅ | ✅ (e4f0feb) | ✅ | ✅ | ✅ G7-1/2/3 (`90d48f5`) |
| 2 | S1 V1.2 | `[OLM, PositionMetadataMixin, Strategy]` ✅ | ✅ | ⚠ partial | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ G7-1/2/3 (`3241553`) |
| 3 | S6 ATV11 | `[OLM, PositionMetadataMixin, Strategy]` ✅ | ✅ | ⚠ partial | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ G7-1/2/3 (`4b02463`) |
| 4 | S11 NS4DCA | `[OLM, PositionMetadataMixin, Strategy]` ✅ | ✅ | ⚠ partial | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ G7-1/2/3 (`aa6cea8`) |
| 5 | SL-08 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ❌ | ❌ | ✅ line 64 | ❌ | ✅ (landed `7c2791c`) |
| 6 | SL-11 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ | ✅ (landed `7c2791c`) |
| 7 | SL-05 S3 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ✅ init_nui_and_pg | ✅ register_force_exit | ❌ on_bar touch pending | ❌ | ✅ C1 (`298b8cf`) |
| 8 | SL-06 S2 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ✅ init_nui_and_pg | ✅ register_force_exit | ❌ on_bar touch pending | ❌ | ✅ C1 (`298b8cf`) |
| 9 | SL-16 S7 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ✅ _init_nui | ✅ _handle_force_exit | ✅ heartbeat() | ❌ | ✅ C1 (`298b8cf`) |
| 10 | SL-04 S8 | full 4-mixin ✅ | ✅ `db_path` | ❌ | ❌ | ✅ init_nui_and_pg | ✅ register_force_exit | ❌ on_bar touch pending | ❌ | ✅ C1 (`298b8cf`) |

Legend: ✅ done · ❌ missing · ⚠ partial · `G7` deferred.

---

## 3. Reuse Inventory

Verified directly from source at writing time. Use these instead of building new modules.

### 3.1 SDK at `/home/neelesh/NT-V3/nui/sdk/` (bind-mounted to `/app/sdk` per `strategies.d/s4-ralli-v1.yml.example:22`)

#### `sdk.client.NautilusUIClient` (`client.py:52-1438`)

```python
@dataclass
class NautilusUIClient:
    strategy_id:     str
    display_name:    str
    version:         str = ""
    mode:            str = "live"
    venue:           Optional[str] = None
    db_path:         str = ""              # PG DSN; falls back to POSTGRES_DSN env / POSTGRES_DSN_FILE secret
    poll_interval_s: int = 1800            # heartbeat interval (staleness detection)
    cmd_poll_interval_s: int = 5           # command poll interval
    account_type:    str = ""              # spot | futures
    initial_equity:  Optional[float] = None
```

Key public methods (file:line at signature):

| Method | Line | Purpose |
|---|---|---|
| `register(actor=None)` | 404 | **Mandatory bootstrap at on_start**. Upserts `strategies` row, queries `_pre_session_realized_pnl` from `live_trades`, calls `set_actor_ref(actor)` if passed (wires `force_exit`/`reduce_position`/`resubmit_order` defaults + advertises capability flags). |
| `heartbeat(status="online")` | 579 | Updates `strategies.last_heartbeat`. |
| `report_data_seen(ts=None)` | 590 | Updates `strategies.last_data_ts`. |
| `poll(equity, open_pnl, open_positions, drawdown_pct, extra="")` | 600 | Composite: heartbeat + report_data_seen + report_equity. Call every heartbeat cycle. |
| `report_open_trade(symbol, direction, entry_price, ..., nt_position_id=None, entry_tag=None, reason=None, opening_order_id=None) -> int` | 734 | Inserts `live_trades` open row via `PgTradeWriter.log_trade_open`. Returns PG row id. |
| `report_equity(equity, open_pnl, ...)` | 950 | Updates `equity_snapshots` row with compounding (`reported = equity + _pre_session_realized_pnl`). |
| `set_metadata(key, value)` | 998 | Writes `metadata` table k/v. |
| `set_command_callback(command, callback)` | 1314 | Register handler. Standard cmds (pause/resume/stop) handled automatically; use for force_exit/reload_config/etc. |
| `set_actor_ref(actor)` | 1328 | Wires defaults (`_default_force_exit`, `_default_resubmit_order`, `_default_reduce_position`) via `setdefault` (custom callbacks registered first WIN). Advertises capability flags. |
| `close_position(trade_id, fraction=None, order_type='market', limit_price=None)` | 1394 | Submits close, binding `position_id=live_trades.nt_position_id`. |
| `reduce_position(trade_id, fraction)` | 1438 | Wrapper for partial close. |

**DSN resolution priority** (`client.py:105-127`):

1. `db_path` field if it starts with `postgresql://` or `postgres://`
2. `POSTGRES_DSN` env var
3. `POSTGRES_DSN_FILE` secret file path
4. Raise `RuntimeError`

#### `sdk.pg_trade_writer.PgTradeWriter` (`pg_trade_writer.py:91-700+`)

```python
class PgTradeWriter:
    def __init__(self, strategy_id: str, venue: str) -> None       # line 91
    def connect(self) -> None                                       # line 98
    def log_trade_open(self, symbol, direction, entry_price, qty,  # line 133 — 21 args, qty REQUIRED
                       entry_time_ns, strategy_version, month_key,
                       theta, alpha, l_val, is_sharpe, weight,
                       dry_run, stop_at_entry=None,
                       nt_position_id=None, entry_tag=None,
                       stake_amount=None, reason=None,
                       fee_pct=None, venue_order_id=None,
                       trade_id=None, opening_order_id=None) -> Optional[int]
    def log_trade_close(self, ...) -> Optional[int]                 # line 251
    def update_open_upnl(self, ...) -> None                         # line 334
    def ensure_open_row_completeness(self, ...) -> None             # line 422
    def log_order_event(self, ...) -> None                          # line 567
    def log_regime(self, ...) -> None                               # line 639
```

`log_trade_open` raises `ValueError` if `qty is None or qty <= 0` — boundary contract from BUG-CONFIG-VIS-001 (2026-04-16 refactor).

#### `sdk.pg_marketdata` (`pg_marketdata.py:1-580`)

Module docstring: "Replaces SQLite reads in S6, S1, and S11 strategies."

13 functions verified at file:line:

| Function | Line | Use |
|---|---|---|
| `_connect(dsn)` | 33 | psycopg2 connection helper |
| `_ts_to_ns(ts)` | 44 | timestamp → unix nanoseconds |
| `load_candles_warmup(dsn, symbol, timeframe, num_bars)` | 58 | **Generic warmup loader for any strategy** |
| `load_candles_for_calibration(...)` | 112 | Calibration window query |
| `load_funding_rates(...)` | 158 | Generic funding rates |
| `load_market_caps(...)` | 192 | Market cap snapshots |
| `load_candles_s1(...)` | 230 | S1-specific |
| `load_candles_s1_per_symbol(...)` | 275 | S1 per-symbol |
| `load_first_bar_per_symbol_s1(...)` | 335 | S1 first-bar |
| `load_funding_rates_s1(...)` | 375 | S1 funding |
| `load_candles_s11_btc_1h(...)` | 416 | S11 BTC 1h |
| `load_candles_s11_1h_pair(...)` | 451 | S11 per-pair 1h |
| `load_candles_s11_5m_pair(...)` | 497 | S11 per-pair 5m |
| `has_5m_candles(dsn) -> bool` | 542 | Capability probe |

**Note**: the `_s11_*` functions were named for LIVE S11 NS4DCA. SL-11 (ElliotV5HO_30m) needs the same shape (BTC 1h + per-pair 5m + per-pair 1h). Signatures should align but **must be verified before reuse** (audit pending — see §6).

#### Other SDK modules

| Module | Use | Status |
|---|---|---|
| `sdk.pg_healer` | Self-healing reconciliation | reuse when needed |
| `sdk.pg_dual_write` | Transition-period dual-write | not needed for SLBT |
| `sdk.venue_binance.fetch_position_details` | Direct Binance HTTP fallback | reuse for venue truth |
| `sdk.liveness` | Heartbeat file primitives | reuse for PG-9 |
| `sdk.order_sizing` | Position sizing helper | reuse where applicable |
| `sdk.db` | DB connection wrapper | internal |

### 3.2 strategies/shared/ modules

| Module | Use | Status (verified file exists) |
|---|---|---|
| `order_lifecycle_mixin.py` | 16-event super()-chain logger | landed in MRO for SL-08+SL-11 (`7c2791c`) |
| `position_metadata_mixin.py` | attach/detach metadata keyed by NT PositionId | in use across fleet |
| `sl_gate_mixin.py` | SL gate-stack helpers | in use SL-08+SL-11 |
| `daily_pnl_kill_mixin.py` | daily-kill arithmetic | in use SL-08+SL-11 |
| `position_id.py:35` | `build_hedging_position_id(prefix, symbol, sequence, side)` | mandatory for HEDGING (Binance adapter contract) |
| `hard_floor_stop.py` | `submit_hard_floor_stop` / `cancel_hard_floor_stop` | in use |
| `trade_logging.py` | `record_open(pg, ...)` wrapper around `PgTradeWriter.log_trade_open` | in use S6/S11 |
| `cold_start_preload.py` | SQLite-backed warmup (`preload_indicators_from_sqlite`) | **to be replaced by PG variant** |
| `indicator_health.py` | warmup verification | in use |
| `nui_bridge_actor.py` | the bridge Actor — auto-registered via run.py | 5497 LoC, in use |
| `custom_indicators.py` | EWO + other custom | in use |
| `aggregation.py` (per-strategy `core/aggregation.py`) | Agg5to30 etc. | persisted via `on_save`/`on_load` (`6526ca0`) |
| `MIXIN_ORDER.md` (new, landed `7c2791c`) | canonical MRO | enforced by `tests/test_mixin_mro.py` |
| `signing.py` | Binance HTTP signing (legacy) | being retired (3.1.17 epic) |

### 3.3 NT-core primitives (verified at `/home/neelesh/NT-V3/nautilus_core/`)

| Primitive | File:line | Notes |
|---|---|---|
| `Position.realized_pnl` | `model/position.pyx:889-957` | Reliable on FLAT close; commission only deducted when `commission.ccy == settlement.ccy` |
| `Position.avg_px_open` | `model/position.pyx:95-96, 568-569` | Set on first fill; weighted-avg on subsequent fills |
| `Position.opening_order_id` / `closing_order_id` | `model/position.pyx:81-82, 561, 623` | Populated for first-open / last-close |
| `OrderFilled` event | `model/events/order.pyx:4515-4625` | 21 fields; `position_id` always set by engine before strategy receives event (`execution/engine.pyx:1427-1463`) |
| `cache.position(position_id)` | `cache/cache.pyx` | Canonical lookup; reliable post-first-fill |
| `cache.positions(strategy_id=...)` | `cache/cache.pyx:5327` | All positions (open + closed) — closed retained until `purge_closed_positions()` called |
| `cache.positions_open(strategy_id=...)` | `cache/cache.pyx:5362` | Open only — strategy_id filter works |
| `cache.positions_closed(strategy_id=...)` | `cache/cache.pyx:5397` | Closed only |
| `Portfolio.realized_pnl(...)` / `realized_pnls(...)` | `portfolio/portfolio.pyx:866, 1110` | **NO strategy_id filter** — unsafe for per-strategy daily-kill on shared account |
| Strategy event hooks (`on_order_filled`, `on_order_rejected`, etc.) | `trading/strategy.pyx:723, 563, 595, 611, 499, 755, 771, 787` | All `cpdef void` no-ops; override-safe |
| `on_event(self, Event)` | `common/actor.pyx:638` | Legacy generic dispatcher; receives ALL events. S11 NS4DCA uses this pattern. |
| `on_mark_price` | `common/actor.pyx:490` | On Actor base, not Strategy; Strategy inherits |
| `MessageBus.publish_c` | `common/component.pyx:2759-2791` | Local in-memory dispatch FIRST, then Redis fanout SECOND. Per-container isolation. |
| MessageBus topics | `execution/engine.pyx:859-886` | Already strategy-scoped: `events.order.{strategy_id}`, `events.position.{strategy_id}` |

### 3.4 PG schema at `/home/neelesh/NT-V3/postgres/init/`

35 init scripts. Key tables for strategies:

| Table | File | Writer | SLBT uses |
|---|---|---|---|
| `candles` (1h/6h/1d) | `10_marketdata_schema.sql:13-46` | `binance-data-updater` | warmup |
| `candles_5m` | `10_marketdata_schema.sql` | `binance-data-updater` | warmup |
| `funding_rates` | `18_funding_adjustments.sql:7-58` + `24_funding_rates_sym_ts_index.sql` | `binance-data-updater` | funding cost |
| `live_trades` | `11_trading_ops_schema.sql:10-44` + `13_nui_consolidation.sql` + `19_precision_and_position_fields.sql` + `26_entry_exit_ts_ns.sql` + `33_canonical_trade_idempotency.sql` | bridge actor (WS-2) + strategy via PgTradeWriter (supplementary) | trade ledger |
| `order_events` | `17_order_events.sql:8-33` + `30_order_events_dismissal.sql` | bridge actor | full order lifecycle |
| `reconciliation_log` | `22_reconciliation_log.sql:10-25` | bridge actor | recon audit |
| `equity_snapshots` | `27_manager_tables.sql` | bridge actor + NautilusUIClient.poll | equity time-series |
| `strategies` | `27_manager_tables.sql:19-153` | NautilusUIClient.register/heartbeat | registry |
| `metadata` | `27_manager_tables.sql` | NautilusUIClient.set_metadata | capability flags |
| `nui_commands` | `27_manager_tables.sql` | NUI Manager (operator clicks) | strategy LISTENs |
| Canonical NT schema `"order"`, `"position"`, `"trade"`, etc. | various | CDC translator | not read by strategies |

### 3.5 PG NOTIFY channel

Single channel: **`nautilus_events`** (`ARCHITECTURE.md:80-84`, verified across `14_event_system.sql`, `21_sprint7_schema.sql`, `22_reconciliation_log.sql`, `29_nui_audit_log_notify.sql`).

| Trigger source | File:line | Event type emitted |
|---|---|---|
| `live_trades` INSERT | `15_event_triggers.sql:69-72` | `TRADE_ENTRY` |
| `live_trades` UPDATE open→closed | `15_event_triggers.sql:124-127` | `TRADE_EXIT` |
| `risk_state` halted=TRUE | `15_event_triggers.sql:173-176` | `CIRCUIT_BREAKER` |
| `risk_state` halted=FALSE | `15_event_triggers.sql:219-222` | `CIRCUIT_BREAKER_RECOVERED` |
| `strategy_events` INSERT | `14_event_system.sql:71-73` | full envelope |
| `nui_audit_log` `cmd_executed:*` | `29_nui_audit_log_notify.sql:47-50` | `OPERATOR_COMMAND` |
| `reconciliation_log` INSERT | `22_reconciliation_log.sql:52-55` | `RECONCILIATION_LOG` |

---

## 4. Design Contracts

Ten contracts. Each is the locked design for the work. Cross-reference §5 for which strategies implement each.

### 4.1 Mixin MRO (canonical)

Source of truth: `strategies/shared/MIXIN_ORDER.md` (landed `7c2791c`). Enforced by `strategies/shared/tests/test_mixin_mro.py`.

```python
class XxxStrategy(
    OrderLifecycleMixin,    # 1. event-hook super()-chain (front-mandatory)
    PositionMetadataMixin,  # 2. attach/detach metadata keyed by PositionId
    SLGateMixin,            # 3. SL gate-stack helpers (port-only)
    DailyPnLKillMixin,      # 4. daily-kill arithmetic (port-only)
    Strategy,               # 5. NT-core base — always last
):
```

Live strategies retrofit (G7) adds `OrderLifecycleMixin` at the front. SL-08 and SL-11 already have the full stack.

### 4.2 3-layer fill-handler architecture

| Layer | File | LoC | Status |
|---|---|---|---|
| **L1** per-port | inline `on_order_filled`, `on_order_rejected`, `on_order_canceled`, `on_order_expired`, `on_mark_price` in each strategy | ~30 each | TBD per strategy |
| **L2 shared** | `strategies/shared/fill_handlers.py` (`handle_entry_fill`, `handle_exit_fill`, `handle_rejection`, `handle_cancel_or_expire`) | ~120 | TBD (TDD pending) |
| **L2 shared** | `strategies/shared/daily_kill.py` (`get_strategy_realized_pnl_today`) | ~30 | TBD |
| **L2 shared** | `strategies/shared/boot_checks.py` (`assert_bnb_burn_disabled`, `assert_commission_currency`) | ~50 | TBD |
| **L3 shared** | `strategies/shared/nui_pg_wiring.py` (`init_nui_and_pg(strategy)`, `register_force_exit_callback(strategy, on_cancel_floor_fn)`) | ~80 | TBD |
| **L3 per-port** | compose YAML `actors[]` registration for NUIBridgeActor + `pg_marketdata_dsn` secret | ~10 each | TBD per strategy |

Reuse contract: L2 `handle_entry_fill` delegates to `client.report_open_trade(...)` and `submit_hard_floor_stop(...)`. L2 `handle_exit_fill` delegates to `cancel_hard_floor_stop(...)`, `client.close_position(...)` for operator-initiated closes (or strategy-side exit dispatch for signal-driven), then `PgTradeWriter.log_trade_close(...)`.

### 4.3 Hybrid PnL resolution (close fills)

Source: §15.2 of the audit history (preserved in Appendix A.4). `fill_handlers._resolve_close_pnl`:

```python
position = strategy.cache.position(event.position_id)  # NT-core lookup
post_fill_qty = float(position.quantity.as_double()) if position else 0.0

if post_fill_qty > 0:
    # PARTIAL exit: NT-core's realized_pnl stays 0 until FLAT.
    # Use arithmetic shadow formula.
    direction_sign = 1.0 if meta.direction == "long" else -1.0
    pnl_usdt = (event.last_px - meta.entry_price) * event.last_qty * direction_sign
    source = "arithmetic_partial"
else:
    # FULL exit: leg is FLAT, NT-core realized_pnl is correct.
    # Hybrid: primary NT-core, shadow arithmetic, warn on >0.5% divergence.
    nt_pnl = float(position.realized_pnl.as_double()) if position and position.realized_pnl else None
    shadow_pnl = ((event.last_px - meta.entry_price) * event.last_qty *
                  (1.0 if meta.direction == "long" else -1.0)) if meta and meta.entry_price else None
    if nt_pnl is not None and shadow_pnl is not None:
        rel_div = abs(nt_pnl - shadow_pnl) / max(abs(nt_pnl), abs(shadow_pnl), 1e-9)
        if rel_div > 0.005:
            strategy.log.warning(f"PnL divergence > 0.5%: nt={nt_pnl:.4f} shadow={shadow_pnl:.4f}")
    pnl_usdt = nt_pnl if nt_pnl is not None else (shadow_pnl or 0.0)
    source = "nt_core" if nt_pnl is not None else "arithmetic_fallback"
return pnl_usdt, source
```

The `source` tag flows into `log_trade_close(reason=source)` for audit trail.

### 4.4 Daily-kill durability — PG primary + cache fallback

`strategies/shared/daily_kill.py`:

```python
def get_strategy_realized_pnl_today(strategy, pg) -> float:
    """PG live_trades PRIMARY; NT-core cache FALLBACK on PG outage."""
    # Primary: PG (durable across restarts)
    if pg and pg.connected:
        try:
            today_start = _utc_today_start_ns()
            return _pg_sum_today(pg, strategy.id, today_start)
        except Exception as exc:
            strategy.log.warning(f"daily_kill PG primary failed: {exc}; falling back to cache")
    # Fallback: cache (loses pre-restart closed PnL if cache rebuild misses them)
    return sum(
        p.realized_pnl.as_double()
        for p in strategy.cache.positions_closed(strategy_id=strategy.id)
        if p.ts_closed and _is_today(p.ts_closed, strategy.clock)
    )
```

Bridge `_reconcile_open_pg_against_canonical` (`ARCHITECTURE.md:654-690`) already self-heals stale `live_trades` rows from WS-3 canonical — so PG primary is even more robust than first thought.

### 4.5 SDK bootstrap (mandatory at on_start)

```python
def on_start(self) -> None:
    super().on_start()
    self._init_order_lifecycle()       # OrderLifecycleMixin
    self._init_metadata_mixin()        # PositionMetadataMixin
    self._sl_gates_init()              # SLGateMixin
    self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)  # DailyPnLKillMixin

    # SDK bootstrap (MANDATORY per ARCHITECTURE.md SDK contract)
    self._pg = PgTradeWriter(strategy_id=self.cfg.nui_strategy_id, venue="BINANCE")
    self._pg.connect()

    self._nui_client = NautilusUIClient(
        strategy_id=self.cfg.nui_strategy_id,
        display_name=self.cfg.nui_display_name,
        version=self.cfg.nui_version,
        mode=("dry" if self.cfg.dry_run else "live"),
        venue="BINANCE",
        initial_equity=self.cfg.initial_equity,
        account_type="futures",  # SLBT ports are HEDGING futures
    )
    # Register CUSTOM force-exit callback BEFORE register() so it wins over default
    self._nui_client.set_command_callback("force_exit", self._handle_force_exit_command)
    self._nui_client.register(actor=self)   # advertises caps + wires defaults + queries pre-session PnL

    # Periodic heartbeat via clock timer
    self.clock.set_timer(
        name="nui_heartbeat",
        interval=timedelta(seconds=self.cfg.heartbeat_interval_secs or 180),
        callback=self._nui_heartbeat,
    )
```

The `_handle_force_exit_command` callback contract:

```python
def _handle_force_exit_command(self, payload: dict) -> None:
    """Operator clicked Force Exit in dashboard. Cancel hard-floor THEN delegate to SDK."""
    trade_id_or_all = payload.get("tradeid", payload.get("trade_row_id"))
    sym = payload.get("symbol")
    if sym:
        cancel_hard_floor_stop(strategy=self, position_key=sym)
    if trade_id_or_all == "all":
        self._nui_client.close_all_positions(order_type="market")
    else:
        self._nui_client.close_position(trade_id=int(trade_id_or_all), order_type="market")
```

**Helper available in L3** (per user decision Q1):

```python
# strategies/shared/nui_pg_wiring.py
def register_force_exit_callback(
    strategy,
    *,
    on_cancel_floor: Callable[[Strategy, str], None] | None = None,
    on_pre_close: Callable[[Strategy, dict], None] | None = None,
) -> None:
    """Register a standard force-exit handler that cancels hard-floor before delegating."""
    ...
```

### 4.6 PG warmup migration (SQLite → sdk.pg_marketdata)

Replace `cold_start_preload.preload_indicators_from_sqlite(db_path, ...)` with a thin wrapper:

```python
# strategies/shared/pg_cold_start_preload.py (NEW)
from sdk.pg_marketdata import load_candles_warmup

def preload_indicators_from_pg(
    dsn: str,
    bar_specs: dict[tuple[str, str], int],
    bar_callback: Callable[[str, str, dict], None],
    *,
    end_ts_ns: int | None = None,
    timeout_sec: float = 600,
) -> dict[tuple[str, str], int]:
    """PG-backed drop-in replacement for cold_start_preload.preload_indicators_from_sqlite."""
    # Loop bar_specs, call load_candles_warmup per (sym, tf), feed bar_callback in ts order
```

Strategies pass `cfg.pg_dsn` (read from `POSTGRES_DSN_FILE` secret or env). Old `db_path: str` SQLite field stays as deprecated for one release cycle.

### 4.7 Commission-currency boot check

Source: §15.3. Defense in depth (preflight + first-fill):

```python
# strategies/shared/boot_checks.py (NEW)

def assert_bnb_burn_disabled(api_client) -> None:
    """Preflight: GET /sapi/v1/bnbBurn/status. Raise BootCheckError if BNB burn enrolled."""
    ...

def check_commission_currency_on_first_fill(strategy, event) -> None:
    """One-shot: on first OrderFilled, assert event.commission.currency == settlement_currency."""
    if getattr(strategy, "_commission_ccy_checked", False):
        return
    if event.commission.currency != strategy.cfg.settlement_currency:
        strategy.log.error(
            f"COMMISSION CURRENCY MISMATCH: commission={event.commission.currency} "
            f"settlement={strategy.cfg.settlement_currency} — realized_pnl will silently exclude commission. "
            f"Check BNB fee discount enrollment on Binance account."
        )
    strategy._commission_ccy_checked = True
```

Preflight allows operator override via `cfg.allow_bnb_discount: bool = False`.

### 4.8 Persistence (on_save / on_load)

Landed `6526ca0` for SL-11. Pattern for any port with stateful aggregators:

```python
def on_save(self) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    state.update(self._save_metadata_state())  # PositionMetadataMixin
    state.update(_save_aggregators_state(self._states))  # per-strategy helper
    return state

def on_load(self, state: dict[str, bytes]) -> None:
    self._load_metadata_state(state)
    _load_aggregators_state(state, self._states)
```

`_save_aggregators_state` and `_load_aggregators_state` are per-strategy module-level helpers. Test fixture pattern in `tests/test_persistence.py`.

### 4.9 Hard-floor at fill-price (gated on backtest replay)

Currently SL-08 and SL-11 submit hard-floor at bar-close. The L2 design changes this to fill-price (matches S6 ATV11 pattern). **Backtest-before-swap rule applies** (HI-8): a 30-day replay comparing both timings must show ≤5% trade-count drift and ≤0.2 Sharpe drift before the swap lands.

### 4.10 Operator command routing — dual-key contract

`live_trades.id` is UI routing key; `nt_position_id` is execution ownership key. L1 + L2 must:

- Mint `nt_position_id` via `build_hedging_position_id(prefix, symbol, sequence, side)` (`strategies/shared/position_id.py:35`)
- Write `nt_position_id` to `live_trades` on entry (via `PgTradeWriter.log_trade_open` or `record_open`)
- On exit, submit with `position_id=PositionId(<nt_position_id>)` so the LONG leg closes the LONG leg, not opens a phantom SHORT

The SDK's `_submit_close_via_pg` already enforces this — strategies that use `client.close_position(...)` get it for free.

---

## 5. Per-Strategy Plans

Each plan: prose context + nested checklist. Priority tags: **P0** = gate-3 blocker; **P1** = pre-live; **P2** = post-go-live polish; **G7** = retrofit (separate workstream).

### 5.1 SL-08 RalliV1 (`strategies/S4/S4_RalliV1_Binance/`)

**Context**: Phase C2 port complete; Gate-3 wire-ups inherited from G3 pattern. Class `RalliV1_NTStrategy` at `RalliV1_NT.py:100`. Currently has SQLite warmup via `cfg.db_path` (`core/config.py:18`), no PG integration, no NUI heartbeat, no force-exit callback. OLM is wired (`7c2791c`). Health file is wired (`RalliV1_NT.py:64`).

#### Checklist

- [x] **P0 PG-1** Add to `core/config.py`: `pg_dsn: str = ""`, `pg_marketdata_dsn: str = ""`, `nui_strategy_id: str = "s4_ralli_v1_binance_nt"`, `nui_display_name: str = "S4 RalliV1"`, `nui_version: str = "1.0.0"`, `heartbeat_interval_secs: int = 180`. Deprecate `db_path` for one release. _(commit `41e5fb7`)_
- [x] **P0 PG-2** Build `strategies/shared/pg_cold_start_preload.py` (thin wrapper around `sdk.pg_marketdata.load_candles_warmup`). Update `RalliV1_NT.py` cold-start path (currently around `on_start` at line 155) to use the PG wrapper. Verify `load_candles_warmup` signature handles SL-08's (BTC 1h + per-pair 5m) bar specs. _(commit `3e1f1df`)_
- [x] **P0 PG-3** Build L2 modules (`fill_handlers.py`, `daily_kill.py`, `boot_checks.py`) — TDD with `strategies/shared/tests/_fixtures.py:make_order_filled` factory. _(Phase 1 shared modules)_
- [x] **P0 PG-4** Build L3 module (`nui_pg_wiring.py`) with `init_nui_and_pg(strategy)` + `register_force_exit_callback(strategy, on_cancel_floor)` helpers. _(Phase 1 shared modules)_
- [x] **P0 PG-5** Wire L1 in `RalliV1_NTStrategy`:
   - Override `on_order_filled`, `on_order_rejected`, `on_order_canceled`, `on_order_expired`, `on_mark_price`
   - Each delegates to L2 helpers
   - All call `super().on_order_*` to chain OLM logging
   _(commit `a5764f7`)_
- [x] **P0 PG-6** Wire SDK bootstrap in `on_start`: per §4.5 — `PgTradeWriter`, `NautilusUIClient`, custom `_handle_force_exit_command` registered BEFORE `register(actor=self)`, periodic heartbeat timer. _(commit `60e9e2a`)_
- [x] **P0 PG-7** Implement `_handle_force_exit_command(self, payload)` — cancels hard-floor for symbol then delegates to `client.close_position(trade_id=int(payload["tradeid"]))`. Use L3 helper. _(commit `a5764f7`)_
- [x] **P0 PG-8** Replace `_realized_pnl_tally` field with `daily_kill.get_strategy_realized_pnl_today(self, self._pg)` at every daily-kill check site. _(commit `df046e9`)_
- [x] **P0 PG-9** Compose overlay edits (cross-repo to `NT-V3/strategies.d/s4-ralli-v1.yml.example`):
   - Add `pg_marketdata_dsn` secret to `secrets:` block
   - Confirm `NAUTILUS_UI_STRATEGY_ID` env matches `cfg.nui_strategy_id`
   - Confirm `labels.nautilus.strategy_id` matches
   - Confirm `labels.nautilus.monitor: "true"` present
   - Add `NUIBridgeActor` registration in `TradingNodeConfig.actors[]` via `run.py` (verify auto-registration via `nui_bridge_strategy_id` config field)
   _(NT-V3 commit `7daf3d1`)_
- [x] **P1 PG-10** `risk_state_persistence_enabled: bool = False` config field; wire to `strategies/shared/risk_state.py`. _(load_peak gates daily-kill baseline on restart)_
- [x] **P1 PG-11** Funding cost via `sdk.pg_marketdata.load_funding_rates` IF SL-08 references funding in PnL — **N/A**: RalliV1_NT.py has zero funding references; no wiring needed.
- [x] **P1 PG-12** Verify health file (`/tmp/ralliv1_5m_health`) is written every `on_bar` — **CONFIRMED**: `_heartbeat()` is first call in `on_bar()` (RalliV1_NT.py:378).
- [x] **P2 PG-13** PG position reconciliation fallback (`_fetch_pg_open_trade_rows` from S6 ATV11 lines 4079-4130 pattern) — uses bridge's reconciliation as primary so this is true belt-and-braces.
- [x] **P0 STRATEGY.md update**: append a Gate-3 checklist subsection that references `OPS_GATE_CHECKLIST.md` (see §6.5). _(commit `498856d`)_
- [ ] **P0 HI-8** Backtest replay: 30-day SL-08 W3 (2022H2) window comparing hard-floor at bar-close vs fill-price. Acceptance: ≤5% trade-count drift, ≤0.2 Sharpe drift. External workstream; blocks the hard-floor timing swap in L2.
- [ ] **P0 OPS gate** All 10 items in `OPS_GATE_CHECKLIST.md` pass (§6.5).

### 5.2 SL-11 ElliotV5HO_30m (`strategies/S5/S5_ElliotV5HO_30m_Binance/`)

**Context**: Phase C1 port complete. Class `ElliotV5HO_30m_NTStrategy` at `ElliotV5HO_30m_NT.py:115`. OLM wired (`7c2791c`). Aggregator persistence wired (`6526ca0`). Same gap as SL-08 on PG / NUI integration.

#### Checklist

Same as SL-08 §5.1 (PG-1..PG-9 all done via Phase 3a commits), with these adjustments:

- [x] **P0 PG-1** Config fields added. _(commit `23a45eb`)_
- [x] **P0 PG-2** Use `sdk.pg_marketdata.load_candles_s11_btc_1h` + `load_candles_s11_1h_pair` + `load_candles_s11_5m_pair` (named for live S11 NS4DCA but signature should match SL-11's needs — **verify signatures match before reuse**; if mismatch, add `load_candles_sl11_*` variants or generalize via `load_candles_warmup`). _(commit `6ae23ba`; signatures verified)_
- [x] **P0 PG-3/4** Shared L2/L3 modules. _(Phase 1)_
- [x] **P0 PG-5/7** L1 event hooks + force_exit. _(commit `14da0a5`)_
- [x] **P0 PG-6** SDK bootstrap at on_start. _(commit `b6d813d`)_
- [x] **P0 PG-8** Daily-kill PG-primary. _(commit `3e32657`)_
- [x] **P0 PG-9** Compose overlay path: `NT-V3/strategies.d/s5-elliot-v5ho-30m.yml.example`. Healthcheck TTL adjusted to 3600s (30m bars × 2). _(NT-V3 commit `bddd25a`)_
- [x] **P0 STRATEGY.md** Gate-3 checklist subsection added. _(commit `01edec3`)_
- [ ] **P0 HI-8** Backtest replay window: SL-11 W9 (2024H2) per the SLBT plan.
- [ ] **P0 OPS gate** All 10 items in `OPS_GATE_CHECKLIST.md` pass (§6.5).

### 5.3 SL-05 MacheteV8b (S3 port — C1 complete `298b8cf`)

When porting:

- [x] MRO uses canonical from `MIXIN_ORDER.md` (full 4-mixin, baked in at C1)
- [x] STRATEGY.md references `OPS_GATE_CHECKLIST.md`
- [x] Backtest-before-swap discipline: any logic change from SLBT source verified ≥95% within tolerance before swap
- [ ] Bake in PG-1..PG-13 from day one (no SQLite warmup path) — PG warmup deferred; SQLite `db_path` present; PG primary cold-start is Phase C2
- [ ] Health file touch in `on_bar` (currently no `/tmp/machete_15m_health` write — add before container launch)

### 5.4 SL-06 ZvwapStrategy (S2 port — C1 complete `298b8cf`)

**Backtest status**: Re-sweep complete — 208 runs, 22 configs. CFG-0 mean SR=0.647 across 10 windows. Grade C overall.

**Why missing from original doc (2026-05-15)**: Re-sweep was pending when this doc was written. CFG-16 G-VWAP hypothesis from SL-08 does NOT transfer: disaster windows for SL-06 are W2/W8/W9, not W3 (gate audit Item 4 formally deferred in `research_NTC/strategy_league/docs/GATE_AUDIT_FIXES.md`). Must re-pitch G-VWAP on a W2/W8/W9 hypothesis before this strategy gets a production config. Pending operator GO on re-sweep design.

When porting:

- [x] MRO uses canonical from `MIXIN_ORDER.md` (full 4-mixin, baked in at C1)
- [x] STRATEGY.md references `OPS_GATE_CHECKLIST.md`
- [x] Backtest-before-swap discipline: any logic change from SLBT source verified ≥95% within tolerance before swap
- [ ] Bake in PG-1..PG-13 from day one — PG warmup deferred; SQLite `db_path` present; PG primary cold-start is Phase C2
- [ ] Health file touch in `on_bar` (currently no `/tmp/zvwap_5m_health` write — add before container launch)
- [ ] G-VWAP gate hypothesis must be re-pitched for W2/W8/W9 disaster profile before accepting any best-config selection

### 5.5 S7 VisionDonchianChand (SL-16 port — C1 complete `298b8cf`)

**Strategy assigned (2026-05-17)**: SL-16 VisionDonchianV12BidirChand Chandelier variant. Source: `research_NTC/strategy_league/strategies/VisionDonchianV12BidirChand_SLBT.py`. Class `VisionDonchianV1_2_Chand_NTStrategy`. Naming collision with old "SL-16" label in §5.5 was resolved by this assignment.

When porting:

- [x] MRO uses canonical from `MIXIN_ORDER.md` (full 4-mixin, baked in at C1)
- [x] STRATEGY.md references `OPS_GATE_CHECKLIST.md`
- [x] Backtest-before-swap discipline: any logic change from SLBT source verified ≥95% within tolerance before swap
- [ ] Bake in PG-1..PG-13 from day one — PG warmup deferred; SQLite `db_path` present; PG primary cold-start is Phase C2
- [ ] S7 has its own `_init_nui` / `_init_pg` (more complete than shared `init_nui_and_pg`). Verify no double-init when full PG wiring is added in Phase C2

### 5.10 SL-04 ElliotV5HO 5m (research pool — look-ahead audit required)

**Why missing from original doc (2026-05-15)**: Re-sweep was still in progress as of 2026-05-10. The doc was written before results were available.

**Backtest status**: Re-sweep complete — 160 runs, 16 configs (CFG-0..CFG-11 + ISO variants). CFG-0 mean SR=2.102 across 10 windows.

**Window profile (CFG-0)**:

| Window | Sharpe | MDD | Trades |
| --- | --- | --- | --- |
| W1 | 4.65 | −0.30 | 252 |
| W2 | 3.02 | −0.58 | 119 |
| W3 | 2.29 | −0.08 | 25 |
| W4 | **−5.65** | −0.90 | 63 |
| W5 | −0.19 | −0.23 | 31 |
| W6 | 1.90 | −0.46 | 203 |
| W7 | 2.03 | −0.47 | 174 |
| W8 | 2.80 | −1.07 | 167 |
| W9 | 3.25 | −1.04 | 793 |
| FULL | 6.91 | −0.23 | 70 |

**Red flags requiring investigation before production decision**:

1. **Look-ahead risk**: Pre-fix synthesis flagged "1h EWO uses unclosed current bar at 5m entry time — up to 55-min look-ahead." This is independent of the BTC-bar fix and must be audited at source (`research_NTC/strategy_league/strategies/ElliotV8Ichi_NT.py` or equivalent) before accepting any config selection.
2. **Suspicious outlier configs**: CFG-11 and CFG-6 both show Sharpe 17.73 — identical values across different gate combinations are a look-ahead or gate-bypass signature.
3. **G-VWAP configs not yet run**: CFG-12..CFG-16 absent from DB. W4 disaster is severe (−5.65); G-VWAP may help but must be run.
4. **97% correlation with SL-09**: Portfolio value depends on SL-09 decision (see §5.11).

**Status**: ✅ LOOK-AHEAD DISMISSED (2026-05-17). NT port (`ElliotV5HO_5m_NT.py`) uses only 5m closed bars; `on_bar` subscribes to `5-MINUTE-LAST-EXTERNAL` only. EWO computed from `_a50`/`_a200` EMAs on 5m close — no 1h bar read in entry/exit path. The 1h `informative_tf` declared in the Freqtrade source is NOT present in the NT port. See `SL_DRIFT_FIX_LOG_2026-04-09.md`. **Production slot assigned: S8.** C1 port complete (`298b8cf`).

**Decision gate**:

- [x] Audit `1h EWO uses unclosed current bar` claim at source — DISMISSED (NT port is pure 5m; see `ElliotV5HO_5m_NT.py` on_start line 190ff)
- [ ] Explain CFG-11/CFG-6 identical Sharpe 17.73 — check for gate bypass or data leak (deferred to pre-live T12 smoke)
- [ ] Run CFG-12..CFG-16 (G-VWAP) to test W4 mitigation
- [x] Production slot assigned (S8) and C1 port begun (`298b8cf`)

### 5.11 SL-09 ElliotV8Ichi 5m (formally deferred — portfolio correlation)

**Why missing from original doc (2026-05-15)**: Re-sweep was pending and no explicit rejection decision had been documented. Oversight — should have been listed as formally deferred.

**Backtest status**: 208 runs, 22 configs. CFG-0 mean SR=0.364.

**Rejection rationale** (from `research_NTC/strategy_league/analysis/outputs/reports/`):

1. **PBO=0.871 (extreme overfitting)** — fails the PBO < 0.70 production gate across all configs
2. **97.2% return correlation with SL-04** — zero marginal portfolio value if SL-04 is already in book
3. **S13/S14 gates produce 0 trades** due to `rsi_fast<35` pre-filter incompatibility — gate stack cannot be applied without first removing the filter (requires re-backtest)
4. Suspicious CFG-1/2/3 all show identical Sharpe 4.863 — look-ahead or degenerate-gate signature

**Decision**: **FORMALLY DEFERRED.** Do not port. If SL-04 is eventually rejected AND SL-09 correlation drops below 70% after differentiating (removing `rsi_fast<35`), revisit. Otherwise retire.

### 5.12 SL-16 VisionDonchianV12BidirChand — Chandelier short-stop variant (A/B vs SL-13)

**Why missing from original doc (2026-05-15)**: SL-16 was added to the SLBT harness on 2026-05-12 (commit documented in `research_NTC/strategy_league/docs/SLBT_HANDOVER_2026-05-12.md`). The GATE3 doc was written on 2026-05-15 before the full walk-forward sweep was complete. The label "SL-16" was also erroneously used in §5.5 for the S7 slot (corrected there).

**What it is**: V1.2 (SL-13) with Chandelier exit replacing ATR-trail for short positions. Hypothesis: Chandelier stop (ATR from swing-high) closes shorts earlier in recovery, reducing W4/W5 damage.

**Backtest status**: 162 runs, 18 configs (CFG-0..CFG-17 — full G-VWAP sweep included).

**A/B comparison vs SL-13 at CFG-0** (9 walk-forward windows):

| Window | SL-13 Sharpe | SL-16 Sharpe | Winner | Notes |
| --- | --- | --- | --- | --- |
| W1 | 0.753 | 0.747 | ≈ tie | |
| W2 | 1.423 | **2.895** | SL-16 | +104% |
| W3 | 2.585 | **4.112** | SL-16 | +59% |
| W4 | −1.410 | **−1.267** | SL-16 | less damage |
| W5 | −2.753 | −2.851 | SL-13 | Chandelier slightly worse |
| W6 | −0.317 | **−0.163** | SL-16 | less damage |
| W7 | **1.600** | 1.280 | SL-13 | |
| W8 | **−2.060** | −2.209 | SL-13 | less damage |
| W9 | **1.302** | 1.253 | SL-13 | |
| **Mean** | **0.125** | **0.422** | **SL-16 +238%** | |

**Verdict**: SL-16 Chandelier wins the CFG-0 baseline. SL-16 leads on mean Sharpe (0.422 vs 0.125), outperforms in W2/W3 (bull/trending), and reduces damage in W4/W6. SL-13 wins W7, W8, W9 (bear/choppy). W5 is a disaster for both.

**Next step**: The A/B summary doc (`WIKI/analyses/slbt-short-stop-2026-05-12.md`) was requested in the SLBT_HANDOVER but not yet written. Full CFG-1..CFG-17 comparison needed before adopting Chandelier stop in S1 V1.2 live.

**C1 port complete** (2026-05-17, `298b8cf`): `strategies/S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py` — full 4-mixin MRO baked in; production bootstrap wired; super() chained into existing event hooks. See §5.5 for port checklist.

**Decision gate**:

- [ ] Write `WIKI/analyses/slbt-short-stop-2026-05-12.md` comparing SL-13 vs SL-16 across all 18 configs × 9 windows (MDD, win-rate, avg-hold-hours, trade count)
- [ ] If Chandelier wins on best-config selection: apply to S1 V1.2 live via backtest-before-swap workflow (§8.1 rule)
- [ ] If ATR-trail wins: document decision and mark SL-16 as experimental-closed

### 5.6 S1 V1C (`strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py`) — G7

**Context**: LIVE. Class at line 485. Multi-SQLite (`db_path`, `funding_db_path`, `trades_db_path`, `nui_db_path` at lines 111-113). Has per-event hooks (`on_order_filled` at line 1895, `on_position_opened` at line 2663, `on_position_closed` at line 2726). Uses `PgTradeWriter` via `record_open` at line 2698 (live path) and line 1588 (dry-run path). `_handle_force_exit_command` already migrated (commit `e4f0feb` 2026-04-27 per `ARCHITECTURE.md:289-291`).

#### Checklist — G7 (S1 V1C)

- [x] **G7-1** Add `OrderLifecycleMixin` to MRO at front: `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]`. Update `tests/test_mixin_mro.py` `EXPECTED_MROS` to add S1 V1C. _(commit `90d48f5` 2026-05-17)_
- [x] **G7-2** Call `self._init_order_lifecycle()` at top of `on_start()`. _(commit `90d48f5` 2026-05-17)_
- [x] **G7-3** Replace multi-SQLite warmup with `sdk.pg_marketdata.load_candles_s1*` (already exists) + `load_funding_rates_s1`. Update config to add `pg_dsn` / `pg_marketdata_dsn`; deprecate `db_path` / `funding_db_path`. _(pre-existing: both `_load_historical_data` and `_load_funding_rates` already PG-primary via `_read_pg_dsn()`)_
- [ ] **G7-4** Paper-mode soak: 48 hours with `dry_run: true` against PG-only warmup. Verify trade count + Sharpe within ±5% of baseline.
- [ ] **G7-5** Production cutover after soak.

### 5.7 S1 V1.2 (`strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py`) — G7

**Context**: LIVE. Class at line 426. MRO is just `(Strategy)` — no mixins. Has `PgTradeWriter` integration.

#### Checklist — G7 (S1 V1.2)

- [x] **G7-1** Add `OrderLifecycleMixin` + `PositionMetadataMixin` to MRO: `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]`. Test update. _(commit `3241553` 2026-05-17)_
- [x] **G7-2** Call `self._init_order_lifecycle()` + `self._init_metadata_mixin()` at on_start. _(commit `3241553` 2026-05-17)_
- [x] **G7-3** Replace SQLite warmup with `sdk.pg_marketdata.load_candles_s1*`. _(pre-existing: `_load_historical_data` and `_load_funding_rates` both PG-primary via `_read_pg_dsn()`)_
- [ ] **G7-4** Paper-mode soak 48 hours.
- [ ] **G7-5** Cutover.

### 5.8 S6 ATV11 (`strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py`) — G7

**Context**: LIVE, **gold-standard reference** for the fleet. Class at line 1815. MRO `[PositionMetadataMixin, Strategy]`. SQLite warmup of `binance_master_data.sqlite` at line 310. `PgTradeWriter` at line 4023. NUI heartbeat at line 4041-4068. `_handle_force_exit_command` already migrated.

#### Checklist — G7 (S6 ATV11)

- [x] **G7-1** Add `OrderLifecycleMixin` at front of MRO. _(commit `4b02463` 2026-05-17)_
- [x] **G7-2** Init OLM at on_start. _(commit `4b02463` 2026-05-17)_
- [x] **G7-3** Replace `binance_master_data.sqlite` reads with `sdk.pg_marketdata.load_candles_warmup`. Verify all SQLite call sites covered. _(pre-existing: `_load_historical_data` PG-primary via `load_candles_warmup`; `_load_funding_rates` PG-primary via `pg_marketdata.load_funding_rates`; `db_path` param vestigial)_
- [ ] **G7-4** Paper-mode soak 48 hours.
- [ ] **G7-5** Cutover.

### 5.9 S11 NS4DCA (`strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py`) — G7

**Context**: LIVE. Class at line 305. Uses legacy `on_event(self, event)` dispatch (isinstance branches) at line 1266 — fully wired: entry fill at 1268, exit fill at 1327 (`cancel_hard_floor_stop` at 1332), denial at 1379 (`notify_rejection` at 1386). No production hazard despite earlier audit flag (false positive — §13 of audit history).

#### Checklist — G7 (S11 NS4DCA)

- [x] **G7-1** Add `OrderLifecycleMixin` to MRO. Note: OLM uses per-event method overrides (`on_order_filled` etc.) and `super().on_order_*`. S11 uses `on_event` dispatch. The two patterns coexist — `on_event` is the Actor-level dispatcher; per-event hooks are downstream of it. Test update to verify both patterns work together. _(commit `aa6cea8` 2026-05-17; 6/6 MRO tests + 404/404 total green)_
- [x] **G7-2** Init OLM at on_start. _(commit `aa6cea8` 2026-05-17)_
- [x] **G7-3** Replace SQLite warmup with `sdk.pg_marketdata.load_candles_s11_*` (already exists, named after this strategy). _(pre-existing: warmup uses `load_candles_s11_btc_1h`, `load_candles_s11_1h_pair`, `load_candles_s11_5m_pair`)_
- [ ] **G7-4** Paper-mode soak 48 hours.
- [ ] **G7-5** Cutover.

---

## 6. Cross-Cutting Tasks

### 6.1 NEW-1: PG unique partial index on `live_trades` ✅ DONE

**Background**: NUIBridgeActor's cache-projection INSERT at `nui_bridge_actor.py:3080` uses an in-memory `if key not in pg_index` guard (not SQL-level `WHERE NOT EXISTS`). Race possible if `PgTradeWriter` writes between pg_index snapshot and INSERT.

**Fix**: Add migration script `postgres/init/36_live_trades_unique_open.sql`:

```sql
CREATE UNIQUE INDEX IF NOT EXISTS uniq_live_trades_open
ON live_trades (strategy_id, symbol, pos_dir)
WHERE status = 'open';
```

Convert line 3080 INSERT to `INSERT ... ON CONFLICT DO UPDATE` (qty/recon_status update).

**Severity**: MEDIUM. Belt-and-braces; bridge already handles via in-memory guard most of the time.

**Status**: _(NT-V3 commit `5c19031`)_

### 6.2 NEW-2: Ops runbook update

Document the `binance-data-updater` cadence in the ops runbook (`NT-V3/docs/sys_docs/OPERATIONS.md`):

- 1h candles HOURLY at HH:10
- 6h candles 4×/day at 01:30, 06:30, 12:30, 18:30 UTC
- Funding rates 1×/day at 01:00 UTC
- 5m candles HH:15

**Severity**: LOW. Documentation only.

### 6.3 NEW-3: NUIBridgeActor subscription-isolation smoke test

- [x] **DONE 2026-05-17** — `tests/test_nui_bridge_isolation.py` (commit `669c5b1`). 3 tests: handler-no-cross, same-bus-delivers, wildcard-no-cross. All pass. Note: NT-core uses `*` as multi-level wildcard (not AMQP `#`).

Add a runtime test that publishes a synthetic event from a different `trader_id` (e.g., via separate TradingNode in same test) and asserts the local bridge's handler does NOT fire. Locks in the §1.2 per-container isolation claim.

**Severity**: LOW. Per-container isolation already verified at source (`component.pyx:2759-2791`); this is belt-and-braces against future NT-core regressions.

### 6.4 G6 process fixes

- [x] Add `verify-before-implementing-from-audit` to operating standards — in §8.3 above
- [x] Document audit-miscall track record + mitigation pattern — §13 + §8.3 cover this
- [x] Cross-link `MIXIN_ORDER.md` from each strategy's STRATEGY.md — added to S1/S4/S5/S6/S11 (2026-05-17)
- [x] Add MRO-update procedure to onboarding doc for new port authors — `STRATEGY_DEVELOPMENT_GUIDE.md` Step 3 already covers this (line 148)

### 6.5 OPS_GATE_CHECKLIST.md (separate file)

Per user decision Q2 — single source of truth referenced from each strategy's `STRATEGY.md`. File: `strategies/OPS_GATE_CHECKLIST.md` (to be created in §7 sequencing step 11).

10 items per `STRATEGY_DEPLOYMENT.md:461-482`:

1. One week testnet/paper with zero `CrashLoopBackoff`
2. Heartbeat freshness < 90s sustained over 24h
3. Force-exit round-trip from dashboard (operator click → fill in PG)
4. Telegram `/status` returns expected open positions
5. Resource limits (`cpus`, `memory`) profiled — not template defaults
6. Healthcheck TTL = bar period × 2 (SL-08 5m → 600s; SL-11 30m → 3600s)
7. `read_only: true` + `cap_drop: [ALL]` enabled in compose overlay
8. Risk-state command tested (halt → resume cycle via dashboard)
9. Position-recovery tested (kill container mid-trade, restart, verify reconcile)
10. Off-host backup of `${STRATEGIES_DIR}` current

---

## 7. Sequencing + Dependencies

```text
┌─────────────────────────────────────────────────────────────────────┐
│ PHASE 1 — Shared modules (TDD, in order)                            │
│  1. strategies/shared/tests/_fixtures.py (make_order_filled)        │
│  2. strategies/shared/fill_handlers.py (L2)                         │
│  3. strategies/shared/daily_kill.py (L2)                            │
│  4. strategies/shared/boot_checks.py (L2)                           │
│  5. strategies/shared/pg_cold_start_preload.py (new)                │
│  6. strategies/shared/nui_pg_wiring.py (L3)                         │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
┌──────────────────────────────────▼──────────────────────────────────┐
│ PHASE 2 — Pre-retrofit cross-cutting                                │
│  7. strategies/OPS_GATE_CHECKLIST.md (new file)                     │
│  8. NEW-1 PG unique partial index (postgres/init/36_*.sql)          │
│  9. Update memory/operating-standards (verify-before-implement)     │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                ┌──────────────────┼──────────────────┐
                │                  │                  │
┌───────────────▼───────────┐ ┌────▼──────────────┐ ┌─▼────────────┐
│ PHASE 3a — SL-11 retrofit │ │ PHASE 3b — HI-8   │ │ G7-1..5      │
│  10. PG-1..PG-12 +        │ │  backtest replay  │ │ (4 live      │
│      OPS-1..10            │ │  (parallel)       │ │  strategies, │
│                           │ │                   │ │  sequential) │
└───────────────┬───────────┘ └───────────────────┘ └──────────────┘
                │
┌───────────────▼───────────┐
│ PHASE 3c — SL-08 retrofit │
│  11. Same shape as SL-11  │
└───────────────┬───────────┘
                │
┌───────────────▼───────────┐
│ PHASE 4 — New ports       │
│  12. SL-05 / SL-06 / SL-16│
│      (bake-in)            │
└───────────────────────────┘
```

Critical paths:

- **HI-8 backtest replay can run in parallel** with Phase 1+2 (external workstream).
- **G7 retrofits gated on paper-mode soak** — each live strategy needs 1-week paper run before cutover. Stagger so only one is in soak at a time.

---

## 8. Operating Standards

### 8.1 Existing rules (from memory + prior workstreams)

- Read files before editing (always).
- For new Python files: `touch` → `Read` → `Edit` (not `Write`).
- Take user approval at each major step.
- Citadel-level quant thinking: economic causality for all decisions.
- Prefer explicit file paths and line number references.
- Strategies live in `Nautilus_Strategies` repo; never git-add them from NT-V3 main repo.
- Edit in `Nautilus_Strategies` first; bind-mount is read-only.
- Verify NT-core support + Binance API support before changing strategy core logic.
- Multi-round adversarial audits for new write paths / persistence / SQL predicates / pre-commit gates.
- Backtest-before-swap for indicator / signal / entry-exit logic changes (95% threshold).
- Verify before destroy: schema diff + row-set intersection + timestamp coverage + sample-row hashing before any destructive operation against a source data store. Row counts are NOT migration proofs.
- Always choose the long-term robust fix.
- For UI work: chain into Playwright auto-screenshot verification.

### 8.2 NT-core + Binance support verification

Any new feature touching exchange behavior must cite:

- NT-core source (`/home/neelesh/NT-V3/nautilus_core/nautilus_trader/...`) at file:line.
- Binance API reference if it's a venue-side feature.
- Existing strategy that uses the feature (reuse evidence).

### 8.3 NEW: Verify-before-implementing-from-audit

Per user decision Q3. Added 2026-05-15 after 4 audit miscalls in this workstream (CR-2, CR-3 false positives in §13; Claim 7 false REFUTE in §17; SDK summary half-correctness in §18).

**Rule**: when an audit (Explore-agent or otherwise) recommends an implementation step that crosses an integration contract (SDK API, NT-core hook, schema column, container topology), **cross-check the canonical NT-V3 docs and source at file:line BEFORE writing the implementation**. The audit's `what` may be right while its `how` is wrong.

**Process**:

1. Read the agent's finding.
2. Identify each cited file:line in the finding.
3. Open each file at the cited line and verify the claim independently.
4. If the claim crosses an SDK / NT-core boundary, also read the corresponding section of:
   - `/home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md`
   - `/home/neelesh/NT-V3/docs/SDK_INTEGRATION.md`
   - `/home/neelesh/NT-V3/docs/STRATEGY_DEPLOYMENT.md`
5. Only then write code or doc.

_Mitigates_: claims based on inference, training-data memories, or paraphrased agent summaries.

### 8.4 Unified-plan invariants

When extending this plan:

1. Every architectural claim must cite file:line read at writing time (not paraphrased from memory).
2. Every task must reference (a) the file to be modified, (b) the verified reuse source.
3. False-positive findings get archived in Appendix A.1; not deleted (forensic record).
4. New findings get added to Appendix A.1 with severity + evidence + resolution at the time of discovery.

---

## 9. Evidence Index

Master file:line index. All claims in §1-§7 must trace to one of these.

### 9.1 Canonical NT-V3 docs

| Doc | Path | Relevance |
|---|---|---|
| Architecture | `/home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md` | 1220 LoC, [3.1.16] |
| SDK integration | `/home/neelesh/NT-V3/docs/SDK_INTEGRATION.md` | 838 LoC |
| Strategy deployment | `/home/neelesh/NT-V3/docs/STRATEGY_DEPLOYMENT.md` | 581 LoC |
| NUI integration map | `/home/neelesh/NT-V3/docs/sys_docs/NUI_INTEGRATION_MAP.md` | 247 LoC |
| Nautilus core internals | `/home/neelesh/NT-V3/docs/sys_docs/NAUTILUS_CORE.md` | 397 LoC |
| Operations | `/home/neelesh/NT-V3/docs/sys_docs/OPERATIONS.md` | 690 LoC |
| Build process | `/home/neelesh/NT-V3/docs/sys_docs/BUILD_PROCESS.md` | 403 LoC |
| CDC translator runbook | `/home/neelesh/NT-V3/docs/sys_docs/CDC_TRANSLATOR_RUNBOOK.md` | 325 LoC |

### 9.2 NT-core source (vendored at `/home/neelesh/NT-V3/nautilus_core/`)

| Symbol | File:line |
|---|---|
| `Position.realized_pnl` computation | `nautilus_trader/model/position.pyx:889-957` |
| `Position.avg_px_open` | `nautilus_trader/model/position.pyx:95-96, 568-569` |
| `OrderFilled.__init__` | `nautilus_trader/model/events/order.pyx:4570-4625` |
| `OrderFilled` doc | `nautilus_trader/model/events/order.pyx:4515-4569` |
| `Cache.positions(strategy_id=)` | `nautilus_trader/cache/cache.pyx:5327` |
| `Cache.positions_open(strategy_id=)` | `nautilus_trader/cache/cache.pyx:5362` |
| `Cache.positions_closed(strategy_id=)` | `nautilus_trader/cache/cache.pyx:5397` |
| `Cache.cache_positions` | `nautilus_trader/cache/cache.pyx:447-463` |
| `Cache.purge_closed_positions` | `nautilus_trader/cache/cache.pyx:893-925` |
| `Portfolio.realized_pnl` | `nautilus_trader/portfolio/portfolio.pyx:1110-1139` |
| `Portfolio.realized_pnls` | `nautilus_trader/portfolio/portfolio.pyx:866-895` |
| `Strategy.on_order_filled` | `nautilus_trader/trading/strategy.pyx:723` |
| `Strategy.on_order_rejected` | `nautilus_trader/trading/strategy.pyx:563` |
| `Strategy.on_order_canceled` | `nautilus_trader/trading/strategy.pyx:595` |
| `Strategy.on_order_expired` | `nautilus_trader/trading/strategy.pyx:611` |
| `Strategy.on_order_denied` | `nautilus_trader/trading/strategy.pyx:499` |
| `Strategy.on_position_opened` | `nautilus_trader/trading/strategy.pyx:755` |
| `Strategy.on_position_changed` | `nautilus_trader/trading/strategy.pyx:771` |
| `Strategy.on_position_closed` | `nautilus_trader/trading/strategy.pyx:787` |
| `Actor.on_event` | `nautilus_trader/common/actor.pyx:638` |
| `Actor.on_mark_price` | `nautilus_trader/common/actor.pyx:490` |
| `MessageBus.publish_c` | `nautilus_trader/common/component.pyx:2759-2791` |
| MessageBus topic templates | `nautilus_trader/execution/engine.pyx:859-886` |
| Engine OrderFilled flow | `nautilus_trader/execution/engine.pyx:1310-1340` |
| Position-id assignment | `nautilus_trader/execution/engine.pyx:1427-1463` |
| Position add to cache | `nautilus_trader/execution/engine.pyx:1650-1664` |

### 9.3 SDK source (`/home/neelesh/NT-V3/nui/sdk/`)

| Symbol | File:line |
|---|---|
| `NautilusUIClient` class | `client.py:52` |
| `NautilusUIClient.register` | `client.py:404` |
| `NautilusUIClient.heartbeat` | `client.py:579` |
| `NautilusUIClient.report_data_seen` | `client.py:590` |
| `NautilusUIClient.poll` | `client.py:600` |
| `NautilusUIClient.report_open_trade` | `client.py:734` |
| `NautilusUIClient.report_equity` | `client.py:950` |
| `NautilusUIClient.set_metadata` | `client.py:998` |
| `NautilusUIClient.set_command_callback` | `client.py:1314` |
| `NautilusUIClient.set_actor_ref` | `client.py:1328` |
| `NautilusUIClient.close_position` | `client.py:1394` |
| `NautilusUIClient.reduce_position` | `client.py:1438` |
| `PgTradeWriter` class | `pg_trade_writer.py:91` |
| `PgTradeWriter.log_trade_open` | `pg_trade_writer.py:133` |
| `PgTradeWriter.log_trade_close` | `pg_trade_writer.py:251` |
| `PgTradeWriter.update_open_upnl` | `pg_trade_writer.py:334` |
| `PgTradeWriter.ensure_open_row_completeness` | `pg_trade_writer.py:422` |
| `PgTradeWriter.log_order_event` | `pg_trade_writer.py:567` |
| `PgTradeWriter.log_regime` | `pg_trade_writer.py:639` |
| `pg_marketdata.load_candles_warmup` | `pg_marketdata.py:58` |
| `pg_marketdata.load_funding_rates` | `pg_marketdata.py:158` |
| `pg_marketdata.load_candles_s1` etc. | `pg_marketdata.py:230-415` |
| `pg_marketdata.load_candles_s11_*` | `pg_marketdata.py:416-540` |
| `pg_marketdata.has_5m_candles` | `pg_marketdata.py:542` |

### 9.4 Strategies repo (`/home/neelesh/Nautilus_Strategies/strategies/`)

| Symbol | File:line |
|---|---|
| `NUIBridgeActor` class | `shared/nui_bridge_actor.py:456` |
| NUIBridgeActor `__init__` (strategy_id assignment) | `shared/nui_bridge_actor.py:468-470` |
| NUIBridgeActor on_start subscriptions | `shared/nui_bridge_actor.py:657-722` |
| `_on_order_event` | `shared/nui_bridge_actor.py:1087` |
| `_on_position_event` | `shared/nui_bridge_actor.py:1171` |
| `_project_cache_to_pg` (cache-projection INSERT) | `shared/nui_bridge_actor.py:3080` (no SQL-level guard — NEW-1) |
| reconciliation reclaim INSERT (WHERE NOT EXISTS) | `shared/nui_bridge_actor.py:2757-2770` |
| MISSED_INSERTED INSERT (WHERE NOT EXISTS) | `shared/nui_bridge_actor.py:3624-3637` |
| `OrderLifecycleMixin` | `shared/order_lifecycle_mixin.py:60` |
| `build_hedging_position_id` | `shared/position_id.py:35` |
| `record_open` | `shared/trade_logging.py` |
| `submit_hard_floor_stop` / `cancel_hard_floor_stop` | `shared/hard_floor_stop.py` |
| `MIXIN_ORDER.md` canonical order | `shared/MIXIN_ORDER.md` |
| `test_mixin_mro.py` registry | `shared/tests/test_mixin_mro.py` |
| `RalliV1_NTStrategy` class | `S4/S4_RalliV1_Binance/RalliV1_NT.py:100` |
| SL-08 `on_start` | `S4/S4_RalliV1_Binance/RalliV1_NT.py:155` |
| SL-08 health file | `S4/S4_RalliV1_Binance/RalliV1_NT.py:64-69` |
| `ElliotV5HO_30m_NTStrategy` class | `S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py:115` |
| SL-11 `on_start` | `S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py:222` |
| SL-11 `on_save` / `on_load` | `S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py:271+` |
| S1 V1C class | `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py:485` |
| S1 V1C `on_order_filled` | `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py:1895` |
| S1 V1C `on_position_opened` (live `record_open` site) | `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py:2663, 2698` |
| S6 ATV11 class | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:1815` |
| S6 ATV11 `_init_pg` | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:4020-4039` |
| S6 ATV11 `PgTradeWriter` init | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:4023` |
| S6 ATV11 `_nui_heartbeat` | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:4041-4068` |
| S11 NS4DCA class | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py:305` |
| S11 NS4DCA `on_event` | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py:1266` |
| S11 NS4DCA entry-fill branch | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py:1268-1326` |
| S11 NS4DCA exit-fill branch | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py:1327-1378` |
| S11 NS4DCA `notify_rejection` | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py:1386` |

### 9.5 PG schema (`/home/neelesh/NT-V3/postgres/init/`)

| Table / migration | File:line |
|---|---|
| `candles` schema | `10_marketdata_schema.sql:13-46` |
| `live_trades` base schema | `11_trading_ops_schema.sql:10-44` |
| `nui_consolidation` columns | `13_nui_consolidation.sql` |
| `event_system` (NOTIFY infrastructure) | `14_event_system.sql:71-73` |
| `event_triggers` (4 triggers) | `15_event_triggers.sql:69-72, 124-127, 173-176, 219-222` |
| `order_events` | `17_order_events.sql:8-33` |
| `funding_adjustments` + `funding_rates` | `18_funding_adjustments.sql:7-58` |
| `precision_and_position_fields` | `19_precision_and_position_fields.sql` |
| `sprint7_schema` (signal_events, reconciliation_events) | `21_sprint7_schema.sql:30-41, 110-123` |
| `reconciliation_log` | `22_reconciliation_log.sql:10-25, 52-55` |
| `funding_rates_sym_ts_index` | `24_funding_rates_sym_ts_index.sql:1-6` |
| `entry_exit_ts_ns` | `26_entry_exit_ts_ns.sql` |
| `manager_tables` (strategies, equity_snapshots, etc.) | `27_manager_tables.sql:19-153` |
| `telegram_relay_tables` | `28_telegram_relay_tables.sql:16-36` |
| `nui_audit_log_notify` | `29_nui_audit_log_notify.sql:47-50` |
| `order_events_dismissal` | `30_order_events_dismissal.sql` |
| `cold_archive_log` | `31_cold_archive_log.sql:16-57` |
| `retention_policy` (comments) | `32_retention_policy.sql` |
| `canonical_trade_idempotency` | `33_canonical_trade_idempotency.sql:21-55` |

### 9.6 NT-V3 ops services

| Service | Path |
|---|---|
| binance-data-updater entrypoint | `NT-V3/ops/binance-data-updater/Dockerfile` |
| binance-data-updater refresh loop | `NT-V3/ops/binance-data-updater/scripts/binance_data_refresh_loop.sh:159` (1h hourly) |
| health-monitor entrypoint | `NT-V3/ops/health-monitor/health_monitor.py:1-100` + `Dockerfile:1-19` |
| telegram-relay | `NT-V3/ops/telegram-relay/relay.py` + `pg_subscriber.py` + `pg_live_trades.py` |
| cdc-translator | `NT-V3/services/cdc-translator/translator.py` + `handlers/order_events.py` + `handlers/position_events.py` |
| runner Dockerfile | `NT-V3/runner/Dockerfile` (NT_CORE_BUILD_MODE=local default) |
| runner Dockerfile healthcheck | `NT-V3/runner/Dockerfile:109-115` |

### 9.7 Compose overlay (per-strategy)

| Strategy | Overlay |
|---|---|
| SL-08 | `NT-V3/strategies.d/s4-ralli-v1.yml.example` |
| SL-11 | `NT-V3/strategies.d/s5-elliot-v5ho-30m.yml.example` (verify exists) |

### 9.8 Internal strategies run.py

| Symbol | File:line |
|---|---|
| `run.py` MessageBus config plumbing | `strategies/run.py:125-138` |
| `run.py` NUIBridgeActor registration | `strategies/run.py:1381-1398` |

---

## Appendix A — Findings Ledger

Preserved here in compressed form for forensic record. The full audit-evolution log was at §1-§18 of the prior version of this doc.

### A.1 Cross-cutting findings (CX-1..CX-22 + CR-1..CR-4 + HI-5..HI-11 + ME-12..ME-15 + MISS-1..MISS-11 + NEW-1..NEW-3)

**Algorithmic + risk-control findings (§1-§9 in prior version)**:

CX-1 through CX-14 covered algorithm correctness (SLBT-specific bug recreations) + risk-control gaps (hard-floor dominance, daily-kill arithmetic, RSI canonical scale, indicator warmup, etc.). Resolutions land in the per-strategy task lists in §5.

**Production wiring findings (CX-15..CX-22, from §10)**:

CX-15 PG persistence gap, CX-16 NUI visibility gap, CX-17 NUIBridgeActor registration gap, CX-18 fill-handler coverage gap, CX-19 rejection-notification gap, CX-20 mark-price ingestion gap, CX-21 heartbeat absence, CX-22 hard-floor-at-bar-close timing. All addressed by §4.1-§4.10 design contracts + §5 per-strategy tasks.

**Adversarial audit findings (§12)**:

| ID | Severity | Status | Resolution |
|---|---|---|---|
| CR-1 OrderLifecycleMixin exists but unused | CRITICAL | RESOLVED | Wired into canonical MRO (commit `7c2791c`) |
| CR-2 decision-vs-fill split | CRITICAL | DISMISSED (false positive) | All live strategies write at fill via various hooks; no migration needed |
| CR-3 S11 production hazard | CRITICAL | DISMISSED (false positive) | S11 uses `on_event` dispatch correctly; no hazard |
| CR-4 daily-kill cache-only design | CRITICAL | RESOLVED | PG primary + cache fallback (§4.4) |
| HI-5 commission-currency boot check | HIGH | RESOLVED | Preflight + first-fill (§4.7) |
| HI-6 NUIBridgeActor INSERT dedup | HIGH | VERIFIED MITIGATED | `WHERE NOT EXISTS` guards on 2 of 3 INSERTs; NEW-1 closes the third |
| HI-7 HEDGING dual-leg ordering | HIGH | DISMISSED | `component.pyx:2759-2791` guarantees in-process serialization |
| HI-8 backtest-before-swap (hard-floor) | HIGH | OPEN | Half-day backtest replay required before swap (§5.1, §5.2) |
| HI-9 Agg5to30 persistence | HIGH | RESOLVED | on_save/on_load wired (commit `6526ca0`) |
| HI-10 MIXIN_ORDER doc | HIGH | RESOLVED | `MIXIN_ORDER.md` landed (`7c2791c`) |
| HI-11 PositionMetadataMixin dependency assert | HIGH | DESIGN-LOCKED | L2 asserts `hasattr(strategy, "attach_metadata")` |
| ME-12 partial-exit PnL | MEDIUM | DESIGN-LOCKED | Branch on post-fill quantity (§4.3) |
| ME-13 cache rebuild across restart | MEDIUM | RESOLVED | PG-primary design (§4.4) makes this fallback-only |
| ME-14 per-container topic scoping | MEDIUM | VERIFIED SAFE | Per-container isolation intact (§1.2) |
| ME-15 OrderFilled test fixtures | MEDIUM | OPEN | Build `strategies/shared/tests/_fixtures.py` (Phase 1.1) |

**Architecture cross-verification findings (§18)**:

| ID | Severity | Status |
|---|---|---|
| MISS-1 `client.register(actor=self)` mandatory | CRITICAL | Added to §4.5 |
| MISS-2 `_handle_force_exit_command` callback | CRITICAL | Added to §4.5 |
| MISS-3 Capability flags via `set_metadata` | CRITICAL | Added to §4.5 |
| MISS-4 `live_trades.id` vs `nt_position_id` | HIGH | Added to §4.10 |
| MISS-5 `live_trades.qty` venue-owned | HIGH | Added to §4.10 |
| MISS-6 `PositionChanged` not venue truth | MEDIUM | Documented in §4.10 |
| MISS-7 Bridge `_reconcile_open_pg_against_canonical` | MEDIUM | Strengthens §4.4 |
| MISS-8 `pg_marketdata_dsn` secret | MEDIUM | Added to PG-9 in §5.1 |
| MISS-9 10-item OPS checklist | MEDIUM | OPS_GATE_CHECKLIST.md (§6.5) |
| MISS-10 `initial_historical_backfill.py` | LOW | Documented as prerequisite §1.6 |
| MISS-11 `nautilus.monitor=true` label | LOW | Spot-check in §5.x compose YAML |

**Audit follow-ups (NEW-1..NEW-3)**:

| ID | Severity | Status |
|---|---|---|
| NEW-1 PG unique partial index on live_trades | MEDIUM | Folded into Phase 2 (§7) |
| NEW-2 Ops runbook cadence doc | LOW | §6.2 |
| NEW-3 NUIBridgeActor isolation smoke test | LOW | ✅ DONE 2026-05-17 |

### A.2 Audit miscall track record

| # | Audit miscall | Truth | Lesson |
|---|---|---|---|
| 1 | CR-2 "S1 writes at decision time" | S1 V1C `record_open` at line 1588 is dry-run; live write at line 2698 (`on_position_opened`) | Don't infer from grep without checking branch context |
| 2 | CR-3 "S11 missing on_order_filled" | S11 uses `on_event` dispatch — valid pattern | Don't assume per-event hooks are the only NT-core pattern |
| 3 | Claim 7 "Redis MsgBus breaks isolation" | Local subscribers don't traverse Redis; per-container isolation intact | Don't conflate shared backend with shared in-process delivery |
| 4 | §18 partial half-correctness | Agent named methods correctly but missed `register(actor=self)` semantics | Read SDK source directly when an audit covers an integration contract |

Mitigation: §8.3 "verify-before-implementing-from-audit" rule.

### A.3 Decisions taken (chronological)

- 2026-05-15: Approve L1+L2+L3 wiring contract (§4.2)
- 2026-05-15: Hybrid PnL (NT-core primary + shadow arithmetic + partial-exit branch) (§4.3)
- 2026-05-15: Daily-kill PG primary + cache fallback (§4.4)
- 2026-05-15: Commission-currency check: preflight + one-shot fallback (§4.7)
- 2026-05-15: Partial-exit detect via `cache.position.quantity > 0` (§4.3)
- 2026-05-15: OrderFilled fixtures in `strategies/shared/tests/_fixtures.py` (§7 Phase 1.1)
- 2026-05-15: Wire `OrderLifecycleMixin` into canonical MRO (`7c2791c`)
- 2026-05-15: Q1 L3 `register_force_exit_callback` helper INCLUDED
- 2026-05-15: Q2 OPS-1..10 in single `OPS_GATE_CHECKLIST.md`
- 2026-05-15: Q3 verify-before-implementing-from-audit rule ADDED
- 2026-05-17: SL-04 added as §5.10 — look-ahead audit required before slot assignment
- 2026-05-17: SL-09 formally deferred — PBO=0.871 + 97% correlation with SL-04
- 2026-05-17: SL-16 Chandelier added as §5.12 — A/B shows CFG-0 mean Sharpe 0.422 vs 0.125
- 2026-05-17: §5.5 "SL-16" renamed to "S7 slot (strategy TBD)" to resolve naming collision
- 2026-05-17: SL-04 look-ahead DISMISSED — NT port uses pure 5m closed bars; no 1h EWO read site in entry/exit; slot S8 assigned; C1 port complete (`298b8cf`)
- 2026-05-17: SL-05 MacheteV8b C1 port complete — S3 slot; full 4-mixin MRO; `MacheteV8b_NT` (`298b8cf`)
- 2026-05-17: SL-06 ZvwapStrategy C1 port complete — S2 slot; full 4-mixin MRO; `ZvwapStrategy_NT` (`298b8cf`)
- 2026-05-17: SL-16 VisionDonchianChand C1 port complete — S7 slot assigned; full 4-mixin MRO; super() chained into existing event hooks (`298b8cf`)
- 2026-05-17: G7-1/G7-2/G7-3 complete for all 4 live strategies (S1 V1C/V1.2, S6 ATV11, S11 NS4DCA); G7-4/G7-5 (48h paper soak + cutover) pending operator action

### A.4 Findings code-cited in detail (compressed)

The full hybrid PnL implementation, daily-kill durability code, boot check pattern, fixtures factory plan, and L2/L3 module designs are documented in §4 as the design contracts. The prior §15 / §16 / §17 / §18 of the audit log are superseded by §4 + §5 + §6 of this unified plan.

---

## Appendix B — Glossary

| Term | Definition |
|---|---|
| SLBT | Strategy League Backtest — the canonical source of strategy logic that ports replicate in NT-core form |
| Gate-3 | The pre-live promotion gate — code-correctness checks pass (tests + SLBT-replication tolerance ≤5%) |
| OPS Gate | The pre-live operational gate — `OPS_GATE_CHECKLIST.md` 10 items pass |
| WS-1 | Storage tiering workstream (pgBackRest + Parquet, in flight on `Test` branch) |
| WS-2 | Reconciliation refactor workstream (NT Cache as truth, PG as projection — production) |
| WS-3 | CDC translator workstream (canonical NT-core schema in PG — production [3.1.14+]) |
| G3 | Pre-live gates inherited from SL-11 — included in §5 task lists per strategy |
| G4 | Cross-cutting helpers (boot checks, daily-kill, fill handlers) — Phase 1 of §7 |
| G5 | Per-strategy specifics — folded into §5 |
| G6 | Process fixes — §6.4 |
| G7 | Live-strategy retrofit (S1 V1C / V1.2 / S6 / S11) — §5.6-5.9 |
| L1 | Per-port NT-core event handler overrides — §4.2 |
| L2 | Shared fill-handler helpers (`fill_handlers.py`, `daily_kill.py`, `boot_checks.py`) — §4.2 |
| L3 | Shared SDK wiring helper (`nui_pg_wiring.py`) — §4.2 |
| OLM | OrderLifecycleMixin — `strategies/shared/order_lifecycle_mixin.py` |
| PMM | PositionMetadataMixin — `strategies/shared/position_metadata_mixin.py` |
| Hybrid PnL | `position.realized_pnl` (primary) + `(exit-entry)*qty` (shadow), warn on >0.5% divergence — §4.3 |
| Trader prefix | NT-core MessageBus stream naming: `trader-<TRADER_ID>:nautilus_msgbus` — per-strategy isolated stream |
| HEDGING OMS | NT-core order-management mode where LONG and SHORT can coexist on same instrument — required for Binance USDT-M perps |
| `live_trades.id` | UI command routing key (BIGSERIAL int) — operator clicks resolve to this |
| `nt_position_id` | NT execution ownership key (text, e.g. `S4-RALLI-BTC-1-LONG`) — bound to `position_id=` on submit_order |
| CX-/CR-/HI-/ME-/MISS-/NEW- | Finding ID prefixes (cross-cutting / critical / high / medium / canonical-doc-miss / new follow-up) — see Appendix A.1 |

---

_— End of unified plan. Doc reset 2026-05-15. Subsequent edits append-only with timestamps. —_
