# Strategy Development Guide — SLBT-Port Recipe

> **Status:** living document • **Updated:** 2026-05-16 (covers Phase 1.3 deliverables) • **Audience:** anyone porting an SLBT (Strategy League Backtest) strategy into NT-V3 production • **Companion docs:** [STRATEGY_ARCHITECTURE.md](../strategies/STRATEGY_ARCHITECTURE.md), [MIXIN_ORDER.md](../strategies/shared/MIXIN_ORDER.md), [OPS_GATE_CHECKLIST.md](../strategies/OPS_GATE_CHECKLIST.md), [SLBT_GATE3_REMEDIATION_2026-05-15.md](SLBT_GATE3_REMEDIATION_2026-05-15.md), [NT-V3 SDK_INTEGRATION.md](../../NT-V3/docs/SDK_INTEGRATION.md), [NT-V3 STRATEGY_DEPLOYMENT.md](../../NT-V3/docs/STRATEGY_DEPLOYMENT.md)

This guide is the **recipe** for taking an SLBT backtest and turning it into a live NT-V3 strategy. It's structured as a sequence of steps; each step references the corresponding architectural construct in `STRATEGY_ARCHITECTURE.md`. Steps unlock as Phase 1 modules ship — the current set covers Phases 1.1, 1.2, 1.3.

**Target reader:** has the SLBT backtest working, understands the signal logic, but needs to wire it into NT-V3's L1/L2/L3 stack without re-deriving the architecture each time.

---

## Quick layout summary

A new SLBT-port strategy lives in a single directory under `strategies/SX/SX_NAME_Binance/`:

```text
strategies/S4/S4_RalliV1_Binance/
├── RalliV1_NT.py              # The strategy class — L1 code (target ~500-800 LoC)
├── core/
│   ├── __init__.py
│   ├── config.py              # Pydantic-style cfg dataclass
│   ├── metadata.py            # Strategy-specific EntryMetadata dataclass
│   └── (other strategy-specific helpers like aggregators, signal models)
├── tests/
│   ├── __init__.py
│   └── test_gates.py          # Strategy-specific gate tests
├── STRATEGY.md                # Per-strategy docs (signal logic, params, gates)
└── (any strategy-specific data files)
```

L2/L3 shared helpers live in `strategies/shared/` — you import them rather than copy.

---

## Table of Contents

| Step | Topic | Phase |
|---|---|---|
| [1](#step-1--scaffold-the-strategy-directory) | Scaffold the strategy directory | — |
| [2](#step-2--define-your-entrymetadata-dataclass) | Define your `EntryMetadata` dataclass | — |
| [3](#step-3--subclass-strategy-with-canonical-mro) | Subclass `Strategy` with canonical MRO | — |
| [4](#step-4--implement-on_start) | Implement `on_start` (mixins + SDK bootstrap) | — |
| [5](#step-5--implement-l1-event-hook-stubs) | Implement L1 event hook stubs | 1.2 |
| [6](#step-6--integrate-daily-kill-via-pg-primary--cache-fallback) | Integrate daily-kill | 1.3 |
| [7](#step-7--boot-checks) | Boot checks (commission currency / BNB burn) | 1.4 |
| [8](#step-8--pg-cold-start-warmup) | PG cold-start warmup | 1.5 |
| [9](#step-9--l3-sdk-wiring) | L3 SDK wiring | 1.6 |
| [10](#step-10--write-the-test-suite-use-shared-fixtures) | Write the test suite (use shared fixtures) | 1.1 |
| [11](#step-11--compose-overlay) | Compose overlay (`NT-V3/strategies.d/*.yml.example`) | — |
| [12](#step-12--pre-live-gates) | Pre-live gates (MRO test, OPS checklist, paper soak) | — |
| [Reference](#reference--where-to-find-what) | Where to find what | — |

---

## Step 1 — Scaffold the strategy directory

```bash
cd /home/neelesh/Nautilus_Strategies
mkdir -p strategies/SX/SX_NAME_Binance/{core,tests}
touch strategies/SX/SX_NAME_Binance/SX_NAME_NT.py
touch strategies/SX/SX_NAME_Binance/core/{__init__.py,config.py,metadata.py}
touch strategies/SX/SX_NAME_Binance/tests/{__init__.py,test_gates.py}
touch strategies/SX/SX_NAME_Binance/STRATEGY.md
```

Pick `SX` (the slot number) by inspecting `STRATEGY_ARCHITECTURE.md §2 fleet integration matrix` and the unified plan §2 strategy fleet table — slots S2, S3, S7 are currently reserved for SL-06, SL-05, SL-16.

**Naming convention** (matches the live fleet):
- Directory: `SX_NAME_Binance` (e.g. `S4_RalliV1_Binance`)
- Module file: `NAME_NT.py` (the `_NT` suffix marks the NT-port version of an SLBT strategy)
- Class: `NAME_NTStrategy` (e.g. `RalliV1_NTStrategy`)

`STRATEGY.md` must end with the "Operations gate" subsection from [OPS_GATE_CHECKLIST.md](../strategies/OPS_GATE_CHECKLIST.md) — verbatim:

```markdown
### Operations gate

Run through `strategies/OPS_GATE_CHECKLIST.md` and paste the signed-off table
into the deployment PR description. All 10 items must pass before live cutover.
```

---

## Step 2 — Define your `EntryMetadata` dataclass

`PositionMetadataMixin` requires each strategy to define an `EntryMetadata` dataclass and override `_metadata_class()` to return its type. This metadata is what gets attached to a position via `attach_metadata` on entry-fill, and detached on exit-fill — see [STRATEGY_ARCHITECTURE.md §3.1.7](../strategies/STRATEGY_ARCHITECTURE.md) for the required fields.

```python
# strategies/SX/SX_NAME_Binance/core/metadata.py

from __future__ import annotations
from dataclasses import dataclass


@dataclass
class SXEntryMetadata:
    # REQUIRED by L2 fill_handlers:
    direction:    str    = "long"    # "long" or "short"
    entry_price:  float  = 0.0
    entry_time_ns: int   = 0         # unix nanoseconds — used by log_trade_close

    # OPTIONAL — written to live_trades via record_open (defaults if absent):
    entry_tag:    str    = ""
    theta:        float  = 0.0
    alpha:        float  = 0.0
    L:            float  = 0.0
    is_sharpe:    float  = 0.0
    weight:       float  = 0.0
    month_key:    str    = ""

    # STRATEGY-SPECIFIC — anything you need to recover during exit signal
    # generation. Examples:
    stop_level:        float = 0.0
    equity_at_entry:   float = 0.0
    bar_buffer:        list  = None    # for trailing-stop strategies
```

**Why field-by-field?** L2 reads required fields directly (`meta.direction`, `meta.entry_price`) and optional ones via `getattr(meta, "name", default)`. Adding a new strategy-specific field is safe — L2 will ignore it.

---

## Step 3 — Subclass `Strategy` with canonical MRO

Per [MIXIN_ORDER.md](../strategies/shared/MIXIN_ORDER.md):

```python
# strategies/SX/SX_NAME_Binance/SX_NAME_NT.py

from nautilus_trader.trading.strategy import Strategy
from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.order_lifecycle_mixin import OrderLifecycleMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin

from .core.metadata import SXEntryMetadata


class SX_NAME_NTStrategy(
    OrderLifecycleMixin,    # 1. event-hook super()-chain (front-mandatory)
    PositionMetadataMixin,  # 2. metadata keyed by PositionId
    SLGateMixin,            # 3. SL gate-stack
    DailyPnLKillMixin,      # 4. daily-kill arithmetic
    Strategy,               # 5. NT-core base — always last
):
    def _metadata_class(self) -> type:
        return SXEntryMetadata
```

**Update [shared/MIXIN_ORDER.md](../strategies/shared/MIXIN_ORDER.md) per-strategy registry table** and [test_mixin_mro.py EXPECTED_MROS](../strategies/shared/tests/test_mixin_mro.py) to include your class. Test must pass before next step.

---

## Step 4 — Implement `on_start`

This is the per-§4.5 SDK bootstrap. See [STRATEGY_ARCHITECTURE.md §2.2](../strategies/STRATEGY_ARCHITECTURE.md):

```python
from datetime import timedelta

from sdk.client import NautilusUIClient
from sdk.pg_trade_writer import PgTradeWriter


def on_start(self) -> None:
    super().on_start()

    # 1. Init mixin state (order matters — see MIXIN_ORDER.md §"Why this order")
    self._init_order_lifecycle()
    self._init_metadata_mixin()
    self._sl_gates_init()
    self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)

    # 2. Strategy-specific state (your aggregators, indicator buffers, etc.)
    # self._initialize_signal_state()

    # 3. PG writer (writes live_trades / order_events)
    self._pg = PgTradeWriter(strategy_id=self.cfg.nui_strategy_id, venue="BINANCE")
    self._pg.connect()

    # 4. NUI client (registration + heartbeat + command callbacks)
    self._nui_client = NautilusUIClient(
        strategy_id=self.cfg.nui_strategy_id,
        display_name=self.cfg.nui_display_name,
        version=self.cfg.nui_version,
        mode=("dry" if self.cfg.dry_run else "live"),
        venue="BINANCE",
        initial_equity=self.cfg.initial_equity,
        account_type="futures",          # SLBT ports are HEDGING futures
    )

    # Custom callbacks registered BEFORE register() win over SDK defaults
    # (see client.py:1328 set_actor_ref uses setdefault).
    self._nui_client.set_command_callback("force_exit", self._handle_force_exit_command)
    self._nui_client.register(actor=self)  # advertises caps + queries pre-session PnL

    # 5. Heartbeat timer
    self.clock.set_timer(
        name="nui_heartbeat",
        interval=timedelta(seconds=self.cfg.heartbeat_interval_secs or 180),
        callback=self._nui_heartbeat,
    )

    # 6. Other strategy-specific timers / data subscriptions
    # self.subscribe_bars(...)


def _nui_heartbeat(self, _) -> None:
    """Called by NT clock every heartbeat_interval_secs."""
    from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg

    try:
        _heartbeat()  # also touch the Docker health file between bars
        self._nui_client.poll(
            equity=self._equity if hasattr(self, "_equity") else 0.0,
            open_pnl=get_strategy_open_upnl_from_pg(self),
            open_positions=len(self.cache.positions_open(strategy_id=self.id)),
            drawdown_pct=0.0,  # compute as appropriate
        )
    except Exception:
        pass  # heartbeat must never crash the strategy


def _handle_force_exit_command(self, payload: dict) -> None:
    """Operator clicked Force Exit. Cancel hard-floor BEFORE delegating to SDK."""
    from strategies.shared.hard_floor_stop import cancel_hard_floor_stop
    trade_id = payload.get("tradeid", payload.get("trade_row_id"))
    symbol = payload.get("symbol")
    if symbol:
        cancel_hard_floor_stop(strategy=self, position_key=symbol)
    if trade_id == "all":
        self._nui_client.close_all_positions(order_type="market")
    else:
        self._nui_client.close_position(trade_id=int(trade_id), order_type="market")
```

---

## Step 5 — Implement L1 event hook stubs

The L1 event hooks are **thin wrappers** delegating to L2 [fill_handlers.py](../strategies/shared/fill_handlers.py). See [STRATEGY_ARCHITECTURE.md §3.1](../strategies/STRATEGY_ARCHITECTURE.md) for the full L2 surface + design rationale.

```python
from nautilus_trader.model.events import (
    OrderFilled,
    OrderRejected,
    OrderDenied,
    OrderCanceled,
    OrderExpired,
)

from strategies.shared.fill_handlers import (
    handle_entry_fill,
    handle_exit_fill,
    handle_rejection,
    handle_cancel_or_expire,
)


def on_order_filled(self, event: OrderFilled) -> None:
    # Dispatch by pending-context lookup.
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

**Submitting an entry order** — you must register pending context BEFORE submit_order:

```python
def _submit_entry(self, instrument_id, symbol, direction, qty, entry_price):
    from nautilus_trader.model.enums import OrderSide, PositionSide
    from strategies.shared.position_id import build_hedging_position_id

    order_side = OrderSide.BUY if direction == "long" else OrderSide.SELL
    pos_side = PositionSide.LONG if direction == "long" else PositionSide.SHORT

    # Mint a HEDGING-mode PositionId (suffix LONG/SHORT mandatory)
    seq = self._next_entry_sequence(symbol)
    pid = build_hedging_position_id("SX", symbol, seq, pos_side)

    order = self.order_factory.market(
        instrument_id=instrument_id,
        order_side=order_side,
        quantity=self.cache.instrument(instrument_id).make_qty(qty),
    )

    # Build + register pending entry metadata BEFORE submit_order
    meta = SXEntryMetadata(
        direction=direction,
        entry_price=entry_price,
        entry_time_ns=int(self.clock.timestamp_ns()),
        # ... strategy-specific fields
    )
    self.register_pending_entry(order.client_order_id.value, meta)

    self.submit_order(order, position_id=pid)
```

**Submitting an exit order** — register pending exit before submit:

```python
def _submit_exit(self, instrument_id, symbol, direction, qty, position_id):
    from nautilus_trader.model.enums import OrderSide

    # Closing side is the OPPOSITE of the position side
    close_side = OrderSide.SELL if direction == "long" else OrderSide.BUY

    order = self.order_factory.market(
        instrument_id=instrument_id,
        order_side=close_side,
        quantity=self.cache.instrument(instrument_id).make_qty(qty),
        reduce_only=True,
    )
    self.register_pending_exit(order.client_order_id.value, symbol)
    self.submit_order(order, position_id=position_id)
```

---

## Step 6 — Integrate daily-kill via PG primary + cache fallback

`DailyPnLKillMixin` provides the threshold check; [daily_kill.py](../strategies/shared/daily_kill.py) is the L2 data source. See [STRATEGY_ARCHITECTURE.md §3.2](../strategies/STRATEGY_ARCHITECTURE.md).

Wherever you currently check daily realized PnL (typically before opening a new position), call:

```python
from strategies.shared.daily_kill import get_strategy_realized_pnl_today


def _should_block_entry(self) -> bool:
    """Daily-kill gate: returns True if today's realized PnL has crossed
    the negative threshold and no new entries should be opened."""
    today_pnl = get_strategy_realized_pnl_today(self)
    # DailyPnLKillMixin reads baseline equity from on_start
    current_equity = self.cfg.initial_equity + today_pnl
    return self._daily_pnl_kill_blocks_entry(current_equity=current_equity)
```

**Key benefits over inline tally:**
- **Durable across restarts** (PG primary path). A container OOM at 11:00 UTC doesn't reset today's losses.
- **Bridge-healed PnL included** (the `reconciled_closed` rows captured by the canonical query — see [STRATEGY_ARCHITECTURE.md §3.2.3](../strategies/STRATEGY_ARCHITECTURE.md)).
- **Graceful PG degradation** — auto-falls-back to cache during PG outages, logs a warning so operators know durability is degraded.

`get_strategy_realized_pnl_today(strategy)` defaults `pg` to `strategy._pg` — no extra wiring needed if `on_start` followed Step 4.

Operator PnL displays use `live_trades` as the strategy-level truth source. For
open rows, mark-price refresh code must write both `current_price` /
`upnl_usdt` and `current_price_num` / `upnl_usdt_num` together; NUI and
Telegram prefer the numeric columns. Do not replace strategy-owned PnL with the
Binance account income ledger on shared accounts: broker `REALIZED_PNL`,
`COMMISSION`, and `FUNDING_FEE` remain separate reconciliation context because
Binance calculates against the aggregate account-side position basis.
If two strategies show open rows for the same symbol/direction on the same
shared account, only the newest open row owns the current broker aggregate.
The bridge closes older peer rows in PG as `cross_strategy_duplicate_owner`
without sending a broker close order; this prevents strategy-wise and net PnL
from double-counting one Binance position.

Heartbeat graph state follows the same contract. `_nui_heartbeat` must report
`open_pnl=get_strategy_open_upnl_from_pg(self)` so
`equity_snapshots.open_pnl`, NUI open-position tables, and Telegram `/pnl` all
read the same `live_trades` open-row uPnL aggregate. Do not pass a literal
`0.0` except as the helper's fail-closed behavior during PG absence/errors.

---

## Step 7 — Boot checks

[boot_checks.py](../strategies/shared/boot_checks.py) defends against the HI-5 hazard: BNB-burn enrollment makes commissions paid in BNB at a discount, breaking NT-core's `Position.realized_pnl` (which only deducts commission when `commission.currency == settlement.currency`). Defense-in-depth with TWO layers — see [STRATEGY_ARCHITECTURE.md §3.3](../strategies/STRATEGY_ARCHITECTURE.md) for the full design.

### 7.1 Preflight in `on_start` — `assert_bnb_burn_disabled`

```python
from strategies.shared.boot_checks import (
    BootCheckError,
    assert_bnb_burn_disabled,
)


def on_start(self) -> None:
    super().on_start()
    # ... mixin init + SDK bootstrap from Step 4 ...

    # HI-5 preflight: ensure Binance account is NOT BNB-burn enrolled.
    # Strategies wrap their HTTP client into a zero-arg callable that
    # returns the JSON response from GET /sapi/v1/bnbBurn/status.
    def _fetch_bnb_burn_status() -> dict:
        # Use whichever signed-request helper your strategy has —
        # legacy strategies/shared/signing.py works; NT-core
        # BinanceHttpClient (3.1.17 epic) also works. The L2 helper
        # doesn't care, as long as the dict shape is returned.
        return self._binance_api.signed_get("/sapi/v1/bnbBurn/status")

    try:
        assert_bnb_burn_disabled(
            _fetch_bnb_burn_status,
            allow_override=getattr(self.cfg, "allow_bnb_discount", False),
        )
    except BootCheckError as exc:
        # SLBT-ports MUST fail fast at boot — silently proceeding with an
        # unverified BNB-burn state corrupts realized_pnl all session.
        self.log.error(f"BNB-burn preflight failed: {exc}")
        raise
```

The `assert_bnb_burn_disabled` helper:
- **Raises** `BootCheckError` if either `spotBNBBurn` or `interestBNBBurn` is true and `allow_override=False`.
- **Raises** `BootCheckError` if the fetch returns a Binance error envelope (`{"code": int, "msg": str}`) — auth/rate-limit failures are NOT silently treated as "not enrolled".
- **Propagates** exceptions from the fetch callable so the on_start caller decides retry vs fatal.
- Add `cfg.allow_bnb_discount: bool = False` to your `core/config.py` to make the override operator-controllable.

### 7.2 First-fill check — automatic via L2

`check_commission_currency_on_first_fill` is **wired automatically** into [fill_handlers.handle_entry_fill](../strategies/shared/fill_handlers.py) — see [STRATEGY_ARCHITECTURE.md §3.1.2 entry-fill flow](../strategies/STRATEGY_ARCHITECTURE.md) and §3.3.4. You don't add anything to your L1 hook for it; Step 5's `on_order_filled` stub already gets the check for free.

Required cfg field (defaults to `"USDT"` if missing — appropriate for the current SLBT fleet of Binance USDT-M perps):

```python
# strategies/SX/SX_NAME_Binance/core/config.py

@dataclass
class SXConfig:
    # ... other fields ...
    settlement_currency: str = "USDT"        # match Binance USDT-M perps
    allow_bnb_discount: bool = False         # default: fail-fast on BNB enrollment
```

The first-fill check:
- **One-shot** per strategy session (`_commission_ccy_checked` sticky flag — subsequent fills incur zero extra cost).
- **Log ERROR (not raise)** on mismatch — mid-trade crash is worse than silently-wrong commission accounting. Operators see the ERROR in Telegram/logs and halt manually.
- **No-op** when `commission.currency == settlement_currency` (happy path).

### 7.3 What this does NOT cover

- **Mid-session BNB-burn re-enrollment between fills** — the one-shot check fires on the FIRST fill only. If the operator enables BNB burn on the Binance account AFTER the first fill of a session, the strategy will not detect the change until the next restart. Mitigation: operations runbook should include "don't toggle BNB burn while strategies are live".
- **Non-USDT settlement currencies** — defaults assume USDT. Future ports on coin-M perps (settled in BTC) must set `cfg.settlement_currency = "BTC"` explicitly to opt out of the default.
- **Rate-limit / 429 retry** in the fetch callable — caller's responsibility. Recommend exponential backoff with 1-2 retries.

---

## Step 8 — PG cold-start warmup

[pg_cold_start_preload.py](../strategies/shared/pg_cold_start_preload.py) is a strict drop-in replacement for the legacy SQLite warmup path ([cold_start_preload.py:26 `preload_indicators_from_sqlite`](../strategies/shared/cold_start_preload.py#L26)). Strategies migrating off SQLite swap only the DSN argument + function name — bar-dict shape, callback signature, progress callback, and timeout enforcement all match. See [STRATEGY_ARCHITECTURE.md §3.4](../strategies/STRATEGY_ARCHITECTURE.md) for the full design + SQLite ↔ PG parity matrix.

### 8.1 Wiring in `on_start`

```python
from strategies.shared.pg_cold_start_preload import preload_indicators_from_pg
from strategies.shared.indicator_health import verify_all_initialized


def on_start(self) -> None:
    super().on_start()
    # ... mixin init + SDK bootstrap (Step 4) + boot checks (Step 7) ...

    # PG warmup — replays most-recent N bars per (sym, tf) through the
    # callback in ascending ts order. EMAs / Donchians / etc. end up
    # .initialized=True before the first live bar arrives.
    def _on_warmup_bar(sym: str, tf: str, bar: dict) -> None:
        # bar has 8 keys: symbol, timeframe, ts_ns, open, high, low, close, volume
        if tf == "1h":
            self._ema_1h.update_raw(bar["close"])
        elif tf == "5m":
            self._ema_5m.update_raw(bar["close"])
        # ... or append to bar buffers, run aggregators, etc.

    counts = preload_indicators_from_pg(
        dsn=self.cfg.pg_marketdata_dsn,
        bar_specs={
            ("BTCUSDT", "1h"): 200,    # 200 hourly bars for 1h indicators
            ("BTCUSDT", "5m"): 500,    # 500 5m bars for fast indicators
        },
        bar_callback=_on_warmup_bar,
        timeout_sec=120.0,             # bound on_start latency
        progress_cb=lambda sym, tf, idx, total: self.log.info(
            f"[WARMUP] {sym}/{tf}: {idx}/{total}"
        ),
    )
    self.log.info(f"[WARMUP] complete: {counts}")

    # Verify every indicator is initialized — catches under-fetch upstream.
    verify_all_initialized(self, indicators=[...])
```

### 8.2 Required cfg field

```python
# strategies/SX/SX_NAME_Binance/core/config.py

@dataclass
class SXConfig:
    # ... other fields ...
    pg_marketdata_dsn: str = ""        # POSTGRES_DSN_FILE secret value
    # Legacy SQLite field stays as deprecated for one release cycle:
    db_path: str = ""                  # deprecated; remove after migration
```

The DSN follows the SDK's resolution priority at [nui/sdk/client.py:105-127](../../NT-V3/nui/sdk/client.py#L105): explicit `postgresql://`-prefixed value, then `POSTGRES_DSN` env, then `POSTGRES_DSN_FILE` secret.

### 8.3 Migrating from the SQLite variant

Mechanical swap; no other changes needed:

```diff
- from strategies.shared.cold_start_preload import preload_indicators_from_sqlite
+ from strategies.shared.pg_cold_start_preload import preload_indicators_from_pg
  ...
- preload_indicators_from_sqlite(
-     db_path=self.cfg.db_path,
+ preload_indicators_from_pg(
+     dsn=self.cfg.pg_marketdata_dsn,
      bar_specs={("BTCUSDT", "1h"): 200},
      bar_callback=self._on_warmup_bar,
      timeout_sec=120.0,
      progress_cb=self._warmup_progress_log,
  )
```

Compose overlay update (NT-V3 side) — add the `pg_marketdata_dsn` secret to the strategy service:

```yaml
services:
  nt-v3-sx-NAME:
    secrets:
      - pg_marketdata_dsn      # mounts the DSN file
    environment:
      POSTGRES_DSN_FILE: /run/secrets/pg_marketdata_dsn
```

### 8.4 What this does NOT support (yet)

- **`end_ts_ns` point-in-time replay** — the SDK's `load_candles_warmup` has no ts-cutoff argument. The wrapper **raises ValueError** if `end_ts_ns` is supplied — silent ignore would let backtest callers proceed with most-recent-N bars while thinking they had point-in-time semantics. Backtests that need ts cutoff: keep using `preload_indicators_from_sqlite` for now.
- **Per-pair batching** — wrapper calls the SDK once per `(sym, tf)` pair. For SLBT-scope (2-6 pairs) this is negligible (~300ms total warmup). For future 20+ pair workloads, a batched mode could be added.
- **Mid-loop exception recovery** — if the SDK raises on pair 3 of 5, the exception propagates and the caller receives no partial dict. Partial warmup is worse than failed warmup; on_start should fail fast and retry.

---

## Step 9 — L3 SDK wiring

[nui_pg_wiring.py](../strategies/shared/nui_pg_wiring.py) collapses the §4.5 SDK-bootstrap boilerplate from Step 4 into two calls. See [STRATEGY_ARCHITECTURE.md §4](../strategies/STRATEGY_ARCHITECTURE.md) for the full design (ordering invariant, override semantics, force_exit callback shape).

### 9.1 Simplified `on_start` (replaces Step 4's SDK bootstrap section)

```python
from strategies.shared.nui_pg_wiring import (
    init_nui_and_pg,
    register_force_exit_callback,
)


def on_start(self) -> None:
    super().on_start()

    # 1. Init mixin state
    self._init_order_lifecycle()
    self._init_metadata_mixin()
    self._sl_gates_init()
    self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)

    # 2. Strategy-specific state (your aggregators, indicator buffers, etc.)
    # self._initialize_signal_state()

    # 3. Boot checks (Step 7 — preflight)
    assert_bnb_burn_disabled(
        self._fetch_bnb_burn_status,
        allow_override=getattr(self.cfg, "allow_bnb_discount", False),
    )

    # 4. L3 SDK bootstrap — TWO calls replace the 25-line block from Step 4.
    #    init_nui_and_pg creates self._pg, self._nui_client, registers the
    #    default force_exit callback, calls register(actor=self), and
    #    schedules the nui_heartbeat timer.
    init_nui_and_pg(self)
    register_force_exit_callback(self)  # uses default cancel_hard_floor_stop

    # 5. PG warmup (Step 8)
    preload_indicators_from_pg(
        dsn=self.cfg.pg_marketdata_dsn,
        bar_specs={("BTCUSDT", "1h"): 200},
        bar_callback=self._on_warmup_bar,
    )

    # 6. Strategy-specific timers / data subscriptions
    # self.subscribe_bars(...)


def _nui_heartbeat(self, _) -> None:
    """L3 schedules this via clock.set_timer. Wrap your equity/PnL state
    in client.poll() — see Step 4 §4.6.2 for the canonical shape."""
    from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg

    try:
        self._nui_client.poll(
            equity=self._equity if hasattr(self, "_equity") else 0.0,
            open_pnl=get_strategy_open_upnl_from_pg(self),
            open_positions=len(self.cache.positions_open(strategy_id=self.id)),
            drawdown_pct=0.0,
        )
    except Exception:
        pass  # heartbeat must never crash the strategy
```

### 9.2 What `init_nui_and_pg` does

In order:
1. Creates `self._pg = PgTradeWriter(strategy_id=cfg.nui_strategy_id, venue="BINANCE")` and calls `.connect()`.
2. Creates `self._nui_client = NautilusUIClient(...)` with all 7 cfg-derived kwargs (strategy_id, display_name, version, mode, venue, initial_equity, account_type).
3. Registers a **default** force_exit callback BEFORE `register()` so it wins the SDK's `setdefault` race (per §4.5 ordering invariant).
4. Calls `self._nui_client.register(actor=self)` — SDK upserts the strategies row + queries pre-session realized PnL + wires `reduce_position` / `resubmit_order` defaults.
5. Validates `self._nui_heartbeat` exists and is callable — fails fast at wiring time rather than 180s later when the timer first fires.
6. Schedules the `nui_heartbeat` timer with `clock.set_timer(name="nui_heartbeat", interval=timedelta(seconds=heartbeat_interval_secs or 180), callback=self._nui_heartbeat)`.

### 9.3 When to call `register_force_exit_callback` with overrides

The default force_exit callback (registered inside `init_nui_and_pg`) does:
1. `cancel_hard_floor_stop(strategy=self, position_key=symbol)` for the symbol
2. `self._nui_client.close_all_positions(order_type="market")` if `tradeid=="all"`
3. `self._nui_client.close_position(trade_id=int(tradeid), order_type="market")` otherwise

If the default is what you need, calling `register_force_exit_callback(self)` with no kwargs simply re-registers the same default — harmless but redundant. Most SLBT-port strategies will use the default.

Use the override kwargs when:

```python
# A. Strategy tracks hard-floors by position_id (not symbol)
def cancel_by_position_id(strategy, symbol):
    pid = strategy._symbol_to_position_id[symbol]
    strategy._cancel_floor_by_pid(pid)

register_force_exit_callback(self, on_cancel_floor=cancel_by_position_id)


# B. Snapshot strategy state before close (audit trail / Telegram alert)
def snapshot_on_force_exit(strategy, payload):
    strategy.log.warning(
        f"[FORCE_EXIT] symbol={payload.get('symbol')} "
        f"trade_id={payload.get('tradeid')} equity={strategy._equity:.2f}"
    )
    # Save full strategy state to an audit blob, etc.

register_force_exit_callback(self, on_pre_close=snapshot_on_force_exit)


# C. Both
register_force_exit_callback(
    self,
    on_cancel_floor=cancel_by_position_id,
    on_pre_close=snapshot_on_force_exit,
)
```

### 9.4 Required cfg + method surface

Required `cfg.*` fields (the 5 mandatory + 1 optional):
- `nui_strategy_id: str` — also matches `NAUTILUS_UI_STRATEGY_ID` env and compose `labels.nautilus.strategy_id`
- `nui_display_name: str` — shown on the dashboard
- `nui_version: str` — appears in audit logs
- `dry_run: bool` — switches NUI mode "live" vs "dry"
- `initial_equity: float` — pre-session PnL baseline
- `heartbeat_interval_secs: Optional[int]` — defaults to 180 (and `0` falls back to 180 per §4.5 spec — `0` would mean "fire continuously" which is a config bug)

Required strategy methods:
- `_nui_heartbeat(self, _) -> None` — clock timer callback (validated at wiring time)

### 9.5 Tradeoffs

`init_nui_and_pg` hardcodes `venue="BINANCE"` and `account_type="futures"` — appropriate for the current SLBT fleet (all USDT-M perps on Binance). Future ports on other venues or spot will need helper extensions (a `venue=` kwarg). Not a current blocker.

---

## Step 10 — Write the test suite (use shared fixtures)

Strategy tests live in `strategies/SX/SX_NAME_Binance/tests/`. Import shared fixtures from [shared/tests/_fixtures.py](../strategies/shared/tests/_fixtures.py) — see [STRATEGY_ARCHITECTURE.md §5](../strategies/STRATEGY_ARCHITECTURE.md).

**Recommended test categories:**

```python
# tests/test_entry_gates.py
def test_entry_gate_passes_when_signal_strong():
    """Test your strategy-specific entry logic."""
    ...

# tests/test_exit_logic.py
def test_exit_triggers_on_stop_loss():
    """Test your strategy-specific exit signals."""
    ...

# tests/test_l2_integration.py — verify the L2 wiring is correct
from strategies.shared.fill_handlers import handle_entry_fill
from strategies.shared.tests._fixtures import (
    make_order_filled, make_strategy_stub,
)
from strategies.SX.SX_NAME_Binance.core.metadata import SXEntryMetadata


def test_handle_entry_fill_attaches_strategy_metadata():
    fill = make_order_filled()
    strategy = make_strategy_stub()
    meta = SXEntryMetadata(direction="long", entry_price=50_000.0, theta=1.5)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    handle_entry_fill(strategy, fill)

    assert strategy.get_metadata(fill.position_id.value) is meta
    assert strategy._pg.log_trade_open_calls[0]["theta"] == 1.5
```

**Boundaries:** test YOUR signal logic with strategy-specific tests. The L2 dispatch logic is already covered by `strategies/shared/tests/test_fill_handlers.py` — don't duplicate. Only add L2-integration tests when you want to verify that YOUR EntryMetadata fields propagate correctly through L2.

---

## Step 11 — Compose overlay

The runtime container is configured by a YAML overlay at `NT-V3/strategies.d/sx-NAME.yml.example`. Copy and adapt from an existing overlay (e.g. `s4-ralli-v1.yml.example`):

```yaml
version: "3.8"
services:
  nt-v3-sx-NAME:
    image: nt-v3-nautilus-runner:latest
    environment:
      NAUTILUS_UI_STRATEGY_ID: sx_NAME_binance_nt    # MUST match cfg.nui_strategy_id
      BINANCE_MODE: testnet                           # flip to "live" only after OPS gate
      # ... API keys via secrets
    labels:
      nautilus.strategy_id: sx_NAME_binance_nt        # MUST match NAUTILUS_UI_STRATEGY_ID
      nautilus.monitor: "true"                        # health-monitor auto-discovery
    volumes:
      - /home/neelesh/Nautilus_Strategies/strategies:/app/strategies:ro
      - /home/neelesh/NT-V3/nui/sdk:/app/sdk:ro       # SDK bind mount
    secrets:
      - pg_marketdata_dsn                              # for PG warmup (Phase 1.5)
    healthcheck:
      test: ["CMD-SHELL", "test $(($(date +%s) - $(stat -c %Y /tmp/sx_NAME_health))) -lt $TTL"]
      # TTL = bar period × 2 seconds:
      #   5m  bars → TTL=600
      #   30m bars → TTL=3600
      #   1h  bars → TTL=7200
      interval: 60s
      start_period: 300s
    deploy:
      resources:
        limits:
          cpus: "1.5"     # tune to observed peak + 30% headroom
          memory: 512M
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    tmpfs:
      - /tmp
      - /app/nui_db
```

**Critical cross-references:**
- `NAUTILUS_UI_STRATEGY_ID` env, `cfg.nui_strategy_id`, and `labels.nautilus.strategy_id` must all match — health-monitor and dashboard routing depend on it.
- `labels.nautilus.monitor: "true"` is required for [health-monitor](../../NT-V3/ops/health-monitor/) auto-discovery.
- Healthcheck TTL = `bar_period_seconds × 2` per the OPS_GATE_CHECKLIST item 6.
- Live strategies must touch the health file in `on_start`, `on_bar`, and
  `_nui_heartbeat`; this lets Docker health become healthy during startup or
  quiet/no-bar windows without weakening the healthcheck TTL.

---

## Step 12 — Pre-live gates

Two gates must pass before `BINANCE_MODE=live` (or `dry_run: false`):

### Gate A — Per-strategy Gate-3 (code correctness)

The strategy's `STRATEGY.md` `## Pre-live gates` subsection. Specific to YOUR strategy's signal logic — typically:

- Backtest-vs-replicated tolerance ≤5%
- All strategy-specific tests pass
- Hard-floor backtest replay if hard-floor timing changed (HI-8)
- MRO test passes ([strategies/shared/tests/test_mixin_mro.py](../strategies/shared/tests/test_mixin_mro.py))
- L2 integration tests pass

### Gate B — Operations gate (10-item checklist)

[strategies/OPS_GATE_CHECKLIST.md](../strategies/OPS_GATE_CHECKLIST.md). Cover ops-side reality:

1. 1-week testnet/paper soak with zero CrashLoopBackoff
2. Heartbeat freshness < 90s sustained 24h
3. Force-exit round-trip from dashboard
4. Telegram `/status` returns expected open positions
5. Resource limits profiled (not template defaults)
6. Healthcheck TTL = bar period × 2
7. `read_only: true` + `cap_drop: [ALL]` enabled
8. Risk-state command tested (halt → resume cycle via dashboard)
9. Position-recovery tested (kill mid-trade, verify reconcile)
10. Off-host backup of `${STRATEGIES_DIR}` current

Paste the signed-off OPS table into the deployment PR description.

---

## Reference — where to find what

| You need... | Look here |
|---|---|
| L1/L2/L3 architecture overview | [STRATEGY_ARCHITECTURE.md §1](../strategies/STRATEGY_ARCHITECTURE.md) |
| Canonical MRO | [strategies/shared/MIXIN_ORDER.md](../strategies/shared/MIXIN_ORDER.md) |
| Test fixtures (events + StrategyStub) | [STRATEGY_ARCHITECTURE.md §5](../strategies/STRATEGY_ARCHITECTURE.md) + [shared/tests/_fixtures.py](../strategies/shared/tests/_fixtures.py) |
| fill_handlers (entry/exit/reject) | [STRATEGY_ARCHITECTURE.md §3.1](../strategies/STRATEGY_ARCHITECTURE.md) + [shared/fill_handlers.py](../strategies/shared/fill_handlers.py) |
| §4.3 hybrid PnL contract | [STRATEGY_ARCHITECTURE.md §3.1.4](../strategies/STRATEGY_ARCHITECTURE.md) + [SLBT_GATE3_REMEDIATION_2026-05-15.md §4.3](SLBT_GATE3_REMEDIATION_2026-05-15.md) |
| daily_kill (PG primary + cache) | [STRATEGY_ARCHITECTURE.md §3.2](../strategies/STRATEGY_ARCHITECTURE.md) + [shared/daily_kill.py](../strategies/shared/daily_kill.py) |
| HEDGING PositionId minting | [shared/position_id.py](../strategies/shared/position_id.py) |
| Hard-floor stops | [shared/hard_floor_stop.py](../strategies/shared/hard_floor_stop.py) |
| OPS checklist | [strategies/OPS_GATE_CHECKLIST.md](../strategies/OPS_GATE_CHECKLIST.md) |
| Compose overlay reference | `NT-V3/strategies.d/s4-ralli-v1.yml.example` |
| NT-V3 SDK contract | [NT-V3/docs/SDK_INTEGRATION.md](../../NT-V3/docs/SDK_INTEGRATION.md) |
| NT-V3 deployment overview | [NT-V3/docs/STRATEGY_DEPLOYMENT.md](../../NT-V3/docs/STRATEGY_DEPLOYMENT.md) |
| NT-V3 platform architecture | [NT-V3/docs/sys_docs/ARCHITECTURE.md §11](../../NT-V3/docs/sys_docs/ARCHITECTURE.md) (Strategy Shared Helpers section) |
| Active SLBT workstream plan | [SLBT_GATE3_REMEDIATION_2026-05-15.md](SLBT_GATE3_REMEDIATION_2026-05-15.md) |
| Audit-driven design history | [STRATEGY_ARCHITECTURE.md §7](../strategies/STRATEGY_ARCHITECTURE.md) |

---

## What's still missing (Phase tracker)

| Phase | Topic | Step | Status |
|---|---|---|---|
| 1.1 | Test infrastructure (fixtures + stubs) | 10 | ✅ shipped (commit `7cb9b51`) |
| 1.2 | L2 `fill_handlers.py` | 5 | ✅ shipped (commit `421a416`) |
| 1.3 | L2 `daily_kill.py` | 6 | ✅ shipped (commit `e9625ae`) |
| 1.4 | L2 `boot_checks.py` (HI-5 commission-currency + BNB-burn) | 7 | ✅ shipped (commit `4ba3a4b`) |
| 1.5 | L2 `pg_cold_start_preload.py` (SQLite → PG warmup) | 8 | ✅ shipped (commit `61a5208`) |
| 1.6 | L3 `nui_pg_wiring.py` (init + force_exit helper) | 9 | ✅ shipped (commit `de3ecb2`) |
| 2.x | NEW-1 PG unique partial index (`live_trades`) | infra | ⏳ pending |
| 3.x | Per-strategy retrofits (SL-08, SL-11, SL-05, SL-06, SL-16) | n/a | ⏳ pending |

**Phase 1 COMPLETE.** All 6 L2/L3 shared modules shipped (6 phases, ~3.5K LoC of impl + tests + docs, 203 tests passing). Next workstreams are Phase 2 (infra: NEW-1 PG unique partial index) and Phase 3 (per-strategy retrofits — wire the L2/L3 helpers into SL-08, SL-11, SL-05, SL-06, SL-16 with paper-mode soak per OPS_GATE_CHECKLIST item 1).

---

_— End of STRATEGY_DEVELOPMENT_GUIDE.md as of 2026-05-16. **Phase 1 COMPLETE.** Next append: Phase 2 NEW-1 PG migration under a new "Step 10 — Schema migrations" section. —_
