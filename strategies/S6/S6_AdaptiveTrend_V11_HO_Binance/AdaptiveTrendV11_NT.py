# ruff: noqa: PLR0913
# G10 — PLR0913 waived module-wide: `simulate_strategy_month`, the short /
# stable-vol quality-filter helpers, and `_submit_entry` take the full trade /
# calibration parameter vector (direction, windows, thresholds, cooldowns,
# regime bands, stop, weight). Each argument is a first-class concept from
# the V11 hyperopt spec; collapsing them into a dataclass would add an
# indirection layer without any structural benefit.
from __future__ import annotations

"""
AdaptiveTrendV11_NT — Self-contained NautilusTrader Strategy for AdaptiveTrend V11 HO.

This is a SINGLE-FILE strategy: all signal logic (V9a calibration, V11 regime
classifier, AJ carry gate, ATR trailing stops) is inlined below. No external
import from AdaptiveTrendV11_HO.py is needed.

Architecture:
  - Signal logic: AdaptiveTrendV11HO class (inlined below, ~700 lines)
    including carry gate, regime classifier, V9a calibration, ATR trailing stops.
  - Execution: NautilusTrader submit_order() with MarketOrder (USDT-M Futures)
  - Data: 6h bar subscriptions via Binance adapter + SQLite historical warmup
  - State: replicates StrategyRuntime._process_bar() gates 0-6 exactly
  - Dashboard: NautilusUI SDK integration (heartbeat, trade reporting)

Key differences from ccxt StrategyRuntime:
  - Bars arrive via on_bar() callback instead of polling loop
  - Orders via self.submit_order() instead of ccxt create_market_order()
  - Month boundary detected per-bar instead of per-poll-cycle
  - Historical warmup at on_start() from SQLite (same DB as ccxt runner)
"""

# ═══════════════════════════════════════════════════════════════════════════
# SECTION A — Health
# ═══════════════════════════════════════════════════════════════════════════
import time as _time
from pathlib import Path as _Path

HEALTH_FILE  = _Path("/tmp/at_v11_ho_nt_health")
MAX_AGE_SECS = 25200   # 7h — 6h bars + 1h buffer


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
from nautilus_trader.config import StrategyConfig


class AdaptiveTrendV11_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """
    Configuration for AdaptiveTrend V11 HO on NautilusTrader.

    All fields map to at_v11_ho_nt_config.yaml. Signal-logic parameters
    (carry gate, regime, universe) are passed through to AdaptiveTrendV11HO
    via _SignalConfig.
    """

    # ── Universe ─────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()
    venue:    str = "binance"
    timeframe: str = "6h"

    # ── DB paths ─────────────────────────────────────────────────────────
    db_path:        str = ""
    mcap_db_path:   str = ""
    trades_db_path: str = ""

    # ── Execution ────────────────────────────────────────────────────────
    initial_equity: float = 1500.0
    dry_run:        bool  = True

    # ── Carry gate (AJ hyperopt — immutable) ─────────────────────────────
    carry_lo: float = 0.4
    carry_hi: float = 0.8
    carry_up: float = 1.3
    carry_dn: float = 0.7

    # ── Position limits ──────────────────────────────────────────────────
    max_long_trades:  int = 10
    max_short_trades: int = 5

    # ── Risk state persistence (P02 / G4) ────────────────────────────────
    # When True, _peak_equity and _halted are persisted to Redis so that
    # container restarts do not reset the drawdown baseline. Default False
    # so the feature is additive and flag-rollback is possible per-strategy.
    risk_state_persistence_enabled: bool = False

    # ── SLBT Gate Stack (canonical schema — see strategies/GATE_REGISTRY.md) ──
    # Schema is fleet-uniform; presence ≠ wired. S6 uses its own custom
    # 4-state regime + carry gate (above) instead of the SLBT mixin stack —
    # ALL toggles below are no-ops in S6 today. Fields kept here so NUI sees
    # the same toggle menu as the SLGateMixin strategies, and so a future
    # retrofit to SLGateMixin (B4-03) can flip them on without a schema
    # change. daily_kill_threshold is also unwired in S6 — S6 has its own
    # circuit breaker at -25% equity drawdown.
    g1_enabled:          bool = False
    g2_enabled:          bool = False
    g9_enabled:          bool = False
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
    daily_kill_threshold: float = 0.08

    # ── NautilusUI ───────────────────────────────────────────────────────
    nui_db_path:      str = ""
    nui_strategy_id:  str = "at_v11_ho_binance_nt"
    nui_display_name: str = "AdaptiveTrend V11 HO (NT)"
    nui_version:      str = "1.0.0"
    nui_mode:         str = "dry"
    # AUD-035 fleet remediation 2026-05-22: run.py:666-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_heartbeat_interval_m: int = 3
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True

    # ── UPL-1 push-driven mark-price streaming ───────────────────────────
    # When True, subscribe to Binance USDT-M @markPrice@1s streams and
    # maintain a per-instrument mark cache used for live uPnL and for
    # mark-to-market equity (get_strategy_equity). Rollback = flag off.
    mark_price_enabled: bool = True

    # ── B2 dynamic regime-based leverage ─────────────────────────────────
    # Binance-side leverage applied per symbol via set_symbol_leverage().
    # Mapping follows the 4-state regime classifier (A=stable-bull,
    # B=mixed, C=choppy, D=bear+chaotic). Margin type is ISOLATED so a
    # per-symbol liquidation cannot cascade into the cross wallet.
    leverage_enabled:       bool = True
    leverage_state_a:       int  = 3
    leverage_state_b:       int  = 3
    leverage_state_c:       int  = 2
    leverage_state_d:       int  = 1
    leverage_margin_type:   str  = "ISOLATED"

    # ── Margin buffer (pre-sizing budget reducer) ────────────────────────
    # Fraction of live equity reserved as margin headroom before slot
    # sizing. trading_pool = live_equity * (1 - margin_buffer_pct).
    # 0.30 keeps 30% free so three concurrent liquidations cannot empty
    # the isolated-margin pool.
    margin_buffer_pct: float = 0.30

    # ── PG dual-write nt_position_id threading ───────────────────────────
    # When True, strategy-minted HEDGING PositionId strings are written
    # into live_trades.nt_position_id. Enables reliable reconcile matching
    # even when the same (symbol, side) is held by multiple opens.
    pg_nt_position_id_enabled: bool = True

    # ── AL-P1-ORD-001: Hard floor stop (exchange-level catastrophic protection) ──
    # Fraction of entry price for the hard floor stop. 0.20 = 20% from entry.
    # Set to 0.0 to disable. The stop lives on the exchange and survives
    # process crashes.
    # AT-V11-HO uses ATR as the canonical exit. The exchange hard-floor stop is
    # disabled by default because it can block normal ATR exits via the open-exit
    # gate; re-enable only after validating the safety order path separately.
    hard_floor_pct: float = 0.0

    # Short-quality filter requires 18 months of loaded history. Keep the
    # calibration loader above that floor so the short leg can form.
    calibration_lookback_days: int = 730

    # Entry-side exposure guard. "off" preserves original behavior, "symbol"
    # prevents simultaneous long/short exposure on the same symbol, and
    # "global" prevents any mixed long/short exposure across the strategy.
    opposite_side_lock_mode: str = "off"

    # Entry-side short regime guard. "off" preserves original behavior.
    # "bear_only" blocks new shorts in BTC bull regimes A/B while preserving
    # the existing C/D sizing rules for bear regimes.
    short_regime_filter_mode: str = "off"


# ═══════════════════════════════════════════════════════════════════════════
# SECTION C — Strategy
# ═══════════════════════════════════════════════════════════════════════════
import json
import logging
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone  # noqa: E402
from decimal import Decimal

import numpy as np
import pandas as pd

from strategies.shared.btc_regime import (
    ATR_WINDOW,
    REGIME_ATR_BARS,
    REGIME_D_SHORT_MULT,
    REGIME_SMA_BARS,
    REGIME_VOL_THRESHOLD,
    _REGIME_MIN_BARS,
    compute_atr,
    compute_regime_state as _compute_regime_state,
)

from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.common.events import TimeEvent
from nautilus_trader.model.data import Bar, BarSpecification, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import (
    BarAggregation,
    OrderSide,
    OrderStatus,
    PositionSide,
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

from strategies.shared.futures_risk import (
    FuturesRiskError,
    configure as _fr_configure,
    get_strategy_equity,
    prove_fenced_symbol_config,
    set_symbol_leverage,
)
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
    is_strategy_owned_position as _is_strategy_owned_position,
)
from strategies.shared.strategy_capital import (
    FixedCapitalAuthorizationDenied,
    authorize_fixed_capital_route,
    configured_capital_reservation_mode,
    configured_fixed_capital_owner_instance_id,
    prepare_fixed_capital_entry,
    read_fixed_capital_authority,
    record_shadow_entry_intent,
)

# Per-strategy prefix tokens for log-truth admission. Narrowing the fleet-wide
# default prevents cross-strategy phantom adoption (e.g. AT-V11 admitting an
# S1 or S11 cache position that happens to carry a generic prefix).
_STRATEGY_PREFIX_TOKENS = frozenset({"ATV11-", "ADAPTIVE", "-EXTERNAL"})

# B-006 (M5 first deletion): S6 no longer inherits the 4 shared mixins. The two
# that carried behavior in S6 (OrderLifecycle = pure logging+super-chain;
# PositionMetadata = stateful overlay) are now held by COMPOSITION via the
# faithful 1:1 services below. SLGateMixin + DailyPnLKillMixin were dormant in
# S6 (zero call sites; all gates default-false; S6 uses its own 4-state regime +
# -25% breaker) and are dropped entirely — their config fields stay on the
# dataclass above for NUI schema parity. The four mixin modules remain in
# strategies/shared/ as deprecated shims for the rest of the fleet migration
# (canonical plan 04_PHASE_B.md:256).
from strategies.shared.services import (
    OrderEventLogForwarder,
    OrderLogService,
    PositionMetadataForwarder,
    PositionMetadataService,
)
from strategies.shared.order_sizing import (
    fixed_capital_quantity_to_step,
    quantize_qty_to_step,
)
from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.risk_state import (
    load_halted,
    load_peak,
    save_halted,
    save_peak,
)
from strategies.shared.symbol_normalization import (
    to_futures_ticker,
    from_futures_ticker,
)
from strategies.shared.trade_logging import record_open

log = logging.getLogger(__name__)


def _read_pg_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("strategy") (AUD-025).

    Bind-mounted at /app/sdk via ./nui/sdk:/app/sdk:ro per strategies.d/*.yml.
    Returns "" on ImportError (host test harness) or miss — call-sites treat
    empty as PG-unavailable and skip silently.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("strategy") or ""


def _read_binance_credentials() -> tuple[str, str, str]:
    """
    Resolve Binance USD-M futures REST credentials + base URL.

    Resolution order (same Docker-first pattern as _read_pg_dsn):
      1. Docker secrets /run/secrets/binance_api_key|secret
         (or legacy /run/secrets/binance_demo_api_key|secret)
      2. Env vars BINANCE_API_KEY_FILE / BINANCE_API_SECRET_FILE -> read file
      3. Env vars BINANCE_API_KEY / BINANCE_API_SECRET
    Base URL from env BINANCE_FAPI_BASE_URL (materialized by run.py via
    shared/environment_loader.apply_env_defaults) or mainnet default.
    Returns ("", "", "") if either credential is missing; caller must
    handle the empty case and skip leverage configuration.
    """
    import os as _os
    from pathlib import Path as _Path2

    def _try_secret(name: str) -> str:
        secret = _Path2(f"/run/secrets/{name}")
        if secret.exists():
            try:
                v = secret.read_text().strip()
                if v:
                    return v
            except (OSError, PermissionError):
                pass
        return ""

    def _try_env_file(env_name: str) -> str:
        path = _os.environ.get(env_name, "")
        if path:
            try:
                v = _Path2(path).read_text().strip()
                if v:
                    return v
            except OSError:
                pass
        return ""

    api_key = (
        _try_secret("binance_api_key")
        or _try_secret("binance_demo_api_key")
        or _try_env_file("BINANCE_API_KEY_FILE")
        or _os.environ.get("BINANCE_API_KEY", "")
    )
    api_secret = (
        _try_secret("binance_api_secret")
        or _try_secret("binance_demo_api_secret")
        or _try_env_file("BINANCE_API_SECRET_FILE")
        or _os.environ.get("BINANCE_API_SECRET", "")
    )
    base_url = _os.environ.get(
        "BINANCE_FAPI_BASE_URL", "https://fapi.binance.com",
    )
    if not api_key or not api_secret:
        return "", "", ""
    return api_key, api_secret, base_url


def _normalize_plan_symbols(entries: list[tuple]) -> list[tuple]:
    """Normalize plan tuples to logical symbols while preserving tuple payload."""
    return [(from_futures_ticker(entry[0]), *entry[1:]) for entry in entries]


# ═══════════════════════════════════════════════════════════════════════════
# SECTION C.0 — Shared dataclasses + AbstractStrategy (from base framework)
# ═══════════════════════════════════════════════════════════════════════════

from abc import ABC, abstractmethod


@dataclass
class OpenPosition:
    """Tracks one live open position."""
    symbol:      str
    direction:   str          # "long" | "short"
    theta:       float        # momentum threshold used for entry
    alpha:       float        # ATR multiplier for stop computation
    L:           int          # momentum lookback period
    is_sharpe:   float        # IS-Sharpe at calibration time
    weight:      float        # capital weight (regime-adjusted at entry)
    month_key:   str          # "YYYY-MM" — calibration month
    entry_time:  pd.Timestamp
    entry_price: float
    stop_level:  float        # trailing stop — moves up (long) or down (short)
    entry_qty:   float = 0.0  # actual filled quantity; used for exact live exits
    equity_at_entry: float = 0.0
    bar_buffer:  list[dict] = field(default_factory=list)
    bars_held:   int = 0      # bars elapsed since entry
    nt_position_id: str = ""  # HEDGING-mode NT PositionId; empty until live fill


@dataclass
class _S6EntryMetadata:
    """RR-W1-001: Strategy-specific metadata for open positions.

    NT Position provides: instrument_id, avg_px_open, quantity, side, ts_opened.
    This dataclass stores only what NT doesn't track natively. Fields mirror
    OpenPosition for duck-type compat with signal delegate (compute_new_stop,
    should_exit).
    """
    symbol:         str = ""
    direction:      str = "long"     # "long" | "short"
    theta:          float = 0.0
    alpha:          float = 0.0
    L:              int = 0
    is_sharpe:      float = 0.0
    weight:         float = 0.0
    month_key:      str = ""
    entry_price:    float = 0.0      # duplicate of NT avg_px_open for delegate compat
    entry_time:     pd.Timestamp = field(default_factory=lambda: pd.Timestamp("NaT"))
    stop_level:     float = 0.0
    entry_qty:      float = 0.0
    equity_at_entry: float = 0.0
    bar_buffer:     list[dict] = field(default_factory=list)
    bars_held:      int = 0


@dataclass
class MonthPlan:
    """Output of setup_month_plan()."""
    long_plan:    list[tuple]   # [(sym, theta, alpha, L, is_sharpe), ...]
    short_plan:   list[tuple]   # [(sym, theta, alpha, L, is_sharpe), ...]
    w_long:       float         # base weight per long position
    w_short:      float         # base weight per short position
    regime_state: str           # "A" | "B" | "C" | "D"
    long_mult:    float         # regime position-size multiplier applied to w_long
    short_mult:   float         # regime position-size multiplier applied to w_short


@dataclass
class EntrySignal:
    """Output of check_entry_signal() when an entry fires."""
    sym:         str
    direction:   str           # "long" | "short"
    entry_price: float
    stop_price:  float
    weight:      float
    theta:       float
    alpha:       float
    L:           int
    is_sharpe:   float
    entry_tag:   str = "mom"


@dataclass
class CalibrationResult:
    """Return type of calibrate() (Phase 2 interface)."""
    universe_long:  list = field(default_factory=list)
    universe_short: list = field(default_factory=list)
    carry_scores:   dict = field(default_factory=dict)
    regime_state:   str  = "A"
    metadata:       dict = field(default_factory=dict)


@dataclass(frozen=True)
class EntrySignalV2:
    """Phase 2 bulk signal output of compute_signals()."""
    symbol:      str
    direction:   str
    raw_score:   float
    confidence:  float
    carry_gate:  float
    regime_mult: float
    metadata:    dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExitSignal:
    """Phase 2 bulk exit output of compute_exits()."""
    symbol:     str
    reason:     str
    exit_price: float
    new_stop:   float = 0.0
    metadata:   dict = field(default_factory=dict)


class AbstractStrategy(ABC):
    """Pure signal logic interface. No DB, no SDK, no exchange."""

    STRATEGY_INTERFACE_VERSION: int = 1

    @abstractmethod
    def setup_month_plan(
        self, bar_data: dict, mcap_df: "pd.DataFrame | None",
        month_start: pd.Timestamp,
    ) -> MonthPlan:
        ...

    @abstractmethod
    def check_entry_signal(
        self, sym: str, bars: "deque", plan_entry: tuple,
    ) -> "EntrySignal | None":
        ...

    @abstractmethod
    def compute_new_stop(
        self, sym: str, pos: OpenPosition, bar: dict,
    ) -> float:
        ...

    @abstractmethod
    def should_exit(
        self, sym: str, pos: OpenPosition, bar: dict,
    ) -> tuple[bool, str]:
        ...

    def confirm_entry(self, sym: str, signal: EntrySignal) -> bool:
        return True

    def confirm_exit(self, sym: str, pos: OpenPosition, reason: str) -> bool:
        return True

    def on_month_plan_ready(self, plan: MonthPlan) -> None:
        pass

    def on_position_opened(self, sym: str, pos: OpenPosition) -> None:
        pass

    def on_position_closed(
        self, sym: str, pos: OpenPosition, exit_price: float, reason: str,
    ) -> None:
        pass

    def on_startup_complete(self) -> None:
        pass

    def get_metadata(self) -> dict:
        return {}

    def get_metadata_schema(self) -> dict:
        return {}

    def get_carry_mult(self, sym: str) -> float:
        return 1.0


# ═══════════════════════════════════════════════════════════════════════════
# SECTION C.1 — Signal Logic (inlined from AdaptiveTrendV11_HO.py)
# ═══════════════════════════════════════════════════════════════════════════
#
# This section contains the FULL production signal pipeline:
#   - Engine functions (ATR, momentum, simulate_strategy_month, calibrate_asset)
#   - Universe builder (V9a — liquidity/quality filters)
#   - V11 regime classifier (4-state BTC-based)
#   - Monthly calibration (calibrate_month)
#   - Entry/exit/stop functions (_check_entry, _should_exit, _compute_new_stop)
#   - AdaptiveTrendV11 strategy class
#   - AdaptiveTrendV11HO subclass (AJ carry gate)
#   - Funding rate helpers (_load_funding_rates, _compute_carry_mult)
#
# Dataclasses (OpenPosition, MonthPlan, EntrySignal, etc.) and AbstractStrategy
# are defined in Section A-B of the HO file but are ALREADY present in this
# file's own Section A-C above — they are NOT duplicated here.
#
# RuntimeConfig is also already defined above.
# ═══════════════════════════════════════════════════════════════════════════

import itertools
import re
import warnings
from collections import defaultdict

warnings.filterwarnings("ignore", category=FutureWarning, module="pandas")

# ── Shared dataclasses (re-export aliases for self._signal references) ────
# OpenPosition, MonthPlan, EntrySignal are defined above in this file.
# These are the canonical versions used by both NT execution and signal logic.

# ── RuntimeConfig stub ────────────────────────────────────────────────────
# The NT file uses AdaptiveTrendV11_NTConfig for its own config.
# AdaptiveTrendV11HO.__init__ expects a RuntimeConfig-like object with .db_path.
# We create a minimal dataclass for this purpose.
from dataclasses import dataclass as _dc

@_dc
class _SignalConfig:
    """Minimal config object for AdaptiveTrendV11HO init."""
    db_path: str = ""


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 1 — Production Engine (Algorithm 1, paper 2602.11708v1)
# ═══════════════════════════════════════════════════════════════════════════

# ─── Core constants ───────────────────────────────────────────────────────

FEE_RATE   = 0.0004    # 4 bps taker fee each side (paper Section 4.2)

# Grid search space — paper calibrates per-asset, per-month on prior month
THETA_GRID  = [0.01, 0.02, 0.04, 0.06, 0.08]   # momentum threshold
ALPHA_GRID  = [1.5, 2.0, 2.5, 3.0, 3.5]         # ATR multiplier (paper optimal: 2.5)
L_MOM_GRID  = [5, 10, 20, 40]                    # lookback window in 6h bars

POSITION_BAR_BUFFER_MAXLEN = ATR_WINDOW + 5

# Portfolio construction (paper Section 3.3)
K_LONGS     = 15    # top-K_L by market cap -> long candidates (paper K_L=15)
K_SHORTS    = 15    # bottom-K_S by market cap -> short candidates (paper Section 3.3)
GAMMA_L     = 1.3   # min Sharpe for long inclusion  [paper Eq. 4]
GAMMA_S     = 1.7   # min Sharpe for short inclusion [paper Eq. 4]
LAMBDA      = 0.70  # 70% to longs, 30% to shorts (paper Section 3.4)

# ─── Circulating Supply Table (for dynamic market cap approximation) ──────
CIRCULATING_SUPPLY = {
    # Mega/large-cap
    "ETH":   120_000_000,    "XRP":  53_000_000_000,   "SOL":   430_000_000,
    "ADA":  35_000_000_000,  "AVAX":  380_000_000,     "DOGE": 142_000_000_000,
    "DOT":   1_400_000_000,  "TRX":  89_000_000_000,   "LINK":  570_000_000,
    "TON":   5_100_000_000,  "LTC":    73_000_000,     "ATOM":  390_000_000,
    "XLM":  28_000_000_000,  "ETC":   145_000_000,     "XMR":    18_300_000,
    "BCH":   19_700_000,     "NEAR":  1_050_000_000,   "HBAR": 35_000_000_000,
    "VET":  86_000_000_000,  "FIL":    530_000_000,    "AAVE":     15_000_000,
    "GRT":  10_000_000_000,  "UNI":    760_000_000,
    # Growth-cap (2021-2024 expansion phase)
    "APT":     400_000_000,  "ARB":  2_700_000_000,    "LDO":    890_000_000,
    "OP":    1_000_000_000,  "INJ":     95_000_000,    "IMX":  1_200_000_000,
    "SUI":   2_400_000_000,  "STX":  1_440_000_000,    "ICP":    480_000_000,
    "TIA":     660_000_000,  "RUNE":   340_000_000,    "QNT":     14_600_000,
    "SNX":     300_000_000,  "ALGO":  7_500_000_000,   "WLD":  1_500_000_000,
    "SEI":   6_000_000_000,  "FET":  1_150_000_000,    "ORDI":    21_000_000,
    "CRV":     900_000_000,  "SUSHI":  250_000_000,    "COMP":    10_000_000,
    "WIF":     998_000_000,  "ENA":  1_500_000_000,    "JUP":  1_350_000_000,
    # Mid-cap (often in long pool depending on price)
    "AXS":     270_000_000,  "SAND":  2_150_000_000,   "MANA":  1_900_000_000,
    "GALA":  7_000_000_000,  "DYDX":   200_000_000,    "ENS":    100_000_000,
    "BLUR":  1_700_000_000,  "CHZ":   1_800_000_000,   "FLOW":  1_000_000_000,
    "APE":   1_000_000_000,  "LRC":   1_350_000_000,   "CELO":    600_000_000,
    "ENJ":   1_000_000_000,  "MASK":    100_000_000,   "1INCH": 1_500_000_000,
    "BAND":     74_000_000,  "BAT":   1_490_000_000,   "KNC":     215_000_000,
    "MEME": 69_000_000_000,  "ALICE":   200_000_000,   "LPT":      30_000_000,
    "MAGIC":   220_000_000,  "JTO":    120_000_000,    "GMX":      10_000_000,
    "KSM":      12_000_000,  "TRB":      2_800_000,    "WOO":   2_000_000_000,
    "RSR":  100_000_000_000, "ASTR":  7_000_000_000,   "KAVA":    800_000_000,
    # Small/micro-cap (natural short candidates)
    "ZEC":      16_500_000,  "DASH":    11_000_000,    "NEO":     70_000_000,
    "XTZ":     950_000_000,  "ONE":  13_400_000_000,   "CHR":     688_000_000,
    "ONT":   1_000_000_000,  "ZRX":    847_000_000,    "ICX":     880_000_000,
    "ZIL":  20_000_000_000,  "IOTA":  2_780_000_000,   "ROSE": 10_000_000_000,
    "SKL":   4_140_000_000,  "CKB":  40_000_000_000,   "SPELL": 120_000_000_000,
    "UMA":      76_000_000,  "ZEN":      13_500_000,   "API3":    100_000_000,
    "HFT":     500_000_000,  "CYBER":    25_000_000,   "JOE":     500_000_000,
    "CFX":   3_500_000_000,  "ACH":   8_000_000_000,   "ARKM":    150_000_000,
    "ONDO":  1_400_000_000,  "YFI":         36_000,    "POL":   9_000_000_000,
    "RENDER":  380_000_000,  "LUNC": 6_800_000_000_000,"GMT":   6_000_000_000,
    "LOOKS":   600_000_000,  "JASMY": 50_000_000_000,  "CTSI":    1_000_000_000,
    "C98":   1_000_000_000,  "DUSK":    500_000_000,   "OMG":     140_000_000,
    "RLC":      86_000_000,  "SFP":     500_000_000,   "TRU":   4_000_000_000,
}


def compute_approx_market_cap(data: dict, syms: list, cal_start, cal_end) -> dict:
    """Approximate monthly market cap = median_close_price x circulating_supply."""
    mcaps = {}
    for sym in syms:
        supply = CIRCULATING_SUPPLY.get(sym)
        if supply is None:
            mcaps[sym] = 0.0
            continue
        df_win = data[sym].loc[cal_start:cal_end]
        if len(df_win) < 5:
            mcaps[sym] = 0.0
            continue
        median_price = df_win["close"].median()
        mcaps[sym] = median_price * supply
    return mcaps


def compute_momentum(close: pd.Series, L: int) -> pd.Series:
    """MOM_t = (P_t - P_{t-L}) / P_{t-L}  [Eq. 2]"""
    return close.pct_change(L)


def simulate_strategy_month(
    df_warmup: pd.DataFrame,
    m_start: pd.Timestamp,
    m_end: pd.Timestamp,
    theta: float,
    alpha: float,
    L: int,
    is_short: bool = False,
    max_entries: int = 999,
    entry_after: pd.Timestamp | None = None,
    cooldown_bars: int = 0,
    coin_regime_bars: int = 0,
    coin_regime_thresh: float = 0.0,
    min_hold_bars: int = 0,
) -> pd.DataFrame:
    """
    Exact implementation of Algorithm 1 (paper Section 3.2) for one month.
    """
    close      = df_warmup["close"].values
    atr        = compute_atr(df_warmup).values
    mom        = compute_momentum(df_warmup["close"], L).values
    idx        = df_warmup.index

    n = len(close)
    in_trade       = False
    entry_price    = 0.0
    stop_level     = 0.0
    entry_bar      = 0
    entry_time     = None
    n_entries      = 0
    cooldown_until = -1

    trades = []

    for i in range(max(L, ATR_WINDOW), n):
        p  = close[i]
        a  = atr[i] if not np.isnan(atr[i]) else 0.0
        m  = mom[i]
        t  = idx[i]

        if np.isnan(p) or np.isnan(m) or a <= 0:
            continue

        in_trade_window = (m_start <= t <= m_end)

        if not in_trade:
            if not in_trade_window:
                continue
            if n_entries >= max_entries:
                continue
            if i < cooldown_until:
                continue
            if entry_after is not None and t <= entry_after:
                continue
            if coin_regime_bars > 0 and i >= coin_regime_bars:
                trailing_ret = (close[i] / close[i - coin_regime_bars]) - 1
                if not is_short and trailing_ret < coin_regime_thresh:
                    continue
                if is_short and trailing_ret > -coin_regime_thresh:
                    continue

            if (not is_short and m > theta) or (is_short and m < -theta):
                in_trade    = True
                entry_price = p
                entry_bar   = i
                entry_time  = t
                if not is_short:
                    stop_level = p - alpha * a
                else:
                    stop_level = p + alpha * a
                n_entries += 1
        else:
            if not is_short:
                stop_level = max(stop_level, p - alpha * a)
                triggered  = (p < stop_level)
            else:
                stop_level = min(stop_level, p + alpha * a)
                triggered  = (p > stop_level)

            if triggered and min_hold_bars > 0 and (i - entry_bar) < min_hold_bars:
                triggered = False

            if triggered:
                if not is_short:
                    pnl_pct = (p - entry_price) / entry_price - 2 * FEE_RATE
                else:
                    pnl_pct = (entry_price - p) / entry_price - 2 * FEE_RATE
                trades.append({
                    "entry_time":  entry_time,
                    "exit_time":   t,
                    "entry_price": entry_price,
                    "exit_price":  p,
                    "pnl_pct":     pnl_pct,
                    "bars_held":   i - entry_bar,
                    "exit_reason": "atr_stop",
                    "is_short":    is_short,
                })
                in_trade       = False
                cooldown_until = i + cooldown_bars

    return pd.DataFrame(trades)


def calibrate_asset(
    df_cal: pd.DataFrame,
    cal_start: pd.Timestamp,
    cal_end: pd.Timestamp,
    is_short: bool = False,
) -> tuple[float, float, int, float]:
    """Grid search (theta, alpha, L) over calibration month."""
    if len(df_cal) < 20:
        return 0.02, 2.5, 10, -999.0

    best_sharpe = -999.0
    best_params = (0.02, 2.5, 10)

    for theta, alpha, L in itertools.product(THETA_GRID, ALPHA_GRID, L_MOM_GRID):
        trades = simulate_strategy_month(df_cal, cal_start, cal_end, theta, alpha, L, is_short,
                                         max_entries=999)
        if len(trades) < 3:
            continue

        r  = trades["pnl_pct"].values
        mu = r.mean()
        sd = r.std()
        if sd < 1e-9:
            continue
        n_trades = len(r)
        sharpe = mu / sd * np.sqrt(n_trades * 12)

        if sharpe > best_sharpe:
            best_sharpe = sharpe
            best_params = (theta, alpha, L)

    return (*best_params, best_sharpe)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 2 — Universe Builder (V9a -- Min Liquidity 5M USDT/6h)
# ═══════════════════════════════════════════════════════════════════════════

_MCAP_EXPLICIT_ALIASES: dict[str, str] = {
    "SHIB1000":   "SHIB",
    "LUNA2":      "LUNA",
}
_NUMERIC_PREFIX_RE = re.compile(r"^(\d{3,})([A-Z][A-Z0-9]+)$")


def normalise_mcap_symbol(sym: str) -> str:
    """Return the MCap DB ticker for a catalog symbol."""
    if sym in _MCAP_EXPLICIT_ALIASES:
        return _MCAP_EXPLICIT_ALIASES[sym]
    m = _NUMERIC_PREFIX_RE.match(sym)
    if m:
        return m.group(2)
    return sym


# ── V9a constants (DO NOT CHANGE without full backtest) ──────────────────
MIN_AGE_MONTHS   = 6
MIN_VOL_USDT_6H  = 5_000_000
VOL_STABILITY    = 0.70
VOL_ACTIVE_FRAC  = 0.20
ALPHA_FLOOR      = 2.5
STRUCTURAL_LONGS = {"ETH", "SOL", "BNB", "XRP", "ADA", "AVAX"}
WARMUP_DAYS      = 60

MAX_LONG_TRADES  = 10
MAX_SHORT_TRADES = 5

MIN_SHORT_AGE_MONTHS  = 18
MAX_SHORT_PRIOR_PUMP  = 0.30
MAX_SHORT_VOL_SPIKE   = 10.0
MAX_SHORT_MONTHLY_VOL = 0.50
MEME_PREFIXES         = ("1000", "1000000")  # operates on BINANCE BASE symbols (e.g. "1000PEPE") — short-quality filter only
# Not equivalent to S1's logical-symbol BLACKLIST; do not merge.


def passes_liquidity_filter(df, cal_start, cal_end, m_start):
    if df.index.min() > m_start - pd.DateOffset(months=MIN_AGE_MONTHS):
        return False, "too_new"
    cal_df = df.loc[cal_start:cal_end]
    if len(cal_df) < 5:
        return False, "insufficient_cal_bars"
    if (cal_df["close"] * cal_df["volume"]).median() < MIN_VOL_USDT_6H:
        return False, "illiquid"
    med_raw = cal_df["volume"].median()
    if med_raw > 0 and (cal_df["volume"] > med_raw * VOL_ACTIVE_FRAC).mean() < VOL_STABILITY:
        return False, "unstable_vol"
    return True, "ok"


def passes_short_quality_filter(df, cal_start, cal_end, m_start, sym, cal_warmup):
    if sym.startswith(MEME_PREFIXES):
        return False, "meme_prefix"
    if df.index.min() > m_start - pd.DateOffset(months=MIN_SHORT_AGE_MONTHS):
        return False, "short_too_new"
    cal_df = df.loc[cal_start:cal_end]
    if len(cal_df) < 5:
        return True, "ok"
    prior_ret = float(cal_df["close"].iloc[-1] / cal_df["close"].iloc[0] - 1)
    if prior_ret > MAX_SHORT_PRIOR_PUMP:
        return False, f"pump:{prior_ret:+.0%}"
    med_vol = cal_df["volume"].median()
    if med_vol > 0:
        spike = cal_df["volume"].max() / med_vol
        if spike > MAX_SHORT_VOL_SPIKE:
            return False, f"vol_spike:{spike:.1f}x"
    wide_df = df.loc[cal_warmup:cal_end]
    if len(wide_df) >= 30:
        bar_rets = wide_df["close"].pct_change().dropna()
        monthly_vol_est = bar_rets.std() * np.sqrt(4 * 30)
        if monthly_vol_est > MAX_SHORT_MONTHLY_VOL:
            return False, f"high_vol:{monthly_vol_est:.2f}"
    return True, "ok"


def build_universe(data, cal_start, cal_end, m_start, mcap_df,
                   apply_short_quality: bool = False, cal_warmup=None):
    flog = {}
    active = [s for s in data if len(data[s].loc[cal_start:cal_end]) >= 5]
    qualified = []
    for sym in active:
        ok, reason = passes_liquidity_filter(data[sym], cal_start, cal_end, m_start)
        if ok:
            qualified.append(sym)
        else:
            flog[sym] = reason

    if mcap_df is not None:
        snap = (mcap_df[mcap_df["date"] <= cal_end.strftime("%Y-%m-%d")]
                .groupby("symbol")["market_cap_usd"].last())
        rank_score = {s: snap.get(normalise_mcap_symbol(s), snap.get(s, 0.0))
                      for s in qualified}
    else:
        approx = compute_approx_market_cap(data, qualified, cal_start, cal_end)
        rank_score = {s: approx.get(s, 0.0) for s in qualified}

    all_ranked  = sorted(qualified, key=lambda s: rank_score.get(s, 0.0), reverse=True)
    long_cands  = all_ranked[:K_LONGS]
    short_elig  = [s for s in all_ranked if s not in STRUCTURAL_LONGS]
    short_pool  = short_elig[-K_SHORTS*3:] if len(short_elig) >= K_SHORTS*3 else short_elig

    if apply_short_quality:
        short_filtered, sqlog = [], {}
        for sym in short_pool:
            ok, reason = passes_short_quality_filter(
                data[sym], cal_start, cal_end, m_start, sym, cal_warmup)
            if ok:
                short_filtered.append(sym)
            else:
                sqlog[sym] = reason
        short_cands = short_filtered[-K_SHORTS:] if len(short_filtered) >= K_SHORTS else short_filtered
        flog.update({f"sq_{k}": v for k, v in sqlog.items()})
    else:
        short_cands = short_elig[-K_SHORTS:] if len(short_elig) >= K_SHORTS else short_elig

    return long_cands, short_cands, flog


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 3 — V11 RegimeGuard Signal Logic
# ═══════════════════════════════════════════════════════════════════════════

def _short_regime_filter_blocks(mode: str, regime_state: str) -> bool:
    """Return True when a configured short-only regime filter blocks entry."""
    mode_norm = str(mode or "off").strip().lower().replace("-", "_")
    if mode_norm in {"off", "none", "false", "0"}:
        return False
    state = str(regime_state or "").strip().upper()
    if mode_norm in {"bear_only", "btc_bear_only", "g1_bear_only"}:
        return state in {"A", "B"}
    return False


def compute_regime_state(btc_df: pd.DataFrame) -> tuple[str, float, float]:
    """
    4-state BTC regime classifier (V11, regime_dhybrid).
    Returns: (state_label, long_multiplier, short_multiplier).
    """
    return _compute_regime_state(btc_df, logger=log)


def calibrate_month(
    data:    dict[str, pd.DataFrame],
    m_start: pd.Timestamp,
    mcap_df: "pd.DataFrame | None",
) -> tuple[list[tuple], list[tuple], float, float]:
    """Calibrate the long/short universe for month m_start using V9a logic."""
    cal_end    = m_start - pd.Timedelta(hours=24)
    cal_start  = cal_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    cal_warmup = cal_start - pd.Timedelta(days=WARMUP_DAYS)

    log.info("=" * 62)
    log.info(f"[CAL] Calibrating month: {m_start.strftime('%Y-%m')}")
    log.info(
        f"[CAL] Window: {cal_start.strftime('%Y-%m-%d')} -> {cal_end.strftime('%Y-%m-%d')}  "
        f"(warmup from {cal_warmup.strftime('%Y-%m-%d')})"
    )
    log.info(f"[CAL] Input: {len(data)} symbols in DB")

    log.info("[CAL] Step 1: Building universe ...")
    long_cands, short_cands, flog = build_universe(
        data, cal_start, cal_end, m_start, mcap_df,
        apply_short_quality=True,
        cal_warmup=cal_warmup,
    )
    log.info(
        f"[CAL] Universe: {len(long_cands)} long candidates, "
        f"{len(short_cands)} short candidates, {len(flog)} filtered out"
    )
    if long_cands:
        log.info(f"[CAL] Long candidates:  {' '.join(long_cands)}")
    if short_cands:
        log.info(f"[CAL] Short candidates: {' '.join(short_cands)}")
    for sym, reason in list(flog.items())[:10]:
        log.debug(f"[CAL] Filtered: {sym:<10} reason={reason}")

    # Calibrate longs
    log.info(f"[CAL] Step 2a: Calibrating {len(long_cands)} long candidates ...")
    long_scored: list[tuple] = []
    long_rejected = 0
    for sym in long_cands:
        df_cal = data[sym].loc[cal_warmup:cal_end] if sym in data else pd.DataFrame()
        if len(df_cal) < 20:
            long_rejected += 1
            continue
        theta, alpha, L, sharpe = calibrate_asset(df_cal, cal_start, cal_end, is_short=False)
        alpha_used = max(alpha, ALPHA_FLOOR)
        if sharpe >= GAMMA_L:
            long_scored.append((sym, theta, alpha_used, L, sharpe))
            log.debug(
                f"[CAL] LONG  {sym}: PASS  IS-Sharpe={sharpe:.3f} >= {GAMMA_L}  "
                f"theta={theta:.2f} alpha={alpha_used:.1f} L={L}"
            )
        else:
            long_rejected += 1
            log.debug(f"[CAL] LONG  {sym}: REJECT  IS-Sharpe={sharpe:.3f} < {GAMMA_L}")

    log.info(
        f"[CAL] Long calibration: {len(long_scored)} passed, {long_rejected} rejected"
    )

    # Calibrate shorts
    log.info(f"[CAL] Step 2b: Calibrating {len(short_cands)} short candidates ...")
    short_scored: list[tuple] = []
    short_rejected = 0
    for sym in short_cands:
        df_cal = data[sym].loc[cal_warmup:cal_end] if sym in data else pd.DataFrame()
        if len(df_cal) < 20:
            short_rejected += 1
            continue
        theta, alpha, L, sharpe = calibrate_asset(df_cal, cal_start, cal_end, is_short=True)
        alpha_used = max(alpha, ALPHA_FLOOR)
        if sharpe >= GAMMA_S:
            short_scored.append((sym, theta, alpha_used, L, sharpe))
            log.debug(
                f"[CAL] SHORT {sym}: PASS  IS-Sharpe={sharpe:.3f} >= {GAMMA_S}  "
                f"theta={theta:.2f} alpha={alpha_used:.1f} L={L}"
            )
        else:
            short_rejected += 1
            log.debug(f"[CAL] SHORT {sym}: REJECT  IS-Sharpe={sharpe:.3f} < {GAMMA_S}")

    log.info(
        f"[CAL] Short calibration: {len(short_scored)} passed, {short_rejected} rejected"
    )

    # Trim and sort
    long_scored.sort(key=lambda x: x[4], reverse=True)
    short_scored.sort(key=lambda x: x[4], reverse=True)
    long_scored  = long_scored[:MAX_LONG_TRADES]
    short_scored = short_scored[:MAX_SHORT_TRADES]

    # Capital weights
    n_L = len(long_scored)
    n_S = len(short_scored)
    w_long  = LAMBDA / max(n_L, 1)
    w_short = (1.0 - LAMBDA) / max(n_S, 1) if n_S > 0 else 0.0

    log.info("-" * 62)
    log.info(
        f"[CAL] FINAL PLAN: {n_L} longs (base_w={w_long:.3f})  "
        f"| {n_S} shorts (base_w={w_short:.3f})"
    )
    for rank, (sym, theta, alpha, L, sh) in enumerate(long_scored, 1):
        log.info(
            f"[CAL]   LONG  #{rank:2d} {sym:<10} theta={theta:.2f} alpha={alpha:.1f} "
            f"L={L:2d}  IS-Sharpe={sh:.3f}"
        )
    for rank, (sym, theta, alpha, L, sh) in enumerate(short_scored, 1):
        log.info(
            f"[CAL]   SHORT #{rank:2d} {sym:<10} theta={theta:.2f} alpha={alpha:.1f} "
            f"L={L:2d}  IS-Sharpe={sh:.3f}"
        )
    log.info("-" * 62)

    return long_scored, short_scored, w_long, w_short


def _compute_new_stop(
    pos: OpenPosition,
    bar: dict,
) -> float:
    """Wilder ATR trailing stop computation."""
    if len(pos.bar_buffer) < ATR_WINDOW + 1:
        log.debug(
            f"[STOP] {pos.symbol}: warming up ATR ({len(pos.bar_buffer)}/{ATR_WINDOW+1}) "
            f"-- holding at {pos.stop_level:.5g}"
        )
        return pos.stop_level

    df_win = pd.DataFrame(pos.bar_buffer)
    df_win.index = pd.to_datetime([b["ts"] for b in pos.bar_buffer], utc=True)
    atr_s  = compute_atr(df_win)
    atr    = float(atr_s.iloc[-1])

    if np.isnan(atr) or atr <= 0:
        log.debug(f"[STOP] {pos.symbol}: ATR NaN/zero -- no stop update")
        return pos.stop_level

    price    = float(bar["close"])
    is_short = pos.direction == "short"

    if not is_short:
        new_floor = price - pos.alpha * atr
        new_stop  = max(pos.stop_level, new_floor)
        log.debug(
            f"[STOP] LONG  {pos.symbol}: close={price:.5g}  ATR={atr:.4f}  "
            f"new_floor={new_floor:.5g}  stop={new_stop:.5g} "
            f"({'raised' if new_stop > pos.stop_level else 'unchanged'})"
        )
        return new_stop
    else:
        new_ceil = price + pos.alpha * atr
        new_stop = min(pos.stop_level, new_ceil)
        log.debug(
            f"[STOP] SHORT {pos.symbol}: close={price:.5g}  ATR={atr:.4f}  "
            f"new_ceil={new_ceil:.5g}  stop={new_stop:.5g} "
            f"({'lowered' if new_stop < pos.stop_level else 'unchanged'})"
        )
        return new_stop


def _should_exit(pos: OpenPosition, bar: dict) -> tuple[bool, str]:
    """Check if the ATR stop has been hit."""
    price    = float(bar["close"])
    is_short = pos.direction == "short"

    if not is_short:
        if price < pos.stop_level:
            log.info(
                f"[STOP] LONG  {pos.symbol}: STOP HIT -- "
                f"close={price:.5g} < stop={pos.stop_level:.5g}"
            )
            return True, "atr_stop"
    else:
        if price > pos.stop_level:
            log.info(
                f"[STOP] SHORT {pos.symbol}: STOP HIT -- "
                f"close={price:.5g} > stop={pos.stop_level:.5g}"
            )
            return True, "atr_stop"

    return False, ""


def _check_entry(
    buf:      "deque | list",
    theta:    float,
    L:        int,
    alpha:    float,
    is_short: bool,
) -> "tuple[bool, float, float]":
    """Check if the momentum entry signal fires on the latest bar."""
    buf_list = list(buf)
    min_bars = max(L, ATR_WINDOW) + 5
    if len(buf_list) < min_bars:
        log.debug(f"[ENTRY] Insufficient bars: {len(buf_list)} < {min_bars}")
        return False, 0.0, 0.0

    df_win = pd.DataFrame(buf_list)
    df_win.index = pd.to_datetime([b["ts"] for b in buf_list], utc=True)

    mom_s = compute_momentum(df_win["close"], L)
    mom   = float(mom_s.iloc[-1])
    if np.isnan(mom):
        return False, 0.0, 0.0

    atr_s = compute_atr(df_win)
    atr   = float(atr_s.iloc[-1])
    if np.isnan(atr) or atr <= 0:
        return False, 0.0, 0.0

    price     = float(df_win["close"].iloc[-1])
    direction = "SHORT" if is_short else "LONG"
    log.debug(
        f"[ENTRY] {direction} signal: mom={mom:+.4f}  "
        f"threshold={'<-' if is_short else '>'}{theta:.4f}?  "
        f"price={price:.5g}  ATR={atr:.4f}  L={L}"
    )

    if (not is_short and mom > theta) or (is_short and mom < -theta):
        stop = price - alpha * atr if not is_short else price + alpha * atr
        log.debug(
            f"[ENTRY] {direction} SIGNAL FIRES: entry={price:.5g}  stop={stop:.5g}"
        )
        return True, price, stop

    return False, 0.0, 0.0


# ═══════════════════════════════════════════════════════════════════════════
# AdaptiveTrendV11 — AbstractStrategy subclass (signal logic, no infra)
# ═══════════════════════════════════════════════════════════════════════════

class AdaptiveTrendV11(AbstractStrategy):
    """
    AdaptiveTrend V11 RegimeGuard -- pure signal logic.
    Implements AbstractStrategy interface.
    """

    STRATEGY_INTERFACE_VERSION: int = 2

    def __init__(self, config):
        self._regime_state:  str   = "A"
        self._regime_l_mult: float = 1.0
        self._regime_s_mult: float = 1.0
        self._current_month: str   = ""
        self._btc_vs_sma200: float = 0.0
        self._atr_rank:      float = 0.0
        self._v2_plan: "MonthPlan | None" = None

    def setup_month_plan(
        self,
        bar_data:    dict,
        mcap_df:     "pd.DataFrame | None",
        month_start: pd.Timestamp,
    ) -> MonthPlan:
        self._current_month = month_start.strftime("%Y-%m")

        long_plan, short_plan, w_long, w_short = calibrate_month(
            bar_data, month_start, mcap_df
        )

        btc_state, l_mult, s_mult = "A", 1.0, 1.0
        if "BTC" in bar_data:
            btc_df = bar_data["BTC"].tail(500)
            btc_state, l_mult, s_mult = compute_regime_state(btc_df)

            if len(btc_df) >= _REGIME_MIN_BARS:
                closes   = btc_df["close"]
                sma200   = float(closes.rolling(REGIME_SMA_BARS).mean().iloc[-1])
                close    = float(closes.iloc[-1])
                self._btc_vs_sma200 = (close - sma200) / sma200
                atr_s    = compute_atr(btc_df[["high", "low", "close"]], ATR_WINDOW)
                atr_tail = atr_s.dropna().tail(REGIME_ATR_BARS)
                if len(atr_tail) >= 20:
                    cur_atr = float(atr_tail.iloc[-1])
                    self._atr_rank = float((atr_tail < cur_atr).mean())
        else:
            log.warning("[REGIME] BTC not in bar_data -- regime defaults to State A")

        self._regime_state  = btc_state
        self._regime_l_mult = l_mult
        self._regime_s_mult = s_mult

        return MonthPlan(
            long_plan    = long_plan,
            short_plan   = short_plan,
            w_long       = w_long,
            w_short      = w_short,
            regime_state = btc_state,
            long_mult    = l_mult,
            short_mult   = s_mult,
        )

    def check_entry_signal(
        self,
        sym:        str,
        bars:       "deque",
        plan_entry: tuple,
    ) -> "EntrySignal | None":
        _, theta, alpha, L, is_sharpe = plan_entry[:5]
        is_short = bool(plan_entry[5]) if len(plan_entry) >= 6 else False

        fired, entry_price, initial_stop = _check_entry(
            bars, theta, L, alpha, is_short
        )
        if not fired:
            return None

        return EntrySignal(
            sym         = sym,
            direction   = "short" if is_short else "long",
            entry_price = entry_price,
            stop_price  = initial_stop,
            weight      = 0.0,
            theta       = theta,
            alpha       = alpha,
            L           = L,
            is_sharpe   = is_sharpe,
            entry_tag   = "mom",
        )

    def compute_new_stop(
        self,
        sym: str,
        pos: OpenPosition,
        bar: dict,
    ) -> float:
        return _compute_new_stop(pos, bar)

    def should_exit(
        self,
        sym: str,
        pos: OpenPosition,
        bar: dict,
    ) -> tuple[bool, str]:
        return _should_exit(pos, bar)

    def get_metadata(self) -> dict:
        return {
            "regime_state":   self._regime_state,
            "long_mult":      self._regime_l_mult,
            "short_mult":     self._regime_s_mult,
            "btc_vs_sma200":  self._btc_vs_sma200,
            "atr_rank":       self._atr_rank,
            "current_month":  self._current_month,
        }

    def get_metadata_schema(self) -> dict:
        return {
            "regime_state": {
                "label":  "Regime",
                "type":   "enum",
                "values": ["A", "B", "C", "D"],
                "colors": {
                    "A": "#00b894",
                    "B": "#fdcb6e",
                    "C": "#e17055",
                    "D": "#d63031",
                },
            },
            "long_mult": {
                "label":  "Long Mult",
                "type":   "number",
                "format": "0.0x",
            },
            "short_mult": {
                "label":  "Short Mult",
                "type":   "number",
                "format": "0.0x",
            },
            "btc_vs_sma200": {
                "label":  "BTC vs SMA-200",
                "type":   "number",
                "format": "+0.00%",
            },
            "atr_rank": {
                "label":  "ATR Rank (42d)",
                "type":   "number",
                "format": "0.0%",
            },
            "current_month": {
                "label": "Current Month",
                "type":  "string",
            },
        }

    # ── Phase 2 pure-contract interface (v2) ─────────────────────────────
    def calibrate(self, market_data) -> "CalibrationResult":
        bar_data: dict = {}
        for sym, buf in market_data.ohlcv.items():
            if buf is None:
                continue
            if isinstance(buf, pd.DataFrame):
                if not buf.empty:
                    bar_data[sym] = buf
            else:
                if buf:
                    df = pd.DataFrame(list(buf))
                    if "ts" in df.columns:
                        df = df.set_index("ts")
                    bar_data[sym] = df

        mcap_df = None
        if market_data.market_caps:
            date_str = market_data.bar_ts.strftime("%Y-%m-%d")
            mcap_rows = [
                {"date": date_str, "symbol": sym, "market_cap_usd": float(cap)}
                for sym, cap in market_data.market_caps.items()
                if cap and cap > 0
            ]
            if mcap_rows:
                mcap_df = pd.DataFrame(mcap_rows)

        month_start = market_data.bar_ts.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0, nanosecond=0
        )

        plan = self.setup_month_plan(bar_data, mcap_df, month_start)
        self._v2_plan = plan

        return CalibrationResult(
            universe_long  = plan.long_plan,
            universe_short = plan.short_plan,
            carry_scores   = {},
            regime_state   = plan.regime_state,
            metadata       = {
                "w_long":     plan.w_long,
                "w_short":    plan.w_short,
                "long_mult":  plan.long_mult,
                "short_mult": plan.short_mult,
            },
        )

    def compute_signals(self, market_data, state) -> list:
        if state.circuit_breaker_on:
            return []

        plan = self._v2_plan
        if plan is None:
            log.warning("[V2] compute_signals called before calibrate -- returning []")
            return []

        signals: list[EntrySignalV2] = []
        open_syms = set(state.open_positions)

        for long_entry in plan.long_plan:
            sym, theta, alpha, L, is_sharpe = long_entry[:5]
            if sym in open_syms:
                continue
            buf = market_data.ohlcv.get(sym)
            if not buf:
                continue
            fired, entry_price, initial_stop = _check_entry(
                buf, theta, L, alpha, is_short=False
            )
            if not fired:
                continue
            signals.append(EntrySignalV2(
                symbol      = sym,
                direction   = "long",
                raw_score   = float(is_sharpe),
                confidence  = min(float(is_sharpe) / 4.0, 1.0),
                carry_gate  = self.get_carry_mult(sym),
                regime_mult = plan.long_mult,
                metadata    = {
                    "theta":       theta,
                    "alpha":       alpha,
                    "L":           L,
                    "is_sharpe":   is_sharpe,
                    "entry_price": entry_price,
                    "stop_price":  initial_stop,
                    "base_weight": plan.w_long,
                    "entry_tag":   "mom",
                },
            ))

        for short_entry in plan.short_plan:
            sym, theta, alpha, L, is_sharpe = short_entry[:5]
            if sym in open_syms:
                continue
            buf = market_data.ohlcv.get(sym)
            if not buf:
                continue
            fired, entry_price, initial_stop = _check_entry(
                buf, theta, L, alpha, is_short=True
            )
            if not fired:
                continue
            signals.append(EntrySignalV2(
                symbol      = sym,
                direction   = "short",
                raw_score   = float(is_sharpe),
                confidence  = min(float(is_sharpe) / 4.0, 1.0),
                carry_gate  = self.get_carry_mult(sym),
                regime_mult = plan.short_mult,
                metadata    = {
                    "theta":       theta,
                    "alpha":       alpha,
                    "L":           L,
                    "is_sharpe":   is_sharpe,
                    "entry_price": entry_price,
                    "stop_price":  initial_stop,
                    "base_weight": plan.w_short,
                    "entry_tag":   "mom",
                },
            ))

        return signals

    def compute_exits(self, market_data, state) -> list:
        from dataclasses import replace as _replace
        exits: list[ExitSignal] = []
        for sym, pos in state.open_positions.items():
            buf = market_data.ohlcv.get(sym)
            if not buf:
                continue
            bar = buf[-1]
            new_stop = _compute_new_stop(pos, bar)
            pos_updated = _replace(pos, stop_level=new_stop)
            stop_hit, reason = _should_exit(pos_updated, bar)

            if stop_hit:
                exits.append(ExitSignal(
                    symbol     = sym,
                    reason     = reason,
                    exit_price = float(bar["close"]),
                    new_stop   = 0.0,
                ))
            else:
                exits.append(ExitSignal(
                    symbol     = sym,
                    reason     = "",
                    exit_price = float(bar["close"]),
                    new_stop   = new_stop,
                ))

        return exits

    def size_position(self, signal, available_capital: float) -> float:
        base_weight = signal.metadata.get("base_weight", 0.10)
        return float(base_weight) * available_capital


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 4 — HO Carry Gate (AJ params -- CWM funding rate size modifier)
# ═══════════════════════════════════════════════════════════════════════════

CARRY_ROLL = 168    # rolling window (168 x 8h = 56 days)
CARRY_LAG  = 8      # building check lag (8 x 8h = 64h ~ 2.67 days)
CARRY_LO   = 0.40   # lower threshold
CARRY_HI   = 0.80   # upper threshold
CARRY_UP   = 1.30   # size multiplier when moderate + building
CARRY_DN   = 0.70   # size multiplier when crowded


def _load_funding_rates(db_path: str, max_rows_per_sym: int = 250) -> dict[str, pd.DataFrame]:
    """Load funding rates from PostgreSQL -> funding_rates table."""
    import sys as _sys
    _sys.path.insert(0, "/app/sdk")
    try:
        from pg_marketdata import load_funding_rates as _pg_load_fr
    except ImportError:
        log.warning("[CARRY] pg_marketdata not available -- carry gate disabled (1.0x everywhere)")
        return {}

    dsn = _read_pg_dsn()
    if not dsn:
        log.warning("[CARRY] No PG DSN configured -- carry gate disabled (1.0x everywhere)")
        return {}

    try:
        rows = _pg_load_fr(dsn, max_rows_per_sym)
    except Exception as exc:
        log.warning(f"[CARRY] PG funding_rates load failed: {exc} -- carry gate disabled")
        return {}

    if not rows:
        log.warning("[CARRY] funding_rates table is empty -- carry gate disabled")
        return {}

    sym_rows: dict[str, list] = defaultdict(list)
    for sym, ts_ns, rate in rows:
        sym_rows[sym].append((ts_ns, rate))

    result: dict[str, pd.DataFrame] = {}
    for sym, pairs in sym_rows.items():
        df = pd.DataFrame(pairs, columns=["ts_ns", "rate"]).set_index("ts_ns").sort_index()
        result[sym] = df

    log.info(f"[CARRY] Loaded funding rates: {len(result)} symbols, {len(rows):,} rows loaded")
    return result


def _compute_carry_mult(sym: str, m_start: pd.Timestamp,
                        funding_data: dict[str, pd.DataFrame]) -> float:
    """CWM carry gate multiplier for one symbol at month start (AJ params)."""
    df = funding_data.get(sym)
    if df is None:
        df = funding_data.get(to_futures_ticker(sym))
    if df is None or len(df) < CARRY_ROLL + CARRY_LAG + 1:
        return 1.0

    m_start_ns = int(m_start.value)
    df_cut = df[df.index <= m_start_ns]
    if len(df_cut) < CARRY_ROLL + CARRY_LAG + 1:
        return 1.0

    # PIPE-01: reject stale funding data (older than 7 days at month start)
    _SEVEN_DAYS_NS = 7 * 24 * 3600 * 1_000_000_000
    _data_age_ns   = m_start_ns - int(df_cut.index[-1])
    if _data_age_ns > _SEVEN_DAYS_NS:
        _days_stale = _data_age_ns / (24 * 3600 * 1_000_000_000)
        log.warning(
            f"[CARRY] {sym} funding data is {_days_stale:.1f} days stale "
            f"(last row: {pd.Timestamp(df_cut.index[-1])}). "
            "Returning neutral mult 1.0 -- run fetch_funding_rates.py to refresh."
        )
        return 1.0

    rates        = df_cut["rate"]
    current_rate = float(rates.iloc[-1])
    lag_rate     = float(rates.iloc[-1 - CARRY_LAG])
    pct          = float((rates.tail(CARRY_ROLL) < current_rate).mean())
    building     = current_rate > lag_rate

    if CARRY_LO < pct < CARRY_HI and building:
        return CARRY_UP
    elif pct >= CARRY_HI:
        return CARRY_DN
    else:
        return 1.0


# ── AdaptiveTrendV11HO -- V11 + AJ carry gate ────────────────────────────

class AdaptiveTrendV11HO(AdaptiveTrendV11):
    """
    AdaptiveTrend V11 HO -- V11 regime_dhybrid + AJ carry gate.
    Inherits AdaptiveTrendV11 entirely. Adds funding rate carry gate.
    """

    def __init__(self, config):
        super().__init__(config)
        self._db_path:            str                       = config.db_path if hasattr(config, 'db_path') else ""
        self._funding_data:       dict[str, pd.DataFrame]   = _load_funding_rates(self._db_path) if self._db_path else {}
        self._carry_mults:        dict[str, float]           = {}
        self._carry_mult_avg:     float                      = 1.0

    def setup_month_plan(
        self,
        bar_data:    dict,
        mcap_df:     "pd.DataFrame | None",
        month_start: pd.Timestamp,
    ) -> MonthPlan:
        # Reload funding rates at month boundary (V3-P2-RELY05)
        if self._db_path:
            self._funding_data = _load_funding_rates(self._db_path)
            if self._funding_data:
                _sample    = next(iter(self._funding_data.values()))
                _latest_ns = int(_sample.index[-1])
                log.info(
                    "[CARRY] Funding rates reloaded at month boundary -- "
                    f"latest row: {pd.Timestamp(_latest_ns)} ({len(self._funding_data)} symbols)"
                )

        plan = super().setup_month_plan(bar_data, mcap_df, month_start)
        plan = MonthPlan(
            long_plan=_normalize_plan_symbols(plan.long_plan),
            short_plan=_normalize_plan_symbols(plan.short_plan),
            w_long=plan.w_long,
            w_short=plan.w_short,
            regime_state=plan.regime_state,
            long_mult=plan.long_mult,
            short_mult=plan.short_mult,
        )

        all_syms = [t[0] for t in plan.long_plan + plan.short_plan]
        self._carry_mults = {}
        boosted: list[str]   = []
        penalised: list[str] = []

        for sym in all_syms:
            m = _compute_carry_mult(sym, month_start, self._funding_data)
            self._carry_mults[sym] = m
            if m > 1.0:
                boosted.append(f"{sym}({m:.2f}x)")
            elif m < 1.0:
                penalised.append(f"{sym}({m:.2f}x)")

        all_m = list(self._carry_mults.values())
        self._carry_mult_avg = sum(all_m) / len(all_m) if all_m else 1.0

        log.info(
            f"[CARRY] {month_start.strftime('%Y-%m')} carry mults:  "
            f"boosted={boosted if boosted else 'none'}  "
            f"penalised={penalised if penalised else 'none'}  "
            f"avg={self._carry_mult_avg:.3f}"
        )

        return plan

    def get_carry_mult(self, sym: str) -> float:
        return self._carry_mults.get(sym, 1.0)

    def get_metadata(self) -> dict:
        meta = super().get_metadata()
        meta["carry_mult_avg"] = self._carry_mult_avg
        return meta

    def get_metadata_schema(self) -> dict:
        schema = super().get_metadata_schema()
        schema["carry_mult_avg"] = {
            "label":  "Carry Mult (avg)",
            "type":   "number",
            "format": "0.00x",
        }
        return schema

    def calibrate(self, market_data) -> "CalibrationResult":
        if self._db_path:
            self._funding_data = _load_funding_rates(self._db_path)
            if self._funding_data:
                _sample    = next(iter(self._funding_data.values()))
                _latest_ns = int(_sample.index[-1])
                log.info(
                    "[CARRY] Funding rates reloaded (v2 calibrate) -- "
                    f"latest row: {pd.Timestamp(_latest_ns)} ({len(self._funding_data)} symbols)"
                )

        result = super().calibrate(market_data)

        plan = self._v2_plan
        if plan is None:
            return result

        month_start = market_data.bar_ts.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0, nanosecond=0
        )
        all_syms = [t[0] for t in plan.long_plan + plan.short_plan]
        self._carry_mults = {}
        boosted: list[str]    = []
        penalised: list[str]  = []

        carry_scores: dict[str, float] = {}
        for sym in all_syms:
            m = _compute_carry_mult(sym, month_start, self._funding_data)
            self._carry_mults[sym] = m
            carry_scores[sym] = m
            if m > 1.0:
                boosted.append(f"{sym}({m:.2f}x)")
            elif m < 1.0:
                penalised.append(f"{sym}({m:.2f}x)")

        all_m = list(self._carry_mults.values())
        self._carry_mult_avg = sum(all_m) / len(all_m) if all_m else 1.0

        log.info(
            f"[CARRY] {month_start.strftime('%Y-%m')} carry mults (v2):  "
            f"boosted={boosted if boosted else 'none'}  "
            f"penalised={penalised if penalised else 'none'}  "
            f"avg={self._carry_mult_avg:.3f}"
        )

        result.carry_scores.update(carry_scores)
        return result


# ═══════════════════════════════════════════════════════════════════════════
# END of inlined signal logic
# ═══════════════════════════════════════════════════════════════════════════


# ── NautilusUI SDK (optional) ────────────────────────────────────────────
def _try_import_sdk():
    for search in [_Path(__file__).parent.parent.parent, _Path("/app")]:
        sdk_dir = search / "sdk"
        if (sdk_dir / "client.py").exists():
            if str(search) not in sys.path:
                sys.path.insert(0, str(search))
            try:
                import sdk.client as mod
                return mod
            except Exception:
                continue
    return None



# ═══════════════════════════════════════════════════════════════════════════
# SECTION D — NautilusTrader Strategy
# ═══════════════════════════════════════════════════════════════════════════

class AdaptiveTrendV11_NTStrategy(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    Strategy,
):
    """
    NautilusTrader execution layer wrapping the full AdaptiveTrendV11HO signal pipeline.

    B-006 (M5 first deletion): this class no longer inherits OrderLifecycleMixin /
    PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin. Order-event logging is
    held by ``self._order_log`` (OrderLogService) and position metadata by
    ``self._pos_meta`` (PositionMetadataService); the strategy keeps thin
    delegating shims (``register_pending_entry`` / ``attach_metadata`` /
    ``detach_metadata`` / ``get_metadata`` / ``iter_open_positions`` /
    ``open_position_count`` / ``open_metadata_count`` / ``pop_pending_entry_context``
    …) so the fleet-wide shared modules (fill_handlers.py / entry_finalize.py)
    that call those names on ``self`` keep working unchanged. Behavior is
    byte-identical to the pre-migration 4-mixin class (proven by the LD-22
    parity gate against ``_adaptive_trend_v11_v1_frozen.py``).

    RR-W1-001: NT-native position tracking via the metadata service.
    Live mode: service metadata keyed by NT PositionId, cache is canonical.
    Dry-run: legacy _open_positions dict (no change in behavior).

    This replicates StrategyRuntime._process_bar() gates 0-6 exactly:
      Gate 0: Circuit breaker (max drawdown halt)
      Gate 1: Trade window (bar within month boundaries)
      Gate 2: Max entries per symbol per month (1)
      Gate 3: entry_after carryover (post-exit cooldown)
      Gate 4: Symbol in calibrated plan
      Gate 5: Regime multiplier > 0
      Gate 6: Momentum signal (delegated to AdaptiveTrendV11HO.check_entry_signal)
      + Carry gate applied to weight (via AdaptiveTrendV11HO.get_carry_mult)

    All signal logic delegated to AdaptiveTrendV11HO. This class ONLY handles:
      - NautilusTrader bar subscriptions
      - Order submission via submit_order()
      - Position tracking and PnL
      - NautilusUI dashboard integration
    """

    # B-006 (M5) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), tests/test_mixin_mro_canonical.py, and NS
    # strategies/shared/tests/test_mixin_mro.py: a composed-service strategy is
    # asserted to hold these services and to NOT inherit the deprecated 4-mixin
    # chain, in place of matching the canonical 4-mixin MRO tail. Future B.2/B.3
    # migrations set this same attribute (the template).
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
    )

    # ── BP-003: the 24-member position-metadata delegating surface is now
    # provided by PositionMetadataForwarder (inherited above), forwarding to
    # self._pos_meta. See strategies/shared/services/forwarders.py.

    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    # ── RR-W1-001: Symbol-based position helpers ────────────────────────
    def _has_open_position(self, sym: str) -> bool:
        if self._cfg.dry_run:
            return sym in self._open_positions
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return False
        return not self.portfolio.is_flat(iid)

    def _get_open_count(self) -> int:
        if self._cfg.dry_run:
            return len(self._open_positions)
        return self.open_position_count()

    def _get_sym_metadata(self, sym: str) -> _S6EntryMetadata | None:
        """Get metadata for a symbol. Dry-run: constructs from OpenPosition (COPY).
        Live: returns actual mixin reference (mutable)."""
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return None
            return _S6EntryMetadata(
                direction=pos.direction, theta=pos.theta, alpha=pos.alpha,
                L=pos.L, is_sharpe=pos.is_sharpe, weight=pos.weight,
                month_key=pos.month_key, entry_price=pos.entry_price,
                entry_time=pos.entry_time, stop_level=pos.stop_level,
                entry_qty=pos.entry_qty, equity_at_entry=pos.equity_at_entry,
                bar_buffer=pos.bar_buffer, bars_held=pos.bars_held,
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
        """Get NT Position + metadata. Live mode only."""
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return None, None
        positions = self.cache.positions_open(
            strategy_id=self.id, instrument_id=iid,
        )
        if not positions:
            return None, None
        pos = positions[0]
        meta = self.get_metadata(pos.id.value)
        return pos, meta

    def _get_long_short_counts(self) -> tuple[int, int]:
        """Count filled and pending entries against their side-specific caps."""
        if self._cfg.dry_run:
            n_long = sum(1 for p in self._open_positions.values() if p.direction == "long")
            n_short = sum(1 for p in self._open_positions.values() if p.direction == "short")
            return n_long, n_short
        n_long = n_short = 0
        for _pos, meta in self.iter_open_positions():
            if meta is not None:
                if meta.direction == "long":
                    n_long += 1
                elif meta.direction == "short":
                    n_short += 1
        for meta in getattr(self, "_pending_entry_ctx", {}).values():
            if getattr(meta, "direction", "") == "long":
                n_long += 1
            elif getattr(meta, "direction", "") == "short":
                n_short += 1
        return n_long, n_short

    def _current_open_position_symbols(self) -> set[str]:
        """Return set of symbols with open positions."""
        if not self._cfg.dry_run:
            try:
                result: set[str] = set()
                for pos in self.cache.positions_open(strategy_id=self.id):
                    sym = AdaptiveTrendV11_NTStrategy._sym_from_position(self, pos)
                    if sym:
                        result.add(sym)
                return result
            except Exception:
                return set()
        return set(self._open_positions)

    def _opposite_side_lock_blocks(self, sym: str, direction: str) -> bool:
        """Return True when the configured mixed-side exposure guard blocks entry."""
        mode = str(getattr(self._cfg, "opposite_side_lock_mode", "off") or "off").lower()
        if mode in {"", "off", "none", "false"}:
            return False
        if mode == "symbol":
            if sym not in self._current_open_position_symbols():
                return False
            meta = self._get_sym_metadata(sym)
            existing_direction = str(getattr(meta, "direction", "") or "").lower()
            return existing_direction != direction
        if mode == "global":
            n_long, n_short = self._get_long_short_counts()
            return (direction == "long" and n_short > 0) or (direction == "short" and n_long > 0)
        log.warning(f"[ENTRY] Unknown opposite_side_lock_mode={mode!r}; preserving original behavior")
        return False

    def __init__(self, config: AdaptiveTrendV11_NTConfig) -> None:
        super().__init__(config)
        self._cfg = config   # self.config is read-only on NT Strategy base

        # ── Production signal delegate (FULL pipeline, inlined) ─────────
        sig_cfg = _SignalConfig(db_path=config.db_path)
        self._signal: AdaptiveTrendV11HO = AdaptiveTrendV11HO(sig_cfg)
        log.info(
            f"[NT] Signal delegate: AdaptiveTrendV11HO  "
            f"carry_gate=ACTIVE  funding_syms={len(self._signal._funding_data)}"
        )

        # ── State (mirrors StrategyRuntime) ─────────────────────────────
        self._bar_buffers: dict[str, deque] = {}   # sym -> deque of bar dicts
        # B-006: Live uses the composed PositionMetadataService (was the
        # PositionMetadataMixin; constructed here, where _init_metadata_mixin
        # used to run — H8). Dry-run still uses the _open_positions dict.
        # _S6EntryMetadata replaces the mixin's _metadata_class() hook (H4).
        self._pos_meta = PositionMetadataService(self, _S6EntryMetadata)
        self._open_positions: dict[str, OpenPosition] = {}  # dry-run only
        self._current_month: str = ""
        self._current_plan:  MonthPlan | None = None
        self._entered_this_month: set[str] = set()
        self._last_exit: dict[str, pd.Timestamp] = {}
        self._equity: float = config.initial_equity
        self._peak_equity: float = config.initial_equity
        self._halted: bool = False   # circuit breaker

        # ── Bar subscription tracking ───────────────────────────────────
        self._bar_types: dict[str, BarType] = {}
        self._instrument_ids: dict[str, InstrumentId] = {}

        # ── NautilusUI SDK ──────────────────────────────────────────────
        self._nui_client = None
        self._nui_sdk = None

        # ── Pending orders (for live mode fill tracking) ─────────────────
        self._pending_entries: dict[str, object] = {}   # client_order_id -> {"sym", "initial_stop", "nt_position_id"}
        self._pending_exits:  dict[str, str] = {}    # client_order_id -> sym

        # ── PostgreSQL dual-write (DBA C4 — fire-and-forget) ──────────
        self._pg = None

        # ── UPL-1: push-driven mark-price cache (Binance @markPrice@1s) ─
        # Populated by on_mark_price(); consumed by _compute_open_upnl()
        # for heartbeat uPnL and by futures_risk.get_strategy_equity()
        # for per-strategy mark-to-market sizing. Positions without a
        # fresh mark are OMITTED from uPnL aggregation, never guessed.
        self._latest_mark: dict[InstrumentId, Price] = {}

        # ── Per-strategy realised PnL tally (for get_strategy_equity) ──
        # Strategy-local running sum of realised fills. Does NOT include
        # initial_equity — the equity helper adds that separately. Kept
        # alongside the legacy self._equity tracker during canary.
        self._realized_pnl_tally: float = 0.0

        # ── F08 recovery guard ─────────────────────────────────────────
        # False until on_start finishes loading history + recovering open
        # positions from the NT cache. Sizing paths refuse to submit
        # entries while False so a restart can't race the recovery path
        # and open duplicate positions before state is known.
        self._recovery_complete: bool = False

        # ── HEDGING PositionId monotonic sequence ──────────────────────
        # Incremented per entry. Pairs with strategies.shared.position_id
        # to mint Binance-suffix-compliant PositionIds. Restarts reset to
        # 0; uniqueness is enforced by the symbol+side+sequence tuple.
        self._pid_sequence: int = 0

        # ── Process-singleton futures-risk client availability ─────────
        # True once _fr_configure() has run successfully in on_start.
        # Guards set_symbol_leverage calls so a missing-credentials boot
        # does not crash the strategy (degrades to "leverage unchanged").
        self._fr_ready: bool = False

    # ── on_start ───────────────────────────────────────────────────────────

    def on_start(self) -> None:
        """Subscribe to 6h bars for all universe symbols."""
        log.info(f"[NT] on_start — universe={len(self._cfg.universe)} symbols")
        heartbeat()
        # B-006: order-event structured logging is now held by composition.
        # Constructed here (on_start, after self.id is valid — H8), mirroring
        # where _init_order_lifecycle used to run. OrderLogService is the
        # faithful 1:1 extraction of OrderLifecycleMixin's _olm_log /
        # _olm_log_denial (same logger name → byte-identical log lines).
        self._order_log = OrderLogService(strategy_id=str(self.id))

        # Subscribe to 6h bars on Binance USDT-M Futures
        bar_spec = BarSpecification(6, BarAggregation.HOUR, PriceType.LAST)

        for sym in self._cfg.universe:
            # Map logical symbol to Binance futures ticker (e.g. PEPE → 1000PEPE)
            futures_base = to_futures_ticker(sym)
            iid = InstrumentId.from_str(f"{futures_base}USDT-PERP.BINANCE")
            bar_type = BarType(iid, bar_spec)
            self._bar_types[sym] = bar_type
            self._instrument_ids[sym] = iid
            # BTC needs larger buffer for SMA-200 regime (200 bars × 6h = 50 days)
            self._bar_buffers[sym] = deque(maxlen=720 if sym == "BTC" else 480)

            self.subscribe_bars(bar_type)
            log.info(f"[NT] Subscribed: {bar_type} (logical={sym})")

            # UPL-1: subscribe @markPrice@1s for push-driven uPnL
            if self._cfg.mark_price_enabled:
                try:
                    self.subscribe_mark_prices(iid)
                    log.info(f"[NT] Subscribed mark-price: {iid} (logical={sym})")
                except Exception as exc:
                    log.warning(f"[NT] mark_price subscribe failed for {sym}: {exc}")

        # Load historical data from SQLite to warm up bar buffers
        self._load_historical_data()

        # Init NautilusUI (before calibration so [MONTH]/[PLAN] logs are written)
        self._init_nui()

        # Init PostgreSQL dual-write (DBA C4)
        self._init_pg()

        # ── B2 dynamic leverage: configure FuturesRiskClient ─────────────
        # Credentials are read from Docker secrets (preferred) or env. If
        # missing, leverage configuration is SKIPPED — strategy keeps
        # running at the venue's default leverage. This lets dry-run and
        # backtest containers start without futures credentials.
        if self._cfg.leverage_enabled:
            api_key, api_secret, base_url = _read_binance_credentials()
            if api_key and api_secret:
                try:
                    _fr_configure(
                        api_key=api_key,
                        api_secret=api_secret,
                        base_url=base_url,
                    )
                    self._fr_ready = True
                    log.info(f"[NT] FuturesRiskClient configured base_url={base_url}")
                except Exception as exc:
                    log.warning(f"[NT] FuturesRiskClient configure failed: {exc}")
                    self._fr_ready = False
            else:
                log.warning(
                    "[NT] Binance credentials not found "
                    "(/run/secrets/binance_demo_api_{key,secret} or env); "
                    "leverage configuration skipped"
                )

        # Initial calibration — compute plan immediately from DB history so the
        # strategy can trade on the very first bar, not wait until next month.
        # Matches ccxt StrategyRuntime behaviour (calibrates on startup).
        now = pd.Timestamp.utcnow()
        self._calibrate(now)
        AdaptiveTrendV11_NTStrategy._recover_open_positions_from_cache(self)

        # ── L3: Validate all open positions have a HEDGING position_id ────
        # Belt-and-suspenders: sweep any positions recovered from cache or
        # on_load that ended up with an empty nt_position_id. Resolve from
        # NT cache before the first bar arrives.
        for sym, pos in self._open_positions.items():
            if pos.nt_position_id:
                continue
            iid = self._instrument_ids.get(sym)
            if iid is None:
                continue
            resolved = self._resolve_position_id_from_cache(iid, pos.direction)
            if resolved:
                pos.nt_position_id = resolved
                log.info(f"[NT] Startup: resolved missing position_id for {sym}: {resolved}")
            else:
                log.warning(
                    f"[NT] Startup: {sym} has no position_id — "
                    f"exits will attempt cache fallback at submit time"
                )

        # Apply initial per-symbol leverage based on the calibrated regime.
        # Idempotent: subsequent calls with the same (sym, lev, mt) are no-ops.
        if self._cfg.leverage_enabled and self._fr_ready:
            self._apply_regime_leverage_all()

        # ── Restart-safe risk state (P02 / G4) ──────────────────────────
        # Rehydrate _peak_equity (HWM used by drawdown circuit breaker) and
        # _halted (kill-switch flag) from Redis. Without this, __init__'s
        # hard-reset makes the drawdown gate measure from the wrong baseline
        # after any container restart. Flag-gated so rollback = restart with
        # flag off. Helper is fail-safe: Redis unavailable → keep __init__
        # values (today's behaviour).
        if self._cfg.risk_state_persistence_enabled:
            sid = self._cfg.nui_strategy_id
            old_peak = self._peak_equity
            self._peak_equity = load_peak(sid, fallback=self._cfg.initial_equity)
            self._halted      = load_halted(sid, fallback=False)
            log.info(
                "[NT] risk_state restored: peak %.2f -> %.2f  halted=%s",
                old_peak, self._peak_equity, self._halted,
            )

        # Set up NUI heartbeat timer (configurable, default 3 min)
        _hb_m = getattr(self._cfg, 'nui_heartbeat_interval_m', 3)
        self.clock.set_timer(
            name="nui_heartbeat",
            interval=pd.Timedelta(minutes=_hb_m),
        )

        # Force initial heartbeat so NUI shows green immediately
        self._nui_heartbeat()

        log.info(
            f"[NT] on_start complete — {len(self._bar_types)} subscriptions, "
            f"carry_gate={'ACTIVE' if self._signal and self._signal._funding_data else 'DISABLED'}, "
            f"plan={'SET' if self._current_plan else 'NONE'}"
        )

        # ── F08 recovery guard: flip AFTER all state-loading finishes ──
        # Sizing paths (_submit_entry) refuse entries while False; this
        # prevents a restart mid-fill from duplicating a position that
        # the NT cache has not yet caught up on.
        self._recovery_complete = True
        log.info("[NT] recovery_complete = True")

        # P7-K F-5 / R1-CRIT-3 H8: one-shot startup WARN if any currently-open
        # PG position carries the legacy bare-form key while the shared
        # finalize_entry now writes venue-form. Runs after _init_pg + cache
        # recovery so the helper sees the canonical state.
        warn_on_currently_open_drift(self)

    # ── on_bar ─────────────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        """
        Process each 6h bar — replicates StrategyRuntime._process_bar() exactly.

        Flow:
          1. Buffer the bar
          2. Detect month boundary → recalibrate (with funding rate reload)
          3. Branch A: open position → update stop → exit if triggered
          4. Branch B: no position → gates 0-6 → entry if signal fires
        """
        sym = self._sym_from_bar(bar)
        if sym is None:
            return

        # Convert Nautilus Bar to dict for signal logic compatibility
        bar_ts = unix_nanos_to_dt(bar.ts_event)
        bar_dict = {
            "open":   float(bar.open),
            "high":   float(bar.high),
            "low":    float(bar.low),
            "close":  float(bar.close),
            "volume": float(bar.volume),
            "ts":     bar_ts,
        }
        self._bar_buffers[sym].append(bar_dict)

        bar_month = bar_ts.strftime("%Y-%m")

        # Monthly boundary — recalibrate (triggered on BTC bar, same as production)
        if bar_month != self._current_month and sym == "BTC":
            self._calibrate(bar_ts)

        if self._current_plan is None:
            return

        # Compute month boundaries for gate 1
        m_start = bar_ts.replace(day=1, hour=0, minute=0, second=0, microsecond=0, )
        # Last day of month
        if bar_ts.month == 12:
            m_end = bar_ts.replace(year=bar_ts.year + 1, month=1, day=1) - pd.Timedelta(seconds=1)
        else:
            m_end = bar_ts.replace(month=bar_ts.month + 1, day=1) - pd.Timedelta(seconds=1)

        # ─── Branch A: Manage open position ─────────────────────────────
        if self._has_open_position(sym):
            self._process_exit(sym, bar_dict, bar_ts)
            if sym == "BTC":
                heartbeat()
                self._nui_heartbeat()
            return

        # ─── Branch B: Check for new entry (gates 0-6) ──────────────────
        self._process_entry(sym, bar_dict, bar_ts, m_start, m_end)

        # Heartbeat on BTC bar (one per 6h cycle)
        if sym == "BTC":
            heartbeat()
            self._nui_heartbeat()

    # ── on_event handlers ──────────────────────────────────────────────────

    def on_order_filled(self, event: OrderFilled) -> None:
        """Handle order fill — open/close position tracking (live mode only)."""
        # B-006: was OrderLifecycleMixin.on_order_filled via super(); the mixin
        # logged the structured DEBUG line then chained to the NT base. Now the
        # log is emitted by the composed OrderLogService and super() reaches
        # Strategy directly (mixin no longer in the MRO).
        self._order_log.log_event(event, "FILLED")
        super().on_order_filled(event)
        coid = str(event.client_order_id)

        if coid in self._pending_entries:
            # P7-K: delegate canonical entry-finalize to the shared dispatcher.
            # handle_entry_fill defers intermediate slices (status PARTIALLY_FILLED)
            # and on the final slice (status FILLED) runs:
            #   - pop_pending_entry_context → attach_metadata (the meta we registered in _submit_entry)
            #   - submit_hard_floor_stop sized to order.filled_qty (cumulative)
            #     anchored at order.avg_px (volume-weighted)
            #   - record_open one live_trades row at cumulative qty + avg_px
            # See strategies.shared.entry_finalize.finalize_entry +
            # docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md §3.
            _fill_handlers.handle_entry_fill(self, event)

            # Strategy-specific final-slice post-work — runs once per logical entry.
            order = self.cache.order(event.client_order_id)
            if order is not None and order.status == OrderStatus.FILLED:
                pending = self._pending_entries.pop(coid, None)
                sym = (
                    pending.get("sym") if isinstance(pending, dict)
                    else str(pending) if pending else None
                )
                if sym is None:
                    return
                evt_pid = getattr(event, "position_id", None)
                pid_str = (
                    str(evt_pid) if evt_pid is not None
                    else (pending.get("nt_position_id", "") if isinstance(pending, dict) else "")
                )
                if not pid_str:
                    # P7-K F-A2 / R2-S6-H1: 3-step deterministic chain.
                    # NT-core's _index_order_position dict (cache.pyx:150,2177)
                    # is populated by the execution engine when a position is
                    # linked to a fill; cache.position_id(coid) is the O(1)
                    # canonical lookup (cache.pyx:5230-5245). On miss, fall
                    # through to the strategy's existing log-truth-filtered
                    # helper which refuses cross-strategy NETTING phantoms.
                    _pid_obj = self.cache.position_id(event.client_order_id)
                    if _pid_obj is not None:
                        pid_str = str(_pid_obj)
                    else:
                        direction = (
                            "long" if event.order_side == OrderSide.BUY
                            else "short"
                        )
                        pid_str = self._resolve_position_id_from_cache(
                            event.instrument_id, direction,
                        ) or ""
                    if not pid_str:
                        log.warning(
                            f"[NT] on_order_filled: cannot resolve position_id "
                            f"for {sym} side={event.order_side} — meta update "
                            f"+ report will skip"
                        )
                avg_px = float(order.avg_px) if order.avg_px else float(event.last_px)
                qty_cum = float(order.filled_qty.as_double())
                direction = "long" if event.order_side == OrderSide.BUY else "short"

                # Update the attached metadata's entry_price + entry_qty +
                # entry_time to cumulative values (registered with submit-time
                # intent in _submit_entry; needs to reflect the actual fill
                # for downstream stop / exit calculations).
                meta = self.get_metadata(pid_str) if pid_str else None
                if meta is not None:
                    meta.entry_price = avg_px
                    meta.entry_qty = qty_cum
                    meta.entry_time = unix_nanos_to_dt(event.ts_event)
                self._entered_this_month.add(sym)

                weight = meta.weight if meta is not None else 0.0
                is_sharpe_val = meta.is_sharpe if meta is not None else 0.0
                log.info(
                    f"[NT] ENTRY FILLED: {sym} {direction} "
                    f"qty={qty_cum:.4f} @ {avg_px:.2f} weight={weight:.4f}"
                )
                self._nui_report_open(
                    sym,
                    meta,
                    nt_position_id=pid_str or None,
                    opening_order_id=event.client_order_id.value,
                    account_id=str(event.account_id) if event.account_id is not None else None,
                    declared_position_mode=str(getattr(self.config, "oms_type", "") or "").upper() or None,
                    position_mode_source="runner_config",
                    instrument_id=str(event.instrument_id),
                    nt_strategy_id=str(self.id),
                )
                if self._nui_client:
                    try:
                        regime = self._current_plan.regime_state if self._current_plan else "?"
                        self._nui_client.log("INFO", (
                            f"[OPEN] {'LONG' if direction == 'long' else 'SHORT'} {sym}  "
                            f"price={avg_px:.5g}  IS-Sharpe={is_sharpe_val:.3f}  "
                            f"weight={weight:.3f}  regime={regime}"
                        ))
                    except Exception:
                        pass

        elif coid in self._pending_exits:
            sym = self._pending_exits.pop(coid)
            # AL-P1-ORD-001 + P7-K R1-CRIT-3: Cancel under venue-form key.
            # Shared finalize_entry registered the stop under
            # event.instrument_id.symbol.value (venue-form, e.g.
            # "BTCUSDT-PERP"); prior bare-form `sym` (e.g. "BTC" via
            # _sym_from_*) would miss the dict lookup → catastrophic stop
            # leak on the venue.
            cancel_hard_floor_stop(
                strategy=self,
                position_key=event.instrument_id.symbol.value,
            )
            # RR-W1-001: detach metadata on exit fill (live mode)
            evt_pid = getattr(event, "position_id", None)
            pid_str = str(evt_pid) if evt_pid is not None else ""
            meta = self.detach_metadata(pid_str) if pid_str else None
            if meta is not None:
                fill_price = float(event.last_px)
                pnl = self._calc_pnl(meta, fill_price)
                self._equity += pnl
                self._realized_pnl_tally += pnl
                _new_peak = max(self._peak_equity, self._equity)
                if self._cfg.risk_state_persistence_enabled and _new_peak > self._peak_equity:
                    save_peak(self._cfg.nui_strategy_id, _new_peak)
                self._peak_equity = _new_peak
                self._last_exit[sym] = AdaptiveTrendV11_NTStrategy._entry_after_from_exit_time(
                    self,
                    unix_nanos_to_dt(event.ts_event),
                )

                log.info(
                    f"[NT] EXIT FILLED: {sym} {meta.direction} "
                    f"@ {fill_price:.2f}  PnL={pnl:+.2f}  equity={self._equity:.2f}"
                )
                self._nui_report_close(sym, meta, fill_price, pnl)
                if self._pg:
                    _pg_close_kwargs = {}
                    if self._cfg.pg_nt_position_id_enabled and pid_str:
                        _pg_close_kwargs["nt_position_id"] = pid_str
                    self._pg.log_trade_close(
                        symbol=sym,
                        entry_time_ns=int(meta.entry_time.value),
                        exit_price=fill_price,
                        exit_time_ns=int(event.ts_event),
                        exit_reason="fill",
                        pnl_pct=pnl / (self._equity - pnl) if (self._equity - pnl) > 0 else 0.0,
                        **_pg_close_kwargs,
                    )
                if self._nui_client:
                    try:
                        self._nui_client.log("INFO", (
                            f"[CLOSE] {meta.direction.upper()} {sym}  "
                            f"exit={fill_price:.5g}  PnL={pnl:+.2f}  "
                            f"equity={self._equity:.2f}"
                        ))
                    except Exception:
                        pass

    def on_order_rejected(self, event: OrderRejected) -> None:
        # B-006: mixin logged the WARNING denial line then chained super();
        # OrderLogService now emits the (byte-identical) line, super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
        coid = str(event.client_order_id)
        # Strategy shadow cleanup (independent of mixin / shared-handler state).
        self._pending_entries.pop(coid, None)
        self._pending_exits.pop(coid, None)
        # P7-K: delegate to shared handler which does partial-fill discrimination
        # (routes partial-fill terminations through finalize_partial_on_terminal
        # so the partial position gets registered + protected) + _on_entry_rejected
        # hook for state restoration + notify_rejection on zero-fill path. See
        # docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md §3 + fill_handlers.handle_rejection.
        _fill_handlers.handle_rejection(self, event)

    def on_order_denied(self, event: OrderDenied) -> None:
        # B-006 / H5 — PRESERVED ASYMMETRY: in the pre-migration class this
        # override fully SHADOWED OrderLifecycleMixin.on_order_denied (it did
        # NOT call super()), so v1 emitted NO [OrderLifecycle] DENIED log line
        # and never reached Strategy.on_order_denied. v2 keeps that exact
        # behavior — no self._order_log.log_denial(...) here, and no super().
        coid = str(event.client_order_id)
        self._pending_entries.pop(coid, None)
        self._pending_exits.pop(coid, None)
        _fill_handlers.handle_rejection(self, event)  # OrderDenied is pre-submit; shared handler covers both

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """Cancel cleanup — P7-K migrated to shared dispatcher.

        Venue-emitted cancels (post-only rejections, TIF expiries, partial-IOC
        tail cancels) bypass on_order_rejected/denied. Shared
        handle_cancel_or_expire does partial-fill discrimination (registers the
        partial as a real entry on filled_qty > 0) + zero-fill cleanup
        (_on_entry_rejected hook + _pending_entry_ctx pop).
        """
        # B-006: mixin logged CANCELED (DEBUG) then chained super(); preserved
        # via OrderLogService, super()→Strategy.
        self._order_log.log_event(event, "CANCELED")
        super().on_order_canceled(event)
        coid = str(event.client_order_id)
        # Strategy shadow cleanup — keep the original entry/exit log for
        # operator visibility before delegating.
        pending_entry = self._pending_entries.pop(coid, None)
        if pending_entry is not None:
            sym = (pending_entry.get("sym")
                   if isinstance(pending_entry, dict)
                   else str(pending_entry))
            log.info(f"[NT] ENTRY CANCELED: {sym} coid={coid}")
        else:
            sym = self._pending_exits.pop(coid, None)
            if sym is not None:
                log.info(f"[NT] EXIT CANCELED: {sym} coid={coid}")
            else:
                # NT-auto cid fallback (future-proofs partial-IOC tail cancels
                # with cids never pre-registered in the shadow maps).
                order = self.cache.order(event.client_order_id)
                if order is not None:
                    log.info(
                        f"[NT] Order {coid} canceled (cache-resolved): "
                        f"{self._sym_from_instrument_id(order.instrument_id)}"
                    )
        _fill_handlers.handle_cancel_or_expire(self, event)

    def on_order_expired(self, event: OrderExpired) -> None:
        """TIF expiry cleanup — delegates to shared (same shape as canceled)."""
        # B-006: mixin logged EXPIRED (DEBUG) then chained super(); preserved.
        self._order_log.log_event(event, "EXPIRED")
        super().on_order_expired(event)
        coid = str(event.client_order_id)
        self._pending_entries.pop(coid, None)
        self._pending_exits.pop(coid, None)
        _fill_handlers.handle_cancel_or_expire(self, event)

    # ── BP-003: the 11 uniformly-thin order-event handlers (9 informational
    # + cancel_rejected + modify_rejected) are now provided by
    # OrderEventLogForwarder (inherited above). S6's own filled/rejected/
    # canceled/expired (fill-dispatch) and on_order_denied (which fully
    # SHADOWS — no log, no super — preserved exactly) stay above; the
    # forwarder omits all five so S6's behaviour is byte-identical.

    # ── UPL-1: mark-price push handler ─────────────────────────────────────

    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        """UPL-1: cache latest mark price for push-driven uPnL.

        Binance USDT-M @markPrice@1s emits one update per symbol per
        second. This handler stores the latest Price per InstrumentId;
        consumers (_compute_open_upnl, get_strategy_equity) read it
        without any additional I/O. No per-tick work beyond the cache
        write — emission is done on the NUI heartbeat timer to avoid
        spamming the dashboard at 1Hz.
        """
        self._latest_mark[mark.instrument_id] = mark.value

    def _compute_open_upnl(self) -> float:
        """Sum unrealised PnL over this strategy's open positions.

        Uses the push-driven UPL-1 mark cache. Positions without a
        fresh mark are OMITTED rather than priced from stale bar data,
        so a stuck subscription shows up as falling aggregated uPnL
        (under-report) rather than drift.
        """
        total = 0.0
        try:
            positions = self.cache.positions_open(strategy_id=self.id)
        except Exception:
            return 0.0
        for pos in positions:
            mark = self._latest_mark.get(pos.instrument_id)
            if mark is None:
                continue
            try:
                total += float(pos.unrealized_pnl(mark).as_double())
            except Exception:
                continue
        return total

    def _latest_atr_for_symbol(self, sym: str) -> float | None:
        """Best-effort ATR(14) snapshot for UI overlay rendering."""
        bars = self._bar_buffers.get(sym)
        if not bars or len(bars) < (ATR_WINDOW + 2):
            return None
        try:
            df = pd.DataFrame(list(bars)[-max(ATR_WINDOW * 3, ATR_WINDOW + 8):])
            atr_series = compute_atr(df[["high", "low", "close"]], ATR_WINDOW)
            atr_val = float(atr_series.iloc[-1])
            if np.isfinite(atr_val) and atr_val > 0.0:
                return atr_val
        except Exception:
            return None
        return None

    def _publish_nui_leg_overlays(self) -> None:
        """Publish normalized per-leg SL/ATR metadata for the dashboard."""
        if self._nui_client is None:
            return
        try:
            overlay_count = 0
            for nt_pos, meta in self.iter_open_positions():
                if meta is None:
                    continue
                sym = (str(getattr(meta, "symbol", "") or "").upper().strip()
                       or str(self._sym_from_position(nt_pos) or "").upper().strip())
                direction = str(getattr(meta, "direction", "") or "").lower().strip()
                if not sym or direction not in ("long", "short"):
                    continue
                stop_level = float(getattr(meta, "stop_level", 0.0) or 0.0)
                if stop_level > 0.0:
                    self._nui_client.set_metadata(
                        f"{sym}_{direction}_sl",
                        f"{stop_level:.10f}",
                    )
                atr_val = self._latest_atr_for_symbol(sym)
                if atr_val is not None:
                    self._nui_client.set_metadata(
                        f"{sym}_{direction}_atr",
                        f"{atr_val:.10f}",
                    )
                overlay_count += 1
            self._nui_client.set_metadata("leg_overlay_count", str(overlay_count))
        except Exception:
            pass

    def _current_equity(self) -> float:
        """Return strategy equity — NT cache in live mode, self._equity in dry_run.

        RR-W1-003: Recomputes from initial_equity + realized PnL + unrealized PnL
        using NT cache positions and push-driven mark prices. Updates self._equity
        as side-effect so heartbeat/peak tracking stay fresh.
        """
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
                # UPL-1: prefer pushed mark price over last bar close
                mark_price = self._latest_mark.get(position.instrument_id)
                if mark_price is not None:
                    try:
                        equity += float(position.unrealized_pnl(mark_price).as_double())
                    except Exception:
                        pass
                    continue
                # Fallback: last close from bar buffer
                sym = self._sym_from_instrument_id(position.instrument_id)
                last_close = None
                if sym is not None and self._bar_buffers.get(sym):
                    last_bar = self._bar_buffers[sym][-1]
                    last_close = float(last_bar.get("close", 0.0))
                if last_close and last_close > 0:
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

    # ── B2 dynamic leverage helpers ────────────────────────────────────────

    def _leverage_for_regime(self) -> int:
        """Map current plan.regime_state -> configured leverage integer."""
        state = "A"
        if self._current_plan is not None:
            state = (self._current_plan.regime_state or "A").upper()
        return int(
            getattr(
                self._cfg,
                f"leverage_state_{state.lower()}",
                self._cfg.leverage_state_a,
            )
        )

    def _apply_regime_leverage_all(self) -> None:
        """Apply regime-derived leverage + margin type to every tracked symbol.

        Idempotent inside FuturesRiskClient. Called at start-up and
        after each monthly calibration that may transition the regime.
        """
        if not self._fr_ready:
            return
        lev = self._leverage_for_regime()
        margin_type = self._cfg.leverage_margin_type
        for sym, iid in self._instrument_ids.items():
            # Binance futures symbol token: strip "-PERP" and venue
            base = str(iid.symbol).split("-")[0]  # "BTCUSDT-PERP" -> "BTCUSDT"
            try:
                set_symbol_leverage(
                    symbol=base,
                    leverage=lev,
                    margin_type=margin_type,
                )
            except FuturesRiskError as exc:
                log.warning(
                    f"[NT] set_symbol_leverage({base}, {lev}, {margin_type}) "
                    f"failed: {exc}"
                )

    # ── Timer events ───────────────────────────────────────────────────────

    def on_event(self, event) -> None:
        """Handle timer events (NUI heartbeat)."""
        if isinstance(event, TimeEvent):
            if event.name == "nui_heartbeat":
                self._nui_heartbeat()
                heartbeat()

    # ── on_save / on_load — persist open-position state across restarts ──

    _STATE_SCHEMA_VERSION = 2  # v2: RR-W1-001 mixin metadata
    _PERSISTED_KEYS = frozenset({
        "state_schema_version", "open_positions", "position_metadata",
        "pid_sequence", "entered_this_month",
    })

    def on_save(self) -> dict[str, bytes]:
        """Persist open positions + HEDGING PositionIds for crash recovery."""
        state: dict[str, bytes] = {
            "state_schema_version": str(self._STATE_SCHEMA_VERSION).encode(),
            "pid_sequence": str(self._pid_sequence).encode(),
        }
        allowed_symbols = set(self._cfg.universe)
        open_positions = {}
        for sym, pos in self._open_positions.items():
            if sym not in allowed_symbols:
                continue
            open_positions[sym] = {
                "symbol": pos.symbol,
                "direction": pos.direction,
                "theta": pos.theta,
                "alpha": pos.alpha,
                "L": pos.L,
                "is_sharpe": pos.is_sharpe,
                "weight": pos.weight,
                "month_key": pos.month_key,
                "entry_time": pos.entry_time.isoformat(),
                "entry_price": pos.entry_price,
                "stop_level": pos.stop_level,
                "entry_qty": pos.entry_qty,
                "equity_at_entry": pos.equity_at_entry,
                "bars_held": pos.bars_held,
                "nt_position_id": pos.nt_position_id,
            }
        if open_positions:
            state["open_positions"] = json.dumps(open_positions).encode()
        # RR-W1-001: save mixin metadata (live mode)
        state.update(self._save_metadata_state())
        entered = [s for s in self._entered_this_month if s in allowed_symbols]
        if entered:
            state["entered_this_month"] = json.dumps(entered).encode()
        return state

    def on_load(self, state: dict[str, bytes]) -> None:
        """Restore open positions + HEDGING PositionIds from persisted state."""
        if not state:
            return

        version_raw = state.get("state_schema_version", b"0")
        try:
            version = int(version_raw.decode())
        except Exception:
            log.warning("[NT] on_load: unparseable schema version — skipping restore")
            return
        if version not in (1, 2):
            log.warning(f"[NT] on_load: schema version {version} unsupported — skipping restore")
            return

        # Reject unknown keys (fail closed)
        unknown = set(state.keys()) - self._PERSISTED_KEYS
        if unknown:
            log.warning(f"[NT] on_load: unknown keys {unknown} — skipping restore")
            return

        allowed_symbols = set(self._cfg.universe)

        # Restore pid_sequence
        pid_raw = state.get("pid_sequence", b"0")
        try:
            self._pid_sequence = max(self._pid_sequence, int(pid_raw.decode()))
        except Exception:
            pass

        # Restore entered_this_month
        entered_raw = state.get("entered_this_month")
        if entered_raw:
            try:
                for sym in json.loads(entered_raw.decode()):
                    if sym in allowed_symbols:
                        self._entered_this_month.add(sym)
            except Exception:
                pass

        # RR-W1-001 v2: load mixin metadata (live mode). This must not
        # depend on the legacy open_positions payload, because current live
        # state persists position metadata under position_metadata.
        if version >= 2:
            meta_count = self._load_metadata_state(state)
            if meta_count:
                log.info(f"[NT] Restored {meta_count} position metadata entries from v2 state")

        # Restore open positions
        positions_raw = state.get("open_positions")
        if not positions_raw:
            return
        try:
            positions_data = json.loads(positions_raw.decode())
        except Exception:
            log.warning("[NT] on_load: failed to parse open_positions JSON")
            return

        restored = 0
        for sym, payload in positions_data.items():
            if sym not in allowed_symbols:
                continue
            try:
                entry_time = pd.Timestamp(payload["entry_time"])
                if entry_time.tzinfo is None:
                    entry_time = entry_time.tz_localize("UTC")
                pos = OpenPosition(
                    symbol=payload["symbol"],
                    direction=payload["direction"],
                    theta=float(payload.get("theta", 0.0)),
                    alpha=float(payload.get("alpha", ALPHA_FLOOR)),
                    L=int(payload.get("L", 0)),
                    is_sharpe=float(payload.get("is_sharpe", 0.0)),
                    weight=float(payload.get("weight", 0.0)),
                    month_key=payload.get("month_key", ""),
                    entry_time=entry_time,
                    entry_price=float(payload["entry_price"]),
                    stop_level=float(payload["stop_level"]),
                    entry_qty=float(payload.get("entry_qty", 0.0)),
                    equity_at_entry=float(payload.get("equity_at_entry", 0.0)),
                    bars_held=int(payload.get("bars_held", 0)),
                    nt_position_id=payload.get("nt_position_id", ""),
                )
                self._open_positions[sym] = pos
                self._entered_this_month.add(sym)
                restored += 1
            except Exception as exc:
                log.warning(f"[NT] on_load: skipping {sym}: {exc}")
                continue

        if restored:
            log.info(f"[NT] on_load restored {restored} open position(s) from persisted state")
    # ── on_stop ────────────────────────────────────────────────────────────

    def on_stop(self) -> None:
        log.info(
            f"[NT] on_stop — {self._get_open_count()} open positions, "
            f"equity={self._equity:.2f}  realized_tally={self._realized_pnl_tally:+.2f}"
        )

        # UPL-1: unsubscribe mark-price streams (symmetric with on_start).
        if self._cfg.mark_price_enabled:
            for iid in list(self._instrument_ids.values()):
                try:
                    self.unsubscribe_mark_prices(iid)
                except Exception:
                    pass

        if self._pg:
            self._pg.close()
        heartbeat()

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — Calibration (delegates to AdaptiveTrendV11HO.setup_month_plan)
    # ═══════════════════════════════════════════════════════════════════════

    def _calibrate(self, bar_ts: pd.Timestamp) -> None:
        """
        Run monthly calibration using production signal pipeline.

        CRITICAL: Calibration loads ALL symbols from the SQLite DB (650+),
        NOT just the subscribed bar universe. The V9a universe builder
        requires the full pool to rank by market cap and apply liquidity
        filters correctly. After calibration, bar subscriptions are updated
        to match the calibrated universe.

        This calls AdaptiveTrendV11HO.setup_month_plan() which:
          1. Reloads funding rates from DB (V3-P2-RELY05)
          2. Runs V9a calibration (universe selection from ALL symbols)
          3. Computes V11 regime state (A/B/C/D)
          4. Computes per-symbol carry multipliers (AJ params)
        """
        month_str = bar_ts.strftime("%Y-%m")
        log.info(f"[NT] Monthly calibration: {month_str}")

        # Load ALL symbols from SQLite for calibration (not just subscribed bar universe).
        # This matches ccxt StrategyRuntime line 3839: data = load_all_history(db_path, start, now)
        bar_data = self._load_all_history_for_calibration(bar_ts)
        if not bar_data:
            log.error("[NT] No OHLCV data loaded for calibration — using bar buffers as fallback")
            bar_data = {}
            for sym, buf in self._bar_buffers.items():
                if len(buf) >= 20:
                    df = pd.DataFrame(list(buf))
                    if "ts" in df.columns:
                        df.index = pd.to_datetime(df["ts"], utc=True)
                        df = df.drop(columns=["ts"])
                    bar_data[sym] = df

        log.info(f"[NT] Calibration input: {len(bar_data)} symbols from DB")

        # Load market caps from DB
        mcap_df = self._load_mcap(bar_ts)

        # Staleness guard: activate approx fallback if CMC/CG data is stale.
        if mcap_df is not None:
            latest = pd.to_datetime(mcap_df["date"].max()).date()
            staleness = (bar_ts.date() - latest).days
            if staleness > 3:
                log.warning(
                    f"mcap_df stale by {staleness}d (latest {latest}) — using approx fallback"
                )
                mcap_df = None  # activates compute_approx_market_cap() in build_universe()

        month_start = bar_ts.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )

        try:
            # Delegate to production class — includes carry gate reload
            plan = self._signal.setup_month_plan(bar_data, mcap_df, month_start)
            self._current_plan = plan
            self._current_month = month_str
            self._entered_this_month = set()

            log.info(
                f"[NT] Calibration done: regime={plan.regime_state} "
                f"L×{plan.long_mult:.1f} S×{plan.short_mult:.1f} "
                f"longs={len(plan.long_plan)} shorts={len(plan.short_plan)} "
                f"carry_avg={self._signal._carry_mult_avg:.3f}"
            )

            # NautilusUI calibration logs (matches ccxt runtime [MONTH]/[PLAN])
            if self._nui_client:
                try:
                    self._nui_client.log("INFO", (
                        f"[MONTH] New month: {month_str}  regime=State {plan.regime_state}  "
                        f"L×{plan.long_mult:.2f}  S×{plan.short_mult:.2f}  "
                        f"{self._get_open_count()} positions carry over"
                    ))
                    long_summary = "  ".join(
                        f"{t[0]}(θ={t[1]:.2f},L={t[3]},IS={t[4]:.2f})" for t in plan.long_plan
                    )
                    short_summary = "  ".join(
                        f"{t[0]}(θ={t[1]:.2f},L={t[3]},IS={t[4]:.2f})" for t in plan.short_plan
                    )
                    self._nui_client.log("INFO", (
                        f"[PLAN] {month_str} — {len(plan.long_plan)}L / {len(plan.short_plan)}S  "
                        f"regime={plan.regime_state} (L×{plan.long_mult:.2f} S×{plan.short_mult:.2f})"
                    ))
                    if plan.long_plan:
                        self._nui_client.log("INFO", f"[PLAN] LONGS:  {long_summary}")
                    if plan.short_plan:
                        self._nui_client.log("INFO", f"[PLAN] SHORTS: {short_summary}")
                except Exception:
                    pass

            # PG dual-write: regime transition (DBA C4)
            if self._pg:
                self._pg.log_regime(plan.regime_state, plan.long_mult, plan.short_mult)

            # Update bar subscriptions to match calibrated universe
            self._update_subscriptions_for_plan(plan)

            # B2 dynamic leverage: re-apply regime leverage to all subscribed
            # symbols. Idempotent — symbols whose (sym, lev, mt) key is still
            # cached are no-ops; a regime transition produces a new key and
            # re-issues the REST call so exchange-side leverage tracks the
            # strategy-side sizing model.
            if self._cfg.leverage_enabled and self._fr_ready:
                self._apply_regime_leverage_all()

        except Exception as exc:
            # Fail closed on calibration errors: keep the previous month key so
            # BTC bars continue retrying calibration, but do not keep trading
            # against the stale month plan in the meantime.
            self._current_plan = None
            self._entered_this_month = set()
            log.error(f"[NT] Calibration failed: {type(exc).__name__}: {exc}")
            if self._nui_client:
                try:
                    self._nui_client.log(
                        "ERROR",
                        f"[NT] Calibration failed for {month_str}: {type(exc).__name__}: {exc}",
                    )
                except Exception:
                    pass

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — Entry (replicates StrategyRuntime._process_bar gates 0-6)
    # ═══════════════════════════════════════════════════════════════════════

    def _process_entry(
        self,
        sym:     str,
        bar:     dict,
        bar_ts:  pd.Timestamp,
        m_start: pd.Timestamp,
        m_end:   pd.Timestamp,
    ) -> None:
        """
        Check for new entry — replicates StrategyRuntime._process_bar Branch B.

        Gates 0-6 checked in the same order as production:
          0. Circuit breaker
          1. Trade window
          2. Entered this month
          3. entry_after carryover
          4. Plan membership
          5. Regime multiplier > 0
          6. Momentum signal (delegated to strategy)
          + Carry gate applied to weight
        """
        plan = self._current_plan
        if plan is None:
            return

        # Gate -1: operator controls (entries only)
        if self._nui_client is not None and self._nui_client.is_paused:
            log.debug(f"[ENTRY] {sym}: skip — entries paused by operator")
            return

        # Gate 0: Circuit breaker
        if self._halted:
            log.debug(f"[ENTRY] {sym}: skip — circuit breaker active")
            return

        # Gate 1: Trade window
        if not (m_start <= bar_ts <= m_end):
            return

        # Gate 2: max_entries=1 per symbol per month
        if sym in self._entered_this_month:
            return

        # Gate 3: entry_after carryover
        prev_exit = self._last_exit.get(sym)
        if prev_exit is not None and prev_exit >= bar_ts:
            return

        # Gate 4: symbol must be in the calibrated plan
        plan_entry = next(
            (t for t in plan.long_plan + plan.short_plan if t[0] == sym), None
        )
        if plan_entry is None:
            return

        is_short   = any(t[0] == sym for t in plan.short_plan)
        direction  = "short" if is_short else "long"

        # Gate 4.5: pair locks (entries only; exits always allowed)
        if self._nui_client is not None and self._nui_client.is_pair_locked(sym, direction):
            log.debug(f"[ENTRY] {sym}: skip — pair lock active ({direction})")
            return

        # Gate 5: Regime multiplier check
        regime_mult = plan.short_mult if is_short else plan.long_mult
        if regime_mult == 0.0:
            log.info(
                f"[ENTRY] {sym}: REGIME BLOCK — State {plan.regime_state} "
                f"sets {direction} multiplier=0.0"
            )
            return
        if is_short and _short_regime_filter_blocks(
            getattr(self._cfg, "short_regime_filter_mode", "off"),
            plan.regime_state,
        ):
            log.info(
                f"[ENTRY] {sym}: SHORT REGIME BLOCK — State {plan.regime_state} "
                f"mode={self._cfg.short_regime_filter_mode}"
            )
            return

        # Position limit check (RR-W1-001: dry-run/live split)
        n_long, n_short = self._get_long_short_counts()
        if direction == "long" and n_long >= self._cfg.max_long_trades:
            return
        if direction == "short" and n_short >= self._cfg.max_short_trades:
            return

        if self._opposite_side_lock_blocks(sym, direction):
            log.debug(
                f"[ENTRY] {sym}: skip — opposite-side lock "
                f"mode={self._cfg.opposite_side_lock_mode} direction={direction}"
            )
            return

        # Compute weight: base_weight × regime_mult × carry_gate
        base_weight = plan.w_short if is_short else plan.w_long
        weight = base_weight * regime_mult
        # Carry gate — delegated to AdaptiveTrendV11HO.get_carry_mult()
        carry_mult = self._signal.get_carry_mult(sym) if self._signal else 1.0
        weight *= carry_mult

        # Gate 6: Momentum signal — delegated to strategy
        bars = self._bar_buffers.get(sym)
        if not bars or len(bars) < 10:
            return

        plan_entry_with_dir = (*plan_entry, is_short)
        signal: EntrySignal | None = None
        try:
            signal = self._signal.check_entry_signal(sym, bars, plan_entry_with_dir)
        except Exception as exc:
            log.error(f"[ENTRY] {sym}: check_entry_signal error: {exc}")
            return

        if signal is None:
            return

        # Signal fires — submit entry
        log.info(
            f"[ENTRY] {sym}: SIGNAL FIRES → opening {direction.upper()}  "
            f"(regime={plan.regime_state} mult={regime_mult:.2f} "
            f"carry={carry_mult:.2f} IS-Sh={plan_entry[4]:.3f} "
            f"θ={plan_entry[1]:.2f} L={plan_entry[3]})"
        )

        self._submit_entry(
            sym, direction, signal.entry_price, signal.stop_price,
            weight, plan_entry, bar_ts,
        )

    def _compute_entry_weight(self, sym: str, direction: str) -> float:
        """Compute entry weight (base × regime × carry) for a symbol."""
        plan = self._current_plan
        if plan is None:
            return 0.0
        is_short = direction == "short"
        base_weight = plan.w_short if is_short else plan.w_long
        regime_mult = plan.short_mult if is_short else plan.long_mult
        carry_mult = self._signal.get_carry_mult(sym) if self._signal else 1.0
        return base_weight * regime_mult * carry_mult

    def _next_hedging_position_id(self, sym: str, direction: str) -> PositionId:
        """Mint a restart-safe HEDGING PositionId for a new AT-V11 entry."""
        time_sequence = int(_time.time_ns() // 1_000_000)
        sequence = max(int(getattr(self, "_pid_sequence", 0) or 0) + 1, time_sequence)
        self._pid_sequence = sequence
        position_side = PositionSide.LONG if direction == "long" else PositionSide.SHORT
        return build_hedging_position_id(
            prefix="ATV11",
            symbol=sym,
            sequence=sequence,
            side=position_side,
        )

    def _submit_entry(
        self, sym: str, direction: str, entry_price: float,
        initial_stop: float, weight: float, plan_entry: tuple,
        bar_ts: pd.Timestamp,
    ) -> None:
        """Submit a market order entry via NautilusTrader."""
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return

        # F08 recovery guard: refuse entries until on_start has finished
        # loading history + recovering open positions from the NT cache.
        # Prevents a restart mid-fill from duplicating a position.
        if not self._recovery_complete:
            log.info(f"[NT] {sym}: entry deferred (recovery_complete=False)")
            return

        instrument = self.cache.instrument(iid)
        if instrument is None:
            log.warning(f"[NT] No instrument for {iid} — skipping entry")
            return

        # Position size: mark-to-market per-strategy equity × weight / price.
        # Pre-sizing margin buffer: trading_pool = equity × (1 - buffer).
        # See futures_risk.get_strategy_equity — it filters by strategy_id
        # so S1/S6/S11 sharing one Binance account size independently.
        if self._cfg.mark_price_enabled:
            try:
                live_equity = get_strategy_equity(self)
            except Exception as exc:
                log.warning(f"[NT] get_strategy_equity failed ({exc}); falling back to _equity")
                live_equity = self._equity
        else:
            live_equity = self._equity
        buffer_pct = float(getattr(self._cfg, "margin_buffer_pct", 0.0) or 0.0)
        trading_pool = live_equity * max(0.0, 1.0 - buffer_pct)
        notional = trading_pool * weight
        if entry_price <= 0:
            return
        # Floor notional/price to size_increment + min_quantity / min_notional.
        # See strategies/shared/order_sizing.py — landed 2026-05-03 after
        # ns4dca-ctl LOT_SIZE rejections on BABYUSDT. Always rounds DOWN —
        # never crosses notional budget.
        qty = quantize_qty_to_step(notional / entry_price, instrument, price=entry_price)
        if qty is None or float(qty) <= 0:
            return

        side = OrderSide.BUY if direction == "long" else OrderSide.SELL

        _, theta, alpha, L, is_sharpe = plan_entry[:5]

        # Mint HEDGING-mode PositionId. Binance futures HEDGING OMS requires
        # a LONG/SHORT suffix; the sequence is persisted and time-backed so
        # restarts cannot reuse the low per-process counter range.
        pid = self._next_hedging_position_id(sym, direction)

        if self._cfg.dry_run:
            # Simulate fill for dry-run (same as production StrategyRuntime)
            pos = OpenPosition(
                symbol      = sym,
                direction   = direction,
                theta       = theta,
                alpha       = alpha,
                L           = L,
                is_sharpe   = is_sharpe,
                weight      = weight,
                month_key   = self._current_month,
                entry_time  = bar_ts,
                entry_price = entry_price,
                entry_qty   = float(qty),
                stop_level  = initial_stop,
                equity_at_entry = self._equity,
                bar_buffer  = list(self._bar_buffers.get(sym, [])),
                nt_position_id = str(pid),
            )
            self._open_positions[sym] = pos
            self._entered_this_month.add(sym)

            log.info(
                f"[NT] DRY-RUN ENTRY: {sym} {direction} "
                f"qty={float(qty):.4f} @ ~{entry_price:.2f} "
                f"weight={weight:.4f} stop={initial_stop:.2f} pid={pid}"
            )
            _pg_nt_pid = str(pid) if self._cfg.pg_nt_position_id_enabled else None
            record_open(
                self._pg,
                symbol=sym,
                direction=direction,
                entry_price=entry_price,
                qty=float(qty),
                entry_time_ns=int(bar_ts.value),
                strategy_version=self._cfg.nui_version,
                month_key=self._current_month,
                theta=theta,
                alpha=alpha,
                l_val=L,
                is_sharpe=is_sharpe,
                weight=weight,
                stop_at_entry=initial_stop,
                dry_run=True,
                nt_position_id=_pg_nt_pid,
            )
        else:
            # Live mode — submit via NautilusTrader
            current_basis = Decimal(str(live_equity))
            shadow_multiplier = (
                (Decimal("1") - Decimal(str(buffer_pct)))
                * Decimal(str(weight))
            )
            leverage = (
                Decimal(str(self._leverage_for_regime()))
                if self._cfg.leverage_enabled and self._fr_ready
                else None
            )
            margin_mode = (
                self._cfg.leverage_margin_type
                if leverage is not None
                else None
            )
            reservation_mode = configured_capital_reservation_mode()
            params = None
            if reservation_mode == "off":
                order = self.order_factory.market(
                    instrument_id=iid,
                    order_side=side,
                    quantity=qty,
                    time_in_force=TimeInForce.IOC,
                )
                coid = str(order.client_order_id)
                record_shadow_entry_intent(
                    self,
                    client_order_id=coid,
                    instrument_id=str(iid),
                    side=side.name,
                    position_side="LONG" if direction == "long" else "SHORT",
                    desired_quantity=Decimal(str(qty)),
                    price_evidence=Decimal(str(entry_price)),
                    price_evidence_source="strategy_entry_price",
                    price_evidence_at=bar_ts.to_pydatetime(),
                    current_basis=current_basis,
                    current_desired_capital=current_basis * shadow_multiplier,
                    shadow_multiplier=shadow_multiplier,
                    leverage=leverage,
                    margin_mode=margin_mode,
                )
            else:
                submitted_qty = qty
                desired_capital = current_basis * shadow_multiplier
                client_order_id = self.order_factory.generate_client_order_id()
                coid = getattr(client_order_id, "value", str(client_order_id))
                authority = None
                try:
                    authority = read_fixed_capital_authority(self)
                    if authority is not None:
                        sizing = fixed_capital_quantity_to_step(
                            fixed_basis=authority.frozen_allocated_budget,
                            multiplier=shadow_multiplier,
                            price=Decimal(str(entry_price)),
                            instrument=instrument,
                        )
                        if reservation_mode == "enforce":
                            if sizing.quantity is None:
                                raise FixedCapitalAuthorizationDenied(
                                    "fixed capital quantity is below venue filters",
                                )
                            submitted_qty = sizing.quantity
                            desired_capital = sizing.desired_capital
                    if reservation_mode == "enforce" and (
                        leverage is None or margin_mode is None
                    ):
                        raise FixedCapitalAuthorizationDenied(
                            "S6 policy risk target is unavailable",
                        )
                except Exception as exc:
                    if reservation_mode == "enforce":
                        log.warning(
                            f"[NT] ENTRY DENIED: {sym} {direction} "
                            f"fixed-capital authorization unavailable ({type(exc).__name__})"
                        )
                        return
                    log.warning(
                        f"[NT] observe accounting unavailable for {sym} "
                        f"({type(exc).__name__}); submission unchanged"
                    )
                    submitted_qty = qty
                    desired_capital = current_basis * shadow_multiplier
                    authority = None

                try:
                    prepared = prepare_fixed_capital_entry(
                        self,
                        client_order_id=coid,
                        instrument_id=str(iid),
                        side=side.name,
                        position_side="LONG" if direction == "long" else "SHORT",
                        desired_quantity=Decimal(str(submitted_qty)),
                        desired_capital=desired_capital,
                        price_evidence=Decimal(str(entry_price)),
                        price_evidence_source="strategy_entry_price",
                        price_evidence_at=bar_ts.to_pydatetime(),
                        leverage=leverage,
                        margin_mode=margin_mode,
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                        authority=authority,
                    )
                    if reservation_mode == "enforce":
                        owner = configured_fixed_capital_owner_instance_id(self)
                        venue_symbol = iid.symbol.value.removesuffix("-PERP")
                        route = authorize_fixed_capital_route(
                            self,
                            prepared=prepared,
                            client_order_id=coid,
                            instrument_id=str(iid),
                            position_side="LONG" if direction == "long" else "SHORT",
                            owner_instance_id=owner,
                            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
                            prove_risk_configuration=lambda lease: prove_fenced_symbol_config(
                                sdk_client=self._nui_client,
                                lease=lease,
                                owner_instance_id=owner,
                                instrument_id=str(iid),
                                symbol=venue_symbol,
                                leverage=int(prepared.desired_leverage),
                                margin_type=prepared.desired_margin_type,
                            ),
                        )
                        if Decimal(str(submitted_qty)) != route.submitted_quantity:
                            raise FixedCapitalAuthorizationDenied(
                                "route quantity differs from fixed sizing",
                            )
                        params = route.params
                except Exception as exc:
                    if reservation_mode == "enforce":
                        log.warning(
                            f"[NT] ENTRY DENIED: {sym} {direction} "
                            "fixed-capital intent unavailable "
                            f"({type(exc).__name__})"
                        )
                        return
                    log.warning(
                        f"[NT] observe intent persistence unavailable for {sym} "
                        f"({type(exc).__name__}); submission unchanged"
                    )
                    submitted_qty = qty
                    params = None
                order = self.order_factory.market(
                    instrument_id=iid,
                    order_side=side,
                    quantity=submitted_qty,
                    time_in_force=TimeInForce.IOC,
                    client_order_id=client_order_id,
                )
            self._pending_entries[coid] = {
                "sym": sym,
                "initial_stop": float(initial_stop),
                "nt_position_id": str(pid),
            }
            # P7-K: pre-register entry metadata so the shared dispatcher
            # (fill_handlers.handle_entry_fill → finalize_entry) can pop
            # it on the final slice and attach to the position with the
            # cumulative-fill data. entry_price + entry_qty + entry_time
            # are initialised with submit-time intent; the on_order_filled
            # post-finalize block updates them with cumulative
            # order.avg_px + order.filled_qty + final-slice ts_event.
            entry_meta = _S6EntryMetadata(
                symbol=sym,
                direction=direction,
                theta=theta,
                alpha=alpha,
                L=L,
                is_sharpe=is_sharpe,
                weight=weight,
                month_key=self._current_month,
                entry_price=entry_price,
                entry_time=bar_ts,
                entry_qty=float(qty),
                stop_level=float(initial_stop),
                equity_at_entry=self._equity,
                bar_buffer=list(self._bar_buffers.get(sym, [])),
            )
            self.register_pending_entry(coid, entry_meta)
            # HEDGING OMS requires an explicit position_id; NT execution
            # raises PyCondition.not_none when HEDGING + None (see
            # nautilus_trader/adapters/binance/execution.py:744-750).
            if reservation_mode == "off":
                self.submit_order(order, position_id=pid)
            else:
                self.submit_order(order, position_id=pid, params=params)
            log.info(
                f"[NT] ENTRY SUBMITTED: {sym} {direction} "
                f"qty={float(qty):.4f} side={side.name} coid={coid} pid={pid}"
            )

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — Exit (replicates StrategyRuntime._process_bar Branch A)
    # ═══════════════════════════════════════════════════════════════════════

    def _process_exit(self, sym: str, bar: dict, bar_ts: pd.Timestamp) -> None:
        """
        Check ATR trailing stop for open position.
        Replicates StrategyRuntime._process_bar Branch A exactly:
          1. Append bar to position buffer + increment bars_held
          2. Compute new (ratcheted) stop via strategy.compute_new_stop()
          3. Check exit via strategy.should_exit()
          4. Close if triggered
        """
        # RR-W1-001: dry-run uses OpenPosition (mutable ref), live uses metadata (mutable ref).
        # Both have bar_buffer, bars_held, stop_level, direction, alpha, entry_price
        # — duck-typed for signal delegate compat.
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
        else:
            pos = self._get_sym_metadata(sym)
        if pos is None:
            return

        # Runtime appends bar to position buffer before calling strategy
        pos.bar_buffer.append(bar)
        if len(pos.bar_buffer) > POSITION_BAR_BUFFER_MAXLEN:
            pos.bar_buffer = pos.bar_buffer[-POSITION_BAR_BUFFER_MAXLEN:]
        pos.bars_held += 1

        # Strategy computes new (ratcheted) stop level
        try:
            new_stop = self._signal.compute_new_stop(sym, pos, bar)
            pos.stop_level = float(new_stop)
        except Exception as exc:
            log.error(f"[EXIT] {sym}: compute_new_stop error: {exc}")
            return

        # Strategy decides whether to exit
        try:
            should_exit, exit_reason = self._signal.should_exit(sym, pos, bar)
        except Exception as exc:
            log.error(f"[EXIT] {sym}: should_exit error: {exc}")
            return

        if should_exit:
            self._submit_exit(sym, float(bar["close"]), bar_ts, exit_reason)

    def _submit_exit(
        self,
        sym: str,
        exit_price: float,
        bar_ts: pd.Timestamp,
        reason: str,
        qty_override: float | None = None,
    ) -> bool:
        """Submit a market order exit via NautilusTrader.

        RR-W1-001: dry-run uses OpenPosition dict. Live uses metadata + NT Position.

        Returns True when an exit order is submitted, False otherwise.

        QTY-OVERRIDE 2026-04-26 (restored from V2): operator partial-close path
        passes a target qty < full position; without this argument the V3
        signature silently full-closed the leg regardless of operator input.
        Resolution order for the live-mode quantity:
          1. qty_override (if positive) — operator-issued
          2. NT cache position quantity — venue truth
          3. meta.entry_qty / meta.weight × equity / exit_price — strategy intent
          4. PG live_trades qty hint — caps if smaller (avoids over-reducing)
        Plus a make_qty rounding loop so float→Quantity precision can never
        round UP past raw_qty (which would over-reduce).
        """
        iid = self._instrument_ids.get(sym)
        if iid is None:
            return False

        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return False
            # Simulate fill for dry-run
            pnl = self._calc_pnl(pos, exit_price)
            self._equity += pnl
            _new_peak = max(self._peak_equity, self._equity)
            if self._cfg.risk_state_persistence_enabled and _new_peak > self._peak_equity:
                save_peak(self._cfg.nui_strategy_id, _new_peak)
            self._peak_equity = _new_peak
            self._open_positions.pop(sym, None)
            self._last_exit[sym] = AdaptiveTrendV11_NTStrategy._entry_after_from_exit_time(self, bar_ts)

            # Circuit breaker check
            dd = (self._equity - self._peak_equity) / self._peak_equity
            if dd <= -0.25 and not self._halted:
                self._halted = True
                if self._cfg.risk_state_persistence_enabled:
                    save_halted(self._cfg.nui_strategy_id, True)
                log.warning(
                    f"[NT] CIRCUIT BREAKER: equity={self._equity:.2f} "
                    f"peak={self._peak_equity:.2f} dd={dd:.2%} — halting new entries"
                )

            log.info(
                f"[NT] DRY-RUN EXIT: {sym} {pos.direction} "
                f"@ ~{exit_price:.2f} reason={reason} PnL={pnl:+.2f} "
                f"equity={self._equity:.2f}"
            )
            self._nui_report_close(sym, pos, exit_price, pnl)
            if self._pg:
                _pg_close_kwargs = {}
                if self._cfg.pg_nt_position_id_enabled and pos.nt_position_id:
                    _pg_close_kwargs["nt_position_id"] = pos.nt_position_id
                self._pg.log_trade_close(
                    symbol=sym,
                    entry_time_ns=int(pos.entry_time.value),
                    exit_price=exit_price,
                    exit_time_ns=int(bar_ts.value),
                    exit_reason=reason,
                    pnl_pct=pnl / (self._equity - pnl) if (self._equity - pnl) > 0 else 0.0,
                    **_pg_close_kwargs,
                )
            return True
        else:
            # RR-W1-001: Live mode — use NT Position + metadata
            nt_pos, meta = self._get_sym_position_and_metadata(sym)
            if meta is None:
                return False
            side = OrderSide.SELL if meta.direction == "long" else OrderSide.BUY
            pg_qty_hint = self._lookup_pg_open_qty(sym)

            # ── Exit gate (G2 / K-08 NT-core integration) ───────────────
            open_exits = [
                o for o in self.cache.orders_open(
                    strategy_id=self.id, instrument_id=iid,
                )
                if o.side == side
            ]
            if open_exits:
                log.info(
                    f"[NT] EXIT SKIPPED: {sym} reason={reason} — "
                    f"exit already open ({len(open_exits)} order(s))"
                )
                return False

            instrument = self.cache.instrument(iid)
            if instrument is None:
                return False

            if qty_override is not None and qty_override > 0.0:
                raw_qty = float(qty_override)
            else:
                raw_qty = 0.0
                if nt_pos is not None:
                    nt_qty_obj = getattr(nt_pos, "quantity", None)
                    nt_qty = (
                        float(nt_qty_obj.as_double())
                        if hasattr(nt_qty_obj, "as_double")
                        else float(nt_qty_obj or 0.0)
                    )
                    raw_qty = abs(nt_qty)
                if raw_qty <= 0.0:
                    raw_qty = meta.entry_qty if meta.entry_qty > 0 else meta.weight * self._equity / exit_price
                if pg_qty_hint is not None and pg_qty_hint > 0.0 and pg_qty_hint < raw_qty:
                    raw_qty = pg_qty_hint
            raw_qty = float(raw_qty or 0.0)
            if raw_qty <= 0.0:
                return False

            # Floor to size_increment + min_quantity / min_notional gates.
            # See strategies/shared/order_sizing.py — entry path landed
            # 2026-05-03 (commit 63c2d49); extended to exit path 2026-05-04
            # after BABYUSDT stoploss-exit LOT_SIZE rejections (qty=4186.809,
            # step=1.0). The previous defensive iterative loop only fired
            # when make_qty ROUNDED UP past raw_qty — it didn't catch
            # the case where size_precision != size_increment. Helper
            # always rounds DOWN — never sells more than NT thinks we own.
            ref_price = (
                float(meta.entry_price)
                if meta is not None and meta.entry_price is not None
                else float(exit_price)
            )
            qty = quantize_qty_to_step(raw_qty, instrument, price=ref_price)
            if qty is None:
                log.warning(
                    f"[EXIT] {sym} skipped — LOT_SIZE rounding returned None "
                    f"(raw_qty={raw_qty:.8f}, ref_price={ref_price})"
                )
                return False
            qty_value = float(qty.as_double()) if hasattr(qty, "as_double") else float(qty or 0.0)
            if qty_value <= 0.0:
                return False

            order = self.order_factory.market(
                instrument_id=iid,
                order_side=side,
                quantity=qty,
                time_in_force=TimeInForce.IOC,
                tags=[SAFETY_ORDER_TAG],  # I-1: protective exit must never be throttle-dropped
            )
            coid = str(order.client_order_id)
            self._pending_exits[coid] = sym

            # RR-W1-001: HEDGING position_id from NT Position (canonical)
            exit_pid = str(nt_pos.id) if nt_pos is not None else ""
            if not exit_pid:
                exit_pid = self._resolve_position_id_from_cache(iid, meta.direction)
                if exit_pid:
                    log.warning(
                        f"[NT] EXIT position_id resolved from cache for {sym}: {exit_pid}"
                    )
            if exit_pid:
                self.submit_order(order, position_id=PositionId(exit_pid))
            else:
                log.error(
                    f"[NT] EXIT BLOCKED: no position_id for {sym} {meta.direction} "
                    f"reason={reason} — close manually on exchange"
                )
                del self._pending_exits[coid]
                return False

            log.info(
                f"[NT] EXIT SUBMITTED: {sym} {meta.direction} "
                f"reason={reason} coid={coid} pid={exit_pid} qty={qty_value:.8g}"
            )
            return True

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — Data loading
    # ═══════════════════════════════════════════════════════════════════════

    def _load_historical_data(self) -> None:
        """Load historical OHLCV from PostgreSQL to warm up bar buffers."""
        import sys as _sys
        _sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_warmup as _pg_warmup
        except ImportError:
            log.warning("[NT] pg_marketdata not available — no historical warmup")
            return

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[NT] No PG DSN configured — no historical warmup")
            return

        # Build list of DB symbols (Binance futures naming, e.g. 1000PEPE)
        db_symbols = [to_futures_ticker(sym) for sym in self._cfg.universe]
        # Use max of per-symbol limits — warmup fn accepts a single max_bars
        # BTC needs 720, others 480; fetch 720 for all (extras dropped by deque maxlen)
        max_bars = 720

        try:
            warmup_data = _pg_warmup(
                dsn, db_symbols, self._cfg.venue.upper(), self._cfg.timeframe, max_bars
            )
        except Exception as exc:
            log.error(f"[NT] PG historical warmup failed: {type(exc).__name__}: {exc}")
            return

        total_loaded = 0
        for sym in self._cfg.universe:
            db_symbol = to_futures_ticker(sym)
            df = warmup_data.get(db_symbol)
            if df is None or df.empty:
                log.warning(f"[NT] No historical bars for {db_symbol}")
                continue
            buf = self._bar_buffers[sym]
            for _, row in df.iterrows():
                buf.append({
                    "open":   float(row["open"]),
                    "high":   float(row["high"]),
                    "low":    float(row["low"]),
                    "close":  float(row["close"]),
                    "volume": float(row["volume"]),
                    "ts":     pd.Timestamp(int(row["ts_ns"]), unit="ns", tz="UTC"),
                })
            total_loaded += len(df)
            log.info(f"[NT] Loaded {len(df)} historical bars for {sym}")
        log.info(f"[NT] Historical warmup complete: {total_loaded} bars across {len(self._cfg.universe)} symbols")

    def _load_mcap(self, bar_ts: pd.Timestamp) -> pd.DataFrame | None:
        """Load market cap data from PostgreSQL for calibration."""
        import sys as _sys
        _sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_market_caps as _pg_mcap
        except ImportError:
            log.error("[NT] pg_marketdata not available — mcap load failed")
            return None

        dsn = _read_pg_dsn()
        if not dsn:
            log.error("[NT] No PG DSN configured — mcap load failed")
            return None

        try:
            df = _pg_mcap(dsn, limit=10000)
            return df if not df.empty else None
        except Exception as exc:
            log.error(f"[NT] Mcap load failed: {type(exc).__name__}: {exc}")
            return None

    def _load_all_history_for_calibration(self, bar_ts: pd.Timestamp) -> dict[str, pd.DataFrame]:
        """
        Load ALL symbols from PostgreSQL for calibration (matches ccxt load_all_history).

        Returns {sym: DataFrame} with DatetimeIndex covering 365 days.
        This is the FULL DB — 650+ symbols — not just the config universe.
        """
        import sys as _sys
        _sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_for_calibration as _pg_calib
        except ImportError:
            log.warning("[NT] pg_marketdata not available — calibration load failed")
            return {}

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[NT] No PG DSN configured — calibration load failed")
            return {}

        lookback_days = int(getattr(self._cfg, "calibration_lookback_days", 730))
        lookback_ns = int(pd.Timedelta(days=lookback_days).value)
        start_ns    = int(bar_ts.value) - lookback_ns

        try:
            df_all = _pg_calib(
                dsn,
                venue=self._cfg.venue.upper(),
                timeframe=self._cfg.timeframe,
                since_ns=start_ns,
                until_ns=int(bar_ts.value),
            )
        except Exception as exc:
            log.error(f"[NT] PG calibration load failed: {type(exc).__name__}: {exc}")
            return {}

        if df_all.empty:
            return {}

        data: dict[str, pd.DataFrame] = {}
        for (sym, venue), grp in df_all.groupby(["symbol", "venue"]):
            # Prefer Binance venue if duplicates exist
            if sym in data and venue != "BINANCE":
                continue
            g = grp.copy()
            g.index = pd.to_datetime(g["ts_ns"], unit="ns", utc=True)
            data[sym] = g[["open", "high", "low", "close", "volume"]]

        log.info(
            f"[NT] Loaded {len(data)} symbols from PG for calibration "
            f"({len(df_all)} total rows)"
        )
        return data

    def _update_subscriptions_for_plan(self, plan: MonthPlan) -> None:
        """
        After calibration, ensure bar subscriptions cover all symbols in the
        plan + open positions. Subscribe to new symbols, keep existing.
        """
        plan_syms = set()
        for entry in plan.long_plan:
            plan_syms.add(entry[0])
        for entry in plan.short_plan:
            plan_syms.add(entry[0])
        # RR-W1-001: include symbols from cache (live) or dict (dry-run)
        plan_syms.update(self._current_open_position_symbols())
        # Always subscribe BTC for regime computation
        plan_syms.add("BTC")

        bar_spec = BarSpecification(6, BarAggregation.HOUR, PriceType.LAST)

        new_subs = 0
        for sym in plan_syms:
            if sym in self._bar_types:
                continue  # already subscribed
            futures_base = to_futures_ticker(sym)
            iid = InstrumentId.from_str(f"{futures_base}USDT-PERP.BINANCE")
            bar_type = BarType(iid, bar_spec)
            self._bar_types[sym] = bar_type
            self._instrument_ids[sym] = iid
            self._bar_buffers[sym] = deque(maxlen=720 if sym == "BTC" else 480)
            try:
                self.subscribe_bars(bar_type)
                new_subs += 1
                log.info(f"[NT] New subscription: {bar_type} (logical={sym})")
            except Exception as exc:
                log.warning(f"[NT] Failed to subscribe {sym}: {exc}")

            # UPL-1: mark-price subscription for push-driven uPnL
            if self._cfg.mark_price_enabled:
                try:
                    self.subscribe_mark_prices(iid)
                    log.info(f"[NT] New mark-price subscription: {iid} (logical={sym})")
                except Exception as exc:
                    log.warning(f"[NT] mark_price subscribe failed for {sym}: {exc}")

            # B2 leverage: apply current regime leverage for the new symbol.
            if self._cfg.leverage_enabled and self._fr_ready:
                try:
                    lev = self._leverage_for_regime()
                    futures_sym = str(iid.symbol).split("-")[0]
                    set_symbol_leverage(
                        symbol=futures_sym,
                        leverage=lev,
                        margin_type=self._cfg.leverage_margin_type,
                    )
                except FuturesRiskError as exc:
                    log.warning(f"[NT] set_symbol_leverage failed for {sym}: {exc}")
                except Exception as exc:
                    log.warning(f"[NT] set_symbol_leverage unexpected error for {sym}: {exc}")

        if new_subs:
            log.info(f"[NT] Added {new_subs} new bar subscriptions after calibration")

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — Helpers
    # ═══════════════════════════════════════════════════════════════════════

    def _sym_from_bar(self, bar: Bar) -> str | None:
        """Extract logical symbol from bar instrument ID.

        Handles Binance futures naming: 1000PEPEUSDT-PERP.BINANCE → PEPE
        """
        iid_str = str(bar.bar_type.instrument_id)
        # Format: BTCUSDT-PERP.BINANCE → BTC, 1000PEPEUSDT-PERP.BINANCE → 1000PEPE
        base = iid_str.split("USDT")[0] if "USDT" in iid_str else None
        if base is None:
            return None
        # Reverse-map futures symbol to logical name (e.g. 1000PEPE → PEPE)
        logical = from_futures_ticker(base)
        if logical in self._bar_buffers:
            return logical
        return None

    def _sym_from_position(self, position: object) -> str | None:
        """Extract logical symbol from a Nautilus cache position."""
        instrument_id = getattr(position, "instrument_id", None)
        if instrument_id is None:
            return None

        iid_str = str(instrument_id)
        base = iid_str.split("USDT")[0] if "USDT" in iid_str else None
        if base is None:
            return None
        return from_futures_ticker(base)

    def _sym_from_instrument_id(self, instrument_id) -> str | None:
        """Extract logical symbol from a NT instrument_id (cache.order path).

        Used by on_order_canceled / on_order_expired to resolve the symbol
        for cids that were not pre-registered in the shadow maps (future-
        proof against NT-auto-minted cids if this strategy ever adopts
        ``close_position()`` for exits).
        """
        if instrument_id is None:
            return None
        iid_str = str(instrument_id)
        base = iid_str.split("USDT")[0] if "USDT" in iid_str else None
        if base is None:
            return None
        return from_futures_ticker(base)

    def _coerce_position_float(self, value: object) -> float:
        """Best-effort numeric conversion for Nautilus model objects."""
        if value is None:
            return 0.0
        try:
            return float(value)
        except Exception:
            pass

        for attr in ("as_double", "to_double"):
            method = getattr(value, attr, None)
            if callable(method):
                try:
                    return float(method())
                except Exception:
                    pass

        try:
            return float(str(value))
        except Exception:
            return 0.0

    def _resolve_position_id_from_cache(
        self,
        instrument_id,
        direction: str,
    ) -> str:
        """Resolve HEDGING position_id from NT cache for an instrument.

        After a container restart, NT reconciliation assigns venue-generated
        position IDs (e.g. ``BTCUSDT-PERP.BINANCE-LONG``).  This helper
        queries the cache for open positions matching the instrument and
        direction, returning the first valid PositionId string.

        WS-2.1 Stage 3b (2026-05-01): apply the log-truth filter before
        returning a PositionId. Cross-strategy phantoms have NETTING-default
        ids (no strategy prefix) AND are absent from this strategy's
        live_trades log; without this filter they could be returned and
        used by submit_order(position_id=...) to submit a SELL against
        another strategy's real position. See
        docs/RECONCILIATION_ARCHITECTURE.md section 13.

        Returns empty string if no matching ADMITTED position is found.
        """
        if instrument_id is None:
            return ""
        suffix = "LONG" if direction == "long" else "SHORT"
        log_keys = _fetch_log_truth_keys(
            getattr(self, "_pg", None),
            getattr(self._cfg, "nui_strategy_id", "") or "",
        )
        try:
            cache_positions = list(
                self.cache.positions_open(strategy_id=self.id, instrument_id=instrument_id)
            )
            for cp in cache_positions:
                pid_obj = cp.id
                if pid_obj is None:
                    continue
                pid_str = getattr(pid_obj, "value", "") or str(pid_obj)
                if not (pid_str and pid_str.endswith(suffix)):
                    continue
                if not _admit_cache_position(cp, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                    log.warning(
                        f"[AT-V11] log-truth skip cache position for exit: "
                        f"pid={pid_str} dir={direction} -- no strategy prefix "
                        f"and not in live_trades log; refusing to use as "
                        f"submit_order(position_id=...)"
                    )
                    continue
                return pid_str
        except Exception as exc:
            log.warning(f"[NT] _resolve_position_id_from_cache failed: {exc}")
        return ""

    @staticmethod
    def _sequence_from_position_id(position_id: str) -> int:
        """Extract the ATV11 sequence component from a HEDGING PositionId."""
        raw = str(position_id or "")
        try:
            prefix_symbol, sequence, side = raw.rsplit("-", 2)
        except ValueError:
            return 0
        if not prefix_symbol.startswith("ATV11-") or side not in {"LONG", "SHORT"}:
            return 0
        try:
            return int(sequence)
        except ValueError:
            return 0

    def _estimate_recovery_stop(
        self,
        sym: str,
        direction: str,
        entry_price: float,
        alpha: float,
        bar_buffer: list[dict],
    ) -> float:
        """Estimate a safe restart stop when no persisted live stop is available."""
        if entry_price <= 0 or alpha <= 0 or not bar_buffer:
            return entry_price

        probe = OpenPosition(
            symbol=sym,
            direction=direction,
            theta=0.0,
            alpha=alpha,
            L=0,
            is_sharpe=0.0,
            weight=0.0,
            month_key="",
            entry_time=pd.Timestamp.utcnow(),
            entry_price=entry_price,
            stop_level=entry_price,
            bar_buffer=list(bar_buffer),
        )
        try:
            return float(_compute_new_stop(probe, bar_buffer[-1]))
        except Exception:
            return entry_price

    def _estimate_bars_held(self, entry_time: pd.Timestamp, bar_buffer: list[dict]) -> int:
        """Approximate bars held from the warmup buffer after a restart."""
        if not bar_buffer:
            return 0

        count = 0
        for bar in bar_buffer:
            try:
                bar_ts = pd.Timestamp(bar["ts"])
                if bar_ts.tzinfo is None:
                    bar_ts = bar_ts.tz_localize("UTC")
                if bar_ts > entry_time:
                    count += 1
            except Exception:
                continue
        return count

    def _entry_after_from_exit_time(self, exit_time: pd.Timestamp) -> pd.Timestamp:
        """Convert an exit timestamp into the next allowed entry timestamp."""
        try:
            cooldown = pd.Timedelta(str(getattr(self._cfg, "timeframe", "6h")))
        except Exception:
            cooldown = pd.Timedelta(hours=6)
        return exit_time + cooldown

    def _recover_open_positions_from_cache(self) -> None:
        """Rebuild position metadata from Nautilus cache on restart.

        RR-W1-001: Creates mixin metadata entries (not OpenPosition) for
        live mode. Uses on_load legacy data for v1→v2 upgrade.
        """
        if self._cfg.dry_run:
            return
        # Skip if mixin already has metadata (on_load v2 restored it)
        if self.open_metadata_count > 0:
            return

        cache = getattr(self, "cache", None)
        if cache is None:
            return

        try:
            cache_positions = list(cache.positions_open(venue=None, instrument_id=None, strategy_id=self.id))
        except TypeError:
            try:
                cache_positions = list(cache.positions_open(strategy_id=self.id))
            except Exception as exc:
                log.warning(f"[NT] Restart recovery skipped: cache query failed ({exc})")
                return
        except Exception as exc:
            log.warning(f"[NT] Restart recovery skipped: cache query failed ({exc})")
            return

        if not cache_positions:
            return

        # WS-2.1 audit C1 (2026-05-01): apply log-truth filter to STARTUP
        # recovery loop. Without this, a cross-strategy phantom in cache
        # at boot time becomes _open_positions[sym] AND seeds nt_position_id
        # at line 3800 -- subsequent submit_order(position_id=...) would
        # then route a SELL against another strategy's real venue position.
        # This is the same gate the bridge L3 and the per-exit
        # _resolve_position_id_from_cache fallback already use; without it
        # here, the primary recovery path is the unprotected vector.
        log_keys = _fetch_log_truth_keys(
            getattr(self, "_pg", None),
            getattr(self._cfg, "nui_strategy_id", "") or "",
        )
        admitted_positions = []
        for cp in cache_positions:
            if _admit_cache_position(cp, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                admitted_positions.append(cp)
            else:
                pid_str = getattr(getattr(cp, "id", None), "value", "") or str(getattr(cp, "id", ""))
                log.warning(
                    f"[NT] log-truth skip cache position during startup recovery: "
                    f"pid={pid_str} -- no strategy prefix and not in live_trades log; "
                    f"refusing to seed _open_positions"
                )
        cache_positions = admitted_positions
        if not cache_positions:
            return

        recovered = 0
        recovered_pid_sequence = 0
        for cache_pos in cache_positions:
            sym = AdaptiveTrendV11_NTStrategy._sym_from_position(self, cache_pos)
            if not sym:
                continue

            signed_qty = AdaptiveTrendV11_NTStrategy._coerce_position_float(
                self,
                getattr(cache_pos, "signed_qty", 0.0),
            )
            qty = abs(signed_qty)
            if qty <= 0:
                qty = abs(AdaptiveTrendV11_NTStrategy._coerce_position_float(
                    self,
                    getattr(cache_pos, "quantity", 0.0),
                ))
            if qty <= 0:
                continue

            direction = "short" if signed_qty < 0 else "long"
            plan = self._current_plan
            plan_entry = None
            if plan:
                plan_list = plan.short_plan if direction == "short" else plan.long_plan
                plan_entry = next((t for t in plan_list if t[0] == sym), None)

            theta = 0.0
            alpha = ALPHA_FLOOR
            L = 0
            is_sharpe = 0.0
            if plan_entry:
                _, theta, alpha, L, is_sharpe = plan_entry[:5]

            entry_price = AdaptiveTrendV11_NTStrategy._coerce_position_float(
                self,
                getattr(cache_pos, "avg_px_open", 0.0),
            )
            if entry_price <= 0:
                continue

            entry_time_ns = getattr(cache_pos, "ts_opened", 0)
            try:
                entry_time = pd.Timestamp(int(entry_time_ns), unit="ns", tz="UTC")
            except Exception:
                entry_time = pd.Timestamp.utcnow(tz="UTC")

            bar_buffer = list(self._bar_buffers.get(sym, []))
            stop_level = AdaptiveTrendV11_NTStrategy._estimate_recovery_stop(
                self,
                sym,
                direction,
                entry_price,
                float(alpha or ALPHA_FLOOR),
                bar_buffer,
            )
            bars_held = AdaptiveTrendV11_NTStrategy._estimate_bars_held(self, entry_time, bar_buffer)
            weight = 0.0
            if plan is not None:
                raw_weight = getattr(plan, "w_short", 0.0) if direction == "short" else getattr(plan, "w_long", 0.0)
                weight = float(raw_weight or 0.0)

            # Recover HEDGING PositionId from NT cache so exits can
            # route to the correct position after a container restart.
            # NT reconciliation assigns venue-generated IDs (e.g.
            # "BTCUSDT-PERP.BINANCE-LONG") which replace the original
            # custom IDs ("ATV11-BTC-1-LONG"). Both formats are valid
            # — the Binance adapter only checks the -LONG/-SHORT suffix.
            recovered_pid = ""
            try:
                pid_obj = cache_pos.id
                if pid_obj is not None:
                    recovered_pid = getattr(pid_obj, "value", "") or str(pid_obj)
            except Exception as exc:
                log.warning(f"[NT] cache_pos.id extraction failed for {sym}: {exc}")
            if not recovered_pid:
                recovered_pid = self._resolve_position_id_from_cache(
                    getattr(cache_pos, "instrument_id", None), direction,
                )
                if recovered_pid:
                    log.info(f"[NT] Resolved position_id from cache for {sym}: {recovered_pid}")
            recovered_pid_sequence = max(
                recovered_pid_sequence,
                self._sequence_from_position_id(recovered_pid),
            )

            if self._cfg.dry_run:
                pos = OpenPosition(
                    symbol=sym,
                    direction=direction,
                    theta=float(theta or 0.0),
                    alpha=float(alpha or ALPHA_FLOOR),
                    L=int(L or 0),
                    is_sharpe=float(is_sharpe or 0.0),
                    weight=weight,
                    month_key=entry_time.strftime("%Y-%m"),
                    entry_time=entry_time,
                    entry_price=entry_price,
                    stop_level=stop_level,
                    entry_qty=qty,
                    bar_buffer=bar_buffer,
                    bars_held=bars_held,
                    nt_position_id=recovered_pid,
                )
                self._open_positions[sym] = pos
            else:
                # RR-W1-001: live recovery uses mixin metadata
                meta = _S6EntryMetadata(
                    symbol=sym,
                    direction=direction,
                    theta=float(theta or 0.0),
                    alpha=float(alpha or ALPHA_FLOOR),
                    L=int(L or 0),
                    is_sharpe=float(is_sharpe or 0.0),
                    weight=weight,
                    month_key=entry_time.strftime("%Y-%m"),
                    entry_price=entry_price,
                    entry_time=entry_time,
                    stop_level=stop_level,
                    entry_qty=qty,
                    equity_at_entry=self._equity,
                    bar_buffer=bar_buffer,
                    bars_held=bars_held,
                )
                self.attach_metadata(recovered_pid, meta)
            self._entered_this_month.add(sym)
            recovered += 1

            log.info(
                f"[NT] RECOVERED OPEN POSITION: {sym} {direction} "
                f"qty={qty:.4f} entry={entry_price:.4f} stop={stop_level:.4f} "
                f"pid={recovered_pid or '(none)'}"
            )

        if recovered:
            # Advance _pid_sequence past any recovered positions so new
            # entries don't collide with existing HEDGING PositionIds.
            self._pid_sequence = max(self._pid_sequence, recovered_pid_sequence)
            log.info(
                f"[NT] Restart recovery restored {recovered} open position(s) "
                f"from Nautilus cache (pid_sequence={self._pid_sequence})"
            )

    def _calc_pnl(self, pos, exit_price: float) -> float:
        """Calculate PnL for a position exit using equity at entry time.

        Accepts OpenPosition (dry-run) or _S6EntryMetadata (live).
        Both expose: equity_at_entry, entry_qty, entry_price, weight, direction.
        """
        equity_at_entry = pos.equity_at_entry if pos.equity_at_entry > 0 else self._cfg.initial_equity
        if pos.entry_qty > 0:
            qty = pos.entry_qty
            notional = pos.entry_qty * pos.entry_price
        else:
            notional = pos.weight * equity_at_entry
            qty = notional / pos.entry_price

        fee_cost = 2 * FEE_RATE * notional
        if pos.direction == "long":
            gross_pnl = (exit_price - pos.entry_price) * qty
        else:
            gross_pnl = (pos.entry_price - exit_price) * qty
        return gross_pnl - fee_cost

    # ═══════════════════════════════════════════════════════════════════════
    # PRIVATE — NautilusUI integration
    # ═══════════════════════════════════════════════════════════════════════

    def _init_nui(self) -> None:
        """Initialize NautilusUI SDK if configured."""
        if not self._cfg.nui_db_path:
            return

        sdk = _try_import_sdk()
        if sdk is None:
            log.info("[NT] NautilusUI SDK not available — dashboard disabled")
            return

        try:
            self._nui_sdk = sdk
            try:
                runtime_account_ids = {
                    str(account.id).strip()
                    for account in self.cache.accounts()
                    if getattr(account, "id", None) is not None
                    and str(account.id).strip()
                }
            except Exception:
                runtime_account_ids = set()
            runtime_account_id = (
                next(iter(runtime_account_ids))
                if len(runtime_account_ids) == 1
                else ""
            )
            # NautilusUIClient is a dataclass — strategy_id and display_name are required
            from strategies.shared.capital_policy import legacy_initial_equity_client_kwargs
            self._nui_client = sdk.NautilusUIClient(
                strategy_id    = self._cfg.nui_strategy_id,
                display_name   = self._cfg.nui_display_name,
                version        = self._cfg.nui_version,
                mode           = self._cfg.nui_mode,
                db_path        = self._cfg.nui_db_path,
                trades_db_path = self._cfg.trades_db_path,
                venue          = "BINANCE",
                poll_interval_s = getattr(self._cfg, 'nui_heartbeat_interval_m', 3) * 60,
                account_type = "futures",
                runtime_account_id = runtime_account_id,
                runtime_declared_position_mode = str(
                    getattr(self.config, "oms_type", "") or "",
                ).strip().upper(),
                runtime_position_mode_source = "runner_config",
                runtime_nt_strategy_id = str(self.id),
                **legacy_initial_equity_client_kwargs(self._cfg),
            )

            # actor=self auto-wires SDK default handlers for force_exit,
            # reduce_position, resubmit_order via NT primitives. Custom
            # callback below overwrites the force_exit default.
            self._nui_client.register(actor=self)
            from strategies.shared.nui_pg_wiring import seed_strategy_config_metadata
            seed_strategy_config_metadata(self._nui_client, self._cfg)
            # Capability flags: enable only controls that this strategy enforces.
            self._nui_client.set_metadata("cap_pause_entries", "true")
            self._nui_client.set_metadata("cap_pair_locks", "true")
            self._nui_client.set_metadata("cap_force_exit_all", "true")
            # NT-V3 item 51-C/a: KILL SWITCH /risk/set-state was 409'ing because
            # cap_reset_halt was unset. Bridge actor routes the state change
            # into circuit_breaker; only the capability flag was missing.
            self._nui_client.set_metadata("cap_reset_halt", "true")
            # Phase 15 M-CL3: force_exit is delivered over the in-process msgbus
            # (commands.exec.{sid}), NOT the SDK-daemon callback path (the daemon
            # excludes force_exit from its claim query). Install the shared
            # command-lifecycle subscriber with our custom handler so each close
            # is cmd:<id>-tagged and the CommandProjection owns completion. Install
            # LAST in this try so a set_config/set_metadata failure (which routes to
            # the except below and nulls _nui_client) can never leave a live
            # subscription bound to a now-null client (every force_exit would then
            # resolve to manual_action_required with no visible install error).
            from strategies.shared.command_lifecycle import install_command_lifecycle
            install_command_lifecycle(
                self,
                nui_client=self._nui_client,
                force_exit_handler=self._handle_force_exit_command,
            )
            log.info(f"[NT] NautilusUI registered: {self._cfg.nui_strategy_id}")
        except Exception as exc:
            log.warning(f"[NT] NautilusUI init failed: {exc}")
            self._nui_client = None

    def _init_pg(self) -> None:
        """Initialize PostgreSQL trade writer (W2-004). Graceful fallback."""
        try:
            from sdk.pg_trade_writer import PgTradeWriter
            self._pg = PgTradeWriter(
                strategy_id=self._cfg.nui_strategy_id,
                venue=self._cfg.venue.upper(),
            )
            self._pg.connect()
            if self._pg.connected:
                log.info(f"[NT][PG] Trade writer enabled for {self._cfg.nui_strategy_id}")
            else:
                log.info("[NT][PG] No PG DSN configured — trade writer disabled")
                self._pg = None
        except ImportError:
            log.info("[NT][PG] pg_trade_writer module not available — trade writer disabled")
            self._pg = None
        except Exception as exc:
            log.warning(f"[NT][PG] Init failed: {exc} — trade writer disabled")
            self._pg = None

    def _nui_heartbeat(self) -> None:
        """Send heartbeat + equity + poll log to NautilusUI via SDK poll()."""
        if self._nui_client is None:
            return
        # RR-W1-003: refresh equity from NT cache before reporting
        equity = self._current_equity()
        dd_pct = 0.0
        if self._peak_equity > 0:
            dd_pct = (equity - self._peak_equity) / self._peak_equity
        regime = self._current_plan.regime_state if self._current_plan else "?"
        # UPL-1: live uPnL sourced from push-driven mark-price cache.
        # Replaces the hardcoded 0.0 that made the dashboard UPNL panel
        # appear stuck — see bug thread S952/S955/S961.
        try:
            open_pnl = self._compute_open_upnl()
        except Exception:
            open_pnl = 0.0
        self._publish_nui_leg_overlays()
        try:
            self._nui_client.poll(
                equity=equity,
                open_pnl=open_pnl,
                open_positions=self._get_open_count(),
                drawdown_pct=dd_pct,
                extra=f"regime={regime}  dd={dd_pct*100:+.1f}%  uPnL={open_pnl:+.2f}",
            )
        except Exception:
            pass

    # ── Operator force_exit (restored from V2 — was dropped during NUI V3 cutover) ──

    # ── PG truth-side helpers (restored from V2 2026-04-26) ───────────────
    # _fetch_pg_open_trade_rows + _lookup_pg_open_qty form the cross-check
    # path used by _submit_exit's qty resolution. Without them the exit
    # quantity falls back to NT cache + meta.entry_qty only, which silently
    # over-reduces when PG has been corrected for partial fills the cache
    # didn't see.

    def _fetch_pg_open_trade_rows(self) -> list[tuple[str, str, float, float]]:
        """Best-effort open rows from PG for overlay fallback.

        Returns tuples: (symbol, direction, entry_price, qty).
        """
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
        target = str(sym or "").upper().strip()
        if not target:
            return None
        for row_sym, _direction, _entry_price, qty in self._fetch_pg_open_trade_rows():
            if row_sym == target and qty > 0.0:
                return qty
        return None

    def _resolve_operator_exit_price(self, sym: str) -> float | None:
        """Resolve a safe operator exit price from live buffers/cache."""
        try:
            bars = self._bar_buffers.get(sym)
            if bars:
                px = float(bars[-1]["close"])
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        try:
            nt_pos, meta = self._get_sym_position_and_metadata(sym)
            if nt_pos is not None:
                px = float(getattr(nt_pos, "avg_px_open", 0.0) or 0.0)
                if np.isfinite(px) and px > 0.0:
                    return px
            if meta is not None:
                px = float(getattr(meta, "entry_price", 0.0) or 0.0)
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is not None:
                try:
                    px = float(getattr(pos, "entry_price", 0.0) or 0.0)
                    if np.isfinite(px) and px > 0.0:
                        return px
                except Exception:
                    pass
        return None

    def _handle_force_exit_command(self, payload: dict, command_id: int | None = None) -> int:
        """NautilusUI callback for force-exit — delegates to the central
        ``NautilusUIClient.close_position`` / ``close_all_positions`` API.

        Direction is resolved from PG ``live_trades.pos_dir`` inside the
        SDK helper. The strategy's own ``_submit_exit`` remains for
        strategy-driven exits (regime stops, trailing exits) and is not
        consulted here, so operator force-exits land via the same
        PG-routed path used by every other strategy.

        Phase 15 M-CL3: installed on the in-process ``commands.exec.{sid}`` msgbus
        subscription (NOT the dead SDK-daemon callback path). ``command_id`` is
        threaded into every close so each order is tagged ``cmd:<id>`` and the
        CommandProjection completes the command from REAL position-flat events.
        Returns the number of close orders submitted (the lifecycle treats 0 →
        ``manual_action_required``; an exception → ``manual_action_required`` with
        the error). NEVER writes a terminal lifecycle for a tagged submit.
        """
        # Null-client guard (Phase 15 M-CL3, mirrors S11's C1 guard): if the NUI
        # client failed to initialize we cannot resolve pos_dir from PG
        # live_trades — refuse LOUDLY so the lifecycle marks the command
        # manual_action_required and the operator sees an actionable error,
        # rather than crashing on a None attribute access. Restart restores it.
        if self._nui_client is None:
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
        # PG-based; handles single AND 'all', spot AND futures) so the
        # protective-order cancel below survives a submit failure, is not racy
        # with the close fill flattening the position, and — critically on this
        # HEDGING strategy — cancels ONLY the closed position's stop, never a
        # sibling position's stop on the same instrument (R1 C1).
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
                log.error(f"[CMD] force_exit ALL failed: {exc}")
                raise
            log.info(f"[CMD] force_exit ALL submitted={n}")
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
                reduce_only=True,
                command_id=command_id,
            )
        except Exception as exc:
            log.error(f"[CMD] force_exit {raw_tid} failed: {exc}")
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
        log.info(f"[CMD] force_exit submitted=1 tradeid={raw_tid}")
        return 1

    def _nui_report_open(
        self,
        sym: str,
        pos,
        *,
        nt_position_id: str | None = None,
        opening_order_id: str | None = None,
        account_id: str | None = None,
        declared_position_mode: str | None = None,
        position_mode_source: str | None = None,
        instrument_id: str | None = None,
        nt_strategy_id: str | None = None,
    ) -> None:
        if self._nui_client is None:
            return
        try:
            self._nui_client.report_open_trade(
                symbol=sym,
                direction=pos.direction,
                entry_price=pos.entry_price,
                nt_position_id=nt_position_id,
                opening_order_id=opening_order_id,
                account_id=account_id,
                declared_position_mode=declared_position_mode,
                position_mode_source=position_mode_source,
                instrument_id=instrument_id,
                nt_strategy_id=nt_strategy_id,
            )
        except Exception:
            pass

    def _nui_report_close(self, sym: str, pos, exit_price: float, pnl: float) -> None:
        if self._nui_client is None:
            return
        try:
            self._nui_client.report_closed_trade(
                symbol=sym,
                direction=pos.direction,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                pnl=pnl,
            )
        except Exception:
            pass
