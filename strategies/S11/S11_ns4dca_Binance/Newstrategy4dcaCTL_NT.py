"""
Newstrategy4dcaCTL_NT.py — NautilusTrader Strategy for ns4dca CTL (Binance Spot).

Ported from VBT validated code:
  - Signals: core/signals.py (10 entry signals, 6 exit conditions)
  - Indicators: core/indicators.py (compute_all_5m, compute_all_1h)
  - Config: core/config.py (all params, universe)

This NT file is the canonical implementation. See STRATEGY.md for audit history.

Architecture:
  - Self-contained: ALL signal logic via core/ imports
  - Event-driven: deque buffers → numpy arrays → compute_all_5m → signal eval
  - Long-only spot: BinanceAccountType.SPOT, buy/sell spot only
  - 5m timeframe: 288 bars/day, warmup 220 bars (~18h)
  - 1h BTC bars: separate subscription for S13/S14 gates

Signal stack (10 entry signals, priority order):
  nfi_7 > nfi_37 > nfi_44 > vwap > local_uptrend > nfix29 > nfix39 > clucha > break > dip

Exit conditions (checked in order):
  1. stoploss_floor (-12%)
  2. trail_target_1 / trail_target_2 (configurable profit/drawdown)
  3. EMA crossover (sell1/sell2 — HMA50 + RSI + high_offset)
  4. Deadfish (narrow BB + below EMA200 + CMF < 0)
  5. Fisher trend (HA declining + fisher threshold)

Gates:
  S13: clucha suppressed when BTC 1h close < EMA200
  S14: nfix29 suppressed when BTC 1h EMA200 24-bar slope ≤ 0

Walk-forward validated results (152 pairs, CTL, OOS 2023-2026):
  Sharpe 1.529, MDD -2.1%, CAGR 12.4%, 1732 trades, Win 71.6%

DO NOT CHANGE without full WF revalidation:
  - All params in core/config.py BUY_PARAMS, SELL_PARAMS, NFI_PARAMS, SIGNAL_PARAMS, TRAIL_PARAMS
  - WARMUP_BARS = 220, MAX_OPEN_TRADES = 15
  - STOPLOSS_FLOOR = -0.12
  - STAKE_AMOUNT = 100.0
"""

# ═══════════════════════════════════════════════════════════════════════════
# SECTION A — Health
# ═══════════════════════════════════════════════════════════════════════════
from __future__ import annotations

import time as _time
from pathlib import Path as _Path

HEALTH_FILE  = _Path("/tmp/ns4dca_ctl_nt_health")
MAX_AGE_SECS = 900   # 15min — 5m bars + 10m buffer


def heartbeat() -> None:
    """Write current unix timestamp for Docker HEALTHCHECK."""
    HEALTH_FILE.write_text(str(_time.time()))


def is_alive() -> bool:
    try:
        return _time.time() - float(HEALTH_FILE.read_text()) < MAX_AGE_SECS
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════════════════
# SECTION B — Config
# ═══════════════════════════════════════════════════════════════════════════
import logging
import sqlite3
import os
import sys
import gc
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone  # noqa: E402
from decimal import Decimal
from typing import Optional

import numpy as np
import pandas as pd

from nautilus_trader.config import StrategyConfig
from nautilus_trader.common.events import TimeEvent
from nautilus_trader.model.data import Bar, BarSpecification, BarType, QuoteTick
from nautilus_trader.model.enums import (
    BarAggregation,
    OrderSide,
    OrderStatus,
    PriceType,
    TimeInForce,
)
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.model.objects import Price
from nautilus_trader.trading.strategy import Strategy

from strategies.shared.hard_floor_stop import (
    cancel_hard_floor_stop,
    cancel_protective_orders_for_positions,
    resolve_force_exit_target_position_ids,
    SAFETY_ORDER_TAG,
)
from strategies.shared import fill_handlers as _fill_handlers
from strategies.shared.entry_drift_warn import warn_on_currently_open_drift
from strategies.shared.log_truth import (
    admit_cache_position as _admit_cache_position,
    fetch_log_truth_keys as _fetch_log_truth_keys,
)

# Per-strategy prefix tokens for log-truth admission. Narrowing the fleet-wide
# default prevents cross-strategy phantom adoption (e.g. ns4dca-ctl admitting
# an AT-V11 or S1 cache position that happens to carry a generic prefix).
_STRATEGY_PREFIX_TOKENS = frozenset({"NS4DCA-", "NEWSTRATEGY", "-EXTERNAL"})

# B-007 (M6, 3rd deletion): S11 migrated off the 4-mixin chain to composed
# services. Order-event logging is held by OrderLogService and position
# metadata by PositionMetadataService (faithful 1:1 extractions of
# OrderLifecycleMixin / PositionMetadataMixin). SLGateMixin + DailyPnLKillMixin
# were DORMANT in S11 (zero self._sl_* / self._daily_* call sites; all gates
# default false) and are dropped entirely — their config fields are kept on the
# Config for NUI schema parity. Behavior is byte-identical to the pre-migration
# 4-mixin class, proven by the LD-22 parity gate against
# _newstrategy4dca_ctl_v1_frozen.py.
from strategies.shared.services.forwarders import (
    OrderEventLogForwarder,
    PositionMetadataForwarder,
)
from strategies.shared.services.order_log_service import OrderLogService
from strategies.shared.services.position_metadata_service import (
    PositionMetadataService,
)
from strategies.shared.order_sizing import (
    fixed_capital_quantity_to_step,
    quantize_qty_to_step,
)
from strategies.shared.risk_state import load_peak, save_peak
from strategies.shared.trade_logging import record_open
from strategies.shared.validation_observer import (
    DISABLED_VALIDATION_EVALUATION,
    ValidationObserverSession,
    canonical_float_hex,
)
from strategies.shared.strategy_capital import (
    FixedCapitalAuthorizationDenied,
    authorize_fixed_capital_route,
    configured_capital_reservation_mode,
    configured_fixed_capital_owner_instance_id,
    configured_fixed_fraction,
    prepare_fixed_capital_entry,
    read_fixed_capital_authority,
    record_shadow_entry_intent,
)

# Strategy-specific imports (core/ is a sibling directory)
_S13_DIR = _Path(__file__).parent
if str(_S13_DIR) not in sys.path:
    sys.path.insert(0, str(_S13_DIR))

from core.config import (
    BUY_PARAMS, SELL_PARAMS, NFI_PARAMS, SIGNAL_PARAMS, TRAIL_PARAMS,
    STAKE_AMOUNT, STOPLOSS_FLOOR, MIN_NOTIONAL_USDT,
    UNIVERSE, UNIVERSE_BLACKLIST,
    LIQUIDITY_LOOKBACK_BARS, LIQUIDITY_MULTIPLE_CTL,
)
from core.indicators import compute_all_5m, compute_all_1h, ema
from core.signals import (
    compute_entry_signals,
    sig_exit_trail,
)

log = logging.getLogger(__name__)


def _validation_number(value) -> str | None:
    """Project an already-computed numeric value into canonical JSON."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not np.isfinite(number):
        return None
    return canonical_float_hex(number)


def _validation_last_values(values: dict) -> dict[str, str | None]:
    """Project only the last already-computed value of each named series."""
    projected = {}
    for key in sorted(values):
        series = values[key]
        try:
            projected[str(key)] = _validation_number(series[-1])
        except (IndexError, KeyError, TypeError):
            projected[str(key)] = None
    return projected


class _ValidationBoundary:
    """Latch observation-only construction failures without entering actor flow."""

    __slots__ = ("_observation", "_phase")

    def __init__(self, observation, phase: str) -> None:
        self._observation = observation
        self._phase = phase

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, error, traceback) -> bool:
        del exc_type, traceback
        if error is None:
            return False
        self._observation.fail(error, phase=self._phase)
        return True


def _read_pg_marketdata_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("marketdata") (AUD-025).

    Bind-mounted at /app/sdk via ./nui/sdk:/app/sdk:ro per strategies.d/*.yml.
    Returns "" on ImportError (host test harness) or miss — call-sites treat
    empty as PG-unavailable and skip silently.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("marketdata") or ""


def _read_pg_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("strategy") (AUD-025)."""
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("strategy") or ""


class _NullNUIClient:
    """No-op NautilusUI client used when the SDK is unavailable."""

    def register(self, *args, **kwargs) -> None:
        return None

    def unregister(self, *args, **kwargs) -> None:
        return None

    def log(self, *args, **kwargs) -> None:
        return None

    def poll(self, *args, **kwargs) -> None:
        return None

    def queue_notification(self, *args, **kwargs) -> None:
        return None

    def report_open_trade(self, *args, **kwargs) -> None:
        return None

    def report_closed_trade(self, *args, **kwargs) -> None:
        return None

    def set_config(self, *args, **kwargs) -> None:
        return None

    def set_metadata(self, *args, **kwargs) -> None:
        return None


class Newstrategy4dcaCTL_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """Configuration for ns4dca CTL on NautilusTrader (Binance Spot)."""

    # ── Universe ─────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()     # empty = auto-discover from DB
    venue:    str = "binance"
    timeframe: str = "5m"

    # ── Dynamic-universe filters (INACTIVE on spot — see project_dynamic_universe_plan.md)
    # Fields declared here so the live YAML can supply forward-look values; the
    # spot strategy code does NOT read them yet. Defaults match the Futures variant
    # disabled state. Activation pending backtest validation per memory note
    # "S11 dynamic chain ready but INACTIVE — needs backtest validation".
    # Added 2026-05-21 as W1.T1 Option-A drift fix (AUD-035 sweep finding).
    min_market_cap_usd:  int                = 0          # 0 = filter disabled
    mcap_max_age_days:   int                = 14         # how stale a market_caps row may be
    meme_blacklist:      tuple[str, ...]    = ()         # uppercase bases, e.g. ("PEPE", "DOGE")

    # ── DB paths ─────────────────────────────────────────────────────────
    db_path:        str = ""    # binance_master_data.sqlite (5m candles)
    trades_db_path: str = ""    # trade logging

    # ── Execution ────────────────────────────────────────────────────────
    initial_equity: float = 4097.0
    dry_run:        bool  = True
    max_open_trades: int  = 10
    fee:            float = 0.001   # 0.10% per side (Binance spot)

    # ── Risk-state persistence (P02 / G4) ────────────────────────────────
    # When true, _peak_equity is persisted to Redis so a container restart
    # does not reset the drawdown HWM baseline. Default false → additive,
    # rollback by flipping to false and restarting.
    risk_state_persistence_enabled: bool = False

    # ── AL-P1-ORD-001: Hard floor stop (exchange-level catastrophic protection) ──
    # Fraction of entry price for the hard floor stop. 0.12 = 12% (matches STOPLOSS_FLOOR).
    # Set to 0.0 to disable. Spot does NOT support reduce_only — uses reduce_only=False.
    hard_floor_pct: float = 0.12

    # ── NautilusUI ───────────────────────────────────────────────────────
    nui_db_path:      str = ""
    nui_strategy_id:  str = "ns4dca_ctl_binance_nt"
    nui_display_name: str = "ns4dca CTL (NT Spot)"
    nui_version:      str = "1.0.0"
    nui_mode:         str = "dry"
    nui_heartbeat_interval_m: int = 3
    # AUD-035 fleet remediation 2026-05-22: run.py:667-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True

    # ── UPL-1: push-driven uPnL via quote-tick stream (spot) ────────────
    # Binance spot has no @markPrice stream, so we subscribe to
    # @bookTicker (best bid/ask) and cache the midpoint. _current_equity
    # prefers the pushed quote over the last 5m bar close so uPnL tracks
    # live market rather than the last completed bar. Fixes the "stuck
    # UPNL" bug family that shows zero uPnL between bar boundaries.
    quote_tick_enabled: bool = True

    # ── G1: BTC SMA-200d fleet-wide entry gate ───────────────────────────
    # Phase 1: entry block only. Force-exit deferred to Phase 2 pending
    # backtest comparison. btc_sma_bars=4800 requires _btc_1h_close maxlen≥5000.
    g1_enabled:    bool  = False
    btc_sma_bars:  int   = 4800   # 200 days × 24h at 1h bars

    # ── G9: Volume gate (rolling per-entry, SPOT $1M threshold) ─────────
    # PG candles is FUTURES only — no startup universe filter for S11.
    # Applied at _check_entry() time from live 5m close×volume buffers.
    g9_enabled:              bool  = False
    min_daily_notional_usdt: float = 1_000_000.0  # $1M/day (VBT-validated threshold)
    volume_lookback_days:    int   = 30

    # ── SLBT Gate Stack (canonical schema — see strategies/GATE_REGISTRY.md) ──
    # Schema is fleet-uniform; presence ≠ wired. In S11 SPOT today:
    #   - g1_enabled: live (defined above at L248, consumed at L864/1647/1728).
    #   - g9_enabled: live (defined above at L254, consumed at L868).
    #   - All other *_enabled toggles below: unwired in S11 — fields present
    #     so NUI sees the same toggle menu as the SLGateMixin strategies and
    #     so the B4-03 mixin retrofit can flip them on without a schema change.
    g2_enabled:          bool = False
    g9_liq_enabled:      bool = False
    g7_volume_sort:      bool = False
    rc1_enabled:         bool = False
    reg_v11_enabled:     bool = False
    s13_enabled:         bool = False
    s14_enabled:         bool = False
    vscore_enabled:      bool = False
    gamma_enabled:       bool = False
    g2_ho_enabled:       bool = False
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled:   bool = False
    gvwap_width_enabled: bool = False
    daily_kill_threshold: float = 0.08   # NO-OP in S11 today (no daily-kill mixin wired)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION C — Constants
# ═══════════════════════════════════════════════════════════════════════════

WARMUP_BARS     = 220    # bars before signals fire
MIN_BUFFER_BARS = 650    # longest indicator lookback
BTC_EMA200_SLOPE_BARS = 24  # 1h bars for EMA200 slope

# Merged params dict for signal/indicator functions
PARAMS = {
    **BUY_PARAMS, **SELL_PARAMS, **NFI_PARAMS,
    **SIGNAL_PARAMS, **TRAIL_PARAMS,
    "stoploss_floor": STOPLOSS_FLOOR,
}

# Signal priority for entry tag selection — highest numeric = highest priority
_SIGNAL_PRIORITY = {
    "nfi_7":         9,
    "nfi_37":        8,
    "nfi_44":        7,
    "vwap":          6,
    "local_uptrend": 5,
    "nfix29":        4,
    "nfix39":        3,
    "clucha_signal": 2,
    "break_signal":  1,
    "dip_signal":    0,
}

# Permanently excluded pairs
BLACKLIST = frozenset(UNIVERSE_BLACKLIST)


@dataclass
class _OpenPosition:
    """DEPRECATED — kept for dry-run mode only. Live mode uses PositionMetadataMixin."""
    symbol:        str
    entry_price:   float
    entry_ts:      pd.Timestamp
    size_usdt:     float        # notional in USDT
    peak_price:    float        # running max for trail
    entry_tag:     str = ""


@dataclass
class _S11EntryMetadata:
    """RR-W1-001: Strategy-specific metadata for open positions.

    NT Position provides: instrument_id, avg_px_open, quantity, ts_opened, side.
    This dataclass stores only what NT doesn't track natively.
    """
    entry_tag:   str = ""       # signal tag (dca_signal, nfi_7, etc.)
    peak_price:  float = 0.0    # running max for trailing stop
    size_usdt:   float = 0.0    # notional at entry (qty * price)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION D — NautilusTrader Strategy
# ═══════════════════════════════════════════════════════════════════════════

class Newstrategy4dcaCTL_NTStrategy(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    Strategy,
):
    """
    NautilusTrader execution for ns4dca CTL on Binance Spot.

    Self-contained: all signal logic via core/ imports.
    Event-driven: maintains deque buffers per pair, recomputes indicators on each bar.

    B-007 (M6, 3rd deletion): this class no longer inherits OrderLifecycleMixin /
    PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin. Order-event logging is
    held by ``self._order_log`` (OrderLogService) and position metadata by
    ``self._pos_meta`` (PositionMetadataService); the strategy keeps thin
    delegating shims (``register_pending_entry`` / ``register_pending_exit`` /
    ``attach_metadata`` / ``detach_metadata`` / ``get_metadata`` /
    ``pop_pending_entry_context`` / ``pop_pending_exit_context`` /
    ``clear_pending_order`` / ``open_position_count`` / ``open_metadata_count``
    / ``iter_open_positions`` …) so the fleet-wide shared modules
    (fill_handlers.py / entry_finalize.py) that call those names on ``self`` keep
    working unchanged (parity hazard H10). SLGateMixin + DailyPnLKillMixin were
    DORMANT in S11 (zero call sites; all gates false) and are dropped; their
    config fields stay on the Config for NUI schema parity. Behavior is
    byte-identical to the pre-migration 4-mixin class (proven by the LD-22 parity
    gate against ``_newstrategy4dca_ctl_v1_frozen.py``).

    Flow per 5m bar:
      1. Buffer the bar (OHLCV into deque)
      2. If bar is for BTC: update BTC 1h gate state
      3. For each open position: check 6 exit conditions
      4. For each non-position symbol: compute indicators → 10 entry signals → open if clear
      5. Cap enforcement: max 15 open positions
    """

    # B-007 (M6) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), tests/test_mixin_mro_canonical.py, and NS
    # strategies/shared/tests/test_mixin_mro.py: a composed-service strategy is
    # asserted to hold these services and to NOT inherit the deprecated 4-mixin
    # chain, in place of matching the canonical 4-mixin MRO tail.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
    )

    SUBSCRIBE_BATCH_SIZE = 50
    _STATE_SCHEMA_VERSION: int = 2  # RR-W1-001: bumped for metadata mixin

    def _metadata_class(self) -> type:
        return _S11EntryMetadata

    # ── BP-003: the 24-member position-metadata delegating surface is now
    # provided by PositionMetadataForwarder (inherited above), forwarding to
    # self._pos_meta. See strategies/shared/services/forwarders.py.

    # ── BP-003: the 11 uniformly-thin order-event handlers (9 informational
    # + cancel_rejected + modify_rejected) are now provided by
    # OrderEventLogForwarder (inherited above), each forwarding to self._order_log
    # then chaining super() to the NT base. S11 had all 16 as thin log+super
    # shims; the 5 the forwarder deliberately omits — filled/canceled/expired/
    # rejected (terminal) + denied (customized across the fleet) — stay here as
    # the same thin shims so their per-event log line is preserved (parity hazard
    # H1). self._order_log is constructed in on_start.
    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    def on_order_denied(self, event) -> None:
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)

    def on_order_canceled(self, event) -> None:
        self._order_log.log_event(event, "CANCELED")
        super().on_order_canceled(event)

    def on_order_expired(self, event) -> None:
        self._order_log.log_event(event, "EXPIRED")
        super().on_order_expired(event)

    def on_order_filled(self, event) -> None:
        self._order_log.log_event(event, "FILLED")
        super().on_order_filled(event)

    def on_order_rejected(self, event) -> None:
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)

    # ── RR-W1-001: Symbol-based position helpers ────────────────────────
    # S11 logic is symbol-keyed (string). These translate to NT cache queries.

    def _has_open_position(self, sym: str) -> bool:
        """Check if we have an open position for a symbol.

        Dry-run: checks _open_positions dict.
        Live: checks NT cache via portfolio.is_flat().
        """
        if self._cfg.dry_run:
            return sym in self._open_positions
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return False
        return not self.portfolio.is_flat(iid)

    def _get_open_count(self) -> int:
        """Count filled positions and entries awaiting a terminal event.

        Dry-run: len(_open_positions).
        Live: NT cache positions_open count plus pending entries.
        """
        if self._cfg.dry_run:
            return len(self._open_positions)
        return self.open_position_count() + len(
            getattr(self, "_pending_entry_ctx", {})
        )

    def _get_sym_metadata(self, sym: str) -> _S11EntryMetadata | None:
        """Get metadata for a symbol's position.

        Dry-run: translates from _open_positions dict.
        Live: looks up via NT Position → PositionId → metadata.
        """
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return None
            return _S11EntryMetadata(
                entry_tag=pos.entry_tag,
                peak_price=pos.peak_price,
                size_usdt=pos.size_usdt,
            )
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return None
        positions = self.cache.positions_open(
            strategy_id=self.id, instrument_id=iid,
        )
        if not positions:
            return None
        return self.get_metadata(positions[0].id.value)

    def _get_sym_position_and_metadata(self, sym: str):
        """Get (NT Position, metadata) for a symbol. Live only.

        WS-2.1 Stage 3b (2026-05-01): apply the log-truth filter so a
        cross-strategy phantom in cache cannot become the source of
        ``managed_position_id`` at the call site (Newstrategy4dcaCTL_NT.py
        line ~1209: ``submit_order(order, position_id=PositionId(managed_position_id))``).
        See docs/RECONCILIATION_ARCHITECTURE.md section 13.

        Returns (None, None) if not found OR if the only matches are
        foreign cache positions rejected by the log-truth gate.
        """
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return None, None
        positions = self.cache.positions_open(
            strategy_id=self.id, instrument_id=iid,
        )
        if not positions:
            return None, None
        log_keys = _fetch_log_truth_keys(
            getattr(self, "_pg", None),
            getattr(self._cfg, "nui_strategy_id", "") or "",
        )
        for pos in positions:
            if not _admit_cache_position(pos, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                pid_str = getattr(getattr(pos, "id", None), "value", "") or str(getattr(pos, "id", ""))
                log.warning(
                    f"[ns4dca] log-truth skip cache position for {sym}: "
                    f"pid={pid_str} -- no strategy prefix and not in "
                    f"live_trades log; refusing to source managed_position_id"
                )
                continue
            meta = self.get_metadata(pos.id.value)
            return pos, meta
        return None, None

    def __init__(self, config: Newstrategy4dcaCTL_NTConfig) -> None:
        super().__init__(config)
        self._cfg = config

        # ── Bar buffers (per symbol, 5m) ─────────────────────────────────
        self._close_buffers:  dict[str, deque[float]] = {}
        self._high_buffers:   dict[str, deque[float]] = {}
        self._low_buffers:    dict[str, deque[float]] = {}
        self._open_buffers:   dict[str, deque[float]] = {}
        self._volume_buffers: dict[str, deque[float]] = {}
        self._ts_ns_buffers:  dict[str, deque[int]]   = {}

        # ── Indicator cache: keyed by last-bar ts_event ─────────────────
        # Avoids recomputing 700-bar indicator arrays on every entry check
        # when the buffer hasn't changed since the last computation.
        self._ind5m_cache:     dict[str, tuple[int, dict]] = {}  # sym → (last_ts, ind)
        self._ind1h_cache:     dict[str, tuple[int, dict]] = {}  # sym → (last_ts, ind)
        self._gc_counter:      int = 0  # tracks calls since last explicit GC

        # ── BTC 1h buffers (for S13/S14 gates) ──────────────────────────
        self._btc_1h_close:  deque[float] = deque(maxlen=5000)  # 4800 for G1 SMA + headroom
        self._btc_1h_ts:     deque[int]   = deque(maxlen=300)
        self._btc_bar_type_1h: Optional[BarType] = None

        # ── Per-pair 1h OHLCV buffers (for real 1h indicators) ────────
        # Williams %R(480) is longest lookback → 500 bar buffer
        _1H_BUF_SIZE = 520
        self._1h_open_buffers:   dict[str, deque[float]] = {}
        self._1h_high_buffers:   dict[str, deque[float]] = {}
        self._1h_low_buffers:    dict[str, deque[float]] = {}
        self._1h_close_buffers:  dict[str, deque[float]] = {}
        self._1h_volume_buffers: dict[str, deque[float]] = {}
        self._1h_ts_buffers:     dict[str, deque[int]]   = {}
        self._1h_bar_types:      dict[str, BarType] = {}  # sym -> 1h BarType
        self._1H_BUF_SIZE = _1H_BUF_SIZE
        self._1H_WARMUP   = 480  # min 1h bars before 1h indicators are valid

        # ── BTC gate state ──────────────────────────────────────────────
        self._btc_ema200_bull:      bool = True   # S13: BTC close > EMA200
        self._btc_ema200_slope_pos: bool = True   # S14: EMA200 slope > 0
        self._btc_g1_bull:          bool = True   # G1: BTC close > SMA(4800 × 1h)
        self._btc_sma200d:          float = float("nan")  # cached SMA(4800) value

        # ── Open positions (RR-W1-001) ─────────────────────────────────
        # Live: NT cache is canonical truth. Service stores metadata only.
        # Dry-run: still uses _open_positions dict (no NT cache in dry-run).
        # B-007 (H8): construct PositionMetadataService where
        # _init_metadata_mixin() used to run; the delegating shims above route
        # the former mixin method surface to it.
        self._pos_meta = PositionMetadataService(self, _S11EntryMetadata)
        self._open_positions: dict[str, _OpenPosition] = {}  # dry-run only

        # ── Bar subscription tracking ───────────────────────────────────
        self._bar_types:      dict[str, BarType] = {}
        self._instrument_ids: dict[str, InstrumentId] = {}

        # ── Equity tracking ─────────────────────────────────────────────
        self._equity:      float = config.initial_equity
        self._peak_equity: float = config.initial_equity

        # ── Pending orders (RR-W1-001: mixin manages live pending context,
        #    _pending_entries/_pending_exits kept for dry-run) ──────────
        self._pending_entries: dict[str, str] = {}   # client_order_id -> sym (dry-run)
        self._pending_exits:  dict[str, str] = {}    # client_order_id -> sym (dry-run)

        # ── NautilusUI ──────────────────────────────────────────────────
        self._nui_client = None

        # ── Bar counter (warmup gate) ───────────────────────────────────
        self._bars_processed: int = 0

        # ── Trades DB ───────────────────────────────────────────────────
        self._trades_db: Optional[sqlite3.Connection] = None

        # ── PostgreSQL dual-write (DBA C4 — fire-and-forget) ──────────
        self._pg = None

        # NTI-036: track subscribed BarTypes for clean teardown in on_stop()
        self._subscribed_bar_types: list[BarType] = []

        # ── UPL-1 + F08 recovery guard ──────────────────────────────────
        # _latest_mark: push-driven mark cache keyed by InstrumentId,
        #   updated by on_quote_tick with the bid/ask midpoint. Preferred
        #   over last-close buffers when computing uPnL.
        # _recovery_complete: flipped True at the end of on_start once
        #   state-load + reconciliation finishes. _open_position refuses
        #   entries while False so a restart mid-fill cannot duplicate a
        #   position before NT cache has caught up.
        self._latest_mark: dict[InstrumentId, Price] = {}
        self._recovery_complete: bool = False

    # ── Subscription helper (NTI-036) ────────────────────────────────────────

    def _subscribe_bars(self, bar_type: BarType) -> None:
        """Subscribe to bar_type and record it for teardown in on_stop()."""
        self.subscribe_bars(bar_type)
        self._subscribed_bar_types.append(bar_type)

    # ═══════════════════════════════════════════════════════════════════
    # on_start
    # ═══════════════════════════════════════════════════════════════════

    def on_start(self) -> None:
        """
        Startup sequence:
          1. Init NUI + trades DB
          2. Resolve universe (from config or auto-discover)
          3. Subscribe to 5m bar streams for all universe pairs
          4. Subscribe to BTC 1h bar stream for gates
          5. Load historical data from SQLite
          6. Start heartbeat timer
        """
        t0 = _time.time()
        heartbeat()

        assert STOPLOSS_FLOOR == -self._cfg.hard_floor_pct, (
            f"STOPLOSS_FLOOR ({STOPLOSS_FLOOR}) out of sync with "
            f"hard_floor_pct ({self._cfg.hard_floor_pct}) — update core/config.py"
        )

        self._init_nui()
        self._nui_log("INFO", "━━━ STARTUP BEGIN ━━━")
        self._nui_log("INFO", f"Strategy: ns4dca CTL (NT Spot) v{self._cfg.nui_version}")
        self._nui_log("INFO", f"Mode: {self._cfg.nui_mode.upper()} | Venue: {self._cfg.venue} | TF: {self._cfg.timeframe}")
        self._nui_log("INFO", f"Initial equity: ${self._cfg.initial_equity:,.0f}")

        # Init PostgreSQL dual-write (DBA C4)
        self._init_pg()

        # B-007 (M6, 3rd deletion): order-event structured logging is now held
        # by composition. Constructed here (on_start, after self.id is valid —
        # H8), mirroring where _init_order_lifecycle used to run. OrderLogService
        # is the faithful 1:1 extraction of OrderLifecycleMixin's _olm_log /
        # _olm_log_denial (same logger name → byte-identical log lines). The
        # OLM pending-state dicts the comment below referenced were never
        # provided by _init_order_lifecycle (it only set _olm_strategy_id); the
        # pending-context dicts live on PositionMetadataService (constructed in
        # __init__) and are exposed via the _pending_entry_ctx / _pending_exit_ctx
        # shim properties.
        self._order_log = OrderLogService(strategy_id=str(self.id))

        # ── Init trades DB ──────────────────────────────────────────────
        self._init_trades_db()

        # ── Resolve universe ────────────────────────────────────────────
        if self._cfg.universe:
            universe = [s for s in self._cfg.universe if s not in BLACKLIST]
        else:
            # Use config.py UNIVERSE minus blacklist
            universe = [s.replace("/USDT", "") for s in UNIVERSE if s not in UNIVERSE_BLACKLIST]

        # Ensure BTC is in universe (needed for gates)
        if "BTC" not in universe:
            universe.insert(0, "BTC")

        self._nui_log("INFO", f"[1/5] Universe: {len(universe)} symbols")

        # ── Subscribe to 5m bar streams ─────────────────────────────────
        self._nui_log("INFO", "[2/5] Subscribing to 5m bar streams...")
        bar_spec_5m = BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST)

        skipped = []
        for i, sym in enumerate(universe):
            # Binance spot instrument ID: BTCUSDT.BINANCE
            iid = InstrumentId.from_str(f"{sym}USDT.BINANCE")

            instrument = self.cache.instrument(iid)
            if instrument is None:
                skipped.append(sym)
                continue

            bar_type = BarType(iid, bar_spec_5m)
            self._bar_types[sym] = bar_type
            self._instrument_ids[sym] = iid

            buf_size = MIN_BUFFER_BARS + 50
            self._close_buffers[sym]  = deque(maxlen=buf_size)
            self._high_buffers[sym]   = deque(maxlen=buf_size)
            self._low_buffers[sym]    = deque(maxlen=buf_size)
            self._open_buffers[sym]   = deque(maxlen=buf_size)
            self._volume_buffers[sym] = deque(maxlen=buf_size)
            self._ts_ns_buffers[sym]  = deque(maxlen=buf_size)

            self._subscribe_bars(bar_type)

            # UPL-1: @bookTicker quote stream for push-driven uPnL (spot).
            if self._cfg.quote_tick_enabled:
                try:
                    self.subscribe_quote_ticks(iid)
                except Exception as exc:
                    log.warning(f"[S11] quote_tick subscribe failed for {sym}: {exc}")

            if (i + 1) % self.SUBSCRIBE_BATCH_SIZE == 0:
                self._nui_log("INFO", f"  Subscribed: {len(self._bar_types)}/{len(universe)}")

        self._nui_log("INFO", f"  Complete: {len(self._bar_types)} active, {len(skipped)} skipped")

        # ── Subscribe to 1h bar streams for ALL pairs (real 1h indicators) ──
        self._nui_log("INFO", "[3/5] Subscribing to 1h bar streams for all pairs + BTC gates...")
        bar_spec_1h = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)

        for sym in list(self._bar_types.keys()):
            iid = self._instrument_ids[sym]
            bar_type_1h = BarType(iid, bar_spec_1h)
            self._1h_bar_types[sym] = bar_type_1h

            self._1h_open_buffers[sym]   = deque(maxlen=self._1H_BUF_SIZE)
            self._1h_high_buffers[sym]   = deque(maxlen=self._1H_BUF_SIZE)
            self._1h_low_buffers[sym]    = deque(maxlen=self._1H_BUF_SIZE)
            self._1h_close_buffers[sym]  = deque(maxlen=self._1H_BUF_SIZE)
            self._1h_volume_buffers[sym] = deque(maxlen=self._1H_BUF_SIZE)
            self._1h_ts_buffers[sym]     = deque(maxlen=self._1H_BUF_SIZE)

            self._subscribe_bars(bar_type_1h)

        # BTC 1h also used for S13/S14 gate buffers (separate deque)
        btc_iid = InstrumentId.from_str("BTCUSDT.BINANCE")
        self._btc_bar_type_1h = BarType(btc_iid, bar_spec_1h)
        # BTC already subscribed above via the universe loop
        self._nui_log("INFO", f"  1h subscriptions: {len(self._1h_bar_types)} pairs (+ BTC gates)")

        # ── Load historical data ────────────────────────────────────────
        self._nui_log("INFO", "[4/5] Loading historical data from SQLite...")
        self._load_historical_data()
        btc_bars = len(self._close_buffers.get("BTC", []))
        btc_1h_bars = len(self._btc_1h_close)
        # Count pairs with enough 1h history for full indicator computation
        pairs_1h_ready = sum(1 for s in self._1h_close_buffers if len(self._1h_close_buffers[s]) >= self._1H_WARMUP)
        self._nui_log("INFO", f"  Warmup: {len(self._bar_types)} symbols | BTC 5m: {btc_bars} | BTC 1h: {btc_1h_bars}")
        self._nui_log("INFO", f"  1h indicators: {pairs_1h_ready}/{len(self._1h_bar_types)} pairs ready (>={self._1H_WARMUP} bars)")

        # ── Compute initial BTC gate state ──────────────────────────────
        self._update_btc_gates()

        # ── P02 / G4: rehydrate drawdown HWM from Redis (flag-gated) ────
        if self._cfg.risk_state_persistence_enabled:
            sid = self._cfg.nui_strategy_id
            old_peak = self._peak_equity
            self._peak_equity = load_peak(sid, fallback=self._cfg.initial_equity)
            self._nui_log(
                "INFO",
                f"[risk_state] peak rehydrated: {old_peak:,.2f} -> {self._peak_equity:,.2f}",
            )

        # ── Heartbeat timer ─────────────────────────────────────────────
        hb_m = self._cfg.nui_heartbeat_interval_m
        self._nui_log("INFO", f"[5/5] Starting heartbeat ({hb_m}min)...")
        self.clock.set_timer(name="ns4dca_heartbeat", interval=pd.Timedelta(minutes=hb_m))
        self._nui_heartbeat()  # immediate first heartbeat → UI shows online

        # ── Startup complete ────────────────────────────────────────────
        elapsed = _time.time() - t0
        warmup_status = "PASSED (instant from DB)" if self._bars_processed >= WARMUP_BARS else f"waiting ({WARMUP_BARS} bars needed)"
        self._nui_log("INFO", f"━━━ STARTUP COMPLETE ({elapsed:.1f}s) ━━━")
        self._nui_log("INFO", f"  BTC gate: bull={self._btc_ema200_bull}, slope_pos={self._btc_ema200_slope_pos}")
        self._nui_log("INFO", f"  Warmup: {warmup_status}")
        self._nui_log("INFO", f"  {'READY TO TRADE' if self._bars_processed >= WARMUP_BARS else 'Collecting live bars...'}")

        # NTI-021: reconcile open positions against NT cache on restart
        self._reconcile_open_positions()

        # ── F08 recovery guard: flip AFTER all state-loading finishes ──
        # _open_position refuses entries while False; prevents a restart
        # mid-fill from duplicating a position before NT cache catches up.
        self._recovery_complete = True
        self._nui_log("INFO", "[S11] recovery_complete = True")

        # P7-K F-5 / R1-CRIT-3 H8: one-shot startup WARN if any currently-open
        # PG position carries the legacy bare-form key while the shared
        # finalize_entry now writes venue-form. Runs after reconcile + recovery
        # so the helper sees the canonical state.
        warn_on_currently_open_drift(self)

    # ═══════════════════════════════════════════════════════════════════
    # on_bar — main event handler
    # ═══════════════════════════════════════════════════════════════════

    def on_bar(self, bar: Bar) -> None:
        """
        Process each incoming bar (5m for pairs, 1h for BTC gates).

        Flow:
          1. Identify symbol from bar_type
          2. Buffer the bar
          3. If BTC 1h: update gate state only
          4. If 5m: increment bar counter, check exits, check entries
        """
        heartbeat()
        bar_type = bar.bar_type

        # ── 1h bar (per-pair indicators + BTC gates) ──────────────────
        # Detect 1h bars by checking against the 1h bar_type registry
        raw = bar_type.instrument_id.symbol.value  # e.g. "BTCUSDT"
        base = raw.replace("USDT", "")
        if base in self._1h_bar_types and bar_type == self._1h_bar_types[base]:
            # Buffer 1h OHLCV for this pair
            self._1h_open_buffers[base].append(float(bar.open))
            self._1h_high_buffers[base].append(float(bar.high))
            self._1h_low_buffers[base].append(float(bar.low))
            self._1h_close_buffers[base].append(float(bar.close))
            self._1h_volume_buffers[base].append(float(bar.volume))
            self._1h_ts_buffers[base].append(int(bar.ts_event))
            # BTC 1h also feeds the gate buffers
            if base == "BTC":
                self._btc_1h_close.append(float(bar.close))
                self._btc_1h_ts.append(bar.ts_event)
                self._update_btc_gates()
            return

        # ── 5m bar → identify symbol ───────────────────────────────────
        sym = self._bar_type_to_symbol(bar_type)
        if sym is None:
            return

        # ── Buffer the bar ─────────────────────────────────────────────
        self._open_buffers[sym].append(float(bar.open))
        self._high_buffers[sym].append(float(bar.high))
        self._low_buffers[sym].append(float(bar.low))
        self._close_buffers[sym].append(float(bar.close))
        self._volume_buffers[sym].append(float(bar.volume))
        self._ts_ns_buffers[sym].append(bar.ts_event)

        self._bars_processed += 1
        observation = self._begin_entry_observation(sym)

        try:
            # Warmup gate
            if self._bars_processed < WARMUP_BARS:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "global_warmup",
                    "BLOCK",
                    {"ready": False},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="global_warmup_incomplete",
                )
                return
            self._emit_entry_observation(
                observation,
                sym,
                "global_warmup",
                "PASS",
                {"ready": True},
            )

            if self._bars_processed == WARMUP_BARS:
                self._nui_log("INFO", f"━━━ WARMUP COMPLETE ━━━ {WARMUP_BARS} bars reached — READY TO TRADE")
                self._nui_log("INFO", f"  BTC gate: bull={self._btc_ema200_bull} | open={self._get_open_count()}/{self._cfg.max_open_trades}")

            # ── CHECK EXITS for this symbol ────────────────────────────────
            if self._has_open_position(sym):
                self._check_exit(sym, float(bar.close))

            # ── CHECK ENTRY for this symbol ────────────────────────────────
            if not self._has_open_position(sym):
                self._emit_entry_observation(
                    observation,
                    sym,
                    "position_available",
                    "PASS",
                    {"available": True},
                )
                if self._get_open_count() < self._cfg.max_open_trades:
                    self._emit_entry_observation(
                        observation,
                        sym,
                        "capacity",
                        "PASS",
                        {"available": True},
                    )
                    self._check_entry(sym, observation=observation)
                else:
                    self._emit_entry_observation(
                        observation,
                        sym,
                        "capacity",
                        "BLOCK",
                        {"available": False},
                    )
                    self._finish_entry_observation(
                        observation,
                        sym,
                        decision="BLOCK",
                        reason="capacity_reached",
                    )
            else:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "position_available",
                    "BLOCK",
                    {"available": False},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="position_unavailable",
                )
        except BaseException as error:
            if observation.enabled:
                try:
                    exception_payload = {"exception_type": type(error).__name__}
                except BaseException as observation_error:
                    observation.fail(
                        observation_error,
                        phase="S11 on_bar exception metadata observation",
                    )
                else:
                    self._finish_entry_observation(
                        observation,
                        sym,
                        decision="ERROR",
                        reason="on_bar_entry_gate_exception",
                        output_payload=exception_payload,
                        stage_outcome="ERROR",
                    )
            raise

    # ═══════════════════════════════════════════════════════════════════
    # Exit logic
    # ═══════════════════════════════════════════════════════════════════

    def _check_exit(self, sym: str, current_close: float) -> None:
        """Check all exit conditions for an open position."""
        # RR-W1-001: Get entry_price from NT Position (live) or shadow dict (dry-run)
        if self._cfg.dry_run:
            pos = self._open_positions[sym]
            pos.peak_price = max(pos.peak_price, current_close)
            entry_price = pos.entry_price
            peak_price = pos.peak_price
        else:
            nt_pos, meta = self._get_sym_position_and_metadata(sym)
            if nt_pos is None or meta is None:
                return
            entry_price = nt_pos.avg_px_open
            meta.peak_price = max(meta.peak_price, current_close)
            peak_price = meta.peak_price

        profit = (current_close - entry_price) / entry_price
        reason = None

        # 1. Hard stoploss floor (-12%)
        if profit <= STOPLOSS_FLOOR:
            reason = "stoploss_floor"

        # 2. Trail exits
        if reason is None:
            trail2, trail1 = sig_exit_trail(
                open_rate=entry_price,
                max_rate=peak_price,
                current_profit=profit,
                trail2_profit_min=PARAMS["trail2_profit_min"],
                trail2_profit_max=PARAMS["trail2_profit_max"],
                trail2_down=PARAMS["trail2_down"],
                trail1_profit_min=PARAMS["trail1_profit_min"],
                trail1_profit_max=PARAMS["trail1_profit_max"],
                trail1_down=PARAMS["trail1_down"],
            )
            if trail1:
                reason = "trail_target_1"
            elif trail2:
                reason = "trail_target_2"

        # 3. Indicator-based exits (need full buffer)
        if reason is None and len(self._close_buffers.get(sym, [])) >= WARMUP_BARS:
            reason = self._check_indicator_exits(sym, current_close, profit)

        if reason:
            self._close_position(sym, current_close, reason)

    def _check_indicator_exits(self, sym: str, close_val: float, profit: float) -> Optional[str]:
        """Check EMA crossover, deadfish, fisher exits using indicator arrays."""
        ind5m = self._get_5m_indicators(sym)
        if ind5m is None:
            return None
        n = len(ind5m["close"])

        idx = n - 1  # last bar

        # sell1/sell2 (EMA crossover)
        profit_pos = profit > 0
        rsi_cross = ind5m["rsi_fast"][idx] > ind5m["rsi_slow"][idx]
        above_hma = close_val > ind5m["hma_50"][idx]
        sell1 = (profit_pos and above_hma
                 and close_val > ind5m["ma_sell_22"][idx] * PARAMS["high_offset_2"]
                 and ind5m["rsi"][idx] > 50 and rsi_cross)
        sell2 = (profit_pos and above_hma
                 and close_val > ind5m["ma_sell_22"][idx] * PARAMS["high_offset"]
                 and rsi_cross)
        if sell1 or sell2:
            return "static_exit"

        # Deadfish
        if (profit < PARAMS["sell_deadfish_profit"]
                and ind5m["bb_width"][idx] < PARAMS["sell_deadfish_bb_width"]
                and close_val > ind5m["bb_middleband2"][idx] * PARAMS["sell_deadfish_bb_factor"]
                and ind5m["volume_mean_12"][idx] < ind5m["volume_mean_24"][idx] * PARAMS["sell_deadfish_volume_factor"]
                and close_val < ind5m["ema_200"][idx]
                and ind5m["cmf"][idx] < 0.0):
            return "static_exit"

        # Fisher trend exit
        if idx >= 2:
            fisher_val = ind5m["fisher"][idx]
            ha_high_cur = ind5m["ha_high"][idx]
            ha_high_p1 = ind5m["ha_high"][idx - 1]
            ha_high_p2 = ind5m["ha_high"][idx - 2]
            ha_close_cur = ind5m["ha_close"][idx]
            ha_close_p = ind5m["ha_close"][idx - 1]
            ema_fast_val = ind5m["ema_fast"][idx]
            bb_mid_val = ind5m["bb_middleband"][idx]
            vol_val = ind5m["volume"][idx]

            if (fisher_val > PARAMS["sell_fisher"]
                    and ha_high_cur < ha_high_p1
                    and ha_high_p1 < ha_high_p2
                    and ha_close_cur < ha_close_p
                    and ema_fast_val > ha_close_cur
                    and ha_close_cur * PARAMS["sell_bbmiddle_close"] > bb_mid_val
                    and vol_val > 0):
                return "static_exit"

        return None

    # ═══════════════════════════════════════════════════════════════════
    # Entry logic
    # ═══════════════════════════════════════════════════════════════════

    def set_validation_observer(
        self, session: ValidationObserverSession | None
    ) -> None:
        """Attach an adapter-bound validation session outside domain state."""
        current = getattr(self, "_validation_observer_session", None)
        if session is None:
            if current is not None:
                raise RuntimeError("cannot detach an attached validation session")
            return
        if type(session) is not ValidationObserverSession:
            raise TypeError("session must be an exact ValidationObserverSession")
        if current is not None and current is not session:
            raise RuntimeError("cannot replace an attached validation session")
        self._validation_observer_session = session

    def _validation_state_projection(self, sym: str) -> dict[str, object]:
        """Return actor-owned state already present at this boundary."""
        open_positions = getattr(self, "_open_positions", {})
        pending_entries = getattr(self, "_pending_entries", {})
        pending_exits = getattr(self, "_pending_exits", {})
        return {
            "bars_processed": int(getattr(self, "_bars_processed", 0)),
            "equity": _validation_number(getattr(self, "_equity", 0.0)),
            "open_position_symbols": sorted(str(key) for key in open_positions),
            "pending_entry_ids": sorted(str(key) for key in pending_entries),
            "pending_exit_ids": sorted(str(key) for key in pending_exits),
            "symbol": str(sym),
        }

    def _emit_entry_observation(
        self,
        observation,
        sym: str,
        component_id: str,
        stage_outcome: str,
        output_payload: dict[str, object],
    ) -> None:
        if not observation.enabled:
            return
        try:
            observation.emit(
                component_id,
                stage_outcome=stage_outcome,
                output_payload=output_payload,
                state_after_projection=self._validation_state_projection(sym),
            )
        except BaseException as error:
            observation.fail(error, phase="S11 stage observation")

    def _finish_entry_observation(
        self,
        observation,
        sym: str,
        *,
        decision: str,
        reason: str,
        output_payload: dict[str, object] | None = None,
        stage_outcome: str | None = None,
    ) -> None:
        if not observation.enabled:
            return
        if stage_outcome is None and decision == "BLOCK":
            stage_outcome = "BLOCK"
        try:
            observation.finish(
                decision=decision,
                reason=reason,
                output_payload={} if output_payload is None else output_payload,
                stage_outcome=stage_outcome,
                state_after_projection=self._validation_state_projection(sym),
            )
        except BaseException as error:
            observation.fail(error, phase="S11 final observation")

    def _begin_entry_observation(self, sym: str):
        session = getattr(self, "_validation_observer_session", None)
        if session is None:
            return DISABLED_VALIDATION_EVALUATION
        try:
            initial_state_projection = self._validation_state_projection(sym)
        except BaseException as error:
            session.fail_observation(error, phase="S11 initial state projection")
            return DISABLED_VALIDATION_EVALUATION
        return session.begin_evaluation(
            initial_state_projection=initial_state_projection,
        )

    def _emit_deployed_sizing_observation(
        self,
        observation,
        sym: str,
        *,
        instrument,
        raw_quantity: float,
        quantity,
        outcome: str,
    ) -> None:
        """Project the deployed sizing result without re-running its filters."""
        if not observation.enabled:
            return
        try:
            sizing_payload = {
                "quantized_quantity": _validation_number(quantity),
                "raw_quantity": _validation_number(raw_quantity),
            }
            precision_payload = {
                "size_increment": _validation_number(
                    getattr(instrument, "size_increment", None)
                ),
                "size_precision": int(getattr(instrument, "size_precision", 0)),
            }
            minimum_quantity_payload = {
                "minimum_quantity": _validation_number(
                    getattr(instrument, "min_quantity", None)
                ),
            }
            minimum_notional_payload = {
                "minimum_notional": _validation_number(
                    getattr(instrument, "min_notional", None)
                ),
            }
        except BaseException as error:
            observation.fail(error, phase="S11 deployed sizing output projection")
            return
        self._emit_entry_observation(
            observation,
            sym,
            "sizing",
            outcome,
            sizing_payload,
        )
        remaining_outcome = "PASS" if outcome == "PASS" else "NOT_APPLICABLE"
        self._emit_entry_observation(
            observation,
            sym,
            "precision",
            remaining_outcome,
            precision_payload,
        )
        self._emit_entry_observation(
            observation,
            sym,
            "minimum_quantity",
            remaining_outcome,
            minimum_quantity_payload,
        )
        self._emit_entry_observation(
            observation,
            sym,
            "minimum_notional",
            remaining_outcome,
            minimum_notional_payload,
        )

    def _check_entry(self, sym: str, *, observation=None) -> None:
        """Compute indicators and evaluate entry signals for one pair."""
        if observation is None:
            observation = self._begin_entry_observation(sym)
            for component_id in (
                "global_warmup",
                "position_available",
                "capacity",
            ):
                self._emit_entry_observation(
                    observation,
                    sym,
                    component_id,
                    "NOT_APPLICABLE",
                    {"reason": "direct_entry_evaluation"},
                )
        try:
            if self._entries_paused():
                self._nui_log(
                    "DEBUG", f"[ENTRY] {sym}: skip — entries paused by operator"
                )
                self._emit_entry_observation(
                    observation,
                    sym,
                    "operator_pause",
                    "BLOCK",
                    {"paused": True},
                )
                self._finish_entry_observation(
                    observation, sym, decision="BLOCK", reason="entries_paused"
                )
                return
            self._emit_entry_observation(
                observation,
                sym,
                "operator_pause",
                "PASS",
                {"paused": False},
            )

            if len(self._close_buffers.get(sym, [])) < WARMUP_BARS:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "warmup",
                    "BLOCK",
                    {"status": "insufficient_history"},
                )
                self._finish_entry_observation(
                    observation, sym, decision="BLOCK", reason="warmup_incomplete"
                )
                return
            self._emit_entry_observation(
                observation,
                sym,
                "warmup",
                "PASS",
                {"status": "ready"},
            )

            # G1: Fleet-wide BTC SMA-200d entry block (Phase 1 — entry block only)
            if self._cfg.g1_enabled and not self._btc_g1_bull:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "g1",
                    "BLOCK",
                    {"enabled": True, "bull": False},
                )
                self._finish_entry_observation(
                    observation, sym, decision="BLOCK", reason="g1_blocked"
                )
                return
            if self._cfg.g1_enabled:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "g1",
                    "PASS",
                    {"enabled": True, "bull": True},
                )
            else:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "g1",
                    "NOT_APPLICABLE",
                    {"enabled": False, "reason": "disabled"},
                )

            # G9: Rolling 30d per-entry volume gate (SPOT $1M/day threshold)
            if self._cfg.g9_enabled:
                vol_buf = self._volume_buffers.get(sym)
                close_buf = self._close_buffers.get(sym)
                if vol_buf and close_buf:
                    lookback = self._cfg.volume_lookback_days * 288  # 5m bars/day
                    n_g9 = min(len(vol_buf), len(close_buf), lookback)
                    if n_g9 >= 288:  # at least 1 full day of data
                        total_notional = sum(
                            c * v for c, v in zip(list(close_buf)[-n_g9:], list(vol_buf)[-n_g9:])
                        )
                        avg_daily = (total_notional / n_g9) * 288
                        validation_avg_daily = None
                        if observation.enabled:
                            with _ValidationBoundary(
                                observation, "S11 g9 output projection"
                            ):
                                validation_avg_daily = _validation_number(avg_daily)
                        if avg_daily < self._cfg.min_daily_notional_usdt:
                            self._emit_entry_observation(
                                observation,
                                sym,
                                "g9",
                                "BLOCK",
                                {
                                    "average_daily_notional": validation_avg_daily,
                                    "observations": n_g9,
                                },
                            )
                            self._finish_entry_observation(
                                observation, sym, decision="BLOCK", reason="g9_blocked"
                            )
                            return
                        self._emit_entry_observation(
                            observation,
                            sym,
                            "g9",
                            "PASS",
                            {
                                "average_daily_notional": validation_avg_daily,
                                "observations": n_g9,
                            },
                        )
                    else:
                        self._emit_entry_observation(
                            observation,
                            sym,
                            "g9",
                            "NOT_APPLICABLE",
                            {
                                "enabled": True,
                                "observations": n_g9,
                                "reason": "insufficient_history",
                            },
                        )
                else:
                    self._emit_entry_observation(
                        observation,
                        sym,
                        "g9",
                        "NOT_APPLICABLE",
                        {"enabled": True, "reason": "buffers_unavailable"},
                    )
            else:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "g9",
                    "NOT_APPLICABLE",
                    {"enabled": False, "reason": "disabled"},
                )

            # Use cached indicators — recomputed only when a new bar was appended
            ind5m = self._get_5m_indicators(sym)
            if ind5m is None:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "indicators_5m",
                    "BLOCK",
                    {"available": False},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="indicators_5m_unavailable",
                )
                return

            n = len(ind5m["close"])
            indicators_5m_payload = {
                "available": True,
                "last_values": {},
                "observations": n,
            }
            if observation.enabled:
                with _ValidationBoundary(
                    observation, "S11 5m indicator output projection"
                ):
                    indicators_5m_payload["last_values"] = (
                        _validation_last_values(ind5m)
                    )
            self._emit_entry_observation(
                observation,
                sym,
                "indicators_5m",
                "PASS",
                indicators_5m_payload,
            )

            # Compute 1h indicators for this pair (cached per 1h candle close)
            validation_1h_metadata = {}
            ind1h = self._compute_1h_scalars_expanded(
                sym,
                n,
                **(
                    {
                        "_validation_metadata": validation_1h_metadata,
                        "_validation_observation": observation,
                    }
                    if observation.enabled
                    else {}
                ),
            )
            self._emit_entry_observation(
                observation,
                sym,
                "indicators_1h",
                "PASS",
                validation_1h_metadata,
            )

            # Compute entry signals
            sigs = compute_entry_signals(ind5m, ind1h, PARAMS)

            # Check if any signal fires on the last bar
            idx = n - 1
            if idx >= len(sigs.get("entry", np.array([]))):
                self._emit_entry_observation(
                    observation,
                    sym,
                    "entry_signals",
                    "BLOCK",
                    {"index": idx, "reason": "index_out_of_range"},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="signal_index_out_of_range",
                )
                return
            if not sigs["entry"][idx]:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "entry_signals",
                    "BLOCK",
                    {"entry": False, "index": idx},
                )
                self._finish_entry_observation(
                    observation, sym, decision="BLOCK", reason="no_entry_signal"
                )
                return

            # Determine entry tag (highest priority signal that fired)
            tag = "unknown"
            best_prio = -1
            signal_values = {}
            for sig_name, prio in _SIGNAL_PRIORITY.items():
                if observation.enabled:
                    signal_values[sig_name] = False
                if sig_name in sigs and idx < len(sigs[sig_name]) and sigs[sig_name][idx]:
                    if observation.enabled:
                        signal_values[sig_name] = True
                    if prio > best_prio:
                        best_prio = prio
                        tag = sig_name
            self._emit_entry_observation(
                observation,
                sym,
                "entry_signals",
                "PASS",
                {"entry": True, "index": idx, "signal_values": signal_values},
            )
            self._emit_entry_observation(
                observation,
                sym,
                "signal_priority",
                "PASS",
                {"priority": best_prio, "selected": tag},
            )

            # ── S13 clucha bear gate ────────────────────────────────────────
            if tag == "clucha_signal" and not self._btc_ema200_bull:
                # Find next best non-clucha signal
                fallback_tag = None
                for sig_name, prio in sorted(_SIGNAL_PRIORITY.items(), key=lambda x: -x[1]):
                    if sig_name == "clucha_signal":
                        continue
                    if sig_name in sigs and idx < len(sigs[sig_name]) and sigs[sig_name][idx]:
                        fallback_tag = sig_name
                        break
                if fallback_tag is None:
                    self._emit_entry_observation(
                        observation,
                        sym,
                        "s13",
                        "BLOCK",
                        {
                            "fallback_selected": None,
                            "input_tag": "clucha_signal",
                        },
                    )
                    self._finish_entry_observation(
                        observation, sym, decision="BLOCK", reason="s13_blocked"
                    )
                    return  # no other signal, skip entry
                tag = fallback_tag
                self._emit_entry_observation(
                    observation,
                    sym,
                    "s13",
                    "PASS",
                    {
                        "fallback_selected": fallback_tag,
                        "input_tag": "clucha_signal",
                    },
                )
            else:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "s13",
                    "NOT_APPLICABLE",
                    {"reason": "gate_not_triggered", "selected_tag": tag},
                )

            # ── S14 nfix29 slope gate ───────────────────────────────────────
            if tag == "nfix29" and not self._btc_ema200_slope_pos:
                fallback_tag = None
                for sig_name, prio in sorted(_SIGNAL_PRIORITY.items(), key=lambda x: -x[1]):
                    if sig_name in ("nfix29", "clucha_signal"):
                        continue
                    if sig_name in sigs and idx < len(sigs[sig_name]) and sigs[sig_name][idx]:
                        fallback_tag = sig_name
                        break
                if fallback_tag is None:
                    self._emit_entry_observation(
                        observation,
                        sym,
                        "s14",
                        "BLOCK",
                        {
                            "fallback_selected": None,
                            "input_tag": "nfix29",
                        },
                    )
                    self._finish_entry_observation(
                        observation, sym, decision="BLOCK", reason="s14_blocked"
                    )
                    return
                tag = fallback_tag
                self._emit_entry_observation(
                    observation,
                    sym,
                    "s14",
                    "PASS",
                    {
                        "fallback_selected": fallback_tag,
                        "input_tag": "nfix29",
                    },
                )
            else:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "s14",
                    "NOT_APPLICABLE",
                    {"reason": "gate_not_triggered", "selected_tag": tag},
                )

            # ── Liquidity gate ──────────────────────────────────────────────
            # NOTE: ind5m holds the current 5m close/volume arrays.
            recent_notional = (
                ind5m["close"][-LIQUIDITY_LOOKBACK_BARS:]
                * ind5m["volume"][-LIQUIDITY_LOOKBACK_BARS:]
            )
            if recent_notional.mean() < STAKE_AMOUNT * LIQUIDITY_MULTIPLE_CTL:
                self._emit_entry_observation(
                    observation,
                    sym,
                    "liquidity",
                    "BLOCK",
                    {"status": "below_required_notional"},
                )
                self._finish_entry_observation(
                    observation, sym, decision="BLOCK", reason="liquidity_blocked"
                )
                return
            self._emit_entry_observation(
                observation,
                sym,
                "liquidity",
                "PASS",
                {"status": "sufficient_notional"},
            )

            # ── Execute entry ───────────────────────────────────────────────
            entry_price = float(ind5m["close"][-1])
            if observation.enabled:
                self._open_position(
                    sym, entry_price, tag, observation=observation
                )
            else:
                self._open_position(sym, entry_price, tag)
        except BaseException as error:
            if observation.enabled:
                try:
                    exception_payload = {
                        "exception_type": type(error).__name__
                    }
                except BaseException as observation_error:
                    observation.fail(
                        observation_error,
                        phase="S11 exception metadata observation",
                    )
                else:
                    self._finish_entry_observation(
                        observation,
                        sym,
                        decision="ERROR",
                        reason="check_entry_exception",
                        output_payload=exception_payload,
                        stage_outcome="ERROR",
                    )
            raise

    def _entries_paused(self) -> bool:
        nui_client = getattr(self, "_nui_client", None)
        return bool(nui_client is not None and getattr(nui_client, "is_paused", False))

    def _compute_1h_scalars_expanded(
        self,
        sym: str,
        n_5m: int,
        *,
        _validation_metadata: dict[str, object] | None = None,
        _validation_observation=DISABLED_VALIDATION_EVALUATION,
    ) -> dict:
        """
        Compute real 1h indicators for a pair, take last-bar values,
        and expand to 5m array length for signal evaluation.

        Falls back to neutral defaults if insufficient 1h history (<480 bars).
        """
        _NEUTRAL_1H = {
            "bb_width_1h": 1.5, "rocr_1h": 0.60, "rocr1_1h": 0.75,
            "roc_1h": 5.0, "r_480_1h": -50.0, "cti_40_1h": -0.5,
            "sup_level_1h": float("nan"),
        }

        close_1h = self._1h_close_buffers.get(sym)
        if close_1h is None or len(close_1h) < self._1H_WARMUP:
            # Not enough 1h history yet — use neutral fallback
            if _validation_metadata is not None:
                with _ValidationBoundary(
                    _validation_observation, "S11 1h fallback output projection"
                ):
                    _validation_metadata.update(
                        {
                            "last_values": {
                                key: _validation_number(value)
                                for key, value in sorted(_NEUTRAL_1H.items())
                            },
                            "mode": "neutral_fallback",
                        }
                    )
            return {k: np.full(n_5m, v) for k, v in _NEUTRAL_1H.items()}

        # Cache: recompute only when a new 1h bar has arrived. Key by candle
        # timestamp, not close price, because equal consecutive closes are valid.
        ts_1h = self._1h_ts_buffers.get(sym)
        last_1h_ts = ts_1h[-1] if ts_1h else len(close_1h)
        cached_1h = self._ind1h_cache.get(sym)
        if cached_1h is not None and cached_1h[0] == last_1h_ts:
            # Same 1h bar — re-expand cached scalars to current 5m length
            if _validation_metadata is not None:
                with _ValidationBoundary(
                    _validation_observation, "S11 1h cached output projection"
                ):
                    _validation_metadata.update(
                        {
                            "last_values": {
                                key: _validation_number(value)
                                for key, value in sorted(cached_1h[1].items())
                            },
                            "mode": "cached",
                        }
                    )
            return {k: np.full(n_5m, v) for k, v in cached_1h[1].items()}

        # Build 1h arrays and compute real indicators
        o_1h = np.array(self._1h_open_buffers[sym])
        h_1h = np.array(self._1h_high_buffers[sym])
        l_1h = np.array(self._1h_low_buffers[sym])
        c_1h = np.array(close_1h)
        v_1h = np.array(self._1h_volume_buffers[sym])

        ind_1h = compute_all_1h(o_1h, h_1h, l_1h, c_1h, v_1h)

        # Take last-bar scalar from each 1h indicator, expand to 5m array length
        scalars = {}
        for key, default in _NEUTRAL_1H.items():
            if key in ind_1h:
                val = ind_1h[key][-1]  # last 1h bar value
                # NaN check: if indicator returns NaN (insufficient lookback), use default
                if np.isnan(val):
                    val = default
                scalars[key] = val
            else:
                scalars[key] = default

        self._ind1h_cache[sym] = (last_1h_ts, scalars)
        if _validation_metadata is not None:
            with _ValidationBoundary(
                _validation_observation, "S11 1h computed output projection"
            ):
                _validation_metadata.update(
                    {
                        "last_values": {
                            key: _validation_number(value)
                            for key, value in sorted(scalars.items())
                        },
                        "mode": "computed",
                    }
                )
        return {k: np.full(n_5m, v) for k, v in scalars.items()}

    # ═══════════════════════════════════════════════════════════════════
    # Position management
    # ═══════════════════════════════════════════════════════════════════

    def _open_position(
        self,
        sym: str,
        price: float,
        tag: str,
        *,
        observation=DISABLED_VALIDATION_EVALUATION,
    ) -> None:
        """Open a new spot long position."""
        # F08 recovery guard: refuse entries until on_start's state load +
        # _reconcile_open_positions finish. Prevents a restart mid-fill
        # from duplicating a position before NT cache has reconciled.
        if not self._recovery_complete:
            log.warning(f"[S11] Entry {sym} skipped — recovery not complete")
            self._emit_entry_observation(
                observation,
                sym,
                "recovery",
                "BLOCK",
                {"complete": False},
            )
            self._finish_entry_observation(
                observation,
                sym,
                decision="BLOCK",
                reason="recovery_incomplete",
            )
            return
        self._emit_entry_observation(
            observation,
            sym,
            "recovery",
            "PASS",
            {"complete": True},
        )

        if self._cfg.dry_run:
            self._emit_entry_observation(
                observation,
                sym,
                "execution_path",
                "PASS",
                {"mode": "dry_run"},
            )
            self._emit_entry_observation(
                observation,
                sym,
                "instrument_resolution",
                "NOT_APPLICABLE",
                {"reason": "dry_run"},
            )
            self._emit_entry_observation(
                observation,
                sym,
                "sizing",
                "NOT_APPLICABLE",
                {"reason": "fixed_notional_dry_run", "size": _validation_number(STAKE_AMOUNT)},
            )
            for component_id in (
                "precision",
                "minimum_quantity",
                "minimum_notional",
            ):
                self._emit_entry_observation(
                    observation,
                    sym,
                    component_id,
                    "NOT_APPLICABLE",
                    {"reason": "dry_run"},
                )
            # Dry-run: track internally only
            self._open_positions[sym] = _OpenPosition(
                symbol=sym,
                entry_price=price,
                entry_ts=pd.Timestamp.utcnow(),
                size_usdt=STAKE_AMOUNT,
                peak_price=price,
                entry_tag=tag,
            )
            log.info(f"[ENTRY] {sym} @ {price:.6g} tag={tag} (dry-run, {len(self._open_positions)}/{self._cfg.max_open_trades} open)")
            self._log_trade_entry(sym, price, tag)
            self._finish_entry_observation(
                observation,
                sym,
                decision="ENTRY_APPLIED",
                reason="dry_run_entry_applied",
                output_payload={
                    "entry_price": _validation_number(price),
                    "selected_tag": tag,
                },
            )
        else:
            self._emit_entry_observation(
                observation,
                sym,
                "execution_path",
                "PASS",
                {"mode": "live"},
            )
            # Live: submit market buy order via NT
            iid = self._instrument_ids.get(sym)
            if iid is None:
                log.warning(f"[ENTRY] {sym}: no instrument ID, skipping")
                self._emit_entry_observation(
                    observation,
                    sym,
                    "instrument_resolution",
                    "BLOCK",
                    {"resolved": False},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="instrument_id_missing",
                )
                return

            instrument = self.cache.instrument(iid)
            if instrument is None:
                log.warning(f"[ENTRY] {sym}: instrument not found in cache")
                self._emit_entry_observation(
                    observation,
                    sym,
                    "instrument_resolution",
                    "BLOCK",
                    {"instrument_id": str(getattr(iid, "value", iid)), "resolved": False},
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="instrument_not_found",
                )
                return
            self._emit_entry_observation(
                observation,
                sym,
                "instrument_resolution",
                "PASS",
                {"instrument_id": str(getattr(iid, "value", iid)), "resolved": True},
            )

            # 2026-05-03: BABYUSDT (size_increment=1.0, size_precision=8)
            # exposed that NT-core's make_qty only enforces size_precision
            # (decimal places), not Binance's LOT_SIZE step. Strategy was
            # submitting 3976.14314115 BABY which Binance rejects with
            # -1013 LOT_SIZE. quantize_qty_to_step floors to size_increment,
            # then enforces min_quantity + min_notional, then make_qty.
            raw_quantity = STAKE_AMOUNT / price
            qty = quantize_qty_to_step(raw_quantity, instrument, price=price)
            if qty is None or qty <= 0:
                self._emit_deployed_sizing_observation(
                    observation,
                    sym,
                    instrument=instrument,
                    raw_quantity=raw_quantity,
                    quantity=None,
                    outcome="BLOCK",
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="BLOCK",
                    reason="quantity_rejected",
                )
                return
            self._emit_deployed_sizing_observation(
                observation,
                sym,
                instrument=instrument,
                raw_quantity=raw_quantity,
                quantity=qty,
                outcome="PASS",
            )

            reservation_mode = configured_capital_reservation_mode()
            if reservation_mode != "off":
                multiplier = configured_fixed_fraction()
                submitted_qty = qty
                evaluated_qty = qty
                desired_capital = Decimal(str(STAKE_AMOUNT))
                try:
                    if multiplier is None or multiplier <= 0:
                        raise FixedCapitalAuthorizationDenied(
                            "Spot fixed-fraction policy is unavailable",
                        )
                    authority = read_fixed_capital_authority(self)
                    if authority is not None:
                        sizing = fixed_capital_quantity_to_step(
                            fixed_basis=authority.frozen_allocated_budget,
                            multiplier=multiplier,
                            price=Decimal(str(price)),
                            instrument=instrument,
                        )
                        desired_capital = sizing.desired_capital
                        if sizing.quantity is not None:
                            evaluated_qty = sizing.quantity
                        if reservation_mode == "enforce":
                            if sizing.quantity is None:
                                raise FixedCapitalAuthorizationDenied(
                                    "fixed capital quantity is below venue filters",
                                )
                            submitted_qty = sizing.quantity
                    client_order_id = self.order_factory.generate_client_order_id()
                    coid = client_order_id.value
                    prepared = prepare_fixed_capital_entry(
                        self,
                        client_order_id=coid,
                        instrument_id=str(iid),
                        side="BUY",
                        position_side="BOTH",
                        desired_quantity=Decimal(str(evaluated_qty)),
                        desired_capital=desired_capital,
                        price_evidence=Decimal(str(price)),
                        price_evidence_source="strategy_entry_price",
                        leverage=None,
                        margin_mode=None,
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                        authority=authority,
                    )
                    params = None
                    if reservation_mode == "enforce":
                        owner = configured_fixed_capital_owner_instance_id(self)
                        route = authorize_fixed_capital_route(
                            self,
                            prepared=prepared,
                            client_order_id=coid,
                            instrument_id=str(iid),
                            position_side="BOTH",
                            owner_instance_id=owner,
                            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
                            prove_risk_configuration=lambda lease: {
                                "lease_id": lease["lease_id"],
                                "lease_generation": lease["fencing_generation"],
                                "owner_instance_id": owner,
                                "instrument_id": str(iid),
                                "recovery_required": False,
                                "signed_readback_at": datetime.now(timezone.utc),
                            },
                        )
                        if Decimal(str(submitted_qty)) != route.submitted_quantity:
                            raise FixedCapitalAuthorizationDenied(
                                "route quantity differs from fixed sizing",
                            )
                        params = route.params
                    order = self.order_factory.market(
                        instrument_id=iid,
                        order_side=OrderSide.BUY,
                        quantity=submitted_qty,
                        time_in_force=TimeInForce.IOC,
                        client_order_id=client_order_id,
                    )
                except Exception as exc:
                    if reservation_mode == "enforce":
                        log.warning(
                            "[ENTRY] %s fixed-capital entry denied (%s)",
                            sym,
                            type(exc).__name__,
                        )
                        self._finish_entry_observation(
                            observation,
                            sym,
                            decision="BLOCK",
                            reason="fixed_capital_authorization_denied",
                            output_payload={"exception_type": type(exc).__name__},
                        )
                        return
                    log.warning(
                        "[ENTRY] %s observe accounting unavailable (%s); "
                        "submission unchanged",
                        sym,
                        type(exc).__name__,
                    )
                    order = self.order_factory.market(
                        instrument_id=iid,
                        order_side=OrderSide.BUY,
                        quantity=qty,
                        time_in_force=TimeInForce.IOC,
                    )
                    coid = order.client_order_id.value
                    params = None
                self._pending_entries[coid] = sym
                self.register_pending_entry(coid, _S11EntryMetadata(
                    entry_tag=tag,
                    peak_price=price,
                    size_usdt=float(order.quantity) * price,
                ))
                self.submit_order(order, params=params)
                log.info(
                    f"[ENTRY] {sym} @ ~{price:.6g} tag={tag} "
                    f"qty={order.quantity} (order submitted)"
                )
                self._finish_entry_observation(
                    observation,
                    sym,
                    decision="ORDER_SUBMITTED",
                    reason="market_ioc_submitted",
                    output_payload={
                        "client_order_id": str(coid),
                        "entry_price": _validation_number(price),
                        "quantity": _validation_number(order.quantity),
                        "selected_tag": tag,
                    },
                )
                return

            order = self.order_factory.market(
                instrument_id=iid,
                order_side=OrderSide.BUY,
                quantity=qty,
                time_in_force=TimeInForce.IOC,
            )

            # RR-W1-001: Register pending entry context with metadata
            coid = order.client_order_id.value
            current_basis = Decimal(str(self._cfg.initial_equity))
            shadow_multiplier = configured_fixed_fraction() or Decimal("0")
            record_shadow_entry_intent(
                self,
                client_order_id=coid,
                instrument_id=str(iid),
                side="BUY",
                position_side="BOTH",
                desired_quantity=Decimal(str(qty)),
                price_evidence=Decimal(str(price)),
                price_evidence_source="strategy_entry_price",
                current_basis=current_basis,
                current_desired_capital=Decimal(str(STAKE_AMOUNT)),
                shadow_multiplier=shadow_multiplier,
                leverage=None,
                margin_mode=None,
            )
            self._pending_entries[coid] = sym  # backward compat for symbol lookup
            self.register_pending_entry(coid, _S11EntryMetadata(
                entry_tag=tag,
                peak_price=price,
                size_usdt=float(qty) * price,
            ))
            self.submit_order(order)
            log.info(f"[ENTRY] {sym} @ ~{price:.6g} tag={tag} qty={qty} (order submitted)")
            self._finish_entry_observation(
                observation,
                sym,
                decision="ORDER_SUBMITTED",
                reason="market_ioc_submitted",
                output_payload={
                    "client_order_id": str(coid),
                    "entry_price": _validation_number(price),
                    "quantity": _validation_number(qty),
                    "selected_tag": tag,
                },
            )

    def _close_position(
        self,
        sym: str,
        price: float,
        reason: str,
        qty_override: float | None = None,
        position_id_hint: str | None = None,
        allow_unmanaged: bool = False,
    ) -> bool:
        """Close an open spot position. Returns True only when an exit is submitted/applied.

        QTY-OVERRIDE 2026-04-26 (restored from V2): the V3 deployed signature
        was `_close_position(sym, price, reason)` with no qty_override /
        position_id_hint / allow_unmanaged. Operator partial-close + closing
        positions absent from NT cache (zombie / migrated / venue-only) were
        impossible. Restored from V2 with the full resolution chain:
          - qty_override (operator-issued, capped by venue free or PG hint)
          - venue spot free qty (fetch_position_details from Binance)
          - PG live_trades qty (truth ledger)
          - NT cache position quantity
          - meta.size_usdt / price (strategy intent)
        Plus min-notional gate, make_qty rounding loop, position_id resolution
        with PG fallback, allow_unmanaged path for zombie close.
        """
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return False
            profit_pct = (price / pos.entry_price - 1)
            pnl = pos.size_usdt * profit_pct - pos.size_usdt * self._cfg.fee * 2
            del self._open_positions[sym]
            self._equity += pnl
            _new_peak = max(self._peak_equity, self._equity)
            if self._cfg.risk_state_persistence_enabled and _new_peak > self._peak_equity:
                save_peak(self._cfg.nui_strategy_id, _new_peak)
            self._peak_equity = _new_peak

            log.info(
                f"[EXIT] {sym} @ {price:.6g} reason={reason} "
                f"pnl=${pnl:.2f} ({profit_pct:+.2%}) "
                f"equity=${self._equity:.2f} ({len(self._open_positions)} open)"
            )
            self._log_trade_exit(sym, price, reason, pnl, profit_pct)
            if self._pg:
                entry_ns = int(pos.entry_ts.timestamp() * 1e9)
                self._pg.log_trade_close(
                    symbol=sym,
                    entry_time_ns=entry_ns,
                    exit_price=price,
                    exit_time_ns=self.clock.timestamp_ns(),
                    exit_reason=reason,
                    pnl_pct=profit_pct,
                    pnl_abs=pnl,  # F-002: realized PnL → non-NULL live_trades.pnl_usdt
                )
            return True
        else:
            # RR-W1-001: Live — use NT Position + metadata
            nt_pos, meta = self._get_sym_position_and_metadata(sym)
            if nt_pos is None and position_id_hint:
                try:
                    nt_pos = self.cache.position(PositionId(str(position_id_hint)))
                except Exception:
                    nt_pos = None
            managed_position_id = ""
            if nt_pos is not None:
                managed_position_id = (
                    getattr(getattr(nt_pos, "id", None), "value", None)
                    or str(getattr(nt_pos, "id", "") or "")
                )
                managed_position_id = str(managed_position_id).strip()
            if not managed_position_id and position_id_hint:
                managed_position_id = str(position_id_hint).strip()
            if not managed_position_id:
                managed_position_id = str(self._lookup_pg_position_id(sym) or "").strip()
            iid = self._instrument_ids.get(sym)
            if iid is None:
                return False
            iid_text = str(iid).upper()
            is_spot_instrument = "-PERP" not in iid_text

            qty_hint = self._lookup_pg_open_qty(sym)
            venue_qty_hint = self._lookup_spot_free_qty(sym)
            if venue_qty_hint is not None and venue_qty_hint > 0.0:
                if qty_hint is None or qty_hint <= 0.0 or venue_qty_hint < qty_hint:
                    qty_hint = venue_qty_hint

            nt_qty = 0.0
            if nt_pos is not None:
                iid = nt_pos.instrument_id
                iid_text = str(iid).upper()
                is_spot_instrument = "-PERP" not in iid_text
                entry_price = nt_pos.avg_px_open
                size_usdt = meta.size_usdt if meta else float(nt_pos.quantity) * entry_price
                nt_qty_obj = getattr(nt_pos, "quantity", None)
                nt_qty = (
                    float(nt_qty_obj.as_double())
                    if hasattr(nt_qty_obj, "as_double")
                    else float(nt_qty_obj or 0.0)
                )
                nt_qty = abs(nt_qty)
            else:
                if not managed_position_id and not allow_unmanaged:
                    log.warning(
                        f"[EXIT] {sym} skipped reason={reason} — "
                        "unmanaged close requires allow_unmanaged=true",
                    )
                    return False
                if venue_qty_hint is None or venue_qty_hint <= 0.0:
                    log.warning(
                        f"[EXIT] {sym} skipped reason={reason} — "
                        "unmanaged row has no venue free-qty confirmation",
                    )
                    return False
                if qty_hint is None or qty_hint <= 0.0:
                    return False
                entry_price = price
                size_usdt = qty_hint * max(price, 0.0)

            exit_side = OrderSide.SELL
            if nt_pos is not None and not is_spot_instrument:
                pos_side = str(getattr(nt_pos, "side", "")).lower()
                if "short" in pos_side:
                    exit_side = OrderSide.BUY

            # ── Exit gate (G2 / K-08 NT-core integration) ───────────────
            open_exits = [
                o for o in self.cache.orders_open(
                    strategy_id=self.id, instrument_id=iid,
                )
                if o.side == exit_side
            ]
            if open_exits:
                log.info(
                    f"[EXIT] {sym} skipped reason={reason} — "
                    f"exit already open ({len(open_exits)} order(s))"
                )
                return False

            instrument = self.cache.instrument(iid)
            if instrument is None:
                return False

            qty_target = 0.0
            if qty_override is not None and qty_override > 0.0:
                qty_target = float(qty_override)
                if is_spot_instrument:
                    if venue_qty_hint is not None and venue_qty_hint > 0.0:
                        qty_target = min(qty_target, venue_qty_hint)
                    elif qty_hint is not None and qty_hint > 0.0:
                        qty_target = min(qty_target, qty_hint)
                elif nt_qty > 0.0:
                    qty_target = min(qty_target, nt_qty)
                elif venue_qty_hint is not None and venue_qty_hint > 0.0:
                    qty_target = min(qty_target, venue_qty_hint)
            elif is_spot_instrument:
                if venue_qty_hint is not None and venue_qty_hint > 0.0:
                    qty_target = venue_qty_hint
                elif qty_hint is not None and qty_hint > 0.0:
                    qty_target = qty_hint
                elif nt_qty > 0.0:
                    qty_target = nt_qty
            elif nt_pos is not None:
                qty_target = nt_qty
                if qty_hint is not None and qty_hint > 0.0 and (qty_target <= 0.0 or qty_hint < qty_target):
                    qty_target = qty_hint
                if qty_target <= 0.0 and price > 0.0:
                    qty_target = size_usdt / price
            else:
                if qty_hint is None or qty_hint <= 0.0:
                    return False
                qty_target = qty_hint

            qty_target = float(qty_target or 0.0)
            if qty_target <= 0.0:
                return False
            # Floor to size_increment + min_quantity / min_notional gates.
            # See strategies/shared/order_sizing.py — entry path landed
            # 2026-05-03 (commit 63c2d49); extended to exit path 2026-05-04
            # after BABYUSDT stoploss-exit LOT_SIZE rejections (qty=4186.809,
            # step=1.0). The previous defensive iterative loop only fired
            # when make_qty ROUNDED UP past qty_target — it didn't catch
            # the case where size_precision != size_increment. Helper
            # always rounds DOWN — never sells more than NT thinks we own.
            qty = quantize_qty_to_step(
                qty_target, instrument,
                price=float(price or entry_price or 0.0),
            )
            if qty is None or qty <= 0:
                log.warning(
                    f"[EXIT] {sym} skipped reason={reason} — "
                    f"qty_target={qty_target:.8f} doesn't satisfy "
                    f"LOT_SIZE/min_quantity/min_notional"
                )
                return False
            qty_value = float(qty.as_double()) if hasattr(qty, "as_double") else float(qty or 0.0)
            min_notional = float(MIN_NOTIONAL_USDT or 0.0)
            try:
                instrument_min_notional = getattr(instrument, "min_notional", None)
                if instrument_min_notional is not None and hasattr(instrument_min_notional, "as_double"):
                    min_notional = max(min_notional, float(instrument_min_notional.as_double()))
            except Exception:
                pass
            px_for_notional = float(price or entry_price or 0.0)
            notional = qty_value * max(px_for_notional, 0.0)
            if min_notional > 0.0 and notional < min_notional:
                log.warning(
                    f"[EXIT] {sym} skipped reason={reason} — "
                    f"notional {notional:.6f} < min_notional {min_notional:.6f}",
                )
                return False

            order = self.order_factory.market(
                instrument_id=iid,
                order_side=exit_side,
                quantity=qty,
                time_in_force=TimeInForce.IOC,
                tags=[SAFETY_ORDER_TAG],  # I-1: protective exit must never be throttle-dropped
            )

            coid = order.client_order_id.value
            self._pending_exits[coid] = sym  # backward compat
            self.register_pending_exit(coid, sym)
            exit_params = {"accounting": {"classification": "EXIT_REDUCE"}}
            bind_position_id = bool(managed_position_id)
            if bind_position_id:
                self.submit_order(
                    order,
                    position_id=PositionId(managed_position_id),
                    params=exit_params,
                )
            else:
                self.submit_order(order, params=exit_params)
            if nt_pos is None:
                log.info(
                    f"[EXIT] {sym} @ ~{price:.6g} reason={reason} "
                    f"(order submitted side={str(exit_side).split('.')[-1]}, "
                    f"{'managed PG fallback' if bind_position_id else 'unmanaged fallback'} "
                    f"qty={qty_value:.8f} bind_pid={'yes' if bind_position_id else 'no'})"
                )
            else:
                log.info(
                    f"[EXIT] {sym} @ ~{price:.6g} reason={reason} "
                    f"(order submitted side={str(exit_side).split('.')[-1]}, "
                    f"qty={qty_value:.8g} bind_pid={'yes' if bind_position_id else 'no'})"
                )
            return True

    # ═══════════════════════════════════════════════════════════════════
    # Event handlers
    # ═══════════════════════════════════════════════════════════════════

    def on_event(self, event) -> None:
        """Handle order lifecycle events and the strategy heartbeat timer."""
        if isinstance(event, OrderFilled):
            coid = event.client_order_id.value
            fill_price = float(event.last_px)

            if coid in self._pending_entries:
                if self._cfg.dry_run:
                    # DRY-RUN: no multi-slice in dry-run; inline path unchanged.
                    sym = self._pending_entries.pop(coid)
                    self._open_positions[sym] = _OpenPosition(
                        symbol=sym,
                        entry_price=fill_price,
                        entry_ts=pd.Timestamp.utcnow(),
                        size_usdt=float(event.last_qty) * fill_price,
                        peak_price=fill_price,
                    )
                    log.info(f"[FILL-ENTRY] {sym} @ {fill_price:.6g}")
                    record_open(
                        self._pg,
                        symbol=sym, direction="long",
                        entry_price=fill_price,
                        qty=float(event.last_qty),
                        entry_time_ns=int(event.ts_event),
                        strategy_version=self._cfg.nui_version,
                        weight=float(event.last_qty) * fill_price,
                        dry_run=True,
                    )
                else:
                    # P7-K: delegate to shared handle_entry_fill — defers
                    # intermediate slices and on final slice (order.status ==
                    # FILLED) submits hard-floor at cumulative qty + avg_px
                    # + INSERTs one live_trades row + attaches the meta we
                    # registered at submit. See
                    # docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md §3.
                    _fill_handlers.handle_entry_fill(self, event)

                    # Strategy-specific final-slice post-work — DCA metadata
                    # (peak_price + size_usdt) updated from cumulative values
                    # for the trailing-stop logic in _check_exit.
                    order = self.cache.order(event.client_order_id)
                    if order is not None and order.status == OrderStatus.FILLED:
                        sym = self._pending_entries.pop(coid, None)
                        if sym is not None:
                            avg_px = float(order.avg_px) if order.avg_px else fill_price
                            qty_cum = float(order.filled_qty.as_double())
                            pid_value = (
                                event.position_id.value if event.position_id is not None else None
                            )
                            meta = self.get_metadata(pid_value) if pid_value else None
                            if meta is not None:
                                meta.peak_price = avg_px
                                meta.size_usdt = qty_cum * avg_px
                            else:
                                log.warning(
                                    f"[FILL-ENTRY] {sym}: no metadata attached after "
                                    f"finalize (pid_value={pid_value})"
                                )
                            log.info(
                                f"[FILL-ENTRY] {sym} @ {avg_px:.6g} "
                                f"qty={qty_cum:.6g} (cumulative)"
                            )

            elif coid in self._pending_exits:
                sym = self._pending_exits.pop(coid)
                self.pop_pending_exit_context(coid)  # clean mixin state

                # AL-P1-ORD-001 + P7-K R1-CRIT-3: Cancel under venue-form key.
                # Shared finalize_entry registered the stop under
                # event.instrument_id.symbol.value (venue-form, e.g.
                # "BTCUSDT"); prior bare-form `sym` (e.g. "BTC") would miss
                # the dict lookup → catastrophic stop leak on the venue.
                cancel_hard_floor_stop(
                    strategy=self,
                    position_key=event.instrument_id.symbol.value,
                )

                if self._cfg.dry_run:
                    pos = self._open_positions.pop(sym, None)
                    if pos:
                        pnl_pct = (fill_price / pos.entry_price - 1)
                        pnl = pos.size_usdt * pnl_pct
                        self._equity += pnl
                        _new_peak = max(self._peak_equity, self._equity)
                        if self._cfg.risk_state_persistence_enabled and _new_peak > self._peak_equity:
                            save_peak(self._cfg.nui_strategy_id, _new_peak)
                        self._peak_equity = _new_peak
                        log.info(f"[FILL-EXIT] {sym} @ {fill_price:.6g} pnl=${pnl:.2f}")
                else:
                    # RR-W1-001: Detach metadata, compute PnL from NT Position
                    meta = None
                    if event.position_id is not None:
                        meta = self.detach_metadata(event.position_id.value)
                    entry_price = float(event.order.avg_px) if hasattr(event, 'order') else fill_price
                    # Use NT Position's avg_px_open for precise PnL
                    nt_pos = self.cache.position(event.position_id) if event.position_id else None
                    if nt_pos is not None:
                        entry_price = nt_pos.avg_px_open
                    size_usdt = meta.size_usdt if meta else 0.0
                    if entry_price > 0 and size_usdt > 0:
                        pnl_pct = (fill_price / entry_price - 1)
                        pnl = size_usdt * pnl_pct
                    else:
                        pnl_pct = 0.0
                        pnl = 0.0
                    self._equity += pnl
                    _new_peak = max(self._peak_equity, self._equity)
                    if self._cfg.risk_state_persistence_enabled and _new_peak > self._peak_equity:
                        save_peak(self._cfg.nui_strategy_id, _new_peak)
                    self._peak_equity = _new_peak
                    log.info(f"[FILL-EXIT] {sym} @ {fill_price:.6g} pnl=${pnl:.2f}")

                if self._pg and not self._cfg.dry_run:
                    self._pg.log_trade_close(
                        symbol=sym,
                        entry_time_ns=int(nt_pos.ts_opened) if nt_pos else int(event.ts_event),
                        exit_price=fill_price,
                        exit_time_ns=int(event.ts_event),
                        exit_reason="fill",
                        pnl_pct=pnl_pct,
                        # F-002: realized PnL → non-NULL live_trades.pnl_usdt.
                        # Keep NULL (not a fabricated 0) when size is unknown
                        # (metadata lost on crash-restart) so daily-kill's
                        # SUM(pnl_usdt) skips it rather than counting a false 0.
                        pnl_abs=(pnl if size_usdt > 0 else None),
                    )

        elif isinstance(event, (OrderDenied, OrderRejected)):
            # P7-K: delegate to shared handle_rejection (partial-fill
            # discrimination + _on_entry_rejected hook + notify_rejection
            # on zero-fill path). Strategy shadow cleanup runs first.
            coid = event.client_order_id.value
            self._pending_entries.pop(coid, None)
            self._pending_exits.pop(coid, None)
            _fill_handlers.handle_rejection(self, event)

        elif isinstance(event, (OrderCanceled, OrderExpired)):
            # G2 / K-08 NT-core integration — venue-emitted cancels.
            # P7-K: delegate to shared handle_cancel_or_expire (partial-fill
            # discrimination on filled_qty > 0).
            coid = event.client_order_id.value
            sym = self._pending_entries.pop(coid, None) \
                or self._pending_exits.pop(coid, None)
            if sym is None:
                order = self.cache.order(event.client_order_id)
                if order is not None:
                    sym = self._sym_from_instrument_id(order.instrument_id)
            label = "EXPIRED" if isinstance(event, OrderExpired) else "CANCELED"
            log.info(f"[ORDER {label}] {coid}: sym={sym}")
            _fill_handlers.handle_cancel_or_expire(self, event)

        elif isinstance(event, TimeEvent) and event.name == "ns4dca_heartbeat":
            heartbeat()                # Docker HEALTHCHECK file
            # RR-W1-003: refresh equity from NT cache before reporting
            equity = self._current_equity()
            self._nui_heartbeat()      # NautilusUI dashboard
            n_open = self._get_open_count()
            log.info(
                f"[HEARTBEAT] equity=${equity:.2f} open={n_open}/{self._cfg.max_open_trades} "
                f"bars={self._bars_processed} btc_bull={self._btc_ema200_bull}"
            )
            # Scheduled GC: collect generation-2 garbage between candle closes
            # (heartbeat fires every 3 min, well outside the 5m candle burst window).
            # This prevents Python's automatic gen-2 GC from firing mid-burst and
            # causing the periodic ~3.5h CPU spikes observed in production.
            self._gc_counter += 1
            if self._gc_counter % 4 == 0:   # every ~12 min
                gc.collect()

    def _sym_from_instrument_id(self, instrument_id) -> str | None:
        """Resolve a logical S11 symbol from a NT instrument_id.

        Used by the OrderCanceled / OrderExpired branch in ``on_event`` when
        a cid was never pre-registered in ``_pending_entries`` /
        ``_pending_exits`` (e.g. a venue-generated cid for a partial-IOC
        tail cancel). Walks ``_instrument_ids`` — small dict, O(n) is fine
        for the cancel-event frequency.
        """
        if instrument_id is None:
            return None
        for sym, iid in self._instrument_ids.items():
            if iid is instrument_id or str(iid) == str(instrument_id):
                return sym
        return None

    def _current_equity(self) -> float:
        """Return strategy equity — NT cache in live mode, self._equity in dry_run (NTI-012)."""
        if self._cfg.dry_run:
            return self._equity
        strategy_id = getattr(self, "id", None)
        equity = self._cfg.initial_equity
        try:
            for position in self.cache.positions(strategy_id=strategy_id):
                rpnl = getattr(position, "realized_pnl", None)
                if rpnl is not None:
                    equity += float(rpnl.as_double())
            for position in self.cache.positions_open(strategy_id=strategy_id):
                # UPL-1: prefer pushed quote midpoint (subscribe_quote_ticks)
                # over last 5m close. Quote stream updates on every book
                # change so uPnL tracks live market rather than the last
                # completed bar — fixes the "stuck UPNL" bug family.
                mark_price = self._latest_mark.get(position.instrument_id)
                if mark_price is not None:
                    try:
                        equity += float(position.unrealized_pnl(mark_price).as_double())
                    except Exception:
                        pass
                    continue
                last_close = float(getattr(position, "avg_px_open", 0.0))
                sym = position.instrument_id.symbol.value.replace("USDT", "")
                if self._close_buffers.get(sym):
                    last_close = self._close_buffers[sym][-1]
                if last_close > 0:
                    try:
                        instrument = self.cache.instrument(position.instrument_id)
                        equity += float(
                            position.unrealized_pnl(instrument.make_price(last_close)).as_double()
                        )
                    except Exception:
                        pass
        except Exception:
            return self._equity
        self._equity = equity
        return equity

    def on_save(self) -> dict[str, bytes]:
        """Persist auxiliary live state for restart recovery.

        RR-W1-001: Uses PositionMetadataMixin for metadata persistence.
        Schema version 2 stores metadata via mixin + equity snapshot.
        """
        state: dict[str, bytes] = {
            "state_schema_version": str(self._STATE_SCHEMA_VERSION).encode(),
        }
        # RR-W1-001: Persist position metadata via mixin
        state.update(self._save_metadata_state())
        state["equity_snapshot"] = str(self._equity).encode()
        return state

    def on_load(self, state: dict[str, bytes]) -> None:
        """Restore auxiliary live state after restart.

        RR-W1-001: Loads metadata via mixin. Schema v1 data is ignored
        (positions are reconciled from NT cache, not restored from state).
        """
        if not state:
            return
        schema_raw = state.get("state_schema_version")
        if schema_raw is None:
            log.warning("S11 on_load: missing state_schema_version — skipping")
            return
        schema_ver = schema_raw.decode()
        # Accept both v1 (legacy) and v2 (mixin) schemas
        if schema_ver not in ("1", "2"):
            log.warning(f"S11 on_load: unknown schema {schema_ver!r} — skipping")
            return
        equity_raw = state.get("equity_snapshot")
        if equity_raw:
            try:
                self._equity = float(equity_raw.decode())
            except Exception:
                pass
        # RR-W1-001: Restore metadata from mixin state
        if schema_ver == "2":
            count = self._load_metadata_state(state)
            log.info(f"[S11] on_load: restored {count} position metadata entries")
        # Note: positions are NOT blindly restored. Reconciliation in on_start()
        # re-derives open positions from NT cache. Metadata is a hint only.

    def _reconcile_open_positions(self) -> None:
        """Reconcile position metadata against NT cache on startup/restart.

        RR-W1-001: Uses mixin's reconcile_metadata_with_cache() for live mode.
        """
        if self._cfg.dry_run:
            return
        stale, orphans = self.reconcile_metadata_with_cache()
        if stale or orphans:
            log.info(f"[S11] Metadata reconcile: {stale} stale removed, {orphans} orphans")

        # Dust cleanup: remove metadata for positions below min notional
        for pos in list(self.cache.positions_open(strategy_id=self.id)):
            notional = float(pos.quantity) * pos.avg_px_open
            if notional < MIN_NOTIONAL_USDT:
                sym = pos.instrument_id.symbol.value.replace("USDT", "")
                log.warning(f"[S11] Reconcile: dust position {sym} notional=${notional:.2f} < ${MIN_NOTIONAL_USDT}")
                self.detach_metadata(pos.id.value)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        """Cache best-bid/ask midpoint as the latest mark for push-driven uPnL.

        Binance spot @bookTicker fires on every top-of-book change.
        Consumers (_current_equity) read from _latest_mark without any
        additional I/O; the dashboard heartbeat emits at its own cadence
        so the stream never pressures the UI path.
        """
        # NT provides an .extract_price() helper; fall back to bid_price
        # if the instrument makes us construct a Price manually.
        try:
            mid = tick.extract_price(PriceType.MID)
        except Exception:
            mid = tick.bid_price
        self._latest_mark[tick.instrument_id] = mid

    def on_stop(self) -> None:
        """Graceful shutdown."""
        log.info(f"[SHUTDOWN] Final equity: ${self._equity:.2f}, open positions: {self._get_open_count()}")
        if self._pg:
            self._pg.close()
        if self._trades_db:
            self._trades_db.close()
        # NTI-036: unsubscribe all tracked bars
        for bar_type in self._subscribed_bar_types:
            try:
                self.unsubscribe_bars(bar_type)
            except Exception:
                pass
        self._subscribed_bar_types.clear()
        # UPL-1: symmetric quote-tick teardown. Avoids stale subscriptions
        # on hot-restart pointing at a fresh strategy instance.
        if self._cfg.quote_tick_enabled:
            for sym, iid in self._instrument_ids.items():
                try:
                    self.unsubscribe_quote_ticks(iid)
                except Exception:
                    pass

    # ═══════════════════════════════════════════════════════════════════
    # BTC gate helpers
    # ═══════════════════════════════════════════════════════════════════

    def _update_btc_gates(self) -> None:
        """Update S13/S14 gate state and G1 SMA gate from BTC 1h buffer."""
        btc_len = len(self._btc_1h_close)
        if btc_len < 210:
            self._btc_ema200_bull = False
            self._btc_ema200_slope_pos = False
            self._btc_g1_bull = False
            if not getattr(self, "_btc_gate_history_warned", False):
                log.warning(
                    "[GATE] BTC 1h history insufficient: %s/210 bars loaded; "
                    "BTC-gated entries blocked until marketdata backfill is available",
                    btc_len,
                )
                self._btc_gate_history_warned = True
            return

        btc_arr = np.array(self._btc_1h_close)
        btc_ema200 = ema(btc_arr, 200)

        # S13: BTC close > EMA200
        self._btc_ema200_bull = bool(btc_arr[-1] > btc_ema200[-1])

        # S14: EMA200 24-bar slope > 0
        if len(btc_ema200) >= BTC_EMA200_SLOPE_BARS + 1:
            self._btc_ema200_slope_pos = bool(
                btc_ema200[-1] - btc_ema200[-BTC_EMA200_SLOPE_BARS - 1] > 0
            )
        else:
            self._btc_ema200_slope_pos = False

        # G1: BTC close > SMA(4800 × 1h) — fleet-wide entry gate
        if self._cfg.g1_enabled:
            if len(btc_arr) >= self._cfg.btc_sma_bars:
                self._btc_sma200d = float(btc_arr[-self._cfg.btc_sma_bars:].mean())
                self._btc_g1_bull = bool(btc_arr[-1] > self._btc_sma200d)
            else:
                self._btc_g1_bull = False
                if not getattr(self, "_btc_g1_history_warned", False):
                    log.warning(
                        "[GATE] BTC G1 history insufficient: %s/%s bars loaded; "
                        "G1-gated entries blocked until marketdata backfill is available",
                        len(btc_arr),
                        self._cfg.btc_sma_bars,
                    )
                    self._btc_g1_history_warned = True

    # ═══════════════════════════════════════════════════════════════════
    # Array building + data loading
    # ═══════════════════════════════════════════════════════════════════

    def _build_arrays(self, sym: str) -> Optional[dict]:
        """Convert deque buffers to numpy arrays for indicator computation."""
        close_buf = self._close_buffers.get(sym)
        if close_buf is None or len(close_buf) < WARMUP_BARS:
            return None
        return {
            "open":   np.array(self._open_buffers[sym]),
            "high":   np.array(self._high_buffers[sym]),
            "low":    np.array(self._low_buffers[sym]),
            "close":  np.array(close_buf),
            "volume": np.array(self._volume_buffers[sym]),
        }

    def _get_5m_indicators(self, sym: str) -> Optional[dict]:
        """Return compute_all_5m result for sym, using cache when buffer unchanged."""
        ts_buf = self._ts_ns_buffers.get(sym)
        if not ts_buf:
            return None
        last_ts = ts_buf[-1]
        cached = self._ind5m_cache.get(sym)
        if cached is not None and cached[0] == last_ts:
            return cached[1]
        arr = self._build_arrays(sym)
        if arr is None:
            return None
        n = len(arr["close"])
        ts_ns = np.zeros(n, dtype=np.int64)
        ind = compute_all_5m(arr["open"], arr["high"], arr["low"], arr["close"], arr["volume"], ts_ns)
        self._ind5m_cache[sym] = (last_ts, ind)
        return ind

    def _bar_type_to_symbol(self, bar_type: BarType) -> Optional[str]:
        """Extract base symbol from bar_type (e.g. BTCUSDT.BINANCE → BTC)."""
        raw = bar_type.instrument_id.symbol.value  # e.g. "BTCUSDT"
        base = raw.replace("USDT", "")
        if base in self._bar_types:
            return base
        return None

    def _load_historical_data(self) -> None:
        """Load historical bars from PostgreSQL for warmup.

        Available timeframes in PG: '1h', '6h' (no 5m unless explicitly loaded).
        symbol format: base only ('BTC', 'ETH' — no USDT suffix)

        For warmup:
          - 5m data: loaded from PG if available, otherwise warmup from live bars (~18h)
          - BTC 1h: loaded for S13/S14 gates (needs 210 bars); 4900 bars when g1_enabled (G1 SMA-200d)
        """
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import (
                load_candles_s11_btc_1h as _pg_btc_1h,
                load_candles_s11_1h_pair as _pg_1h_pair,
                load_candles_s11_5m_pair as _pg_5m_pair,
                has_5m_candles as _pg_has_5m,
            )
        except ImportError:
            log.warning("[HIST] pg_marketdata not available -- warmup from live bars only")
            return

        dsn = _read_pg_marketdata_dsn()
        if not dsn:
            log.warning("[HIST] No marketdata PG DSN configured -- warmup from live bars only")
            return

        try:
            # Load BTC 1h candles for S13/S14 gates
            btc_1h_loaded = 0
            try:
                _btc_1h_limit = max(300, self._cfg.btc_sma_bars + 100) if self._cfg.g1_enabled else 300
                btc_rows = _pg_btc_1h(dsn, limit=_btc_1h_limit)
                for ts_ns, c in btc_rows:
                    self._btc_1h_close.append(float(c))
                    self._btc_1h_ts.append(int(ts_ns))
                btc_1h_loaded = len(btc_rows)
            except Exception as e:
                log.warning(f"[HIST] Failed to load BTC 1h: {e}")

            # ── Load 1h OHLCV for all pairs (real 1h indicators) ──────────
            loaded_1h = 0
            for sym in self._1h_bar_types:
                try:
                    rows_1h_pair = _pg_1h_pair(dsn, sym, limit=self._1H_BUF_SIZE)
                    if not rows_1h_pair:
                        continue
                    for ts_ns, o, h, l, c, v in rows_1h_pair:
                        self._1h_open_buffers[sym].append(float(o))
                        self._1h_high_buffers[sym].append(float(h))
                        self._1h_low_buffers[sym].append(float(l))
                        self._1h_close_buffers[sym].append(float(c))
                        self._1h_volume_buffers[sym].append(float(v))
                        self._1h_ts_buffers[sym].append(int(ts_ns))
                    loaded_1h += 1
                except Exception as e:
                    log.warning(f"[HIST] Failed to load 1h for {sym}: {e}")

            # ── Load 5m candles (if available in PG) ───────────────────
            loaded_5m = 0
            has_5m = False
            try:
                has_5m = _pg_has_5m(dsn)
            except Exception:
                pass

            if has_5m:
                for sym in self._bar_types:
                    try:
                        rows = _pg_5m_pair(dsn, sym, limit=MIN_BUFFER_BARS)
                        if not rows:
                            continue
                        for ts_ns, o, h, l, c, v in rows:
                            self._open_buffers[sym].append(float(o))
                            self._high_buffers[sym].append(float(h))
                            self._low_buffers[sym].append(float(l))
                            self._close_buffers[sym].append(float(c))
                            self._volume_buffers[sym].append(float(v))
                            self._ts_ns_buffers[sym].append(int(ts_ns))
                        loaded_5m += 1
                    except Exception as e:
                        log.warning(f"[HIST] Failed to load 5m for {sym}: {e}")

            # Count pre-loaded 5m bars so warmup gate passes immediately
            if loaded_5m > 0:
                min_5m_buf = min(
                    (len(self._close_buffers[s]) for s in self._bar_types if len(self._close_buffers[s]) > 0),
                    default=0,
                )
                if min_5m_buf >= WARMUP_BARS:
                    self._bars_processed = WARMUP_BARS
                    log.info(f"  5m DB warmup: {min_5m_buf} bars/sym → warmup gate PASSED (instant)")

            log.info(
                f"[HIST] BTC 1h: {btc_1h_loaded} bars | "
                f"1h pairs: {loaded_1h}/{len(self._1h_bar_types)} | "
                f"5m symbols: {loaded_5m}/{len(self._bar_types)} "
                f"{'(no 5m in PG — warmup from live bars)' if not has_5m else ''}"
            )

        except Exception as e:
            log.warning(f"[HIST] Failed to load from PostgreSQL: {e}")

    # ═══════════════════════════════════════════════════════════════════
    # Trades DB
    # ═══════════════════════════════════════════════════════════════════

    def _init_trades_db(self) -> None:
        """Trade logging now writes only to PostgreSQL via self._pg (PgDualWriter).
        This method is retained for API compatibility but no longer opens a SQLite connection.
        """
        self._trades_db = None  # SQLite writes removed; PG is the sole trade log

    def _log_trade_entry(self, sym: str, price: float, tag: str) -> None:
        entry_ns = self.clock.timestamp_ns()
        record_open(
            self._pg,
            symbol=sym, direction="long",
            entry_price=price,
            size_usdt=STAKE_AMOUNT,
            entry_time_ns=entry_ns,
            strategy_version=self._cfg.nui_version,
            weight=STAKE_AMOUNT,
            dry_run=self._cfg.dry_run,
        )

    def _log_trade_exit(self, sym: str, price: float, reason: str, pnl: float, pnl_pct: float) -> None:
        # Trade exit logging delegated to NautilusUI reporting path (_nui_report_close)
        # which calls self._pg.log_trade_close() when PG is connected.
        pass

    # ═══════════════════════════════════════════════════════════════════
    # 5m bar persistence (live bars → master DB for crash recovery)
    # ═══════════════════════════════════════════════════════════════════

    # ═══════════════════════════════════════════════════════════════════
    # NautilusUI helpers
    # ═══════════════════════════════════════════════════════════════════

    def _init_nui(self) -> None:
        """Initialize NautilusUI SDK client (optional)."""
        db_path = self._cfg.nui_db_path or os.environ.get("NAUTILUS_UI_DB", "")
        if not db_path:
            return
        null_client = _NullNUIClient()
        try:
            sys.path.insert(0, "/app/sdk")
            from client import NautilusUIClient
            from strategies.shared.capital_policy import legacy_initial_equity_client_kwargs
            self._nui_client = NautilusUIClient(
                strategy_id=self._cfg.nui_strategy_id,
                display_name=self._cfg.nui_display_name,
                version=self._cfg.nui_version,
                mode=self._cfg.nui_mode,
                db_path=db_path,
                trades_db_path=self._cfg.trades_db_path,
                venue="BINANCE",
                poll_interval_s=self._cfg.nui_heartbeat_interval_m * 60,
                **legacy_initial_equity_client_kwargs(self._cfg),
            )
            # actor=self auto-wires SDK default handlers for force_exit,
            # reduce_position, and resubmit_order via NT primitives so the
            # dashboard row actions land without per-strategy plumbing.
            # Custom callbacks below overwrite defaults where richer logic
            # is required (limit-priced exits, PG correlation hints).
            self._nui_client.register(actor=self)
            # AUD-009 / W1.T3: seed canonical config_* metadata.
            from strategies.shared.nui_pg_wiring import seed_strategy_config_metadata
            seed_strategy_config_metadata(self._nui_client, self._cfg)
            self._nui_client.set_metadata("cap_force_exit_all", "true")
            # CAP-FLAG-RESTORE 2026-04-26: V2 advertised cap_pause_entries; V3
            # cutover dropped it → NUI Pause-Entries button greyed out.
            self._nui_client.set_metadata("cap_pause_entries", "true")
            # NT-V3 item 51-C/a (2026-04-26): unblock KILL SWITCH /risk/set-state
            # which previously rejected with 409 because no strategy advertised
            # cap_reset_halt. Bridge actor's _execute_set_risk_state already
            # routes ACTIVE/REDUCING/HALTED into circuit_breaker.{halt,reduce,resume}_trading
            # — capability flag was the only missing piece.
            self._nui_client.set_metadata("cap_reset_halt", "true")
            # Phase 15 M-CL3: force_exit is delivered over the in-process msgbus
            # (commands.exec.{sid}), NOT the SDK-daemon callback path (the daemon
            # excludes force_exit from its claim query). Install the shared
            # command-lifecycle subscriber with our custom handler so each close
            # is cmd:<id>-tagged and the CommandProjection owns completion. Install
            # LAST in this try so a metadata-seeding failure (which routes to the
            # except below and nulls _nui_client) can never leave a live
            # subscription bound to a now-null client (every force_exit would then
            # resolve to manual_action_required with no visible install error).
            from strategies.shared.command_lifecycle import install_command_lifecycle
            install_command_lifecycle(
                self,
                nui_client=self._nui_client,
                force_exit_handler=self._handle_force_exit_command,
            )
            log.info(f"[NUI] Registered: {self._cfg.nui_strategy_id}")
        except Exception as e:
            log.warning(f"[NUI] Not available: {e}")
            self._nui_client = null_client

    def _init_pg(self) -> None:
        """Initialize PostgreSQL trade writer (W2-004). Graceful fallback."""
        try:
            sys.path.insert(0, "/app/sdk")
            from pg_trade_writer import PgTradeWriter
            self._pg = PgTradeWriter(
                strategy_id=self._cfg.nui_strategy_id,
                venue=self._cfg.venue.upper(),
            )
            self._pg.connect()
            if self._pg.connected:
                log.info(f"[S11][PG] Trade writer enabled for {self._cfg.nui_strategy_id}")
            else:
                log.info("[S11][PG] No PG DSN configured — trade writer disabled")
                self._pg = None
        except ImportError:
            log.info("[S11][PG] pg_trade_writer module not available — trade writer disabled")
            self._pg = None
        except Exception as exc:
            log.warning(f"[S11][PG] Init failed: {exc} — trade writer disabled")
            self._pg = None

    def _latest_nt_atr(self, sym: str) -> float | None:
        """Return latest NT ATR value for a symbol, if initialized."""
        try:
            indicator_set = self._nt_indicators_5m.get(sym, {})
            atr_ind = indicator_set.get("atr_wilder_14")
            if atr_ind is None:
                return None
            if hasattr(atr_ind, "initialized") and not atr_ind.initialized:
                return None
            atr_val = getattr(atr_ind, "value", None)
            if hasattr(atr_val, "as_double"):
                atr_val = atr_val.as_double()
            atr_val = float(atr_val)
            if np.isfinite(atr_val) and atr_val > 0.0:
                return atr_val
        except Exception:
            return None
        return None

    def _compute_effective_sl(
        self,
        direction: str,
        entry_price: float,
        peak_price: float,
        current_price: float,
    ) -> float | None:
        """Compute effective SL for NUI overlays (floor + active trailing).

        Restored from V2 2026-04-26. Without this method the overlay only
        shows the static floor (entry × (1 + STOPLOSS_FLOOR)) and silently
        drops the trail1 / trail2 thresholds — the displayed SL doesn't
        reflect the actual stop the strategy will fire on, creating a
        backtest-vs-live behaviour drift.
        """
        if entry_price <= 0.0:
            return None
        direction = "short" if direction == "short" else "long"
        if direction == "short":
            floor_sl = entry_price * (1.0 - float(STOPLOSS_FLOOR))
            return float(floor_sl) if np.isfinite(floor_sl) and floor_sl > 0.0 else None

        floor_sl = entry_price * (1.0 + float(STOPLOSS_FLOOR))
        peak = max(float(peak_price or 0.0), entry_price)
        close_now = float(current_price or 0.0)
        if close_now <= 0.0 or not np.isfinite(close_now):
            close_now = entry_price

        profit = (close_now - entry_price) / entry_price
        price_diff = (peak - entry_price) / 100.0
        effective_sl = floor_sl
        if PARAMS["trail1_profit_min"] <= profit < PARAMS["trail1_profit_max"]:
            threshold = price_diff - PARAMS["trail1_down"]
            effective_sl = max(effective_sl, entry_price * (1.0 + threshold))
        elif PARAMS["trail2_profit_min"] <= profit < PARAMS["trail2_profit_max"]:
            threshold = price_diff - PARAMS["trail2_down"]
            effective_sl = max(effective_sl, entry_price * (1.0 + threshold))
        if not np.isfinite(effective_sl) or effective_sl <= 0.0:
            effective_sl = floor_sl
        return float(effective_sl)

    def _publish_nui_leg_overlays(self) -> None:
        """Publish normalized per-leg SL/ATR metadata for ns4dca positions."""
        if not self._nui_client or self._cfg.dry_run:
            return
        try:
            overlay_count = 0
            for pos in self.cache.positions_open(strategy_id=self.id):
                sym = self._sym_from_instrument_id(pos.instrument_id)
                if not sym:
                    continue
                entry_price = float(getattr(pos, "avg_px_open", 0.0) or 0.0)
                if entry_price <= 0.0:
                    continue
                direction = "long"
                # SL-RESTORE 2026-04-26: use _compute_effective_sl (trail1/trail2
                # active SL when in profit) instead of static floor only.
                close_buf = self._close_buffers.get(sym)
                close_now = float(close_buf[-1]) if close_buf else entry_price
                peak_price = max(close_now, entry_price)
                effective_sl = self._compute_effective_sl(
                    direction=direction,
                    entry_price=entry_price,
                    peak_price=peak_price,
                    current_price=close_now,
                )
                floor_sl = effective_sl if effective_sl is not None else entry_price * (1.0 + float(STOPLOSS_FLOOR))
                atr_val = self._latest_nt_atr(sym)
                self._nui_client.set_metadata(
                    f"{sym}_{direction}_sl",
                    f"{floor_sl:.10f}",
                )
                if atr_val is not None:
                    self._nui_client.set_metadata(
                        f"{sym}_{direction}_atr",
                        f"{atr_val:.10f}",
                    )
                overlay_count += 1
            self._nui_client.set_metadata("leg_overlay_count", str(overlay_count))
        except Exception:
            pass

    def _harden_pg_open_row_completeness(self) -> None:
        """Backfill missing open-row fields (entry_price/direction/upnl_usdt)."""
        if self._cfg.dry_run or self._pg is None or not self._pg.connected:
            return
        rows: list[dict[str, object]] = []
        updates: list[dict[str, object]] = []
        try:
            for pos in self.cache.positions_open(strategy_id=self.id):
                pid = str(getattr(pos, "id", "") or "")
                if not pid:
                    continue
                sym = self._sym_from_instrument_id(pos.instrument_id)
                if not sym:
                    continue
                entry_price = float(getattr(pos, "avg_px_open", 0.0) or 0.0)
                qty_obj = getattr(pos, "quantity", None)
                qty = float(qty_obj.as_double()) if hasattr(qty_obj, "as_double") else float(qty_obj or 0.0)
                qty = abs(qty)
                upnl_val = None
                mark = self._latest_mark.get(pos.instrument_id)
                mark_px = None
                if mark is not None:
                    try:
                        mark_px = float(mark.as_double()) if hasattr(mark, "as_double") else float(mark)
                        upnl_val = float(pos.unrealized_pnl(mark).as_double())
                    except Exception:
                        mark_px = None
                        upnl_val = None
                account_id = str(getattr(pos, "account_id", "") or "")
                position_mode = str(
                    getattr(self.config, "oms_type", "") or "",
                ).strip().upper()
                instrument_id = str(pos.instrument_id)
                nt_strategy_id = str(getattr(pos, "strategy_id", "") or "")
                opening_order_id = str(
                    getattr(pos, "opening_order_id", "") or "",
                ).strip()
                rows.append({
                    "nt_position_id": pid,
                    "entry_price": entry_price,
                    "qty": qty,
                    "upnl_usdt": upnl_val,
                    "account_id": account_id,
                    "declared_position_mode": position_mode,
                    "position_mode_source": "runner_config",
                    "instrument_id": instrument_id,
                    "nt_strategy_id": nt_strategy_id,
                    "opening_order_id": opening_order_id,
                })
                if mark_px is not None and np.isfinite(mark_px) and mark_px > 0.0 and upnl_val is not None:
                    updates.append({
                        "nt_position_id": pid,
                        "current_price": mark_px,
                        "upnl_usdt": upnl_val,
                        "account_id": account_id,
                        "declared_position_mode": position_mode,
                        "position_mode_source": "runner_config",
                        "instrument_id": instrument_id,
                        "nt_strategy_id": nt_strategy_id,
                        "opening_order_id": opening_order_id,
                    })
        except Exception:
            return

        if rows:
            try:
                self._pg.ensure_open_row_completeness(rows)
            except Exception:
                pass
        if updates:
            try:
                self._pg.update_open_upnl(updates)
            except Exception:
                pass

    # ── Operator force_exit (restored from V2 — was dropped during NUI V3 cutover) ──

    # ── PG / venue truth-side lookups (restored from V2 2026-04-26) ───────
    # _close_position depends on these for operator partial-close + unmanaged
    # close paths. Without them the close path can't cap qty by venue free
    # balance (spot) or resolve a position_id when NT cache is empty.

    def _fetch_pg_open_trade_rows(self) -> list[tuple[str, str, float, float]]:
        """Best-effort open rows from PG for overlay fallback. Returns
        tuples (symbol, direction, entry_price, qty)."""
        if self._pg is None or not self._pg.connected:
            return []
        conn = getattr(self._pg, "_conn", None)
        if conn is None:
            return []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT symbol,
                           COALESCE(direction, 'long') AS direction,
                           COALESCE(entry_price, 0)::double precision AS entry_price,
                           COALESCE(qty, 0)::double precision AS qty
                    FROM live_trades
                    WHERE strategy_id = %s
                      AND status = 'open'
                      AND COALESCE(qty, 0) > 0
                    ORDER BY id DESC
                    LIMIT 500
                    """,
                    (self._cfg.nui_strategy_id,),
                )
                rows = cur.fetchall() or []
        except Exception:
            return []
        out: list[tuple[str, str, float, float]] = []
        for row in rows:
            try:
                symbol = str(row[0] or "").upper().strip()
                direction = str(row[1] or "").lower().strip()
                entry_price = float(row[2] or 0.0)
                qty = float(row[3] or 0.0)
                if not symbol:
                    continue
                out.append((symbol, direction, entry_price, qty))
            except Exception:
                continue
        return out

    def _lookup_pg_open_qty(self, sym: str) -> float | None:
        """Return PG-recorded open qty for sym (None if missing)."""
        target = str(sym or "").upper().strip()
        if not target:
            return None
        for row_sym, _direction, _entry_price, qty in self._fetch_pg_open_trade_rows():
            if row_sym == target and qty > 0.0:
                return qty
        return None

    def _lookup_spot_free_qty(self, sym: str) -> float | None:
        """Return best-effort free spot balance from venue truth (Binance)."""
        target = str(sym or "").upper().strip()
        if not target:
            return None
        try:
            from venue_binance import fetch_position_details  # type: ignore
        except Exception:
            return None
        try:
            rows = fetch_position_details(account_type="spot") or []
        except Exception:
            return None
        for row in rows:
            try:
                row_sym = str(
                    row.get("symbol")
                    or row.get("logical_symbol")
                    or row.get("venue_symbol")
                    or ""
                ).upper().strip()
                if row_sym.endswith("USDT"):
                    row_sym = row_sym[:-4]
                qty = float(row.get("quantity") or 0.0)
                if row_sym == target and qty > 0.0:
                    return qty
            except Exception:
                continue
        return None

    def _lookup_pg_position_id(self, sym: str, trade_row_id: int | None = None) -> str | None:
        """Return best-effort NT position id from PG live_trades."""
        target = str(sym or "").upper().strip()
        if not target or self._pg is None or not self._pg.connected:
            return None
        normalized_target = "".join(ch for ch in target if ch.isalnum())
        if normalized_target.endswith("USDT"):
            normalized_target = normalized_target[:-4]
        conn = getattr(self._pg, "_conn", None)
        if conn is None:
            return None
        try:
            with conn.cursor() as cur:
                if trade_row_id is not None:
                    cur.execute(
                        """
                        SELECT nt_position_id
                        FROM live_trades
                        WHERE id = %s
                          AND strategy_id = %s
                          AND status = 'open'
                        ORDER BY recon_ts DESC NULLS LAST, id DESC
                        LIMIT 1
                        """,
                        (int(trade_row_id), self._cfg.nui_strategy_id),
                    )
                else:
                    cur.execute(
                        """
                        SELECT nt_position_id
                        FROM live_trades
                        WHERE strategy_id = %s
                          AND status = 'open'
                          AND (
                            UPPER(symbol) = %s
                            OR UPPER(symbol) = %s
                            OR UPPER(REGEXP_REPLACE(symbol, '[^A-Za-z0-9]', '', 'g')) = %s
                            OR UPPER(REGEXP_REPLACE(symbol, '[^A-Za-z0-9]', '', 'g')) = %s
                          )
                        ORDER BY recon_ts DESC NULLS LAST, id DESC
                        LIMIT 1
                        """,
                        (
                            self._cfg.nui_strategy_id,
                            target,
                            f"{target}USDT",
                            normalized_target,
                            f"{normalized_target}USDT",
                        ),
                    )
                row = cur.fetchone()
        except Exception:
            return None
        if not row:
            return None
        pid = str(row[0] or "").strip()
        return pid or None

    def _resolve_operator_exit_price(self, sym: str) -> float | None:
        """Best-effort operator-exit price resolver."""
        try:
            close_buf = self._close_buffers.get(sym)
            if close_buf:
                px = float(close_buf[-1])
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        try:
            nt_pos, _meta = self._get_sym_position_and_metadata(sym)
            if nt_pos is not None:
                px = float(getattr(nt_pos, "avg_px_open", 0.0) or 0.0)
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        try:
            pos = self._open_positions.get(sym)
            if pos is not None:
                px = float(getattr(pos, "entry_price", 0.0) or 0.0)
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        return None

    def _handle_force_exit_command(self, payload: dict, command_id: int | None = None) -> int:
        """Operator force-exit handler — delegates to the central
        ``NautilusUIClient.close_position`` / ``close_all_positions`` API.

        Phase 15 M-CL3: installed on the in-process ``commands.exec.{sid}`` msgbus
        subscription (NOT the dead SDK-daemon callback path). ``command_id`` is
        threaded into every close so each order is tagged ``cmd:<id>`` and the
        CommandProjection completes the command from REAL position-flat events.
        Returns the number of close orders submitted (the lifecycle treats 0 →
        ``manual_action_required``; an exception → ``manual_action_required`` with
        the error). This handler NEVER writes a terminal lifecycle for a tagged
        submit.

        Direction is resolved from PG ``live_trades.pos_dir`` inside the
        SDK helper; the strategy's own ``_close_position`` is reserved for
        strategy-driven exits and is not consulted here. This eliminates
        the spot wrong-direction bug seen on Apr 27 2026 where the
        strategy-side close logic read NT cache (which mis-models spot
        LONG as SHORT because the entry order was a SELL) and submitted
        BUYs to "close" a real LONG, increasing the position by ~$110.

        Payload (from manager.py forceexit route):
          * ``tradeid``    — ``"all"`` or a specific NT PositionId
          * ``ordertype``  — ``"market"`` or ``"limit"`` (default market)
          * ``price``      — limit price (required when ordertype=limit)
          * ``symbol``     — optional symbol filter when tradeid="all"
        """
        # C1 guard (2026-06-16, forensics force_exit_bridge_silent_noop_drift;
        # updated Phase 15 M-CL3 2026-06-18): the shared command-lifecycle
        # subscriber invokes this handler on the NT loop. If the NUI client failed
        # to initialize (null client), we cannot resolve pos_dir from PG
        # live_trades — refuse LOUDLY so the lifecycle records
        # manual_action_required and the operator sees an actionable error, rather
        # than guessing direction (unsafe on spot) or silently no-op'ing. Restart
        # restores force-exit.
        if self._nui_client is None or isinstance(self._nui_client, _NullNUIClient):
            raise RuntimeError(
                "force_exit unavailable: NUI client not initialized "
                "(restart the strategy to restore force-exit)"
            )
        # tradeid resolution MUST match the lifecycle's resolve_force_exit_targets
        # (which persists target_position_ids): tradeid, then the legacy
        # trade_row_id, then the 'all' sentinel. Without the trade_row_id
        # fallback a {'trade_row_id': N} payload (the documented legacy form)
        # would resolve a SINGLE target in the projection but default to "all"
        # here → close_all_positions flattens the ENTIRE book (over-flatten;
        # §6c "specific trade id missing → no broad all-position close").
        raw_tid = str(payload.get("tradeid", payload.get("trade_row_id", "all"))).strip()
        order_type = str(payload.get("ordertype") or payload.get("order_type") or "market")
        try:
            limit_price: float | None = (
                float(payload["price"]) if payload.get("price") is not None
                else float(payload["limit_price"]) if payload.get("limit_price") is not None
                else None
            )
        except (TypeError, ValueError):
            limit_price = None

        # 3G-D: resolve the exact target position id(s) BEFORE submit (read-only,
        # PG-based; handles single AND 'all'). On SPOT the position is NOT in NT's
        # position cache, so the cancel scope MUST come from PG (this resolver),
        # not cache.position — else the spot hard-floor stop is re-orphaned
        # (R1 C2). The order→position index used by the cancel is still set at
        # submit for spot, so the stop is matched + cancelled.
        _fe_target_position_ids = resolve_force_exit_target_position_ids(
            self, payload, self._nui_client
        )

        if raw_tid.lower() == "all":
            try:
                n = self._nui_client.close_all_positions(
                    order_type=order_type,
                    symbol=payload.get("symbol"),
                    command_id=command_id,
                )
            except Exception as exc:
                self._nui_log("ERROR", f"[CMD] force_exit ALL failed: {exc}")
                raise
            self._nui_log("INFO", f"[CMD] force_exit ALL submitted={n}")
            # A6 (audit 3h) + 3G-D: after a close-all, cancel the protective
            # working orders (hard-floor stop + any reduce-only TP/SL) for every
            # closed position by matching the NT cache order→position index —
            # restart-safe + scoped to exactly the positions being closed
            # (symbol-filtered close-all does not over-cancel). Submit-then-cancel
            # (A5): only after closes are in-flight.
            if n > 0:
                cancel_protective_orders_for_positions(self, _fe_target_position_ids)
            return int(n)

        try:
            ok = self._nui_client.close_position(
                raw_tid,
                order_type=order_type,
                limit_price=limit_price,
                # A2 (audit 3h): reduce_only so a force_exit close can NEVER flip the
                # position. If the target flattened autonomously (SL/exit/liq) while
                # this close was in-flight and the position path already completed
                # the command, a reduce_only fill on a flat futures position is
                # venue-rejected rather than opening a phantom opposite-side position.
                # On spot reduce_only is silently dropped (balance-protected anyway).
                reduce_only=True,
                command_id=command_id,
            )
        except Exception as exc:
            self._nui_log("ERROR", f"[CMD] force_exit {raw_tid} failed: {exc}")
            raise

        if not ok:
            raise RuntimeError(
                f"force_exit could not submit close for tradeid={raw_tid} "
                "(no matching open live_trades row)"
            )
        # 3G-D: cancel the closed position's protective working orders (hard-floor
        # stop + any reduce-only TP/SL) only AFTER the close is in-flight (A5),
        # scoped to the exact target position id(s).
        cancel_protective_orders_for_positions(self, _fe_target_position_ids)
        self._nui_log("INFO", f"[CMD] force_exit submitted=1 tradeid={raw_tid}")
        return 1

    def _nui_heartbeat(self) -> None:
        """Send heartbeat + equity + poll log to NautilusUI via SDK poll()."""
        if self._nui_client:
            try:
                self._publish_nui_leg_overlays()
                self._harden_pg_open_row_completeness()
                n_open = self._get_open_count()
                # RR-W1-003: use fresh equity (already refreshed by caller)
                self._nui_client.poll(
                    equity=self._equity,
                    open_positions=n_open,
                    extra=f"max={self._cfg.max_open_trades}  btc_bull={self._btc_ema200_bull}  bars={self._bars_processed}",
                )
            except Exception as e:
                log.warning(f"[NUI] heartbeat failed: {e}")

    def _nui_log(self, level: str, msg: str) -> None:
        """Log to both Python logger and NautilusUI."""
        getattr(log, level.lower(), log.info)(msg)
        if self._nui_client:
            try:
                self._nui_client.log(level, msg)
            except Exception:
                pass
