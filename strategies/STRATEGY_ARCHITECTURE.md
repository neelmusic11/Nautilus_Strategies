# Strategy Architecture — Three-Layer Reference

> **Status:** living document • **Updated:** 2026-05-18 (Phases 1.1–1.6 + Dynamic Universe 2026-05-18) • **Audience:** strategy authors, NT-V3 platform engineers, anyone porting an SLBT backtest into production • **Companion docs:** [STRATEGY_DEVELOPMENT_GUIDE.md](../docs/STRATEGY_DEVELOPMENT_GUIDE.md), [MIXIN_ORDER.md](shared/MIXIN_ORDER.md), [OPS_GATE_CHECKLIST.md](OPS_GATE_CHECKLIST.md), [docs/SLBT_GATE3_REMEDIATION_2026-05-15.md](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md), [NT-V3 ARCHITECTURE.md §11](../../NT-V3/docs/sys_docs/ARCHITECTURE.md)

This document describes the **production strategy stack** that lives in `/home/neelesh/Nautilus_Strategies/strategies/`. It complements:

- **NT-V3 ARCHITECTURE.md** — the operational shell (UI, persistence, monitoring, NUI bridge, CDC translator) around N strategy processes
- **STRATEGY_DEVELOPMENT_GUIDE.md** — the step-by-step how-to for *writing* a new strategy
- **SLBT_GATE3_REMEDIATION_2026-05-15.md** — the active workstream that drove this architecture

Every claim here is cited to a `file:line` that was read at writing time. Sections are append-only per workstream phase — new modules add a sub-section under §3 (L2) or §4 (L3). The current state is **Phase 1.3 complete** (fixtures, fill_handlers, daily_kill).

---

## Table of Contents

1. [Three-Layer Overview](#1-three-layer-overview)
2. [L1: Strategy class (per-port)](#2-l1-strategy-class-per-port)
3. [L2: Shared helpers](#3-l2-shared-helpers)
   - 3.1 [`fill_handlers.py`](#31-fill_handlerspy-phase-12) (Phase 1.2)
   - 3.2 [`daily_kill.py`](#32-daily_killpy-phase-13) (Phase 1.3)
   - 3.3 [`boot_checks.py`](#33-boot_checkspy-phase-14) (Phase 1.4)
   - 3.4 [`pg_cold_start_preload.py`](#34-pg_cold_start_preloadpy-phase-15) (Phase 1.5)
   - 3.5 [`universe_discovery.py`](#35-universe_discoverypy-dynamic-universe-2026-05-18) (Dynamic Universe 2026-05-18)
4. [L3: SDK wiring helpers](#4-l3-sdk-wiring-helpers) (Phase 1.6)
5. [Test infrastructure](#5-test-infrastructure-phase-11) (Phase 1.1)
6. [Cross-cutting contracts](#6-cross-cutting-contracts)
7. [Audit-driven design history](#7-audit-driven-design-history)
8. [Evidence Index](#8-evidence-index)

---

## 1. Three-Layer Overview

```
┌────────────────────────────────────────────────────────────────────────┐
│                                                                        │
│   L1   Per-strategy code in strategies/SX/SX_NAME_Binance/             │
│        ─────────────────────────────────────────────────────           │
│        • XxxStrategy class (extends Strategy + mixins; see §2.1 MRO)   │
│        • EntryMetadata dataclass (strategy-specific fields)            │
│        • on_start: init mixins + SDK bootstrap (§2.2)                  │
│        • on_bar / on_quote: strategy-specific signal generation        │
│        • Event hook overrides (on_order_filled, on_order_rejected,     │
│          on_order_canceled, on_order_expired, on_order_denied) thin    │
│          wrappers delegating to L2 (§3.1)                              │
│                                                                        │
│                              │ delegate via                            │
│                              ▼                                         │
│                                                                        │
│   L2   Shared event-handler + helper logic in strategies/shared/       │
│        ─────────────────────────────────────────────────────           │
│        • fill_handlers.py        (Phase 1.2 — §3.1)                    │
│            handle_entry_fill / handle_exit_fill                        │
│            handle_rejection / handle_cancel_or_expire                  │
│            _resolve_close_pnl (§4.3 hybrid)                            │
│        • daily_kill.py           (Phase 1.3 — §3.2)                    │
│            get_strategy_realized_pnl_today (PG primary / cache fallback)│
│        • boot_checks.py          (Phase 1.4 — pending)                 │
│        • pg_cold_start_preload.py (Phase 1.5 — pending)                │
│        • universe_discovery.py   (Dynamic Universe 2026-05-18 — §3.5)    │
│            discover_symbols_from_pg / filter_by_rc1                    │
│        • Existing helpers:                                             │
│            hard_floor_stop.py    (catastrophic stop submit/cancel)     │
│            trade_logging.py      (record_open wrapper)                 │
│            position_id.py        (HEDGING PositionId minting)          │
│            sl_gate_mixin.py      (SL gate-stack: G1/G9/G7/REG-V11)    │
│              _sl_on_btc_bar(high, low) — 2 args only                   │
│            order_lifecycle_mixin.py (16-event super()-chain logger)    │
│            position_metadata_mixin.py (metadata keyed by PositionId)   │
│            daily_pnl_kill_mixin.py (threshold-check arithmetic)        │
│                                                                        │
│                              │ delegate via                            │
│                              ▼                                         │
│                                                                        │
│   L3   SDK wiring helpers (strategies/shared/nui_pg_wiring.py)         │
│        ─────────────────────────────────────────────────────           │
│        • init_nui_and_pg(strategy) — Phase 1.6 (pending)               │
│        • register_force_exit_callback(strategy, on_cancel_floor)       │
│                                                                        │
│                              │ delegate via                            │
│                              ▼                                         │
│                                                                        │
│   SDK  /home/neelesh/NT-V3/nui/sdk/  (bind-mounted /app/sdk)           │
│        ─────────────────────────────────────────────────────           │
│        • NautilusUIClient        (client.py:52) — heartbeat/register/  │
│                                  poll/report_open_trade/close_position │
│        • PgTradeWriter           (pg_trade_writer.py:91)               │
│        • pg_marketdata.*         (13 functions for candle/funding warmup)│
│        • NUIBridgeActor          (nui_bridge_actor.py:456, in-process) │
│                                                                        │
│                              │ writes/reads                            │
│                              ▼                                         │
│                                                                        │
│   NT-V3 PLATFORM — PostgreSQL, NT MessageBus, Redis MsgBus, CDC        │
│   translator, NUI Manager dashboard, telegram-relay (see NT-V3         │
│   ARCHITECTURE.md §1-§10 for the full system)                          │
│                                                                        │
└────────────────────────────────────────────────────────────────────────┘
```

`NUIBridgeActor` subscribes to NT order/position events by exact NT
`StrategyId` when the runner can derive it, for example
`events.order.MacheteV8b_NT-S3` and `events.position.MacheteV8b_NT-S3`.
Wildcard `events.order.*` / `events.position.*` is fallback-only. This exact
topic contract is load-bearing for `order_events`, `live_trades` close
writeback, and `cmd:<id>` force-exit projection.

**Layer responsibilities:**

| Layer | Owns | Reads strategy state via | Does NOT do |
|---|---|---|---|
| L1 | strategy-specific signal logic, EntryMetadata fields, event-hook stubs | `self.*` | duplicate L2 logic; reach into NT-V3 platform internals |
| L2 | event-handler dispatch, hybrid PnL, daily-kill query, boot checks, PG warmup | `strategy.*` attributes (cfg, _pg, _nui_client, cache, log, metadata mixin methods) | strategy-specific signal logic; venue API I/O |
| L3 | SDK bootstrap orchestration | `strategy.*` | strategy logic; NUI Manager UI flow |
| SDK | NUI command callbacks, PG INSERT/UPDATE, market-data warmup | DSN env/secret | strategy logic; NT-core internals |

**Trust boundary**: L2/L3 are part of the strategies repo (`strategies/shared/`). SDK lives in `NT-V3/nui/sdk/` and is bind-mounted into strategy containers at `/app/sdk` per `NT-V3/strategies.d/*.yml.example:22`.

**Reuse, not duplication**: L2 helpers exist because S6/S11/SL-08/SL-11 had near-identical 60-100 LoC blocks in their `on_order_filled` handlers (per [SLBT_GATE3_REMEDIATION_2026-05-15.md §4.2](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)). Centralizing in L2 reduces drift risk across 5 SLBT-port strategies.

---

## 2. L1: Strategy class (per-port)

### 2.1 Canonical MRO

Source of truth: [shared/MIXIN_ORDER.md](shared/MIXIN_ORDER.md). Enforced by [shared/tests/test_mixin_mro.py](shared/tests/test_mixin_mro.py).

```python
from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.order_lifecycle_mixin import OrderLifecycleMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin
from nautilus_trader.trading.strategy import Strategy


class MyPortStrategy(
    OrderLifecycleMixin,    # 1. event-hook super()-chain (front-mandatory)
    PositionMetadataMixin,  # 2. attach/detach metadata keyed by PositionId
    SLGateMixin,            # 3. SL gate-stack helpers (port-only)
    DailyPnLKillMixin,      # 4. daily-kill arithmetic (port-only)
    Strategy,               # 5. NT-core base — always last
):
    ...
```

Live strategies (S1, S6, S11) are at varying retrofit stages — see `MIXIN_ORDER.md` per-strategy registry. SLBT ports must use the full 5-class MRO from day one.

### 2.2 on_start sequence (§4.5 contract)

```python
def on_start(self) -> None:
    super().on_start()
    self._init_order_lifecycle()       # OrderLifecycleMixin
    self._init_metadata_mixin()        # PositionMetadataMixin
    self._sl_gates_init()              # SLGateMixin
    self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)  # DailyPnLKillMixin

    # SDK bootstrap (mandatory per §4.5)
    self._pg = PgTradeWriter(strategy_id=self.cfg.nui_strategy_id, venue="BINANCE")
    self._pg.connect()

    self._nui_client = NautilusUIClient(
        strategy_id=self.cfg.nui_strategy_id,
        display_name=self.cfg.nui_display_name,
        version=self.cfg.nui_version,
        mode=("dry" if self.cfg.dry_run else "live"),
        venue="BINANCE",
        initial_equity=self.cfg.initial_equity,
        account_type="futures",
    )
    # Custom callbacks registered BEFORE register() win over SDK defaults via setdefault.
    self._nui_client.set_command_callback("force_exit", self._handle_force_exit_command)
    self._nui_client.register(actor=self)  # advertises caps + queries pre-session PnL

    # Heartbeat timer
    self.clock.set_timer(
        name="nui_heartbeat",
        interval=timedelta(seconds=self.cfg.heartbeat_interval_secs or 180),
        callback=self._nui_heartbeat,
    )
```

### 2.3 L1 event hook stubs (delegate to L2)

```python
def on_order_filled(self, event: OrderFilled) -> None:
    # Distinguish entry vs exit by pending-context lookup. Most strategies
    # can dispatch unconditionally and let L2 figure it out.
    if event.client_order_id.value in self._pending_entry_ctx:
        handle_entry_fill(self, event)
    else:
        handle_exit_fill(self, event)

def on_order_rejected(self, event: OrderRejected) -> None:
    handle_rejection(self, event)

def on_order_denied(self, event: OrderDenied) -> None:
    handle_rejection(self, event)

def on_order_canceled(self, event: OrderCanceled) -> None:
    handle_cancel_or_expire(self, event)

def on_order_expired(self, event: OrderExpired) -> None:
    handle_cancel_or_expire(self, event)
```

This is the L1 contract: **thin stubs**. All persistence, hard-floor management, metadata lifecycle, PnL resolution lives in L2.

---

## 3. L2: Shared helpers

### 3.1 `fill_handlers.py` (Phase 1.2)

**File:** [shared/fill_handlers.py](shared/fill_handlers.py) (296 LoC, commit `421a416`)
**Tests:** [shared/tests/test_fill_handlers.py](shared/tests/test_fill_handlers.py) (23 tests — includes the Phase 1.4 wiring test for `check_commission_currency_on_first_fill`)
**Spec:** [SLBT_GATE3_REMEDIATION §4.2 + §4.3](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)

#### 3.1.1 Public surface

```
handle_entry_fill(strategy, event: OrderFilled) -> Optional[int]
handle_exit_fill(strategy, event: OrderFilled, *, exit_reason="fill") -> tuple[Optional[float], str]
handle_rejection(strategy, event: OrderRejected | OrderDenied) -> None
handle_cancel_or_expire(strategy, event: OrderCanceled | OrderExpired) -> None
_resolve_close_pnl(strategy, event: OrderFilled, meta) -> tuple[float, str]   # §4.3 hybrid
```

#### 3.1.2 Entry-fill flow

```
              ┌────────────────────────────────────────┐
              │  L1: on_order_filled(event)            │
              │   └─ handle_entry_fill(self, event)    │
              └──────────────────┬─────────────────────┘
                                 │
              ┌──────────────────▼─────────────────────┐
              │ pop_pending_entry_context(coid)        │
              │  • Yes → meta from L1's submit_order   │
              │           bookkeeping                  │
              │  • No  → log INFO, return None         │
              │           (out-of-band fill — stale or │
              │            post-restart)               │
              └──────────────────┬─────────────────────┘
                                 │ meta exists
              ┌──────────────────▼─────────────────────┐
              │ attach_metadata(event.position_id.value│
              │                 , meta)                │
              └──────────────────┬─────────────────────┘
                                 │
              ┌──────────────────▼─────────────────────┐
              │ check_commission_currency_on_first_    │ ← Phase 1.4 (§3.3)
              │ fill(strategy, event)  (one-shot)      │
              └──────────────────┬─────────────────────┘
                                 │
              ┌──────────────────▼─────────────────────┐
              │ if cfg.hard_floor_pct > 0:             │
              │   submit_hard_floor_stop(strategy=...,│
              │     instrument_id, direction,          │
              │     entry_price, quantity,             │
              │     position_id=event.position_id,     │
              │     position_key=symbol,               │
              │     floor_pct=cfg.hard_floor_pct,      │
              │     reduce_only=True)                  │
              └──────────────────┬─────────────────────┘
                                 │
              ┌──────────────────▼─────────────────────┐
              │ record_open(strategy._pg, symbol,      │
              │   direction, entry_price, qty,         │
              │   entry_time_ns, strategy_version,     │
              │   month_key, theta, alpha, l_val,      │
              │   is_sharpe, weight, dry_run,          │
              │   nt_position_id=event.position_id.value│
              │ )                                      │
              └──────────────────┬─────────────────────┘
                                 │
              ┌──────────────────▼─────────────────────┐
              │ return pg_row_id (Optional[int])       │
              └────────────────────────────────────────┘
```

`record_open` is a no-op when `strategy._pg is None` (see [trade_logging.py:71](shared/trade_logging.py#L71)), so L1 doesn't need a `if self._pg:` guard.

#### 3.1.3 Exit-fill flow + §4.3 hybrid PnL

```
              ┌────────────────────────────────────────┐
              │  L1: on_order_filled(event)            │
              │   └─ handle_exit_fill(self, event)     │
              └──────────────────┬─────────────────────┘
                                 │
                 ┌───────────────▼───────────────┐
                 │ pop_pending_exit_context(coid)│ (may be absent for
                 │ cancel_hard_floor_stop(symbol)│  operator force-exit)
                 └───────────────┬───────────────┘
                                 │
                 ┌───────────────▼───────────────┐
                 │ meta = detach_metadata(pid)   │
                 │   if None: return (None,      │
                 │   "no_metadata") — exit       │
                 │   without PG write            │
                 └───────────────┬───────────────┘
                                 │ meta exists
                 ┌───────────────▼───────────────────┐
                 │ pnl, source = _resolve_close_pnl( │
                 │   strategy, event, meta)          │
                 │                                   │
                 │   See §3.1.4 hybrid branch tree   │
                 └───────────────┬───────────────────┘
                                 │
                 ┌───────────────▼───────────────────┐
                 │ if strategy._pg is not None:      │
                 │   pnl_pct = compute_pnl_pct(...)  │
                 │            (see §3.1.5)           │
                 │   pg.log_trade_close(             │
                 │     symbol, entry_time_ns,        │
                 │     exit_price, exit_time_ns,     │
                 │     exit_reason, pnl_pct,         │
                 │     nt_position_id, pnl_abs=pnl,  │
                 │     venue_order_id_close,         │
                 │     trade_id_close,               │
                 │     closing_order_id=coid)        │
                 └───────────────┬───────────────────┘
                                 │
                 ┌───────────────▼───────────┐
                 │ return (pnl, source)      │
                 └───────────────────────────┘
```

#### 3.1.4 `_resolve_close_pnl` — §4.3 hybrid PnL decision tree

```
                        post_fill_qty = (cache.position(pid).quantity
                                          if position else 0.0)
                                       │
                          ┌────────────┴────────────┐
                          │                         │
                    > 0 (PARTIAL)              == 0 (FULL exit)
                          │                         │
                          ▼                         ▼
              ┌────────────────────┐  ┌──────────────────────────────┐
              │ pnl = (last_px -   │  │ nt_pnl =                     │
              │  entry_price) *    │  │   position.realized_pnl      │
              │  last_qty *        │  │     .as_double()             │
              │  direction_sign    │  │   if position and            │
              │                    │  │      position.realized_pnl   │
              │ source =           │  │   else None                  │
              │ "arithmetic_       │  │                              │
              │  partial"          │  │ shadow_pnl =                 │
              └────────────────────┘  │   (last_px - entry_price) *  │
                                      │   last_qty * direction_sign  │
                                      │   if meta and                │
                                      │      meta.entry_price        │
                                      │   else None                  │
                                      │                              │
                                      │ if both non-None and         │
                                      │    rel_div > 0.5%:           │
                                      │   log.warning(divergence)    │
                                      │                              │
                                      │ pnl = nt_pnl if nt_pnl is    │
                                      │       not None else          │
                                      │       (shadow_pnl or 0.0)    │
                                      │                              │
                                      │ source = "nt_core"           │
                                      │   if nt_pnl is not None else │
                                      │   "arithmetic_fallback"      │
                                      └──────────────────────────────┘
```

**Why hybrid?**
- NT-core `position.realized_pnl` only stamps on FLAT close ([position.pyx:889-957](file:///home/neelesh/NT-V3/nautilus_core/nautilus_trader/model/position.pyx#L889)). Partial exits would report PnL=0 if we relied on NT-core alone.
- Arithmetic shadow `(exit - entry) * qty * sign` is reliable for partials but doesn't account for commission/funding/rounding.
- Hybrid: trust NT-core when available (FLAT close), fall back to arithmetic shadow (partial), warn on >0.5% divergence to catch commission-currency mismatches per [HI-5 §4.7](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md).

#### 3.1.5 `pnl_pct` computation — equity-aware fallback

```python
equity = getattr(strategy, "_equity", None)
if equity is not None and (equity - pnl) > 0:
    pnl_pct = pnl / (equity - pnl)             # S6 portfolio-relative
else:
    notional = meta.entry_price * abs(last_qty)
    pnl_pct = pnl / notional if notional > 0 else 0.0  # position-relative
```

`pnl_pct` is stored as a fraction (0.025 = +2.5%) per [postgres/init/15_event_triggers.sql:77-78](file:///home/neelesh/NT-V3/postgres/init/15_event_triggers.sql#L77). Two production formulas exist:
- **S6 ATV11** ([AdaptiveTrendV11_NT.py:2339](S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py#L2339)) — portfolio-relative `pnl / (equity - pnl)`
- **S11 NS4DCA** ([Newstrategy4dcaCTL_NT.py:1337](S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py#L1337)) — position-relative `(exit/entry - 1)`

L2 prefers S6 when the strategy maintains `_equity`; otherwise the position-relative fallback. Both write to the same `live_trades.pnl_pct` column — semantic difference matters only for dashboard interpretation.

#### 3.1.6 Rejection vs cancel/expire

| Event | Handler | clear_pending? | notify_rejection? | Log level |
|---|---|---|---|---|
| `OrderRejected` | `handle_rejection` | ✅ | ✅ | WARNING |
| `OrderDenied` | `handle_rejection` | ✅ | ✅ | WARNING |
| `OrderCanceled` | `handle_cancel_or_expire` | ✅ | ❌ | INFO |
| `OrderExpired` | `handle_cancel_or_expire` | ✅ | ❌ | INFO |

`notify_rejection` is lazy-imported from `strategies._binance_error_classifier` inside `handle_rejection` to avoid circular imports (mirrors [S6:2358](S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py#L2358) pattern).

#### 3.1.7 Required strategy attributes (the §4.5 contract surface)

L2 reads from `strategy.*`:

| Attribute | Source | Required for |
|---|---|---|
| `strategy.cache.position(pid)` | NT-core Cache | `_resolve_close_pnl` |
| `strategy.log` | NT Actor | all handlers (warnings, info) |
| `strategy._pg` | SDK bootstrap (§4.5) | PG writes (else no-op) |
| `strategy._nui_client` | SDK bootstrap | unused by fill_handlers directly; SDK paths covered by `record_open` |
| `strategy.cfg.hard_floor_pct` | strategy config | entry hard-floor submit |
| `strategy.cfg.dry_run` | strategy config | `record_open` arg |
| `strategy.cfg.strategy_version` | strategy config | `record_open` arg |
| `strategy.cfg.nui_strategy_id` | strategy config | `notify_rejection` arg |
| `strategy._equity` (optional) | strategy state | portfolio-relative `pnl_pct` |
| PositionMetadataMixin methods | mixin | all handlers (attach/detach/pop_pending) |

---

### 3.2 `daily_kill.py` (Phase 1.3)

**File:** [shared/daily_kill.py](shared/daily_kill.py) (159 LoC, commit `e9625ae`)
**Tests:** [shared/tests/test_daily_kill.py](shared/tests/test_daily_kill.py) (16 tests)
**Spec:** [SLBT_GATE3_REMEDIATION §4.4](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)

#### 3.2.1 Public surface

```
get_strategy_realized_pnl_today(strategy, pg=None, *, now_utc=None) -> float
_utc_today_start_ns(now_utc=None) -> int           # midnight-UTC rollover helper
_query_pg_realized_pnl_since(pg, strategy_id, since_ts_ns) -> float    # raw SQL
_sum_cache_realized_pnl_since(strategy, since_ts_ns) -> float          # cache fallback
_now_utc() -> datetime                              # test-monkeypatchable
```

#### 3.2.2 Decision tree

```
              get_strategy_realized_pnl_today(strategy, pg=None, ...)
                                  │
              ┌───────────────────▼───────────────────┐
              │ if pg is None: pg = strategy._pg       │
              │ today_start_ns = _utc_today_start_ns() │
              └───────────────────┬───────────────────┘
                                  │
                  ┌───────────────┴────────────────┐
                  │                                │
            pg is not None &&             pg is None or not connected
            pg.connected                       │
                  │                            │
                  ▼                            │
       ┌────────────────────────┐              │
       │ try _query_pg_realized │              │
       │   _pnl_since(...)      │              │
       │ except Exception:      │              │
       │   log.warning("PG      │              │
       │     primary failed")   │              │
       │   fall through ────────┼──────────────┤
       └────────────────────────┘              │
                  │                            │
                  ▼                            ▼
            return pg_sum         ┌────────────────────────────┐
                                  │ _sum_cache_realized_pnl_   │
                                  │ since(strategy, today_start│
                                  │ _ns)                       │
                                  │                            │
                                  │ Σ position.realized_pnl    │
                                  │   for p in cache.positions │
                                  │   _closed(strategy_id) if  │
                                  │   p.ts_closed and          │
                                  │   p.ts_closed >= since_ns  │
                                  │   and p.realized_pnl not   │
                                  │   None                     │
                                  └────────────────────────────┘
```

#### 3.2.3 Canonical SQL (the schema-pinned query)

```sql
SELECT COALESCE(SUM(pnl_usdt), 0)
FROM live_trades
WHERE strategy_id = %s
  AND status IN ('closed', 'reconciled_closed')
  AND exit_ts_ns IS NOT NULL
  AND exit_ts_ns >= %s
```

**Three schema invariants pinned by [test_query_sql_uses_canonical_column_and_status_names](shared/tests/test_daily_kill.py):**

| Element | Why this value | Evidence |
|---|---|---|
| `pnl_usdt` column | the realized-PnL column in live_trades; `pnl_abs` is only a PgTradeWriter PARAMETER name, NOT a column | [11_trading_ops_schema.sql:24](file:///home/neelesh/NT-V3/postgres/init/11_trading_ops_schema.sql#L24), [pg_trade_writer.py:261](file:///home/neelesh/NT-V3/nui/sdk/pg_trade_writer.py#L261) |
| `IN ('closed', 'reconciled_closed')` | bridge-healed positions write `reconciled_closed` with valid PnL; the canonical NT-V3 pattern includes both | [nui/manager/pg_trades.py:534](file:///home/neelesh/NT-V3/nui/manager/pg_trades.py#L534), [nui/sdk/client.py:494](file:///home/neelesh/NT-V3/nui/sdk/client.py#L494), [nui_bridge_actor.py:2085](shared/nui_bridge_actor.py#L2085), [hot-tier-trim.sh:122](file:///home/neelesh/NT-V3/scripts/hot-tier-trim.sh#L122), [validate-storage-predicates.sh:130-138](file:///home/neelesh/NT-V3/scripts/validate-storage-predicates.sh#L130) |
| `exit_ts_ns` cutoff | nanosecond-precision timestamp added in this migration | [26_entry_exit_ts_ns.sql](file:///home/neelesh/NT-V3/postgres/init/26_entry_exit_ts_ns.sql) |

**Bug history**: the initial Phase 1.3 impl had `SUM(pnl_abs)` (would have crashed in prod, silently fallen back to cache) and `status = 'closed'` (would have silently undercounted bridge-healed PnL). Both caught by Lens B audit before commit; see commit `e9625ae` message + §7 audit history.

#### 3.2.4 UTC midnight semantics

```python
def _utc_today_start_ns(now_utc: Optional[datetime] = None) -> int:
    if now_utc is None:
        now_utc = _now_utc()
    midnight = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
    return int(midnight.timestamp() * 1e9)
```

- **DST-safe**: UTC has no DST.
- **Cutoff inclusive**: `>= since_ts_ns` — a position closed at exactly 00:00:00.000 UTC counts as "today".
- **Test-overridable**: `_now_utc()` is a module-level indirection; tests monkeypatch it without affecting `datetime.now()` callers elsewhere.

#### 3.2.5 PG primary vs cache fallback comparison

| Aspect | PG primary | Cache fallback |
|---|---|---|
| **Durable across restarts?** | ✅ (PG persists) | ❌ (in-memory; pre-restart closes lost if cache rebuild misses them) |
| **Handles bridge-healed rows** | ✅ (`reconciled_closed` filter) | ❌ (positions removed from cache after `purge_closed_positions`) |
| **Handles dry-run** | n/a (dry-run trades not written) | n/a |
| **Requires PG connection** | ✅ | ❌ |
| **When used** | default (`pg.connected==True`) | PG outage / `connected==False` / `pg is None` |

**Operational implication**: a strategy that's running on a degraded PG (e.g., during failover) keeps making correct daily-kill decisions via cache, then resumes durable PG-based decisions when PG recovers. The warning log on PG exception is the operator's signal that durability is currently degraded.

#### 3.2.6 Operator PnL display contract

For operator-facing PnL, `live_trades` is canonical:

| Row type | Truth source | Display rule |
|---|---|---|
| Closed / reconciled closed | `live_trades.pnl_usdt` written from NT `PositionClosed.realized_pnl` or bridge reconciliation | Count in realized PnL only when `pnl_usdt IS NOT NULL`. |
| Cache-cleanup closed rows | `status='cache_says_closed'` without `exit_price` / `pnl_usdt` | Unknown/unverified close, never zero. Count separately until reconciled. |
| Broker-absent closed rows | Signed Binance position snapshot reports no nonzero venue position for the row's symbol/direction | Close the row as `venue_absent_closed`, zero open uPnL, and leave realized PnL unknown unless an event/log/trade-history writer supplies it. |
| Cross-strategy duplicate owner | Another strategy has a newer open row for the same shared-account symbol/direction | Close the older row in PG as `cross_strategy_duplicate_owner`; do not submit a broker close order. This prevents NUI, graphs, and Telegram from double-counting one Binance aggregate position. |
| Open rows | `current_price` + `upnl_usdt` maintained by `NUIBridgeActor` mark-price updates | Count in open uPnL only when a live mark and uPnL are present. |
| Heartbeat graph uPnL | `strategies.shared.pnl_heartbeat.get_strategy_open_upnl_from_pg()` sums `live_trades` open rows | `equity_snapshots.open_pnl` must match the same strategy-owned open uPnL source used by NUI tables and Telegram. |

If strategy logs show `OrderFilled` / `PositionClosed` but `order_events` is
stale, the bridge did not receive/project the NT event stream. Check the bridge
startup log for the derived `nt_strategy_id` and verify it matches the
strategy-side event `strategy_id`.

Price refresh writers must update both the legacy float columns
(`current_price`, `upnl_usdt`) and their numeric mirrors
(`current_price_num`, `upnl_usdt_num`) in the same statement. NUI and
Telegram prefer the numeric mirrors, so a mark-price fallback that only updates
the float fields can leave the operator display stale even while strategy logs
show live marks.

Strategy heartbeats must not synthesize graph uPnL from a local variable or a
literal zero. The canonical heartbeat call is
`open_pnl=get_strategy_open_upnl_from_pg(self)`, which reads
`COALESCE(upnl_usdt_num, upnl_usdt::numeric)` from PG open rows and explicitly
rolls back the read-only transaction on the non-autocommit PgTradeWriter
connection.

Signed venue snapshots are authoritative only for absence. If Binance reports
no nonzero position for `(symbol, direction)`, a PG-open row must not keep
receiving mark-price uPnL because the broker has no open exposure. If Binance
does report a position, ownership may still be ambiguous on a shared account,
so the bridge must not infer per-strategy ownership from that aggregate alone.
When two strategy rows claim the same symbol/direction on the same account, the
newer open row is the owner of the current broker aggregate; older peer rows are
closed in PG as `cross_strategy_duplicate_owner` before `venue_present` can keep
them alive. This is an accounting correction only, not a trade command.

Strategy rows intentionally report strategy-owned PnL from entry, exit, size,
and live mark. Binance account income (`REALIZED_PNL`, `COMMISSION`,
`FUNDING_FEE`) is the broker ledger and can differ on a shared account because
Binance calculates against the aggregate account-side position basis. Fees and
funding should be shown as broker-ledger context, not force-adjusted into
per-strategy open rows.

`NUIBridgeActor._seed_mark_price_subscriptions()` must combine cache-open
positions and PG-open `live_trades` rows. The PG scan is supplemental, not a
fallback only used when the cache is empty; otherwise a strategy with one cached
position can leave other PG-open symbols unpriced after restart. NUI and
Telegram must show missing open marks as `unknown`/unpriced and include quality
counts instead of coercing missing PnL to `0.00`.

---

### 3.3 `boot_checks.py` (Phase 1.4)

**File:** [shared/boot_checks.py](shared/boot_checks.py) (commit `4ba3a4b`, 187 LoC)
**Tests:** [shared/tests/test_boot_checks.py](shared/tests/test_boot_checks.py) (17 tests)
**Spec:** [SLBT_GATE3_REMEDIATION §4.7 + HI-5](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)

#### 3.3.1 The hazard (HI-5)

Binance "BNB burn" enrollment makes commissions charged in BNB at a ~25% discount. NT-core's `Position.realized_pnl` at [position.pyx:889-957](file:///home/neelesh/NT-V3/nautilus_core/nautilus_trader/model/position.pyx#L889) only deducts commission when `commission.currency == settlement.currency`. Mismatch → `realized_pnl` silently overstates profitability across the entire strategy session, which feeds into:
- §4.3 hybrid PnL `nt_core` branch (Phase 1.2) — `live_trades.pnl_usdt` overstated
- §4.4 daily-kill SQL sum (Phase 1.3) — daily realized PnL overstated, possibly missing a halt that should have fired
- Dashboard / Telegram alerts — operators see wrong numbers

Defense-in-depth: BOTH a preflight check (catch the config issue at startup) AND a first-fill check (catch operator drift mid-session).

#### 3.3.2 Public surface

```
BootCheckError(Exception)
    raised by preflight checks when account state is incompatible
    with strategy assumptions and no operator override has been granted.

assert_bnb_burn_disabled(
    fetch_bnb_burn_status: Callable[[], Mapping[str, Any]],
    *, allow_override: bool = False,
) -> None
    Preflight (call from on_start). Raises BootCheckError if either
    spotBNBBurn or interestBNBBurn is true and allow_override is False.

check_commission_currency_on_first_fill(strategy, event) -> None
    First-fill check (auto-wired in L2 handle_entry_fill). One-shot
    log.error on commission/settlement currency mismatch. Does NOT
    raise — mid-trade crash is worse than silently wrong accounting.
```

#### 3.3.3 Preflight decision tree

```
                    assert_bnb_burn_disabled(fetch, *, allow_override=False)
                                       │
              ┌────────────────────────▼────────────────────────┐
              │ response = fetch()                              │
              │  • caller owns HTTP + signing                   │
              │  • fetch exceptions propagate (caller decides   │
              │    retry vs fatal)                              │
              └────────────────────────┬────────────────────────┘
                                       │
                  ┌────────────────────┼────────────────────┐
                  │                    │                    │
        response has                response has        response is a
        {"code", "msg"}             spot/interest       success dict
            keys                      flags
                  │                    │                    │
                  ▼                    │                    │
       ┌────────────────────┐          │                    │
       │ raise BootCheckError│          │                    │
       │ (auth/rate-limit   │          │                    │
       │  error — do NOT    │          │                    │
       │  silently pass)    │          │                    │
       └────────────────────┘          │                    │
                                       └────────┬───────────┘
                                                ▼
                       ┌────────────────────────────────────┐
                       │ spot_enrolled = response.get(      │
                       │   "spotBNBBurn", False)            │
                       │ interest_enrolled = ... same       │
                       └────────────────────────────────────┘
                                                │
                          ┌─────────────────────┴──────────────────────┐
                          │                                            │
                  neither enrolled                          at least one enrolled
                          │                                            │
                          ▼                                            │
                ┌─────────────────┐                  ┌─────────────────┴────────────────┐
                │ return (happy)  │                  │                                  │
                └─────────────────┘            allow_override=False              allow_override=True
                                                     │                                  │
                                                     ▼                                  ▼
                                           ┌─────────────────────┐          ┌──────────────────────┐
                                           │ raise BootCheckError│          │ log.warning(...) +   │
                                           └─────────────────────┘          │ return (proceed)     │
                                                                            └──────────────────────┘
```

#### 3.3.4 First-fill check — auto-wired in `fill_handlers.handle_entry_fill`

The Phase 1.2 entry-fill flow (see §3.1.2) now includes the commission-currency check between `attach_metadata` and the hard-floor / `record_open` calls:

```
              ┌──────────────────────────────────────┐
              │ attach_metadata(pid_value, meta)     │
              └────────────────────┬─────────────────┘
                                   │
              ┌────────────────────▼─────────────────┐
              │ check_commission_currency_on_first_  │ ← Phase 1.4 wiring
              │ fill(strategy, event)                │
              │  • one-shot via _commission_ccy_     │
              │    checked sticky flag               │
              │  • log.error on mismatch (no raise)  │
              └────────────────────┬─────────────────┘
                                   │
              ┌────────────────────▼─────────────────┐
              │ submit_hard_floor_stop(...)          │
              │   if cfg.hard_floor_pct > 0          │
              └──────────────────────────────────────┘
                                   │
                                   ▼
                          record_open(...)
```

All 5 SLBT-port strategies inherit the check for free — no per-strategy L1 wiring required. The check fires exactly once per strategy session (`_commission_ccy_checked` sticky flag), so subsequent fills incur no extra cost.

#### 3.3.5 The fetch callable contract

`assert_bnb_burn_disabled` takes a `Callable[[], Mapping[str, Any]]` rather than a concrete `api_client`. Rationale:
- **Decouples L2 from the HTTP-client transition** — strategies on the legacy [strategies/shared/signing.py](shared/signing.py) and strategies that migrate to NT-core's `BinanceHttpClient` (Phase 3.1.17 epic per [feedback_nt_v3_operating_standards](../../.claude/projects/-home-neelesh/memory/feedback_nt_v3_operating_standards.md)) both work without L2 changes.
- **Testability** — tests pass a `lambda: {...}` returning a deterministic response without mocking HTTP.

Caller responsibilities:
- HTTP + signing (HMAC-SHA256 or Ed25519)
- Timestamp / `recvWindow` / `X-MBX-APIKEY` header per [Binance docs](https://binance-docs.github.io/apidocs/spot/en/#bnb-burn-status-user_data)
- Rate-limit handling (caller's 429-retry logic if any)
- JSON parsing — boolean values must arrive as Python `True`/`False`, not strings (Python's `bool("false")` is `True`)

#### 3.3.6 Why log ERROR (not raise) on first-fill mismatch?

By the time the first fill arrives, the strategy has live orders in flight. Crashing mid-trade is worse than continuing with silently-wrong commission accounting:

| Behavior | Effect on open positions | Operator recovery |
|---|---|---|
| Log ERROR, continue | Existing positions managed normally; new fills accounted (slightly wrong) | Operator sees ERROR in Telegram/logs, can halt + reconcile manually |
| Raise mid-trade | Strategy container crashes; orders left in unknown state; NUIBridgeActor must reconcile from venue | Recovery requires investigating crash + reconcile cycle |

The preflight is the "raise" tier; the first-fill is the "log loudly + degrade gracefully" tier.

#### 3.3.7 Required strategy attributes (the first-fill check surface)

| Attribute | Source | Required for |
|---|---|---|
| `strategy.cfg.settlement_currency` | strategy config (defaults to "USDT" if missing) | comparison target |
| `strategy.log.error(...)` | NT Actor | the mismatch warning |
| `strategy._commission_ccy_checked` | created on first call (sticky bool) | one-shot semantics |
| `event.commission.currency` | `OrderFilled` from NT exec engine | source value being checked |

If `strategy.cfg` is `None` or missing `settlement_currency`, the default `"USDT"` applies — appropriate for the current SLBT fleet which is all Binance USDT-M perps. Future non-USDT ports (e.g., coin-M) MUST set `cfg.settlement_currency` explicitly to opt out of the default.

---

### 3.4 `pg_cold_start_preload.py` (Phase 1.5)

**File:** [shared/pg_cold_start_preload.py](shared/pg_cold_start_preload.py) (commit `61a5208`, 202 LoC)
**Tests:** [shared/tests/test_pg_cold_start_preload.py](shared/tests/test_pg_cold_start_preload.py) (16 tests)
**Spec:** [SLBT_GATE3_REMEDIATION §4.6](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)

#### 3.4.1 What it replaces

Strict drop-in replacement for [shared/cold_start_preload.py:26 `preload_indicators_from_sqlite`](shared/cold_start_preload.py#L26). Strategies swap their on_start warmup call by changing only the DSN argument and the function name:

```python
# Before (SQLite path):
preload_indicators_from_sqlite(
    db_path=cfg.db_path,
    bar_specs={("BTCUSDT", "1h"): 200},
    bar_callback=self._on_warmup_bar,
)

# After (PG path):
preload_indicators_from_pg(
    dsn=cfg.pg_marketdata_dsn,
    bar_specs={("BTCUSDT", "1h"): 200},
    bar_callback=self._on_warmup_bar,
)
```

Both functions:
- Take the same `bar_specs: Mapping[(symbol, timeframe), max_bars]` shape
- Take the same `bar_callback(symbol, timeframe, bar_dict)` signature
- Pass an 8-key `bar_dict` (`symbol`, `timeframe`, `ts_ns`, `open`, `high`, `low`, `close`, `volume`)
- Return the same `dict[(symbol, timeframe), int]` (per-pair bar counts)
- Support the same kwargs: `end_ts_ns`, `timeout_sec`, `progress_cb`
- Replay bars in ascending ts order

#### 3.4.2 Public surface

```
preload_indicators_from_pg(
    dsn,
    bar_specs,
    bar_callback,
    *,
    venue="BINANCE",
    end_ts_ns=None,
    timeout_sec=600.0,
    progress_cb=None,
) -> dict[(symbol, timeframe), int]
```

#### 3.4.3 Replay flow

```
              preload_indicators_from_pg(dsn, bar_specs, bar_callback, ...)
                                 │
              ┌──────────────────▼──────────────────┐
              │ if load_candles_warmup is None:     │ ← /app/sdk not mounted
              │     raise RuntimeError              │
              │ if end_ts_ns is not None:           │ ← SDK has no ts cutoff
              │     raise ValueError                │   yet; use SQLite for
              │ started = time.monotonic()          │   backtest replay
              └──────────────────┬──────────────────┘
                                 │
              ┌──────────────────▼──────────────────┐
              │ for (sym, tf), max_bars in          │
              │ bar_specs.items():                  │
              │   result = load_candles_warmup(     │
              │     dsn=dsn, symbols=[sym],         │ ← one SDK call per pair
              │     venue=venue, timeframe=tf,      │   (simpler than batching;
              │     max_bars=max_bars)              │   negligible for 2-6 pairs)
              │   df = result.get(sym)              │
              │   if df is None or len(df)==0:      │
              │     counts[(sym, tf)] = 0           │
              │     continue                        │
              └──────────────────┬──────────────────┘
                                 │
              ┌──────────────────▼──────────────────┐
              │ for idx, row in df.iterrows():      │
              │   if elapsed > timeout_sec:         │ ← matches SQLite L96-100
              │     raise TimeoutError              │
              │   bar = {symbol, timeframe, ts_ns,  │
              │     open, high, low, close, volume} │
              │   bar_callback(sym, tf, bar)        │
              │   if progress_cb and (idx+1) %      │ ← matches SQLite L103-104
              │     100 == 0:                       │
              │     progress_cb(sym, tf, idx+1, n)  │
              │ if progress_cb and n > 0:           │
              │   progress_cb(sym, tf, n, n)        │ ← final completion signal
              └──────────────────┬──────────────────┘
                                 │
              ┌──────────────────▼──────────────────┐
              │ return counts (complete mirror of   │
              │   bar_specs keys, value=actual N)   │
              └─────────────────────────────────────┘
```

#### 3.4.4 SQLite ↔ PG parity matrix

| Aspect | SQLite variant | PG variant | Notes |
|---|---|---|---|
| `bar_specs` shape | `dict[(sym, tf), int]` | identical | drop-in |
| `bar_callback` signature | `(sym, tf, bar) -> None` | identical | drop-in |
| `bar` dict keys | 8: symbol, timeframe, ts_ns + OHLCV | identical (audit-fixed; initial impl had 6) | strict parity |
| Return shape | `dict[(sym, tf), int]` | identical | drop-in |
| `end_ts_ns` cutoff | implemented (SQL `WHERE ts_ns < ?`) | **raises ValueError** | SDK has no ts cutoff; fail loud not silent |
| `timeout_sec` enforcement | wall-clock per-bar check | identical | audit-fixed |
| `progress_cb` callback | every 100 bars + final | identical | audit-fixed |
| Empty input → empty output | `{}` | `{}` | edge case |
| PG row ordering | n/a | trusts SDK's `ORDER BY ts ASC` (no re-sort); test pins the trust boundary | docs the contract |
| Conditional sdk import | n/a | `try/except ImportError` for host-vs-container compat | tests can monkeypatch |

#### 3.4.5 Why per-pair SDK calls (not batched)

The SDK's `load_candles_warmup(dsn, symbols: list[str], venue, timeframe, max_bars)` accepts a multi-symbol list. The wrapper iterates per-pair (single-symbol calls) instead of batching because:
- The wrapper's `bar_specs` allows different `max_bars` per pair — batching would require over-fetch + per-symbol post-trim
- SLBT-scope pair counts are 2-6 per strategy — 6 PG queries × ~50ms ≈ 300ms warmup, negligible
- Per-pair semantics are simpler to test + reason about

For future ports with N > 20 pairs, the per-pair iteration becomes an optimization opportunity (documented limitation; not a correctness bug).

#### 3.4.6 Required strategy attributes / cfg fields

```python
# In core/config.py
@dataclass
class SXConfig:
    pg_marketdata_dsn: str = ""  # POSTGRES_DSN_FILE secret value
    # ... legacy SQLite path field stays as deprecated for one release cycle:
    db_path: str = ""  # deprecated; remove after migration
```

The DSN is resolved per [SDK DSN-priority at client.py:105-127](file:///home/neelesh/NT-V3/nui/sdk/client.py#L105): `db_path` field if it starts with `postgresql://`, else `POSTGRES_DSN` env, else `POSTGRES_DSN_FILE` secret.

#### 3.4.7 The conditional `sdk` import

```python
try:
    from sdk.pg_marketdata import load_candles_warmup
except ImportError:
    load_candles_warmup = None  # tests monkeypatch this name
```

`sdk` lives at `/app/sdk` in the strategy container (bind-mounted per `NT-V3/strategies.d/*.yml.example:22`) and is NOT pip-installed on the host. The conditional import:
- Lets tests monkey-patch `pg_cold_start_preload.load_candles_warmup` via module-level `setattr`
- Lets the module import successfully on the host (where pytest runs)
- Raises `RuntimeError` at first call when `None`, giving a clear "container misconfigured" message instead of an opaque `ImportError`

---

### 3.5 `universe_discovery.py` (Dynamic Universe 2026-05-18)

**File:** [shared/universe_discovery.py](shared/universe_discovery.py)
**Tests:** [shared/tests/test_universe_discovery.py](shared/tests/test_universe_discovery.py) (5 tests)
**Plan doc:** `WIKI/deployment/DYNAMIC_UNIVERSE_PLAN_2026-05-18.md`
**Reference:** [shared/UNIVERSE_DISCOVERY.md](shared/UNIVERSE_DISCOVERY.md)

#### 3.5.1 What it replaces

Removes per-strategy `_discover_universe_from_db()` methods (e.g. the one in S7).
All futures strategies now call the shared module from `on_start`. S11 (SPOT)
cannot use PG discovery — PG candles table covers FUTURES only.

#### 3.5.2 Public surface

```
read_pg_dsn() -> str
    DSN resolution: /run/secrets/pg_strategy_dsn → POSTGRES_DSN_FILE env → POSTGRES_DSN env.
    Returns "" if nothing configured.    (universe_discovery.py:31)

discover_symbols_from_pg(dsn="", venue="BINANCE", timeframe="1h") -> set[str]
    Queries PG candles hypertable (FUTURES only) for distinct active symbols.
    Removes hard blacklist: {"LUNA", "LUNC", "USTC"}.
    Returns empty set on ImportError (sdk unavailable) or PG failure.
    sdk import guarded try/except → None (same as pg_cold_start_preload.py).
                                         (universe_discovery.py:68)

filter_by_rc1(dsn, symbols, min_history_months, ...) -> list[str]
    Phase 2 stub — no-op when min_history_months <= 0 (all strategies: rc1_enabled=false).
    Full RC1 filter deferred: requires instrument_listing_dates PG table not yet built.
    Fail-open on PG failure.             (universe_discovery.py:112)
```

#### 3.5.3 on_start integration pattern

```python
# Pattern from S2:ZvwapStrategy_NT.py:356 / S3:MacheteV8b_NT.py:357 (identical shape)
if not self.cfg.universe:
    from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1
    _raw = discover_symbols_from_pg()                        # PG-backed; fail-open → empty set
    if not _raw:
        raise RuntimeError("[SX] Universe discovery returned 0 symbols — aborting on_start")
    if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
        syms = filter_by_rc1(dsn, sorted(_raw), self.cfg.min_history_months)
    else:
        syms = sorted(_raw)
else:
    syms = list(self.cfg.universe)       # non-empty YAML list bypasses PG discovery
```

`universe: []` in the YAML → PG-discovered. Non-empty → explicit list. Explicit list
is the debug/override escape hatch.

#### 3.5.4 Data source constraint

PG candles table covers **Binance FUTURES only**. `discover_symbols_from_pg` must
never be called in a SPOT strategy's `on_start`. S11 resolves its universe from
`core/config.py UNIVERSE` list (`Newstrategy4dcaCTL_NT.py:560–564`).

#### 3.5.5 Hard blacklist

```python
_HARD_BLACKLIST = frozenset({"LUNA", "LUNC", "USTC"})  # universe_discovery.py:55
```

Unconditional pre-filter. Protects against stale PG rows or misconfigured G9
thresholds for collapsed/depegged tokens.

#### 3.5.6 Per-strategy G9 calibration

G9 is applied per-entry at bar time (not at startup discovery). The discovery step
returns all FUTURES symbols; G9 gates low-volume symbols dynamically.

| Strategy | Slot | Timeframe | G9 threshold | Calibrated universe |
|---|---|---|---|---|
| VisionDonchianChand | S7 | 1h | **$2M/day** | ~291 symbols |
| MacheteV8b | S3 | 15m+1h | **$5M/day** | ~185 symbols |
| ZvwapStrategy | S2 | 5m | **$5M/day** | ~185 symbols |
| ElliotV5HO-5m | S8 | 5m | **$5M/day** | ~185 symbols |
| ns4dca CTL | S11 | 5m SPOT | $1M/day (runtime only) | explicit list |

Calibration date: 2026-05-18.

G9 fail-open during warmup: all strategies return `True` (allow entry) when volume
buffer has < 1 full day of bars (`ZvwapStrategy_NT.py:785`, `MacheteV8b_NT.py:1114`,
`VisionDonchianChand_NT.py:1445`, `ElliotV5HO_5m_NT.py:571`).

#### 3.5.7 G7 sort key — per-strategy difference

G7 signal queue: signals are queued per bar and flushed next bar sorted by volume
descending. Sort key differs by strategy:

- **S7**: raw base-currency volume `v` (`VisionDonchianChand_NT.py:806`)
- **S2/S3/S8**: `close × volume` (USDT notional) — cross-symbol comparability

---

## 4. L3: SDK wiring helpers

**File:** [shared/nui_pg_wiring.py](shared/nui_pg_wiring.py) (commit `de3ecb2`, 256 LoC)
**Tests:** [shared/tests/test_nui_pg_wiring.py](shared/tests/test_nui_pg_wiring.py) (18 tests)
**Spec:** [SLBT_GATE3_REMEDIATION §4.5 + user-decision Q1](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)

### 4.1 What L3 collapses

The L3 module collapses the §4.5 per-strategy SDK-bootstrap boilerplate into TWO calls. Without L3, every SLBT-port strategy's `on_start` would duplicate ~25 lines of code. With L3, the on_start SDK section is:

```python
def on_start(self) -> None:
    super().on_start()
    self._init_order_lifecycle()
    self._init_metadata_mixin()
    self._sl_gates_init()
    self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)
    # ... strategy-specific state setup ...

    # L3 SDK bootstrap — two calls replace 25+ lines of boilerplate
    init_nui_and_pg(self)
    register_force_exit_callback(self)
```

### 4.2 Public surface

```
init_nui_and_pg(strategy) -> None
    Creates strategy._pg (PgTradeWriter, connected), strategy._nui_client
    (NautilusUIClient, registered with default force_exit callback).
    Schedules nui_heartbeat timer. Validates strategy._nui_heartbeat
    method exists.

register_force_exit_callback(
    strategy,
    *,
    on_cancel_floor: Optional[Callable[(strategy, symbol), None]] = None,
    on_pre_close: Optional[Callable[(strategy, payload), None]] = None,
) -> None
    Replaces the default force_exit callback (registered by
    init_nui_and_pg) with a customized version. Use on_cancel_floor to
    override the default cancel_hard_floor_stop behavior, or on_pre_close
    to hook a state-snapshot / observability point between cancel and SDK
    close.

_build_force_exit_callback(strategy, *, on_cancel_floor, on_pre_close)
    Internal helper that returns the actual callable. Single source of
    truth for callback shape; used by both init_nui_and_pg (defaults)
    and register_force_exit_callback (overrides).
```

### 4.3 init_nui_and_pg flow

```
                init_nui_and_pg(strategy)
                          │
              ┌───────────▼───────────────────────────────┐
              │ if NautilusUIClient is None or            │
              │    PgTradeWriter is None:                 │
              │   raise RuntimeError("sdk.* not          │
              │     available")                          │
              └───────────┬───────────────────────────────┘
                          │
              ┌───────────▼───────────────────────────────┐
              │ 1) strategy._pg = PgTradeWriter(           │
              │      strategy_id=cfg.nui_strategy_id,      │
              │      venue="BINANCE")                      │
              │    strategy._pg.connect()                  │
              └───────────┬───────────────────────────────┘
                          │
              ┌───────────▼───────────────────────────────┐
              │ 2) strategy._nui_client = NautilusUIClient(│
              │      strategy_id, display_name, version,   │
              │      mode=(dry|live), venue="BINANCE",     │
              │      initial_equity, account_type="futures"│
              │    )                                       │
              └───────────┬───────────────────────────────┘
                          │
              ┌───────────▼───────────────────────────────┐
              │ 3) set_command_callback("force_exit",      │
              │       _build_force_exit_callback(strategy))│ ← BEFORE register
              │    SDK's set_actor_ref will setdefault     │   so default wins
              │    later, but our callback already exists  │   setdefault race
              │    so it's preserved per §4.5 invariant.   │   (client.py:1354)
              └───────────┬───────────────────────────────┘
                          │
              ┌───────────▼───────────────────────────────┐
              │ 4) strategy._nui_client.register(           │
              │      actor=strategy)                       │ ← AFTER callback
              │    SDK does UPSERT strategies row,         │   registration
              │    queries pre-session realized_pnl,       │   so our default
              │    set_actor_ref wires reduce_position /   │   force_exit
              │    resubmit_order defaults via setdefault. │   stays put
              └───────────┬───────────────────────────────┘
                          │
              ┌───────────▼───────────────────────────────┐
              │ 5) if not hasattr(strategy, "_nui_         │ ← audit fix:
              │      heartbeat") or not callable(...):    │   validate
              │      raise RuntimeError                    │   AT WIRING TIME
              │    interval = cfg.heartbeat_interval_secs  │   (not 180s later
              │               or 180  (matches §4.5)       │   when timer fires)
              │    clock.set_timer(name="nui_heartbeat",  │
              │      interval=timedelta(seconds=interval),│
              │      callback=strategy._nui_heartbeat)    │
              └────────────────────────────────────────────┘
```

### 4.4 SDK ordering invariant — why the order matters

`client.set_command_callback` at [client.py:1314](../../NT-V3/nui/sdk/client.py#L1314) uses **direct assignment** (`self._cmd_callbacks[command] = callback`). But `client.set_actor_ref` (called from inside `register(actor=...)`) at [client.py:1328-1354](../../NT-V3/nui/sdk/client.py#L1328) uses **setdefault** to wire its defaults — first-registered wins.

So the §4.5 ordering invariant is:

```
   set_command_callback("force_exit", custom_fn)   ← direct assignment
                          │
                          ▼
   register(actor=self)                            ← internally calls set_actor_ref
       │
       └─ set_actor_ref(actor)
              │
              └─ _cmd_callbacks.setdefault("force_exit", default_fn)
                                                            │
                                                            └─ NO-OP because
                                                               custom already
                                                               registered
```

If we registered the custom callback AFTER `register()`, `set_actor_ref` would have already setdefault'd the SDK default — but `set_command_callback` uses assignment, so the override would still take. Both orderings work for **calling** the callback. The pre-`register` ordering matters only for what the SDK observes during its own initialization (capability flags, etc.).

### 4.5 register_force_exit_callback override flow

```
       init_nui_and_pg(strategy)
            │
            └─ default _build_force_exit_callback(strategy) registered for force_exit
                                                                    │
                                                                    ▼
            └─ register(actor=strategy) — set_actor_ref setdefault is a no-op
                                                                    │
                                                                    ▼
       register_force_exit_callback(strategy, on_cancel_floor=fn)
            │
            └─ _build_force_exit_callback(strategy, on_cancel_floor=fn)
                                                                    │
                                                                    ▼
            └─ set_command_callback("force_exit", new_cb)  ← REPLACES default
                                                              (direct assignment)
```

Custom force_exit behavior:
- **`on_cancel_floor=fn(strategy, symbol)`** — override the default `cancel_hard_floor_stop(strategy=..., position_key=symbol)`. Use when the strategy tracks hard-floors by position_id instead of symbol.
- **`on_pre_close=fn(strategy, payload)`** — observation hook fired AFTER hard-floor cancel + BEFORE the SDK close. Use for state snapshots, structured logging, or cross-cutting metrics without intruding on the close path.

### 4.6 The force_exit callback shape

```python
def _force_exit_cb(payload: dict) -> None:
    # 1) Resolve trade_id from dashboard or legacy key
    trade_id_or_all = payload.get("tradeid", payload.get("trade_row_id"))
    symbol = payload.get("symbol")

    # 2) Cancel hard-floor stop (default or overridden)
    if symbol:
        (on_cancel_floor or cancel_hard_floor_stop)(strategy, symbol)

    # 3) Optional pre-close hook
    if on_pre_close is not None:
        on_pre_close(strategy, payload)

    # 4) Delegate to SDK close
    if trade_id_or_all == "all":
        strategy._nui_client.close_all_positions(order_type="market")
    else:
        strategy._nui_client.close_position(
            trade_id=int(trade_id_or_all), order_type="market"
        )
```

**`tradeid` vs `trade_row_id` fallback**: the NUI Manager sends `tradeid` in most code paths but `trade_row_id` in legacy paths (verified at [manager.py:1564](../../NT-V3/nui/manager/manager.py#L1564) `cmd_payload["trade_row_id"] = trade_row_id`). The fallback `payload.get("tradeid", payload.get("trade_row_id"))` handles both. If both are absent, `int(None)` crashes — by design (malformed command should fail loudly, not silently swallow).

### 4.7 Required strategy attributes / cfg fields

| Attribute | Source | Required by |
|---|---|---|
| `cfg.nui_strategy_id` | strategy config | PgTradeWriter + NautilusUIClient + telegram routing |
| `cfg.order_id_tag` | runner effective config | NT-core ClientOrderId namespace + journal/order attribution |
| `cfg.nui_display_name` | strategy config | dashboard display |
| `cfg.nui_version` | strategy config | SDK registration audit log |
| `cfg.dry_run` | strategy config | NUI mode ("dry" vs "live") |
| `cfg.initial_equity` | strategy config | NUI pre-session PnL baseline |
| `cfg.heartbeat_interval_secs` (optional) | strategy config | falls back to 180 via `or` |
| `strategy._nui_heartbeat(self, _)` | strategy method | clock timer callback (validated at wiring time) |
| `strategy.clock.set_timer(...)` | NT Actor | scheduling primitive |

`order_id_tag` is a deployment-critical identity field, not cosmetic metadata.
It namespaces NT-core generated ClientOrderIds as
`O-YYYYMMDD-HHMMSS-NT-<TAG>-<SEQ>` so order, entry, exit, and journal records
cannot collide between strategies. The 2026-07-15 fleet hardening pass verified
the six active deployed strategies as `AT`, `N4`, `S3`, `S4`, `S5`, and `S8`.
The runner can derive tags for future `sNN_...` strategy ids from the leading
slot token, but any new nonstandard strategy id must still be checked for a
unique explicit or derived `order_id_tag` before deployment.

### 4.8 Conditional `sdk` imports — same pattern as Phase 1.5

```python
try:
    from sdk.client import NautilusUIClient
except ImportError:
    NautilusUIClient = None

try:
    from sdk.pg_trade_writer import PgTradeWriter
except ImportError:
    PgTradeWriter = None
```

Both names live at module scope so tests can monkeypatch with stubs. `init_nui_and_pg` raises a clear `RuntimeError` if either is `None` — production strategy containers always have both bind-mounted at `/app/sdk`.

---

## 5. Test infrastructure (Phase 1.1)

**Files:** [shared/tests/_fixtures.py](shared/tests/_fixtures.py), [shared/tests/conftest.py](shared/tests/conftest.py)
**Spec:** [ME-15 in SLBT_GATE3_REMEDIATION §A.1](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md)
**Commit:** `7cb9b51`

### 5.1 OrderEvent factories — real NT-core constructors, not Mock

```
make_order_filled(*, last_qty, last_px, order_side, ...)   -> OrderFilled
make_order_rejected(*, reason, ...)                        -> OrderRejected
make_order_canceled(*, ...)                                -> OrderCanceled
make_order_expired(*, ...)                                 -> OrderExpired
make_order_denied(*, reason, ...)                          -> OrderDenied
```

**HEDGING-correct by default**: `BUY` auto-mints LONG-suffixed PositionId, `SELL` auto-mints SHORT-suffixed, via [build_hedging_position_id](shared/position_id.py#L35) which encodes the Binance adapter contract at [adapters/binance/common/enums.py:666-671](file:///home/neelesh/NT-V3/nautilus_core/nautilus_trader/adapters/binance/common/enums.py#L666). Tests don't have to remember the suffix rule; the factory enforces it.

**Monotonic counters**: `_client_order_counter` / `_trade_counter` ensure repeated factory calls within one test yield unique IDs. Reset per-test via [conftest.py autouse fixture](shared/tests/conftest.py) so test execution order doesn't affect counter values.

### 5.2 StubPosition + StubCache + paired-fill helper

```
@dataclass StubPosition  — mirrors Position attributes L2 reads
make_position_stub(side, post_fill_qty, avg_px_open, realized_pnl_usdt, ts_opened, ...)

@dataclass StubCache  — mirrors Cache.position(pid) / positions_closed / positions_open
make_cache_stub(*positions, closed=[...], open_=[...])

make_close_fill_with_position(side, entry_price, exit_price, pre_fill_qty, post_fill_qty, ...)
    -> (OrderFilled, StubPosition)  — paired with shared position_id
```

The paired helper exists because `_resolve_close_pnl` reads BOTH the OrderFilled event AND `cache.position(event.position_id)` — partial-vs-full branch testing requires controlling both, atomically bound to the same PositionId.

### 5.3 StrategyStub — §4.5 bootstrap surface

```python
StrategyStub(cache=..., cfg=..., pg=..., nui_client=..., log=..., strategy_id=...)

  # PositionMetadataMixin surface
  .register_pending_entry(coid, metadata)
  .register_pending_exit(coid, symbol)
  .pop_pending_entry_context(coid)
  .pop_pending_exit_context(coid)
  .clear_pending_order(coid)
  .attach_metadata(pid, metadata)
  .detach_metadata(pid)
  .get_metadata(pid)

  # SDK-bootstrap surface
  .cache        # StubCache
  .cfg          # _StrategyStubCfg dataclass
  ._pg          # _PgRecorder (or None)
  ._nui_client  # opaque
  .log          # real Python Logger
  .id           # StrategyId
```

**Not implemented** on `StrategyStub`: `order_factory`, `submit_order`, `cache.instrument`. Tests using `submit_hard_floor_stop` / `cancel_hard_floor_stop` monkeypatch them at the import site in `fill_handlers` instead.

---

## 6. Cross-cutting contracts

### 6.1 Dual-key contract (operator commands vs NT execution)

Per [SLBT_GATE3_REMEDIATION §4.10](../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md):

| Key | Type | Purpose | Owner |
|---|---|---|---|
| `live_trades.id` | `BIGSERIAL` int | UI command routing (dashboard click) | PG auto-assigned |
| `nt_position_id` | text e.g. `S4-RALLI-BTC-1-LONG` | NT execution ownership (`position_id=` on submit_order) | strategy via `build_hedging_position_id` |

L2 always passes `nt_position_id` to `record_open` and `log_trade_close` so the two keys stay bound. Operator force-exit resolves `live_trades.id` → `nt_position_id` via the SDK's `client.close_position(trade_id=...)` which internally uses `nt_position_id` for `submit_order`.

### 6.2 PositionMetadataMixin contract — what L2 expects in `meta`

Per [position_metadata_mixin.py](shared/position_metadata_mixin.py):

- `meta` is a strategy-specific dataclass returned by the strategy's `_metadata_class()` override.
- L2 requires: `meta.direction: str` ("long"|"short"), `meta.entry_price: float`.
- Optional fields read via `getattr(meta, name, default)` so strategies extend freely: `theta`, `alpha`, `L`, `is_sharpe`, `weight`, `month_key`, `entry_tag`, `entry_time_ns`.
- See [shared/tests/_fixtures.py `StubEntryMetadata`](shared/tests/_fixtures.py) for the minimal compliant shape.

### 6.3 Hard-floor stop contract

Per [hard_floor_stop.py](shared/hard_floor_stop.py):

- `submit_hard_floor_stop(strategy, instrument_id, direction, entry_price, quantity, position_id, position_key, floor_pct, reduce_only=True)` — submits StopMarket order, tracks in `strategy._hard_floor_stops[position_key]`.
- `cancel_hard_floor_stop(strategy, position_key)` — looks up the tracked order, cancels it.
- L1 strategies don't call these directly; L2 fill_handlers manages submit on entry, cancel on exit.

Broker open-order reconciliation is account-wide in NT-V3 Manager, not
per-strategy. Strategies must make protective order ownership deterministic:
use the runner-derived `order_id_tag`, preserve safety/protective tags on hard
floor and force-exit orders, and keep `opening_order_id` / `closing_order_id`
linked to `live_trades` whenever an entry or exit order is recorded. A strategy
must never cancel every broker-visible conditional order for an instrument on
startup; on the shared Binance futures account that order may protect a sibling
strategy position.

### 6.4 `_sl_on_btc_bar` signature (2 args only)

`SLGateMixin._sl_on_btc_bar(self, high: float, low: float) -> None` takes exactly
**2 positional args** after `self`. Do not pass `volume` or `ts_event`.

Pre-2026-05-18, S2/S3/S7/S8 all passed 4 args `(high, low, volume, ts_event)`.
This was silently accepted in some call sites but is incorrect per the mixin
signature. Fixed at all four call sites on 2026-05-18:

- `ZvwapStrategy_NT.py:405`
- `MacheteV8b_NT.py:438`
- `VisionDonchianChand_NT.py:856`
- `ElliotV5HO_5m_NT.py:307`

### 6.5 Universe config contract

| Config value | Behaviour |
|---|---|
| `universe: []` (empty list) | PG-discovered via `discover_symbols_from_pg()` in `on_start` |
| `universe: [BTC, ETH, ...]` (non-empty) | Explicit list — PG discovery is bypassed entirely |

Non-empty list is the debug/forced-subset escape hatch. All futures strategies
(S2/S3/S7/S8) ship with `universe: []` as of 2026-05-18.

S11 keeps a non-empty `universe:` list in its YAML because PG candles cover
**FUTURES only** — there is no SPOT data in the candles hypertable. S11 resolves
its universe from `core/config.py UNIVERSE` (`Newstrategy4dcaCTL_NT.py:560–564`).

### 6.6 Config validation contract (`forbid_unknown_fields=True`)

**Shipped 2026-05-21 (W1.T1 / AUD-035).** Every msgspec.Struct Config across the fleet declares `forbid_unknown_fields=True` alongside `frozen=True`. A YAML override key that does not match a declared Config field raises `msgspec.ValidationError` at strategy boot with the offending key named in the message, instead of being silently dropped.

| Aspect | Pre-W1.T1 (silent-drop) | Post-W1.T1 (loud-fail) |
|---|---|---|
| YAML typo (e.g. `g1_enable: true` for `g1_enabled`) | parsed; field stays at dataclass default; behaviour silently diverges from operator intent | `msgspec.ValidationError: Object contains unknown field 'g1_enable'`; container exits in `on_start` |
| Detection lag | hours-to-days (only surfaces when missed code path executes) | 0 — boot fails immediately |
| Test coverage | none | `tests/test_yaml_typo_loud_fail.py` (decode-path) + `tests/test_forbid_unknown_fields_coverage.py` (class-attr) |

**Sweep tool.** `strategies/shared/validate_yamls.py` walks every live YAML, resolves `config_path:` → Config class, and reports unknown keys without booting the strategy. Invocation: `cd /home/neelesh/Nautilus_Strategies && python -m strategies.shared.validate_yamls --strict`. Used as the LD-36 pre-flag-flip sweep step and as a local-dev pre-commit check.

**Configs covered (12 classes).** 10 live strategy Configs (S1V1C, S1V12, S2, S3, S4, S5, S6, S7, S8, S11 main) + 1 dormant variant (S11 Futures) + 1 shared `NUIBridgeConfig` (`strategies/shared/nui_bridge_actor.py`).

**Rollback granularity (per LD-31).** The flag can be reverted on any single Config class if a latent YAML typo creates a real behaviour change. Per-Config revert preserves the rest of the fleet's loud-fail posture.

**Doc dependencies updated in the same PR (LD-37).** `GATE_REGISTRY.md` "silent-drop acknowledgement" copy was rewritten to "loud-fail enforced".

**Authoring contract.** New strategy Configs MUST be declared as `class FooConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True)` (or `ActorConfig` for shared actors). `tests/test_forbid_unknown_fields_coverage.py` will fail in CI for any new Config that omits the flag.

---

## 7. Audit-driven design history

### 7.1 Phase-by-phase audit log

Each phase ran 3 parallel adversarial Explore lenses. The pattern:

```
   Phase impl (RED → GREEN) → 3-lens audit → verify findings at source
   → remediate REAL findings → dismiss MISCALLS at source → commit
```

| Phase | Commit | Audit catches | Findings dismissed at source (verified miscalls) |
|---|---|---|---|
| 1.1 | `7cb9b51` | 6 legit (4 critical isinstance-only assertions; cache-pair helper; 3 untested branches) | 2 (PositionIdGenerator format mismatch; "register() emits OrderAccepted") |
| 1.2 | `421a416` | 3 legit (§4.3 spec divergence on shadow_pnl guard; pnl_pct formula vs S6; 6 untested branches) | 7 (missing _nui_report_open/close redundant; missing nt_position_id gate is legacy; missing equity tracking is strategy-side; defensive nice-to-haves) |
| 1.3 | `e9625ae` | **2 CRITICAL SQL bugs** (`pnl_abs` column doesn't exist; missing `reconciled_closed` filter) + 5 coverage gaps | 7 (test-friendly patterns; defensive guards; deferred infra work) |
| 1.4 | `4ba3a4b` | **2 CRITICAL** (Binance error response shape would silently mask auth/rate-limit failures; first-fill check not wired into L2 → not auto-coverage) + 3 coverage additions | 5 (string-bool coercion / event.commission property raise / log.error raise / forward-compat field renames / settlement_currency non-USDT default — all extreme edges, deferred) |
| 1.5 | `61a5208` | **3 CRITICAL parity gaps** (`end_ts_ns` silently ignored → backtest replay broken; `timeout_sec` silently ignored → on_start hang risk; `progress_cb` parameter missing entirely) + HIGH bar-dict shape mismatch (6 keys vs SQLite's 8) + 2 coverage additions | 6 (TZ ambiguity / Decimal dtype / NaN-Inf / max_bars=0/-1 / Mapping type hint laxity / partial-warmup catch-and-continue — all DOUBLE PRECISION schema or non-corruption edges, deferred) |
| 1.6 | `de3ecb2` | **2 CRITICAL** (heartbeat_interval_secs=0 silently inherited 180 instead of spec's truthy-coalescing → 0 means "fire continuously" which would overwhelm the strategy; `_nui_heartbeat` attribute existence not validated at wiring time → silent deferred crash 180s later) + 1 CRITICAL coverage gap (tradeid→trade_row_id fallback untested) + 3 audit-driven tests added | 9 (only-one-SDK-None asymmetric tests / cfg type safety / register() partial-state recovery / heartbeat timer name collision / stub kwarg typo masking / call_order.index() finds first / hardcoded venue + account_type / register() return value / initial_equity not passed to PG — caller-discipline or test-infrastructure concerns, deferred) |
| Closeout tidy (post-1.6) | `c6b750b` | **1 CRITICAL** (force_exit `int(None)` crash on `{"symbol":"X"}` payload — would fire destructive `cancel_hard_floor_stop` + crash callback loop; early guard added BEFORE side effects, evidence cited at manager.py:1500-1502 + hard_floor_stop.py:156,164) + 3 quality fixes (silent-disable `or 0.0` removed at fill_handlers.py:156; `_now_utc` monkeypatch fragility (fake date matched today's date) hardened with year-2030 + call_count assertion; equity-pnl `(equity-pnl)==0` boundary pinned) — 3 new tests, 206/206 passing | n/a (closeout sweep, no new dismissals) |
| **Phase 2 NEW-1** (PG race guard) | NT-V3 `5c19031` | **0 net new CRITICAL** (3-lens audit ran: Lens A `ON CONFLICT WHERE` syntax CRITICAL → MISCALL verified via PG 16.13 EXPLAIN + behavioral temp-table test; Lens C "xmax=0 operator vulnerability" → MISCALL, regex already enforces `=` literally). Real findings: 1 test addition (Lens C `recon_status='cache_projected_recovered'` typo test). 3 carry-over to Phase 2.5: pg_trade_writer.py:218 log_trade_open, nui_bridge_actor.py:2756-2789 native-row reclaim, nui_bridge_actor.py:3663-3687 MISSED_INSERTED — all currently recover gracefully via existing exception handlers; plan §6.1 explicitly scoped NEW-1 to bridge line-3080 only. 13 shape tests added at `NT-V3/tests/test_nui_bridge_race_guard.py`. | 4 (Lens A WHERE-clause syntax — PG 16.13 accepts; Lens A xmax=0 cosmetic count — design choice; Lens C column-order over-spec — existing lockstep test catches the real concern; Lens C xmax-operator — regex already enforces) |
| **Phase 2.5** (ON CONFLICT for 3 carry-overs) | NT-V3 `f7d25c2` | 3 ON CONFLICT conversions for architectural symmetry: (1) `pg_trade_writer.py:218 log_trade_open` → `DO NOTHING RETURNING id` + fallback re-query so the strategy always gets a usable `pg_id` (eliminates prior `pg_id=None` silent-loss); (2) `nui_bridge_actor.py:2756 _update_live_trade_from_native_row` → `DO NOTHING` preserves "skip if already reclaimed" semantic without IntegrityError; (3) `nui_bridge_actor.py:3663 MISSED_INSERTED` → `DO UPDATE SET nt_position_id = COALESCE(...)` consolidates the prior separate fallback UPDATE into one atomic statement. 3 new tests; 16/16 race-guard tests pass; 2/2 existing pg_trade_writer tests no-regression. PG 16.13 behavioral test: DO NOTHING + re-query correctly returns the winning row's id. | n/a (no new audit) |
| **idle-in-tx incident** (live PG lock pileup) | NS `30d4737` + NT-V3 `5214340` | **1 production-verified bug**: `fetch_log_truth_keys` at `strategies/shared/log_truth.py:188-223` (and identical NT-V3 copy) released the implicit psycopg2 transaction only on the EXCEPTION path — success path silently leaked. PgTradeWriter constructs `_conn` with `autocommit=False` (`pg_trade_writer.py:113`), so the SELECT implicitly opened a tx that the cursor context manager never released. Two strategy containers (`s1-vd`, `s1-vd-v12-bidir`) held the tx open for 8.5 DAYS (PIDs 160545, 160661) until manager `/healthz` started 503'ing on `lock timeout` at 5s cadence. Audit ran broader-scope per `feedback_long_term_fixes.md`: 1 leak in 2 file copies, all other `pg_helper._conn` sites verified safe (autocommit=True / explicit commit / context-managed). Fix: move `conn.rollback()` from `except` branch into `finally`. 3 new tests pin success-path + exception-path tx release. Containers restarted → 0 idle-in-tx of any age. Phase 2 NEW-1 migration re-applied cleanly in 129ms with 0 blockers (proves the chronic root cause is closed). | n/a (no audit dismissals; broader-scope audit found 0 false positives) |

**Phase 1 COMPLETE.** Total audit-caught bugs across 6 phases + closeout: **21 legit fixes applied; 36 findings verified at source and dismissed**. Phase 2 NEW-1 + 2.5 carry-over audits: 4 additional dismissals. idle-in-tx incident: 1 verified production bug, 0 false positives, ships separately from SLBT phase numbering (operational incident response). The audit discipline (`feedback_verify_audit_findings_at_source.md`) caught real bugs every phase including Phase 1.3's two CRITICAL SQL bugs (`pnl_abs` column nonexistent, missing `reconciled_closed` filter), Phase 1.4's two CRITICALs (Binance error silent-pass, missing L2 wiring), Phase 1.5's three CRITICAL parity gaps (end_ts_ns, timeout_sec, progress_cb), and Phase 1.6's two CRITICALs (heartbeat=0, _nui_heartbeat validation). Every CRITICAL was verified at source before fixing — no audit miscalls reached production.

### 7.2 Verified miscall track record (operating standard `feedback_verify_audit_findings_at_source.md`)

| Workstream | Total miscalls | Pattern |
|---|---|---|
| Prior workstream (§13/§17/§18) | 4 | inferring from grep without checking branch context; assuming per-event hooks are the only NT-core pattern; conflating shared backend with shared in-process delivery |
| Phase 1.1 audit | 2 | inferring engine behavior from generator class name; fabricating call-graph |
| Phase 1.2 audit | 7 | confusing parameter name vs column name; missing canonical pattern citations; over-engineering defensive code |
| Phase 1.3 audit | 7 | similar patterns; one near-miss where the CRITICAL was real |

Every audit finding gets verified at the cited `file:line` BEFORE any code change. The operating standard ([feedback_verify_audit_findings_at_source.md](../../.claude/projects/-home-neelesh/memory/feedback_verify_audit_findings_at_source.md) in user memory) was added in response to the 4 prior miscalls.

---

## 8. Evidence Index

All `file:line` citations in §1-§7 trace to:

| Source | Path |
|---|---|
| NT-V3 architecture canonical | `/home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md` |
| NT-V3 SDK integration guide | `/home/neelesh/NT-V3/docs/SDK_INTEGRATION.md` |
| NT-core vendored source | `/home/neelesh/NT-V3/nautilus_core/nautilus_trader/` |
| NUI SDK | `/home/neelesh/NT-V3/nui/sdk/` |
| PG schema | `/home/neelesh/NT-V3/postgres/init/*.sql` |
| Operational scripts | `/home/neelesh/NT-V3/scripts/` |
| NUI Manager (canonical queries) | `/home/neelesh/NT-V3/nui/manager/pg_trades.py` |
| Strategies repo | `/home/neelesh/Nautilus_Strategies/strategies/` |
| Unified plan | `/home/neelesh/Nautilus_Strategies/docs/SLBT_GATE3_REMEDIATION_2026-05-15.md` |

---

## 9. Phase 3 Strategy-Accounting Shadow Integration — 2026-10-29

Source checkpoint: `7de4d936a85420d04078cd6f6c29b3fb52da3048`, based on `b3a17e754454557e6ffde727eb707569f4c59927`.

### Shared capital-policy boundary

`strategies/shared/capital_policy.py` is the only policy schema for the six active runners. `strategies/run.py` hydrates it, publishes the capital metadata, and routes standard and custom S6/S11 registration through the existing NUI wiring. The YAML allocation percentage remains nullable in shadow; the repository does not invent an amount or percentage.

The policy is comparison-only in Phase 3:

- `STRATEGY_ACCOUNTING_MODE=off|shadow|display`, default `off`;
- `off` retains existing live/demo, legacy, and backtest behavior;
- `shadow` compares the strategy's current desired size with `frozen_allocated_budget`, records diagnostic intent evidence, and otherwise fails open to existing behavior;
- shadow never blocks an entry, changes submitted quantity, acquires an authoritative claim, performs a signed Binance mutation, or claims reservation safety;
- `display` is an NT-V3 operator/read-model gate and remains unavailable until approved allocations and authoritative epoch prerequisites are satisfied.

`strategies/shared/strategy_capital.py` and `strategies/shared/futures_risk.py` preserve their established public call surfaces. S3/S4/S5/S8 retain equal `1/max_open_trades` slicing, S6 retains its signal weights, and S11 retains its current fixed-stake formula. In Phase 3 these formulas still determine the submitted quantity. All-history `pnl_carryover` is disabled by the NT-V3 client in every non-off accounting mode so pre-epoch rows cannot appear in a compared wallet.

### Six entry hooks

Every hook records the shadow intent after its existing readiness and leverage/configuration checks, and before pending-entry registration/order submit:

| Strategy | Hook | Preserved ordering invariant |
|---|---|---|
| S3 Machete | `_open_position` | readiness/margin checks → shadow comparison/intent → pending entry and submit |
| S4 Ralli | `_open_position` | readiness/margin checks → shadow comparison/intent → shadow state/pending entry and submit |
| S5 Elliot 30m | `_open_position` | readiness/margin checks → shadow comparison/intent → shadow state/pending entry and submit |
| S6 AdaptiveTrend | `_submit_entry` | calibration/leverage/readiness checks → shadow comparison/intent → order construction and submit |
| S8 Elliot 5m | `_open_position` | regime/leverage confirmation → shadow comparison/intent → pending entry and submit; failed confirmation creates neither |
| S11 NS4DCA Spot | `_open_position` | Spot readiness/ownership checks → shadow comparison/intent → pending rung/order submit |

Exits and reductions do not require an entry intent and remain on their existing safety paths.

### Exact fill and funding evidence

`strategies/shared/nui_bridge_actor.py` writes the legacy order event first, then calls the existing protected NT-V3 SDK evidence seam only in a non-off accounting mode. Evidence uses Decimal strings and exact native identities: strategy, client order, venue order, trade/fill, position, canonical instrument, venue position side, event time, commission amount/asset, and fee price when provable. It does not infer ownership from symbol and time.

Spot and one-way/netting events are canonical `position_side=BOTH`, including S11 exits whose native position identifier contains a directional suffix. Futures funding evidence is accepted only from a complete isolated Binance `ACCOUNT_UPDATE` with reason `FUNDING_FEE`, exact transaction time, canonical instrument/raw symbol, and signed LONG/SHORT Decimal quantities. Crossed margin, empty/incomplete legs, ambiguous or external positions, reason/time mismatch, and unsupported evidence produce no strategy attribution call. The coordinator keeps such economics in `HOUSE/UNATTRIBUTED`.

### Runtime boundary

The source checkout at the deployment checkpoint resolves to `7de4d936`, but runner containers were deliberately not recreated because restart would cross signed-read and order-lifecycle risk boundaries. Existing S8 remains unhealthy. No claim is made that runner-loaded Phase 3 code is active, soaked, displayed, release-approved, or ready for Phase 4. A future runner restart requires explicit operator authorization, then shadow evidence for at least 24 hours plus one funding event, approved allocations, an ACTIVE reconciled epoch, exact conservation/rebuild parity, and cleared ownership/HOUSE blockers.

_— End of STRATEGY_ARCHITECTURE.md as of 2026-10-29. Phase 3 strategy-accounting source is complete at the review checkpoint; runtime activation and release gates remain operator-controlled. —_
