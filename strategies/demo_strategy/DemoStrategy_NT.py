"""
DemoStrategy_NT.py — Canonical strategy template for Nautilus Strategies fleet.

NOTE (2026-06-04): the B.0 boot-sequence callouts in this template's
on_start canonical sequence below (steps 5.5 b0_enter_phase1, 12
b0_mark_indicators_rebuilt + b0_mark_reconciliation_clean) refer to
what is now **Phase D** per NT-V3 canonical plan §7. The `b0_` prefix
is preserved across the reclassification for git-history continuity.
Per-strategy D.0.2 migrations that apply this template's 4-edit
safety pattern remain deferred until the Phase D shared-module rewrite
ships per canonical plan §7.2.

PURPOSE
-------
This file is the REFERENCE IMPLEMENTATION that every new strategy should be built from.
It wires every shared module correctly, follows the canonical MRO, initialises all gates
in the right order, and documents every non-obvious decision.

Replace the signal logic inside _process_bar() with your own alpha.
Do NOT change the gate wiring, forwarder order, or on_start() sequence without
reading MIXIN_ORDER.md first.

ARCHITECTURE (3-layer)
----------------------
L1  This file — signal logic, bar routing, config
L2  shared/ modules — composed services, forwarders, preload, universe, fill handlers
L3  SDK wiring — NUI, PG, force-exit callback

STANDARD MRO (BP-003 — DO NOT reorder; forwarders before the NT Strategy base):
    PositionMetadataForwarder  # metadata surface → self._pos_meta
    OrderEventLogForwarder     # 11 thin order-event handlers → self._order_log
    RiskGateForwarder          # SL-gate + daily-PnL-kill surface → self._sl_gate / self._daily_kill
    Strategy                   # NT base class (always last)
  The cross-cutting behaviour lives in the four composed services constructed in
  __init__/on_start; the forwarders only forward to them. (v1 used a 4-mixin
  chain — OrderLifecycle/PositionMetadata/SLGate/DailyPnLKill — now deprecated.)

ON_START CANONICAL SEQUENCE:
    1.   super().on_start()
    2.   self._order_log = OrderLogService(strategy_id=str(self.id))  ← rebuild w/ real id
         (PositionMetadataService + SLGateService + DailyPnLKillService were built in __init__)
    4.   _daily_pnl_kill_reset_baseline(initial_equity)   ← RiskGateForwarder → DailyPnLKillService
    5.   assert_bnb_burn_disabled() + init_nui_and_pg() + register_force_exit_callback()
    5.5. b0_enter_phase1()          ← B.0 immediate-safety entry
    6.   _init_btc_buffers()        ← allocate BTC close/high/low deques
    7.   Universe discovery (PG-dynamic or explicit list)
    8.   Per-symbol state init + bar subscriptions + mark-price subscriptions
    9.   BTC 1h bar subscription (MUST happen; required by SLGateService + G1)
    10.  _load_first_bar_ts() + _preload_from_db()
    11.  _sl_gates_init()           ← RiskGateForwarder → SLGateService — MUST be last gate init
    12.  b0_mark_indicators_rebuilt() + b0_mark_reconciliation_clean()
    13.  b0_install_phase_promote_timer()  ← B.0 phase-promote driver

ENTRY SIGNAL GATE (B.0):
    Inside _process_bar(), before calling _entry_signal(...):
        if not b0_phase_allows(self, "enter_new_position"):
            return    # phases 0/1/2 — new entries disabled
    Phase 3 (full functionality) is reached when the AND-gate passes:
    sidecar cache-age < 300s + reconciliation clean + indicators
    rebuilt + 60s dwell. Honoring existing positions / SL / force_exit
    is NOT gated; only new entries.

ON_BAR CANONICAL SEQUENCE:
    1.  _write_health()             ← Docker HEALTHCHECK signal
    2.  self._sl_current_bar_ts_ns = bar.ts_event   ← F-A14 funding-rate anchor
    3.  if g7_volume_sort: _flush_signal_queue()
    4.  Route by instrument / aggregation:
          BTC 1h  → _on_btc_bar(bar)   ← feeds G1 + REG-V11 + SLGateService
          Symbol  → _process_bar(canon, bar)
    5.  Inside _process_bar:
          a. _update_indicators()
          b. _sl_observe_close()      ← VSCORE buffer seed
          c. warmup guard (bar_count < startup_bars → return)
          d. Trailing / hard stop check
          e. Exit signal check
          f. G1 + G9 + DailyKill checks    ← fail-closed gates
          g. _sl_entry_blocked(canon)       ← SLGateService extended gates
          h. RC1 check
          i. Capacity check
          j. Entry signal check
          k. _sl_size_mult(canon) × base_qty   ← VSCORE-adjusted sizing

KEY CONSTANTS AND WHERE THEY COME FROM
---------------------------------------
RC1 calendar: 30.4375 days/month (= 365.25/12, mean Gregorian month)
BTC SMA bars: cfg.btc_sma_bars (default 4800 = 200 days × 24h)
G9 bars-per-day: derive from cfg.timeframe — do not hardcode
"""
from __future__ import annotations

import logging
import sqlite3
import time as _time
from collections import deque
from dataclasses import dataclass, field  # field used by _SymState dataclass
from pathlib import Path as _Path
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import BarAggregation, OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from strategies.shared.prefixed_hedging_strategy import PrefixedHedgingStrategy

# ── Shared modules (L2) ──────────────────────────────────────────────────────
from strategies.shared.boot_checks import assert_bnb_burn_disabled
from strategies.shared.futures_risk import get_strategy_equity
from strategies.shared.nui_pg_wiring import init_nui_and_pg, register_force_exit_callback
from strategies.shared.b0_boot_phase import (
    b0_enter_phase1,
    b0_install_phase_promote_timer,
    b0_mark_indicators_rebuilt,
    b0_mark_reconciliation_clean,
    b0_phase_allows,
)
# BP-003: composed services + service-binding forwarder mixins (the v2 model).
# This demo is the canonical wiring reference, so it shows the FULL 4-service
# shape: position metadata + order-event logging + SL-gate + daily-PnL-kill, held
# by composition and bound to the strategy surface via the forwarder mixins. The
# deprecated v1 *_mixin chain is gone (BP-004 deprecates those modules).
from strategies.shared.services import (
    DailyPnLKillService,
    OrderEventLogForwarder,
    OrderLogService,
    PositionMetadataForwarder,
    PositionMetadataService,
    RiskGateForwarder,
    SLGateService,
)

log = logging.getLogger(__name__)

# ── Health file path (derived from strategy_id at runtime — not hardcoded) ──
# Set in on_start() after cfg is available:  self._health_file = _Path(...)
_HEALTH_FILE_FALLBACK = _Path("/tmp/demo_strategy_health")

# ── Symbol normalisation (import from shared, do NOT duplicate inline) ───────
# TODO: when shared/symbol_normalization.py exposes FUTURES_SYMBOL_MAP, import it:
# from strategies.shared.symbol_normalization import FUTURES_SYMBOL_MAP as _FM, ...
# For now, local copy. This is the ONLY acceptable reason to have these inline.
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL: frozenset[str] = frozenset(["LUNA", "LUNC", "USTC", "BNB"])

# RC1 calendar constant — 30.4375 days/month (mean Gregorian = 365.25/12)
# Do NOT use 30 or 30.44 — these diverge >5 days over 12 months vs each other.
_DAYS_PER_MONTH_NS: int = int(30.4375 * 86400 * 1_000_000_000)


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class DemoStrategyConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """
    Config for DemoStrategy.

    SECTIONS (copy all verbatim into your strategy's Config class):
      ── REQUIRED: change per strategy ────────────────────────────────────
      universe, venue, timeframe, initial_equity, position_id_prefix,
      nui_strategy_id, nui_display_name + your signal params

      ── GATE_STACK: copy verbatim ─────────────────────────────────────────
      g1_enabled ... gvwap_width_enabled (all gate toggles)

      ── RUNTIME: env-specific ────────────────────────────────────────────
      db_path, preload_end_ts_ns, dry_run, pg_dsn, pg_marketdata_dsn,
      daily_kill_threshold, hard_floor_pct, allow_bnb_discount,
      settlement_currency

      ── NUI: display only ─────────────────────────────────────────────────
      nui_db_path, nui_mode, nui_version, heartbeat_interval_secs,
      risk_state_persistence_enabled
    """

    # ── REQUIRED ─────────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()          # empty → PG dynamic discovery
    venue: str = "BINANCE"
    timeframe: str = "5m"                   # used to derive bars_per_day for G9

    initial_equity: float = 400.0
    max_open_trades: int = 10
    fee: float = 0.0005

    # ── YOUR SIGNAL PARAMS HERE ───────────────────────────────────────────────
    # Example: EMA parameters, RSI thresholds, Donchian N, etc.
    startup_bars: int = 100                 # bars before indicators are warm
    stoploss: float = 0.10                  # 10% hard stop as fraction

    # ── GATE_STACK (copy verbatim to every strategy) ─────────────────────────
    # G1: BTC SMA-200d regime gate
    g1_enabled: bool = True
    btc_sma_bars: int = 4800                # 200 days × 24 bars/day

    # G2: Funding crowding gate (requires db_path + funding tables)
    g2_enabled: bool = False
    # NOTE: StrategyConfig inherits msgspec.Struct — field(default_factory=dict) stores
    # a Field descriptor object, NOT an empty dict. Use plain {} instead.
    g2_thresholds: dict = {}

    # G9: Volume universe filter
    g9_enabled: bool = True
    min_daily_notional_usdt: float = 2_000_000.0   # $2M/day default
    volume_lookback_days: int = 30

    # G9-LIQ: Per-entry intraday liquidity gate
    g9_liq_enabled: bool = False
    g9_liq_mult: float = 10.0

    # G7: Volume-sorted deferred signal buffer
    g7_volume_sort: bool = True

    # RC1: Minimum listing history filter
    rc1_enabled: bool = False
    min_history_months: int = 0

    # REG-V11: 4-state BTC regime size scaler
    reg_v11_enabled: bool = True

    # S13: BTC EMA-200 level soft suppress
    s13_enabled: bool = False

    # S14: BTC EMA-200 slope soft suppress
    s14_enabled: bool = False

    # VSCORE: Per-symbol realised-vol size scaler
    vscore_enabled: bool = False

    # GAMMA: IS-Sharpe per-symbol gate (stub — not yet active)
    gamma_enabled: bool = False

    # G2-HO: Carry-based size scaler
    g2_ho_enabled: bool = False

    # G-VWAP gates (3 layers)
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled: bool = False
    gvwap_width_enabled: bool = False

    # ── RUNTIME ──────────────────────────────────────────────────────────────
    db_path: str = ""                       # SQLite master_data.sqlite path
    preload_end_ts_ns: int = 0              # 0 = preload up to present
    dry_run: bool = True                    # MUST be False for live trading
    pg_dsn: str = ""                        # resolved via read_pg_dsn() if empty
    pg_marketdata_dsn: str = ""             # resolved via read_pg_dsn() if empty

    daily_kill_threshold: float = 0.08     # -8% daily drawdown kill
    hard_floor_pct: float = 0.12           # -12% catastrophic floor
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"

    # ── RUNTIME: prefix ──────────────────────────────────────────────────────
    position_id_prefix: str = "DEMO-"      # REQUIRED: unique per strategy slot

    # ── NUI ──────────────────────────────────────────────────────────────────
    nui_db_path: str = ""
    nui_strategy_id: str = "demo_strategy_binance_nt"
    nui_display_name: str = "Demo Strategy"
    nui_version: str = "1.0.0"
    nui_mode: str = "live"
    heartbeat_interval_secs: int = 180
    risk_state_persistence_enabled: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol state dataclass — YOUR indicator buffers go here
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _SymState:
    bar_count: int = 0
    first_bar_ts_ns: Optional[int] = None
    entry_price: Optional[float] = None

    # Volume notional deque for G9 (maxlen = volume_lookback_days × bars_per_day)
    # Sized conservatively; G9 uses only the last volume_lookback_days worth
    vol_not: deque = field(default_factory=lambda: deque(maxlen=10_000))

    # ── YOUR INDICATOR STATE ─────────────────────────────────────────────────
    # Example: EMA, RSI, ATR etc. Set to None; populate in _update_indicators()
    ema_fast: Optional[float] = None
    ema_slow: Optional[float] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Entry metadata — stored in PositionMetadataService (self._pos_meta) for each open position
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _EntryMeta:
    canon: str
    entry_price: float
    # Add any per-trade metadata needed for NUI reporting or exit logic


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy class — inherits the BP-003 service-binding forwarder mixins (before
# the NT Strategy base, the position the v1 mixins held). Keep this order.
# ═══════════════════════════════════════════════════════════════════════════════

class DemoStrategy_NT(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    PrefixedHedgingStrategy,  # fleet-standardized prefixed HEDGING position ids
):
    """Demo strategy — canonical wiring reference for the NT-V3 fleet.

    BP-003 (composed services + forwarders): cross-cutting behaviour is held by
    four composed services constructed in ``__init__`` / ``on_start`` —
    ``self._pos_meta`` (PositionMetadataService), ``self._order_log``
    (OrderLogService), ``self._sl_gate`` (SLGateService), ``self._daily_kill``
    (DailyPnLKillService) — and the method surface those used to expose via the
    4-mixin chain is now inherited from the forwarder mixins above. The forwarders
    forward to the services; the services own the logic. New strategies scaffolded
    from this template inherit the forwarders out of the box.
    """

    # BP-003 migration marker — recognized by nui/sdk/strategy_checks.py check #3
    # (check_canonical_mro) + the MRO gates: a composed-service strategy holds
    # these services and inherits NONE of the deprecated 4-mixin chain.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
        "SLGateService",
        "DailyPnLKillService",
    )

    # BP-003: SL-gate methods the strategy CALLS that RiskGateForwarder does not
    # provide are kept as thin local shims. _sl_observe_close (VSCORE close-seed)
    # is called in _process_bar + _preload_from_db; it forwards to the service
    # (same as S3/S8). The forwarder intentionally carries only the 4 core SL-gate
    # methods, so any strategy that uses _sl_observe_close must declare this shim.
    def _sl_observe_close(self, canon: str, close: float) -> None:
        self._sl_gate._sl_observe_close(canon, close)

    def __init__(self, config: DemoStrategyConfig) -> None:
        super().__init__(config)
        self.cfg = config

        # ── BP-003: the four composed services ───────────────────────────────
        # PositionMetadataService + SLGateService + DailyPnLKillService are built
        # here (where the v1 _init_metadata_mixin / _sl_gates_init owner used to
        # initialise); OrderLogService is rebuilt in on_start once self.id is
        # valid, but seeded here so an order event before on_start degrades
        # gracefully instead of raising AttributeError. The forwarder mixins
        # (inherited above) expose the method surface that delegates to these.
        # _EntryMeta is the per-position metadata class — the SAME class the
        # strategy attaches to live positions, so on_save/on_load round-trips
        # cleanly. (v1's PositionMetadataMixin used the default BaseEntryMetadata
        # here, which mismatched the live _EntryMeta fields — a latent reload bug;
        # the template ships the consistent class. NT-core is agnostic: on_save
        # persists opaque bytes and never instantiates this dataclass.)
        self._pos_meta = PositionMetadataService(self, _EntryMeta)
        self._sl_gate = SLGateService(strategy=self, cfg=config)
        self._daily_kill = DailyPnLKillService(threshold=config.daily_kill_threshold)
        self._order_log = OrderLogService(strategy_id="")

        # ── Per-symbol state ─────────────────────────────────────────────────
        self._st: dict[str, _SymState] = {}
        self._positions: dict[str, float] = {}           # canon → entry_price

        # ── BTC G1 buffers ───────────────────────────────────────────────────
        # Named _btc_sma_buf so SLGateService auto-detects it in _sl_gates_init()
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None

        # ── G7 signal queue ──────────────────────────────────────────────────
        # Key = bar ts_event (ns), value = list of pending entry dicts
        self._signal_queue: dict[int, list[dict]] = {}

        # ── RC1 first-bar timestamps (ns per canon symbol) ───────────────────
        self._first_bar_ts: dict[str, int] = {}

        # ── F-A14 funding-rate anchor (set at top of on_bar) ─────────────────
        self._sl_current_bar_ts_ns: int = 0

        # NOTE: _pending_entry_ctx / _pending_exit_ctx now live on
        # self._pos_meta (PositionMetadataService, constructed above) and are
        # exposed read-through via PositionMetadataForwarder. Do NOT assign them
        # on self — they are read-only forwarder properties.
        self._preloading: bool = False

        # ── Latest mark prices (for NUI UPNL reporting) ──────────────────────
        self._latest_mark: dict = {}

        # ── Health file path — derived from config, not hardcoded ────────────
        _hf_name = getattr(config, "nui_strategy_id", "demo_strategy")
        self._health_file = _Path(f"/tmp/{_hf_name}_health")

        # ── Derive bars-per-day from configured timeframe ────────────────────
        # Used in G9 to compute avg_daily_notional correctly
        self._bars_per_day: int = _bars_per_day(config.timeframe)

        # ── EMA alpha constants for YOUR indicators (example) ───────────────
        # self._a_fast = 2.0 / (config.fast_n + 1)
        # self._a_slow = 2.0 / (config.slow_n + 1)

    # ═══════════════════════════════════════════════════════════════════════════
    # Lifecycle
    # ═══════════════════════════════════════════════════════════════════════════

    def on_start(self) -> None:
        """
        Canonical on_start sequence.  Follow this order exactly.
        Adding steps out of order is the #1 source of crashes at startup.
        """

        # ── Step 1: NT base class ─────────────────────────────────────────────
        super().on_start()

        # ── Step 2-4: composed-service init (BP-003) ─────────────────────────
        # OrderLogService is rebuilt now that self.id is valid (replaces the v1
        # _init_order_lifecycle, which only stamped the strategy id). The position
        # metadata service was already built in __init__ (replaces
        # _init_metadata_mixin). The daily-PnL-kill baseline reset is a runtime
        # call, still made here via the RiskGateForwarder surface.
        self._order_log = OrderLogService(strategy_id=str(self.id))        # L2
        self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)      # L2

        # ── Step 5: L3 SDK bootstrap ─────────────────────────────────────────
        # Order matters: assert_bnb_burn BEFORE init_nui_and_pg.
        # register_force_exit AFTER init_nui_and_pg (needs _nui_client set).
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

        # ── Step 5.5: B.0 Phase 1 entry — load own open positions + arm safety
        # See NT-V3 docs/B0_SAFETY_FIRST_BOOT_DESIGN.md. After this call:
        #   - self._b0_phase == PHASE_IMMEDIATE_SAFETY (1)
        #   - self._b0_open_positions_at_boot is the recovered list
        #   - force_exit callback is already wired (step 5 above)
        # Strategies that subscribe mark-prices for open-position
        # instruments do so here, ahead of the full-universe subscribe.
        b0_enter_phase1(self)

        # ── Step 6: BTC buffers (SLGateService auto-detects _btc_sma_buf) ──────
        # Already allocated in __init__; nothing extra needed here.

        # ── Step 7: Universe discovery ────────────────────────────────────────
        if self.cfg.universe:
            syms = [s for s in self.cfg.universe if s not in _BL]
            log.info("[DEMO] Explicit universe: %d symbols", len(syms))
        else:
            from strategies.shared.universe_discovery import (
                discover_symbols_from_pg,
                filter_by_rc1,
            )
            _raw = discover_symbols_from_pg()
            if not _raw:
                raise RuntimeError(
                    "[DEMO] Universe discovery returned 0 symbols — abort on_start. "
                    "Check pg_marketdata DSN and volume tables."
                )
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1("", sorted(_raw), self.cfg.min_history_months))
            syms = sorted(s for s in _raw if s not in _BL)
            log.info("[DEMO] Dynamic universe: %d symbols after blacklist", len(syms))

        # ── Step 8a: Per-symbol state + subscriptions ─────────────────────────
        for canon in syms:
            raw = _FM.get(canon, canon)
            self._st[canon] = _SymState()
            bt = BarType.from_str(
                f"{raw}USDT-PERP.{self.cfg.venue}"
                f"-{_timeframe_to_nt(self.cfg.timeframe)}-LAST-EXTERNAL"
            )
            self.subscribe_bars(bt)
            iid = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
            try:
                self.subscribe_mark_prices(iid)
            except Exception as exc:
                log.warning("[DEMO] mark_price subscribe failed for %s: %s", canon, exc)

        # ── Step 9: BTC 1h bar subscription ─────────────────────────────────
        # REQUIRED even if g1_enabled=False — SLGateService REG-V11 needs BTC bars.
        self.subscribe_bars(
            BarType.from_str(f"BTCUSDT-PERP.{self.cfg.venue}-1-HOUR-LAST-EXTERNAL")
        )

        # ── Step 10: Preload ──────────────────────────────────────────────────
        self._load_first_bar_ts()
        if self.cfg.db_path:
            self._preload_from_db()

        # ── Step 11: Gate init — MUST be last (before B.0 timer install) ────
        # _sl_gates_init() reads _btc_sma_buf and warns if called after bars processed.
        self._sl_gates_init()

        # ── Step 12: B.0 indicator-rebuild + reconciliation markers ─────────
        # Preload completed in step 10, so the indicator rebuild flag fires
        # here. The reconciliation-clean flag is a per-strategy concern —
        # production strategies set it from their on_event handler when NT-
        # core's ExecutionMassStatus reports a clean cycle. The demo opts
        # the easy path: mark clean immediately so the phase-promote timer
        # can reach phase 3 on the 60s dwell alone. Real strategies SHOULD
        # replace this with an on_event hook.
        b0_mark_indicators_rebuilt(self)
        b0_mark_reconciliation_clean(self)  # TODO(per-strategy): replace
                                            # with on_event(MassStatus)

        # ── Step 13: B.0 phase-promote timer install ─────────────────────────
        # Drives the (phase 1 → 2 → 3) state machine automatically. Per
        # design §2 the dwell lower bounds are 5 s (1→2) and 60 s (2→3).
        # Phase 3 also requires the two markers set above + the sidecar
        # cache-age < 300 s gate (probed by the timer).
        b0_install_phase_promote_timer(self)

        log.info(
            "[DEMO] on_start complete: %d symbols, bars_per_day=%d, "
            "g1=%s g9=%s reg_v11=%s g7=%s b0_phase=%d",
            len(syms), self._bars_per_day,
            self.cfg.g1_enabled, self.cfg.g9_enabled,
            self.cfg.reg_v11_enabled, self.cfg.g7_volume_sort,
            getattr(self, "_b0_phase", 0),
        )

    def on_stop(self) -> None:
        self._signal_queue.clear()
        log.info("[DEMO] on_stop")

    # ═══════════════════════════════════════════════════════════════════════════
    # Bar routing
    # ═══════════════════════════════════════════════════════════════════════════

    def on_bar(self, bar: Bar) -> None:
        # ── Docker HEALTHCHECK signal ──────────────────────────────────────────
        self._health_file.write_text(str(_time.time()))

        # ── F-A14: anchor funding-rate timestamp for G2/G2-HO lookups ─────────
        self._sl_current_bar_ts_ns = bar.ts_event

        # ── Daily PnL kill — reset baseline at 00:00 UTC (must be called every bar) ─
        # Mixin docstring requires this call; without it the baseline never rolls over.
        self._daily_pnl_kill_check_reset(current_equity=get_strategy_equity(self))

        # ── G7: flush previous bar's queued signals before processing this bar ─
        if self.cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)

        # ── Decode symbol and aggregation ──────────────────────────────────────
        spec = bar.bar_type.spec
        sym_raw = bar.bar_type.instrument_id.symbol.value
        sym = sym_raw.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        base = sym[:-4]
        canon = _FR.get(base, base)

        # ── BTC 1h bar → G1 + REG-V11 + SLGateService ──────────────────────────
        if canon == "BTC" and spec.aggregation == BarAggregation.HOUR:
            self._btc_sma_buf.append(float(bar.close))
            # _sl_on_btc_bar(high, low) — exactly 2 positional args, NO volume/ts
            self._sl_on_btc_bar(float(bar.high), float(bar.low))
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars
            return

        # ── Strategy timeframe bar ─────────────────────────────────────────────
        if canon not in self._st:
            return
        self._process_bar(canon, bar)

    # ═══════════════════════════════════════════════════════════════════════════
    # Core bar processor — replace signal logic inside this method
    # ═══════════════════════════════════════════════════════════════════════════

    def _process_bar(self, canon: str, bar: Bar) -> None:
        st = self._st[canon]
        close = float(bar.close)
        high = float(bar.high)
        low = float(bar.low)
        volume = float(bar.volume)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        # ── Step 5a: Update indicators ────────────────────────────────────────
        self._update_indicators(st, close, high, low, volume)

        # ── Step 5b: Seed VSCORE buffer from every bar (F-A17 / Item 13) ──────
        # Must be called for EVERY bar, including preload and warmup bars.
        self._sl_observe_close(canon, close)

        st.bar_count += 1

        # Return during preload or warmup — indicators not yet warm
        if self._preloading or st.bar_count < self.cfg.startup_bars:
            return

        raw = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id))

        # ── Step 5d: Hard stop check ──────────────────────────────────────────
        if canon in self._positions:
            entry = self._positions[canon]
            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[DEMO] %s HARD-STOP close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, reason="hard_stop")
                return

        # ── Step 5e: Exit signal (YOUR LOGIC) ─────────────────────────────────
        if canon in self._positions:
            if self._exit_signal(st, close):
                self._close_position(canon, bar, reason="signal")
                return

        # ── Step 5f: G1 — BTC bear regime ────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            if canon in self._positions:
                log.info("[DEMO] G1 force-exit %s — BTC bear regime", canon)
                self._close_position(canon, bar, "g1_bear_force_exit")
            return

        # ── Step 5f: G9 — Volume universe ────────────────────────────────────
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Step 5f: Daily P&L kill ───────────────────────────────────────────
        if self._daily_pnl_kill_blocks_entry(get_strategy_equity(self)):
            return

        # ── Step 5g: SLGateService extended gates (G2/S13/S14/REG-V11/VSCORE/…) ─
        _blocked, _reason = self._sl_entry_blocked(canon)
        if _blocked:
            log.debug("[DEMO] %s blocked by %s", canon, _reason)
            return

        # ── Step 5h: RC1 — minimum listing history ────────────────────────────
        if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
            return

        # ── Step 5i: Capacity ─────────────────────────────────────────────────
        if canon in self._positions or nt_has_pos:
            return                          # already have a position in this symbol
        if len(self._positions) >= self.cfg.max_open_trades:
            return

        # ── Step 5j: Entry signal (YOUR LOGIC) ───────────────────────────────
        # B.0: entries are disabled in phases 0/1/2. The phase-promote
        # timer flips to PHASE_FULL_FUNCTIONALITY once the AND-gate (sidecar
        # fresh + reconciliation clean + indicators rebuilt + 60 s dwell)
        # passes. Honoring existing positions / SL / force_exit is NOT
        # gated — only the entry-signal path is.
        if not b0_phase_allows(self, "enter_new_position"):
            return
        if not self._entry_signal(st, close):
            return

        # ── Step 5k: Submit entry (with VSCORE-adjusted sizing) ───────────────
        if self.cfg.g7_volume_sort:
            ts_key = int(bar.ts_event)
            if ts_key not in self._signal_queue:
                self._signal_queue[ts_key] = []
            self._signal_queue[ts_key].append({
                "sym": canon,
                "bar": bar,
                "volume": close * volume,   # USDT notional for G7 sort
            })
        else:
            self._open_position(canon, bar)

    # ═══════════════════════════════════════════════════════════════════════════
    # Signal logic — REPLACE WITH YOUR ALPHA
    # ═══════════════════════════════════════════════════════════════════════════

    def _update_indicators(
        self,
        st: _SymState,
        close: float,
        high: float,
        low: float,
        volume: float,
    ) -> None:
        """Update all rolling indicator state for this symbol + bar."""
        st.vol_not.append(close * volume)
        # YOUR INDICATOR UPDATES HERE
        # Example:
        # if st.ema_fast is None:
        #     st.ema_fast = st.ema_slow = close
        # else:
        #     st.ema_fast += self._a_fast * (close - st.ema_fast)
        #     st.ema_slow += self._a_slow * (close - st.ema_slow)

    def _entry_signal(self, st: _SymState, close: float) -> bool:
        """Return True if entry conditions are met. Replace with your alpha."""
        # Indicators not warm yet
        if st.ema_fast is None or st.ema_slow is None:
            return False
        # Example: golden cross
        return st.ema_fast > st.ema_slow

    def _exit_signal(self, st: _SymState, close: float) -> bool:
        """Return True if exit conditions are met. Replace with your alpha."""
        if st.ema_fast is None or st.ema_slow is None:
            return False
        # Example: death cross
        return st.ema_fast < st.ema_slow

    # ═══════════════════════════════════════════════════════════════════════════
    # Gate helpers
    # ═══════════════════════════════════════════════════════════════════════════

    def _g1_ok(self) -> bool:
        """G1: BTC close > SMA(btc_sma_bars). Fail-open during warmup."""
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return float(self._btc_sma_buf[-1]) > self._btc_sma

    def _g9_ok(self, st: _SymState) -> bool:
        """G9: avg daily notional >= min_daily_notional_usdt. Fail-open during warmup."""
        lookback = self.cfg.volume_lookback_days * self._bars_per_day
        n = min(len(st.vol_not), lookback)
        if n < self._bars_per_day:
            return True                     # less than 1 full day → warmup
        avg_daily = (sum(list(st.vol_not)[-n:]) / n) * self._bars_per_day
        return avg_daily >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_ns: int) -> bool:
        """RC1: symbol must have at least min_history_months of data."""
        first = self._first_bar_ts.get(canon)
        if first is None:
            return True                     # no first-bar data → fail-open
        # Use canonical 30.4375 days/month constant (not 30 or 30.44)
        cutoff_ns = ts_ns - int(self.cfg.min_history_months * _DAYS_PER_MONTH_NS)
        return first <= cutoff_ns

    # ═══════════════════════════════════════════════════════════════════════════
    # G7 signal queue
    # ═══════════════════════════════════════════════════════════════════════════

    def _flush_signal_queue(self, current_ts_ns: int) -> None:
        """Flush signals queued from the previous bar, sorted by USDT notional."""
        stale = [ts for ts in self._signal_queue if ts < current_ts_ns]
        if not stale:
            return
        pending: list[dict] = []
        for ts in stale:
            pending.extend(self._signal_queue.pop(ts))
        pending.sort(key=lambda x: x["volume"], reverse=True)
        log.info("[DEMO] G7 flush: %d signals (sorted by notional)", len(pending))
        for sig in pending:
            sym = sig["sym"]
            if sym in self._positions:
                continue
            if len(self._positions) >= self.cfg.max_open_trades:
                break
            self._open_position(sym, sig["bar"])

    # ═══════════════════════════════════════════════════════════════════════════
    # Order management
    # ═══════════════════════════════════════════════════════════════════════════

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = float(bar.close)
            return
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            return

        # Base size: equal-weight across max_open_trades
        base_qty = (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)) \
                   * (1 - self.cfg.fee) / float(bar.close)

        # ── VSCORE-adjusted sizing ────────────────────────────────────────────
        # _sl_size_mult returns a multiplier in [0.25, 1.5] based on realised vol.
        # Always apply even if vscore_enabled=False (returns 1.0 when disabled).
        qty_raw = base_qty * self._sl_size_mult(canon)

        try:
            qty = instrument.make_qty(qty_raw)
        except ValueError:
            return                          # rounds to 0 for integer-lot instruments

        order = self.order_factory.market(
            instrument_id=inst_id,
            order_side=OrderSide.BUY,
            quantity=qty,
            time_in_force=TimeInForce.IOC,
        )
        self.register_pending_entry(
            order.client_order_id.value,
            _EntryMeta(canon=canon, entry_price=float(bar.close)),
        )
        self.submit_order(order)
        self._positions[canon] = float(bar.close)
        log.info(
            "[DEMO] OPEN %s @ %.4f qty=%.4f (vscore_mult=%.2f)",
            canon, float(bar.close), float(qty), self._sl_size_mult(canon),
        )

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None)
            return
        for pos in positions:
            close_order = self.order_factory.market(
                instrument_id=inst_id,
                order_side=OrderSide.SELL,
                quantity=pos.quantity,
                time_in_force=TimeInForce.IOC,
                reduce_only=True,
            )
            self.register_pending_exit(
                close_order.client_order_id.value,
                inst_id.symbol.value,
            )
            self.submit_order(close_order, position_id=pos.id)
        self._positions.pop(canon, None)
        log.info("[DEMO] CLOSE %s reason=%s", canon, reason)

    # ═══════════════════════════════════════════════════════════════════════════
    # NT event hooks — delegate to shared fill_handlers (DO NOT inline)
    # ═══════════════════════════════════════════════════════════════════════════

    # BP-003: the 11 uniformly-thin order events (9 informational +
    # cancel_rejected + modify_rejected) are inherited from OrderEventLogForwarder.
    # on_order_denied is kept local (the forwarder omits it because strategies
    # customize it across the fleet — see forwarders.py); here it is the thin
    # log+super form the v1 OrderLifecycleMixin provided. filled/rejected/
    # canceled/expired are hand-handled below (fill-handler dispatch).
    def on_order_denied(self, event) -> None:
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)

    def on_order_filled(self, event) -> None:
        super().on_order_filled(event)
        from strategies.shared import fill_handlers
        coid = event.client_order_id.value
        if coid in self._pending_entry_ctx:
            fill_handlers.handle_entry_fill(self, event)
        elif coid in self._pending_exit_ctx:
            fill_handlers.handle_exit_fill(self, event)

    def on_order_rejected(self, event) -> None:
        super().on_order_rejected(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_rejection(self, event)

    def on_order_canceled(self, event) -> None:
        super().on_order_canceled(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def on_order_expired(self, event) -> None:
        super().on_order_expired(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        self._latest_mark[mark.instrument_id] = mark.value

    # ═══════════════════════════════════════════════════════════════════════════
    # Preload helpers — load historical bars from SQLite to warm indicators
    # ═══════════════════════════════════════════════════════════════════════════

    def _preload_from_db(self) -> None:
        """
        Warm all per-symbol indicator state from the SQLite candle store.
        Loads startup_bars + 100 buffer bars (extra buffer for indicator convergence).
        Also seeds VSCORE buffer via _sl_observe_close() for every bar loaded.
        """
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        tf = self.cfg.timeframe
        log.info("[DEMO] preloading %d %s bars per symbol", n_bars, tf)
        try:
            con = sqlite3.connect(self.cfg.db_path)
            total = 0
            for canon in list(self._st.keys()):
                raw = _FM.get(canon, canon)
                query = (
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    f"WHERE symbol=? AND venue='BINANCE' AND timeframe=? "
                    + ("AND ts_ns <= ? " if cutoff else "")
                    + "ORDER BY ts_ns DESC LIMIT ?"
                )
                params = (raw, tf, cutoff, n_bars) if cutoff else (raw, tf, n_bars)
                rows = con.execute(query, params).fetchall()
                for _, op, hi, lo, cl, vl in reversed(rows):
                    self._update_indicators(self._st[canon], cl, hi, lo, vl)
                    self._st[canon].bar_count += 1
                    # F-A17 / Item 13: seed VSCORE + G-VWAP buffers from preload
                    self._sl_observe_close(canon, float(cl))
                total += len(rows)
            con.close()
            log.info("[DEMO] preload complete: %d total rows", total)
        except Exception as exc:
            log.error("[DEMO] preload failed: %s", exc)
        finally:
            self._preloading = False

    def _load_first_bar_ts(self) -> None:
        """Load the earliest candle timestamp per symbol for RC1 gate."""
        if not self.cfg.db_path:
            return
        tf = self.cfg.timeframe
        try:
            con = sqlite3.connect(self.cfg.db_path)
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe=? GROUP BY symbol",
                (tf,),
            ).fetchall()
            for sym, ts in rows:
                base = sym.replace("USDT", "")
                canon = _FR.get(base, base)
                self._first_bar_ts[base] = ts
                self._first_bar_ts[canon] = ts
            con.close()
        except Exception as exc:
            log.warning("[DEMO] _load_first_bar_ts failed: %s", exc)

    # ═══════════════════════════════════════════════════════════════════════════
    # BNB burn preflight — DO NOT COPY INLINE. Use this exact method.
    # When shared/boot_checks.py gains a default implementation, delete this.
    # ═══════════════════════════════════════════════════════════════════════════

    def _fetch_bnb_burn_status(self) -> dict:
        """
        Signed GET /sapi/v1/bnbBurn/status.
        Returns stub {spotBNBBurn: False} for demo/testnet (SAPI not accessible).
        """
        import os
        if os.environ.get("STRATEGY_MODE", "demo") != "live":
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        import requests
        from strategies.shared.signing import binance_headers, sign_query
        api_key = _Path("/run/secrets/binance_api_key").read_text().strip()
        api_secret = _Path("/run/secrets/binance_api_secret").read_text().strip()
        qs = sign_query({}, api_secret)
        url = f"https://api.binance.com/sapi/v1/bnbBurn/status?{qs}"
        resp = requests.get(url, headers=binance_headers(api_key), timeout=10)
        resp.raise_for_status()
        return resp.json()

    # ═══════════════════════════════════════════════════════════════════════════
    # NUI heartbeat — called by the SDK timer
    # ═══════════════════════════════════════════════════════════════════════════

    def _nui_heartbeat(self, _) -> None:
        try:
            self._nui_client.poll(
                equity=get_strategy_equity(self),
                open_pnl=0.0,
                open_positions=len(self.cache.positions_open(strategy_id=self.id)),
                drawdown_pct=0.0,
            )
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════════════
# Module-level helpers
# ═══════════════════════════════════════════════════════════════════════════════

def _bars_per_day(timeframe: str) -> int:
    """Derive bars per day from timeframe string (e.g. '5m' → 288)."""
    tf = timeframe.lower().strip()
    if tf.endswith("m"):
        mins = int(tf[:-1])
        return 1440 // mins
    if tf.endswith("h"):
        hours = int(tf[:-1])
        return 24 // hours
    if tf == "1d":
        return 1
    raise ValueError(f"Unrecognised timeframe: {timeframe!r}")


def _timeframe_to_nt(timeframe: str) -> str:
    """Convert '5m' → '5-MINUTE', '1h' → '1-HOUR', '1d' → '1-DAY'."""
    tf = timeframe.lower().strip()
    unit_map = {"m": "MINUTE", "h": "HOUR", "d": "DAY"}
    for suffix, unit in unit_map.items():
        if tf.endswith(suffix):
            n = tf[:-1]
            return f"{n}-{unit}"
    raise ValueError(f"Unrecognised timeframe: {timeframe!r}")
