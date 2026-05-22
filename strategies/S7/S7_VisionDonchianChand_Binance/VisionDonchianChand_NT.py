# ──────────────────────────────────────────────────────────────────────────
# SL BackTest copy — ADAPTED to the SL harness (SL-13) 2026-05-11.
# Source: Nautilus_Strategies/strategies/S1/S1_VisionDonchian_Binance/
#         VisionDonchianV1_2_NT.py @ commit 748248a (2026-05-03).
# Live container: nt-v3-s1-vd-v12-bidir (USDT-M Futures, 1h, long bull + short bear).
#
# Adaptation applied (VDV1C / SL-12 template — see VisionDonchianV1C_SLBT.py
# for the canonical comment block):
#   • SLGateMixin inheritance (SLGateMixin, Strategy) — V1.2 doesn't use
#     PositionMetadataMixin in the live source (long+short dict-based).
#   • cfg + on_start + on_bar + entry-path + exit-bypass + SQLite preload
#     pattern same as SL-12. Short leg's entry path gets _sl_entry_blocked
#     too; size-mult is cached but short_mult consumption deferred until
#     the next iteration.
#
# Smoke validated 2026-05-11: SL-13 CFG-0 W1 Sharpe=14.276 / 408 trades
# (suspicious — 336 positions open at window end; short-exit semantics
# need a follow-up audit before relying on numbers).
#
# DO NOT edit the live source via this file.
# ──────────────────────────────────────────────────────────────────────────
# ruff: noqa: ERA001
# G10 — ERA001 waived: the `# PnL: direction-aware` style comments in this
# module are section headers, not commented-out code. Ruff false-positives
# on the colon-separated identifier.
from __future__ import annotations

"""
VisionDonchianV1_2_NT.py — V1.2: Short Leg for Bear Regimes (C/D).

Extends V1C with reverse Donchian short entries during bear market regimes.
V1C is long-only and force-exits + blocks all entries when BTC < SMA200.
V1.2 keeps longs in bull (A/B) and adds shorts in bear (C/D).

Architecture delta vs V1C:
  - G1 split: bear → force-exit LONGS + unlock SHORT entries (not blanket shutdown)
  - Reverse Donchian short signal: close < min(close[t-N..t-1])
  - Inverted ATR trailing stop for shorts: close >= trough × (1 + stop_fraction)
  - Short Donchian mid exit: close > dc_mid
  - Separate max_short_trades capacity
  - Short leverage: configurable per regime C/D
  - OpenPosition gains direction field ("long" / "short")
  - G2 funding for shorts: block when funding very NEGATIVE (crowded shorts)

Backtesting target periods:
  - 2022 full year (extended bear — primary validation)
  - 2018-2019 if data available
  - Regime C and D sub-periods isolated

Signal (Donchian breakout):
  Long entry:  close[t] > max(close[t-N..t-1])     where N=donchian_n (50 days)
  Short entry: close[t] < min(close[t-N..t-1])     where N=short_donchian_n (configurable)
  Long exit:   close[t] < mid  OR  close <= peak × (1 - stop_frac)
  Short exit:  close[t] > mid  OR  close >= trough × (1 + stop_frac)

Regime behavior:
  State A (Bull+Stable):  longs only, 3.0× leverage
  State B (Bull+Chaotic): longs only, 1.5× leverage
  State C (Bear+Stable):  shorts only, short_leverage_c leverage
  State D (Bear+Chaotic): shorts only, short_leverage_d leverage

DO NOT CHANGE without full WF revalidation:
  - Long signal params: N=1200, ATR_LEN=72, ATR_MULT=3.5, STOPLOSS=0.20
  - BTC_SMA_BARS=4800, FUNDING_PCT=0.99, FUNDING_PERSIST=6
  - Wilder ATR alpha = 1/ATR_LEN (never 2/(ATR_LEN+1))
"""

# ═══════════════════════════════════════════════════════════════════════════
# SECTION A — Health
# ═══════════════════════════════════════════════════════════════════════════
import time as _time
from pathlib import Path as _Path

HEALTH_FILE  = _Path("/tmp/vdc_chand_1h_health")
MAX_AGE_SECS = 7200

def heartbeat() -> None:
    HEALTH_FILE.write_text(str(_time.time()))

def is_alive() -> bool:
    try:
        return _time.time() - float(HEALTH_FILE.read_text()) < MAX_AGE_SECS
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════════════════
# SECTION B — Config
# ═══════════════════════════════════════════════════════════════════════════
from dataclasses import field

from nautilus_trader.config import StrategyConfig


class VisionDonchianV1_2_Chand_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """
    Configuration for VisionDonchian V1.2 — Long + Short (bear regime).
    Extends V1C config with short-specific parameters.
    """

    # ── Universe ─────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()
    venue:    str = "binance"
    timeframe: str = "1h"

    # ── DB paths ─────────────────────────────────────────────────────────
    db_path:        str = ""
    funding_db_path: str = ""
    trades_db_path: str = ""
    preload_end_ts_ns: int | None = None
    fixed_regime_state: str = ""
    fixed_regime_leverage: float = 0.0
    funding_gate_contract: dict[str, dict[str, float]] | None = None

    g9_mode: str = "rolling"
    g9_monthly_universes: dict | None = None

    # ── Execution ────────────────────────────────────────────────────────
    initial_equity: float = 1000.0
    dry_run:        bool  = True

    # ── Long Donchian signal (immutable — WF validated) ──────────────────
    donchian_n:  int   = 1200
    atr_len:     int   = 72
    atr_mult:    float = 3.5
    stoploss:    float = 0.20
    fee:         float = 0.0005

    # ── Short Donchian signal ────────────────────────────────────────────
    short_donchian_n:  int   = 1200    # Separate N for short breakdowns (default same as long)
    short_atr_mult:    float = 3.5     # ATR multiplier for short stops
    short_stoploss:    float = 0.20    # Hard floor for short stop fraction

    # ── Chandelier exit (short variant of V1.2) ──────────────────────────
    # SLBT (2026-05-12): Chandelier short stop tracks a rolling-low anchor
    # rather than the all-time trough. Stops trigger when price recovers
    # above (rolling_low + ATR × multiplier). More responsive to recent
    # action than the ATR-trail-on-trough used in the main V1.2 SLBT.
    chandelier_lookback_bars: int   = 22    # 22-bar rolling low (≈Tuschar Chande default)
    chandelier_atr_mult:      float = 3.0   # ATR multiplier for the volatility cushion

    # ── G1: BTC SMA regime ───────────────────────────────────────────────
    btc_sma_bars: int = 4800

    # ── G2: Funding crowding ─────────────────────────────────────────────
    funding_pct:         float = 0.99
    funding_persist:     int   = 6
    funding_tight_pct:   float = 0.95
    funding_rolling_win: int   = 2000

    # G2 short: block shorts when funding is very negative (crowded shorts)
    short_funding_pct:       float = 0.01   # Block if funding < 1st percentile
    short_funding_tight_pct: float = 0.05   # Tighten to 5th percentile

    # ── Capacity ─────────────────────────────────────────────────────────
    max_open_trades:  int = 10    # Max long positions
    max_short_trades: int = 5     # Max short positions

    # ── RC1: Minimum history age filter ──────────────────────────────────
    min_history_months: int = 12

    # ── G7: Volume-sorted deferred signal buffer ─────────────────────────
    g7_volume_sort: bool = False

    # ── Capital allocation ────────────────────────────────────────────────
    leverage_buffer: float = 0.20

    # ── G9: Volume universe ──────────────────────────────────────────────
    min_daily_notional_usdt: float = 1_000_000.0
    volume_lookback_days:    int   = 30

    # ── Regime leverage — LONGS (bull regimes A/B) ───────────────────────
    leverage_a: float = 3.0
    leverage_b: float = 1.5
    leverage_c: float = 1.5   # Not used for longs in V1.2 (longs blocked in bear)
    leverage_d: float = 1.0   # Not used for longs in V1.2

    # ── Regime leverage — SHORTS (bear regimes C/D) ──────────────────────
    short_leverage_c: float = 1.5   # Bear + Stable
    short_leverage_d: float = 3.0   # Bear + Chaotic: aggressive — crash = short profits

    max_leverage: float = 3.0

    # ── Bear persistence filter ──────────────────────────────────────────
    # Require N consecutive bear-regime DAYS before unlocking short entries.
    # Filters false signals from brief bull-market corrections that briefly
    # dip BTC below SMA200 then bounce back.  Set to 0 to disable.
    bear_persist_days: int = 14  # S6c sweep: 14d best (short PnL +$6,142 vs 5d +$3)

    # ── Regime ATR params ────────────────────────────────────────────────
    regime_sma_bars:      int   = 4800
    regime_atr_bars:      int   = 168
    regime_vol_threshold: float = 0.40
    regime_atr_hist_bars: int   = 8760

    # ── F1: Per-pair SMA trend gate for shorts ─────────────────────────
    # Only short when pair close < pair EMA(N).  Prevents shorting pairs
    # that are still in an uptrend (dead-cat bounce in a bull correction).
    # Uses EMA (not SMA) for memory efficiency — converges after ~2×N bars.
    short_pair_sma_bars: int = 4800   # 200 days at 1h — same as BTC SMA
    short_pair_sma_gate: bool = True  # Toggle for filter sweep (S1)

    # ── F2: BTC momentum direction gate for shorts ──────────────────────
    # Only short when BTC close < BTC close N bars ago (7-day momentum).
    # Prevents shorts during brief bear-regime blips when BTC is still rising.
    btc_momentum_bars: int = 168      # 7 days at 1h
    btc_momentum_gate: bool = False   # Toggle for filter sweep (S2)

    # ── F5: Max hold duration for shorts ────────────────────────────────
    # Crypto bear trends are sharp and fast — holding shorts too long
    # allows the inevitable bounce to wipe gains.
    short_max_hold_hours: int = 168   # 7 days — force exit
    short_max_hold_gate: bool = False # Toggle for filter sweep (S5)

    # ── Altcoin short universe filter ────────────────────────────────────
    # Minimum market cap rank for short candidates (lower = larger cap).
    # Shorting illiquid micro-caps is dangerous — restrict to liquid alts.
    short_min_daily_notional_usdt: float = 2_000_000.0  # 2× the long threshold

    # ── Risk state persistence (P02 / G4) ────────────────────────────────
    # When True, _peak_equity is persisted to Redis so that container
    # restarts do not reset the drawdown HWM baseline. Default False;
    # flag-gated per-strategy for independent canaries.
    risk_state_persistence_enabled: bool = False

    # ── SLBT (SL BackTest adaptation, 2026-05-11) ───────────────────────
    # Same template as VDV1C (SL-12). See file header.
    backtest_mode: bool = False
    g1_enabled:           bool = True
    g2_enabled:           bool = False
    g9_enabled:           bool = True
    rc1_enabled:          bool = False
    g2_ho_enabled:        bool = False
    g9_liq_enabled:       bool = False
    s13_enabled:          bool = False
    s14_enabled:          bool = False
    reg_v11_enabled:      bool = False
    vscore_enabled:       bool = False
    gamma_enabled:        bool = False
    gvwap_macro_enabled:  bool = False
    gvwap_dev_enabled:    bool = False
    gvwap_width_enabled:  bool = False
    g2_thresholds:        dict | None = None
    g2_fail_mode:         str  = "closed"
    sl_candles_db_path:   str  = ""

    # ── NautilusUI ───────────────────────────────────────────────────────
    nui_db_path:      str = ""
    nui_strategy_id:  str = "s7_visiondonchand_binance_nt"
    nui_display_name: str = "S7 VisionDonchianChand"
    nui_version:      str = "1.2.0"
    nui_mode:         str = "live"
    nui_heartbeat_interval_m: int = 3
    # AUD-035 fleet remediation 2026-05-22: run.py:667-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True

    # ── Production runtime ────────────────────────────────────────────────
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S7-VDC-"
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"

    # ── UPL-1 + B2 dynamic leverage + NTI-F1 HEDGING PID ────────────────
    # mark_price_enabled: subscribe to @markPrice@1s stream and prefer the
    #   pushed mark over last-close when computing uPnL. Fixes the "stuck
    #   UPNL" class of bugs and tightens _current_equity accuracy.
    # leverage_enabled: call Binance /fapi/v1/leverage (+ marginType) on
    #   every regime transition. Keeps exchange-side leverage in lock-step
    #   with the strategy's notional sizing model (long + short legs).
    # leverage_margin_type: ISOLATED | CROSSED. ISOLATED is safer for
    #   multi-strategy sub-accounts (per-symbol margin pool).
    # pg_nt_position_id_enabled: thread nt_position_id through pg_dual_write
    #   calls so the PG trades table can join to NT's PositionId.
    mark_price_enabled: bool = True
    leverage_enabled: bool = True
    leverage_margin_type: str = "ISOLATED"
    pg_nt_position_id_enabled: bool = True


# ═══════════════════════════════════════════════════════════════════════════
# SECTION C — Constants & Data Types
# ═══════════════════════════════════════════════════════════════════════════
import json
import logging
import math
import os
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import numpy as np
import pandas as pd

from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.common.events import TimeEvent
from nautilus_trader.model.data import Bar, BarSpecification, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import (
    BarAggregation,
    OrderSide,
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
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, PositionId
from nautilus_trader.model.objects import Price
from nautilus_trader.trading.strategy import Strategy

from strategies.shared.log_truth import (
    admit_cache_position as _admit_cache_position,
    fetch_log_truth_keys as _fetch_log_truth_keys,
)

# Per-strategy prefix tokens for log-truth admission. Narrowing the fleet-wide
# default prevents cross-strategy phantom adoption (e.g. V1.2 admitting an
# AT-V11 or ns4dca cache position that happens to carry a generic prefix).
_STRATEGY_PREFIX_TOKENS = frozenset({"S1-", "S1V12-", "VISION", "-EXTERNAL"})

from strategies.shared.order_sizing import quantize_qty_to_step
from strategies.shared.futures_risk import (
    FuturesRiskError,
    configure as _fr_configure,
    get_strategy_equity,
    set_symbol_leverage,
)
from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.risk_state import load_peak, save_peak
from strategies.shared.trade_logging import record_open

from strategies.shared.boot_checks import assert_bnb_burn_disabled
from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.order_lifecycle_mixin import OrderLifecycleMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin

log = logging.getLogger(__name__)


def _read_pg_dsn() -> str:
    from pathlib import Path as _Path2
    secret = _Path2("/run/secrets/pg_strategy_dsn")
    if secret.exists():
        try:
            val = secret.read_text().strip()
            if val:
                return val
        except (OSError, PermissionError):
            pass
    dsn_file = os.environ.get("POSTGRES_DSN_FILE", "")
    if dsn_file:
        try:
            val = _Path2(dsn_file).read_text().strip()
            if val:
                return val
        except OSError:
            pass
    return os.environ.get("POSTGRES_DSN", "")


def _read_binance_credentials() -> tuple[str, str, str]:
    """Resolve Binance futures API credentials for B2 dynamic leverage.

    Resolution order:
      1. Docker secrets /run/secrets/binance_api_{key,secret}
         (or legacy /run/secrets/binance_demo_api_{key,secret})
      2. Env var BINANCE_API_KEY / BINANCE_API_SECRET
    base_url defaults to production fapi; override via BINANCE_FAPI_BASE_URL.
    Returns ("","","") if nothing is available — leverage configuration is
    then SKIPPED so the strategy can still boot in dry-run/backtest.
    """
    from pathlib import Path as _Path3

    def _read_first(candidates: list[str]) -> str:
        for name in candidates:
            p = _Path3(f"/run/secrets/{name}")
            if p.exists():
                try:
                    v = p.read_text().strip()
                    if v:
                        return v
                except (OSError, PermissionError):
                    pass
        return ""

    api_key = _read_first(["binance_api_key", "binance_demo_api_key"])
    api_secret = _read_first(["binance_api_secret", "binance_demo_api_secret"])
    if not api_key:
        api_key = os.environ.get("BINANCE_API_KEY", "")
    if not api_secret:
        api_secret = os.environ.get("BINANCE_API_SECRET", "")
    base_url = os.environ.get("BINANCE_FAPI_BASE_URL", "https://fapi.binance.com")
    return api_key, api_secret, base_url


class _NullNUIClient:
    def register(self, *args, **kwargs) -> None: return None
    def unregister(self, *args, **kwargs) -> None: return None
    def log(self, *args, **kwargs) -> None: return None
    def poll(self, *args, **kwargs) -> None: return None
    def queue_notification(self, *args, **kwargs) -> None: return None
    def report_open_trade(self, *args, **kwargs) -> None: return None
    def report_closed_trade(self, *args, **kwargs) -> None: return None
    def set_config(self, *args, **kwargs) -> None: return None
    def set_metadata(self, *args, **kwargs) -> None: return None
    def set_command_callback(self, *args, **kwargs) -> None: return None


BLACKLIST = frozenset(["LUNA", "LUNC", "USTC", "BNB"])

_FUTURES_SYMBOL_MAP: dict[str, str] = {
    "PEPE":   "1000PEPE",
    "BONK":   "1000BONK",
    "SHIB":   "1000SHIB",
    "FLOKI":  "1000FLOKI",
    "SATS":   "1000SATS",
    "LUNC":   "1000LUNC",
    "XEC":    "1000XEC",
    "RATS":   "1000RATS",
    "CAT":    "1000CAT",
    "CHEEMS": "1000CHEEMS",
    "WHY":    "1000WHY",
    "X":      "1000X",
}
_FUTURES_SYMBOL_REVERSE: dict[str, str] = {v: k for k, v in _FUTURES_SYMBOL_MAP.items()}


@dataclass
class OpenPosition:
    """Track a single open position (long or short)."""
    symbol:           str
    direction:        str            # "long" or "short"
    entry_price:      float
    entry_ts:         pd.Timestamp
    peak_price:       float          # highest price since entry (long trailing stop)
    trough_price:     float          # lowest price since entry (short trailing stop)
    stop_fraction:    float          # ATR-based stop fraction (fixed at entry)
    leverage:         float
    size_usdt:        float
    exit_pending:     bool = False
    nt_position_id:   str  = ""      # NTI-F1: PositionId minted at entry


@dataclass
class FundingState:
    rates:           deque
    persist_counter: int = 0
    future_ts_ns:    list[int] = field(default_factory=list)
    future_rates:    list[float] = field(default_factory=list)
    next_rate_index: int = 0
    pct99:           float | None = None
    pct95:           float | None = None
    is_median:       float | None = None


@dataclass
class PendingEntryContext:
    entry_ts:      pd.Timestamp
    stop_fraction: float
    leverage:      float
    size_usdt:     float
    direction:     str = "long"      # "long" or "short"
    nt_position_id: str = ""         # NTI-F1: PositionId minted at submit


_STATE_SCHEMA_VERSION = 2   # version 2: adds direction + trough_price
_PERSISTED_STATE_KEYS = frozenset(
    {
        "state_schema_version",
        "open_positions",
        "pending_entry_context",
        "pending_exit_reasons",
        "last_live_equity_snapshot",
    },
)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION D — NautilusTrader Strategy
# ═══════════════════════════════════════════════════════════════════════════

class VisionDonchianV1_2_Chand_NTStrategy(
    OrderLifecycleMixin,
    PositionMetadataMixin,
    SLGateMixin,
    DailyPnLKillMixin,
    Strategy,
):
    """SL-16 VisionDonchianChand — bidir Donchian+Chandelier stop (slot S7)."""

    def __init__(self, config: VisionDonchianV1_2_Chand_NTConfig) -> None:
        super().__init__(config)
        self._cfg = config
        # SLBT: alias for SLGateMixin (reads self.cfg). See VDV1C SL-12.
        self.cfg = config
        self._sl_size_mult_cached: float = 1.0

        # ── Resolve dataclass Field defaults (frozen StrategyConfig may
        #    leave field() descriptors unresolved on optional dict fields) ──
        _fgc = getattr(config, "funding_gate_contract", {})
        self._funding_gate_contract: dict = _fgc if isinstance(_fgc, dict) else {}
        _g9u = getattr(config, "g9_monthly_universes", {})
        self._g9_monthly_universes: dict = _g9u if isinstance(_g9u, dict) else {}

        # ── Bar buffers (per symbol) ────────────────────────────────────
        self._close_buffers:  dict[str, deque[float]] = {}
        self._high_buffers:   dict[str, deque[float]] = {}
        self._low_buffers:    dict[str, deque[float]] = {}
        self._volume_buffers: dict[str, deque[float]] = {}
        self._ts_buffers:     dict[str, deque[pd.Timestamp]] = {}

        # ── Wilder ATR state ────────────────────────────────────────────
        self._atr_state: dict[str, float] = {}
        self._atr_count: dict[str, int]   = {}

        # ── BTC regime state ────────────────────────────────────────────
        self._btc_sma:         float = float("nan")
        self._btc_is_bull:     bool  = True
        self._regime_state:    str   = "B"
        self._regime_leverage: float = config.leverage_b
        self._short_leverage:  float = config.short_leverage_c

        # ── Bear persistence filter ────────────────────────────────────
        # Counts consecutive days in bear regime. Shorts unlocked only
        # when _bear_day_count >= bear_persist_days.
        self._bear_day_count:  int   = 0
        self._shorts_unlocked: bool  = False

        # ── F1: Per-pair EMA for short trend gate ─────────────────────
        self._pair_ema:       dict[str, float] = {}   # EMA(N) value
        self._pair_ema_count: dict[str, int]   = {}   # bars seen (warmup)

        # ── Open positions (long + short, keyed by symbol) ──────────────
        self._open_positions: dict[str, OpenPosition] = {}

        # ── G2: Funding rate state ──────────────────────────────────────
        self._funding_states: dict[str, FundingState] = {}
        self._funding_loaded: bool = False

        # ── Bar subscription tracking ───────────────────────────────────
        self._bar_types:      dict[str, BarType] = {}
        self._instrument_ids: dict[str, InstrumentId] = {}

        # ── Equity tracking ─────────────────────────────────────────────
        self._equity:      float = config.initial_equity
        self._peak_equity: float = config.initial_equity
        self._last_live_equity_snapshot: float = config.initial_equity

        # ── Pending orders ──────────────────────────────────────────────
        self._pending_entries: dict[str, str] = {}
        self._pending_exits:  dict[str, str] = {}
        self._pending_entry_context: dict[str, PendingEntryContext] = {}
        self._pending_exit_reasons: dict[str, str] = {}
        # fill_handlers guards (strategy uses its own routing above).
        self._pending_entry_ctx: dict = {}
        self._pending_exit_ctx: dict = {}
        self._order_seq: int = 0

        # ── NautilusUI ──────────────────────────────────────────────────
        self._nui_client = None
        self._nui_sdk    = None

        # ── Regime recompute tracking ───────────────────────────────────
        self._last_regime_date: str = ""

        # ── G7: deferred signal buffer ──────────────────────────────────
        self._signal_queue: dict[int, list[dict]] = {}

        # ── PostgreSQL dual-write ───────────────────────────────────────
        self._pg = None

        # ── UPL-1 + B2 dynamic leverage + F08 recovery guard ────────────
        # _latest_mark: push-driven mark cache keyed by InstrumentId,
        #   updated by on_mark_price (@markPrice@1s). Preferred over
        #   last-close buffers when computing uPnL.
        # _realized_pnl_tally: strategy-local realised PnL since boot.
        #   Feeds get_strategy_equity so multi-strategy sub-accounts
        #   stay isolated.
        # _recovery_complete: flipped True at the end of on_start once
        #   state-load finishes. _enter_long/_enter_short refuse entries
        #   while False to avoid duplicating a position across restart.
        # _fr_ready: True after FuturesRiskClient.configure() succeeded.
        self._latest_mark: dict[InstrumentId, Price] = {}
        self._realized_pnl_tally: float = 0.0
        self._recovery_complete: bool = False
        self._fr_ready: bool = False

    # ═══════════════════════════════════════════════════════════════════
    # on_start
    # ═══════════════════════════════════════════════════════════════════

    SUBSCRIBE_BATCH_SIZE = 50

    def on_start(self) -> None:
        super().on_start()
        self._init_order_lifecycle()
        self._init_metadata_mixin()
        self._daily_pnl_kill_reset_baseline(self._cfg.initial_equity)

        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self._cfg.allow_bnb_discount,
        )

        import time as _t
        t0 = _t.time()
        heartbeat()

        self._init_nui()
        self._nui_log("INFO", "━━━ STARTUP BEGIN ━━━")
        self._nui_log("INFO", f"Strategy: {self._cfg.nui_display_name} v{self._cfg.nui_version}")
        self._nui_log("INFO", f"Mode: {self._cfg.nui_mode.upper()} | Venue: {self._cfg.venue} | TF: {self._cfg.timeframe}")
        self._nui_log("INFO", "V1.2 SHORT LEG ENABLED — bear regimes C/D will open shorts")
        self._nui_log("INFO", f"Initial equity: ${self._cfg.initial_equity:,.0f}")

        self._init_pg()

        # ── Resolve universe ──────────────────────────────────────────
        self._nui_log("INFO", "[1/6] Discovering universe...")
        if self._cfg.universe:
            universe = [s for s in self._cfg.universe if s not in BLACKLIST]
            self._nui_log("INFO", f"  Config universe: {len(universe)} symbols")
        else:
            from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1
            dsn = _read_pg_dsn()
            _raw = discover_symbols_from_pg(dsn)
            if not _raw:
                raise RuntimeError("[S7] Universe discovery returned 0 symbols — aborting on_start")
            if self._cfg.rc1_enabled and self._cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(dsn, sorted(_raw), self._cfg.min_history_months))
            universe = sorted(s for s in _raw if s not in BLACKLIST)
            self._nui_log("INFO", f"[S7] Dynamic universe: {len(universe)} symbols after RC1+blacklist")

        if "BTC" in universe:
            universe.remove("BTC")
        universe.insert(0, "BTC")

        # ── Subscribe to bar streams ──────────────────────────────────
        self._nui_log("INFO", f"[2/6] Subscribing to 1h bar streams ({len(universe)} candidates)...")
        bar_spec = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)

        skipped_syms = []
        for i, sym in enumerate(universe):
            futures_base = _FUTURES_SYMBOL_MAP.get(sym, sym)
            iid = InstrumentId.from_str(f"{futures_base}USDT-PERP.BINANCE")

            instrument = self.cache.instrument(iid)
            if instrument is None:
                skipped_syms.append(sym)
                continue
            if instrument.is_spread():
                raise RuntimeError(
                    f"[V1.2] Spread instrument is not supported for this strategy: {iid}",
                )

            bar_type = BarType(iid, bar_spec)
            self._bar_types[sym] = bar_type
            self._instrument_ids[sym] = iid

            buf_size = self._cfg.regime_atr_hist_bars + 100 if sym == "BTC" else max(self._cfg.donchian_n, self._cfg.short_donchian_n) + 100
            self._close_buffers[sym]  = deque(maxlen=buf_size)
            self._high_buffers[sym]   = deque(maxlen=buf_size)
            self._low_buffers[sym]    = deque(maxlen=buf_size)
            self._volume_buffers[sym] = deque(maxlen=buf_size)
            self._ts_buffers[sym]     = deque(maxlen=buf_size)

            self._atr_state[sym] = float("nan")
            self._atr_count[sym] = 0

            self.subscribe_bars(bar_type)

            # UPL-1: mark-price @1s subscription for push-driven uPnL.
            if self._cfg.mark_price_enabled:
                try:
                    self.subscribe_mark_prices(iid)
                except Exception as exc:
                    log.warning(f"[V1.2] mark_price subscribe failed for {sym}: {exc}")

            if (i + 1) % self.SUBSCRIBE_BATCH_SIZE == 0:
                self._nui_log("INFO", f"  Subscribed: {len(self._bar_types)}/{len(universe)}")

        self._nui_log("INFO", f"  Subscriptions: {len(self._bar_types)} active, {len(skipped_syms)} skipped")

        # ── Load historical data ──────────────────────────────────────
        self._nui_log("INFO", "[3/6] Loading historical data...")
        self._load_historical_data()
        btc_bars = len(self._close_buffers.get("BTC", []))
        self._nui_log("INFO", f"  Warmup: {len(self._bar_types)} symbols | BTC: {btc_bars} bars")

        # ── Load funding rates ────────────────────────────────────────
        self._nui_log("INFO", "[4/6] Loading funding rates for G2 gate...")
        self._load_funding_rates()
        self._nui_log("INFO", f"  Funding: {len(self._funding_states)} pairs")

        # ── Compute regime ────────────────────────────────────────────
        self._nui_log("INFO", "[5/6] Computing initial regime state...")
        self._compute_regime()
        self._warmup_bear_persistence()

        # SLBT: initialise SLGateMixin (after preload so BTC buffer is seeded).
        self._btc_closes = self._close_buffers.get("BTC")
        self._sl_gates_init()
        self._nui_log("INFO", f"  Regime: {self._regime_state} | bull={self._btc_is_bull} | long_lev={self._regime_leverage:.1f}x | short_lev={self._short_leverage:.1f}x")
        self._nui_log("INFO", f"  Bear persist: {self._bear_day_count}d (threshold={self._cfg.bear_persist_days}d) shorts_unlocked={self._shorts_unlocked}")

        # ── B2 dynamic leverage: configure FuturesRiskClient ──────────
        # Credentials resolved from Docker secrets / env. Missing ->
        # leverage configuration is SKIPPED (strategy boots at venue
        # default leverage). Idempotent.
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
                    self._nui_log("INFO", f"  FuturesRiskClient configured (base_url={base_url})")
                except Exception as exc:
                    log.warning(f"[V1.2] FuturesRiskClient configure failed: {exc}")
                    self._fr_ready = False
            else:
                self._nui_log(
                    "WARNING",
                    "  Binance credentials missing — leverage configuration skipped",
                )

        # Apply initial leverage per regime to every subscribed symbol.
        if self._cfg.leverage_enabled and self._fr_ready:
            self._apply_regime_leverage_all()

        if not self._cfg.dry_run:
            self._reconcile_loaded_auxiliary_state()

        # ── Restart-safe risk state (P02 / G4) ───────────────────────
        # Rehydrate _peak_equity from Redis so the drawdown HWM survives
        # container restart. Flag-gated; default off. Fail-safe: Redis
        # unavailable → keep __init__ value (today's behaviour).
        if self._cfg.risk_state_persistence_enabled:
            sid = self._cfg.nui_strategy_id
            old_peak = self._peak_equity
            self._peak_equity = load_peak(sid, fallback=self._cfg.initial_equity)
            self._nui_log(
                "INFO",
                f"[risk_state] peak rehydrated: {old_peak:,.2f} -> {self._peak_equity:,.2f}",
            )

        # ── Start heartbeat ───────────────────────────────────────────
        hb_m = self._cfg.nui_heartbeat_interval_m
        self._nui_log("INFO", f"[6/6] Starting heartbeat ({hb_m}min)...")
        self.clock.set_timer(name="s1v12_heartbeat", interval=pd.Timedelta(minutes=hb_m))
        self._nui_heartbeat()

        elapsed = _t.time() - t0
        self._nui_log("INFO",
            f"━━━ STARTUP COMPLETE ({elapsed:.1f}s) ━━━\n"
            f"Subs: {len(self._bar_types)} | Regime: {self._regime_state} "
            f"| BTC: {'BULL' if self._btc_is_bull else 'BEAR'} | Equity: ${self._current_equity():,.0f}"
        )

        if self._nui_client:
            try:
                self._nui_client.queue_notification("startup_complete", {
                    "strategy": self._cfg.nui_display_name,
                    "mode": self._cfg.nui_mode,
                    "subscriptions": len(self._bar_types),
                    "regime": self._regime_state,
                    "long_leverage": f"{self._regime_leverage:.1f}x",
                    "short_leverage": f"{self._short_leverage:.1f}x",
                    "btc_trend": "BULL" if self._btc_is_bull else "BEAR",
                    "warmup_s": round(elapsed, 1),
                    "equity": self._current_equity(),
                })
            except Exception:
                pass

        # ── F08 recovery guard: flip AFTER all state-loading finishes ──
        # _enter_long / _enter_short refuse entries while False; prevents
        # a restart mid-fill from duplicating a position.
        self._recovery_complete = True
        self._nui_log("INFO", "[V1.2] recovery_complete = True")

    # ═══════════════════════════════════════════════════════════════════
    # on_bar — Main processing loop
    # ═══════════════════════════════════════════════════════════════════

    def on_bar(self, bar: Bar) -> None:
        """
        Process each 1h bar.

        Bull (A/B): long entries + long exit management (identical to V1C)
        Bear (C/D): force-exit longs, then short entries + short exit management
        """
        # SLBT (F-A14 / Item 1): anchor SLGateMixin funding-rate lookups.
        self._sl_current_bar_ts_ns = bar.ts_event
        # N-12: capture equity once per bar so reset + all blocks_entry call
        # sites (direct + queue-flush) see the same snapshot even if a fill
        # arrives between the calls.
        self._equity_snap = get_strategy_equity(self)
        # Daily kill — reset baseline at 00:00 UTC (must run every bar).
        self._daily_pnl_kill_check_reset(current_equity=self._equity_snap)

        if self._cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)

        sym = self._sym_from_bar(bar)
        if sym is None:
            return

        if sym not in self._close_buffers:
            return

        bar_ts = unix_nanos_to_dt(bar.ts_event)
        h = float(bar.high)
        lo = float(bar.low)
        c = float(bar.close)
        v = float(bar.volume)

        # Compute Donchian on buffer BEFORE appending (shift(1) replication)
        dc_high, dc_mid, dc_low = self._compute_donchian_full(sym)

        prev_close = self._close_buffers[sym][-1] if self._close_buffers[sym] else c

        # Append current bar
        self._close_buffers[sym].append(c)
        self._high_buffers[sym].append(h)
        self._low_buffers[sym].append(lo)
        self._volume_buffers[sym].append(v)
        self._ts_buffers[sym].append(bar_ts)

        # SLBT (Item 7 + 13): feed per-symbol session-VWAP / VSCORE buffers.
        self._sl_observe_close(sym, c)

        # Update per-pair EMA for F1 short trend gate
        if sym != "BTC" and self._cfg.short_pair_sma_gate:
            n = self._cfg.short_pair_sma_bars
            cnt = self._pair_ema_count.get(sym, 0)
            if cnt == 0:
                self._pair_ema[sym] = c
            else:
                alpha = 2.0 / (n + 1)
                self._pair_ema[sym] = alpha * c + (1 - alpha) * self._pair_ema[sym]
            self._pair_ema_count[sym] = cnt + 1

        # Update Wilder ATR
        tr = max(h - lo, abs(h - prev_close), abs(lo - prev_close))
        self._update_wilder_atr(sym, tr)

        # BTC: update SMA and regime
        if sym == "BTC":
            self._update_btc_regime(c, bar_ts)
            # SLBT (Item 7): feed BTC bar into SLGateMixin.
            self._sl_on_btc_bar(h, lo)
            heartbeat()

        # ═══════════════════════════════════════════════════════════════
        # SHORT EXIT PATH — regime-independent, evaluated every bar
        # ═══════════════════════════════════════════════════════════════
        # SLBT (2026-05-12): shorts must be managed regardless of regime
        # so a bull-flip doesn't leave them stuck. The dedicated
        # _check_short_exit method handles ATR-trailing on trough,
        # Donchian-mid recovery, max-hold, and the stale-watchdog for
        # exit_pending.  Returns True if the position was exited (or an
        # exit was just resubmitted); on True we still continue so the
        # regime branch can run entry logic next bar.
        if sym in self._open_positions and self._open_positions[sym].direction == "short":
            self._check_short_exit(sym, c, dc_mid, bar_ts)
            # After short-exit check we do NOT evaluate the same bar for
            # new entries on this symbol; let the next bar drive flow.
            return

        # ═══════════════════════════════════════════════════════════════
        # BULL REGIME (A/B) — Long only (V1C behavior)
        # ═══════════════════════════════════════════════════════════════
        if self._btc_is_bull:

            # Check long exits
            if sym in self._current_open_position_symbols():
                pos = self._open_positions.get(sym)
                if pos is None or pos.direction != "long":
                    return

                if c > pos.peak_price:
                    pos.peak_price = c

                new_stop = pos.peak_price * (1.0 - pos.stop_fraction)
                if c <= new_stop:
                    log.info(f"[V1.2] Long ATR stop: {sym} close={c:.4f} <= stop={new_stop:.4f}")
                    self._exit_position(sym, "long_atr_trailing_stop", exit_price=c)
                    return

                if dc_mid is not None and c < dc_mid:
                    log.info(f"[V1.2] Long Donchian mid exit: {sym} close={c:.4f} < dc_mid={dc_mid:.4f}")
                    self._exit_position(sym, "long_donchian_mid_exit")
                    return
                return

            # Check long entries
            if dc_high is None:
                return
            if c <= dc_high:
                return

            # G9: volume gate
            if self._cfg.g9_mode == "rolling":
                if not self._passes_volume_gate(sym, c):
                    return
            elif self._cfg.g9_mode == "monthly":
                month_key = bar_ts.strftime("%Y-%m")
                monthly_univ = self._g9_monthly_universes.get(month_key, [])
                if sym not in monthly_univ:
                    return

            # G2: funding crowding (long side)
            if self._is_funding_crowded_long(sym, bar_ts):
                return

            # Daily kill check  (N-12: reuse on_bar snapshot)
            if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
                return

            # SLBT: SLGateMixin entry stack (G-VWAP / S13/S14 / REG / VSCORE)
            _blocked, _gate_reason = self._sl_entry_blocked(sym)
            if _blocked:
                return
            self._sl_size_mult_cached = self._sl_size_mult(sym)

            # Compute stop fraction
            atr_val = self._atr_state.get(sym, float("nan"))
            stop_frac = self._cfg.stoploss
            if not math.isnan(atr_val) and c > 0:
                stop_frac = min(self._cfg.atr_mult * atr_val / c, self._cfg.stoploss)

            if self._cfg.g7_volume_sort:
                ts_key = int(bar.ts_event)
                if ts_key not in self._signal_queue:
                    self._signal_queue[ts_key] = []
                self._signal_queue[ts_key].append({
                    "sym": sym, "price": c, "ts": bar_ts,
                    "stop_frac": stop_frac, "volume": v, "direction": "long",
                })
            else:
                long_count = sum(1 for p in self._open_positions.values() if p.direction == "long")
                if long_count >= self._cfg.max_open_trades:
                    return
                log.info(
                    f"[V1.2] LONG ENTRY: {sym} close={c:.4f} > dc_high={dc_high:.4f} | "
                    f"stop={stop_frac:.4f} lev={self._regime_leverage:.1f}x"
                )
                self._enter_long(sym, c, bar_ts, stop_frac)

        # ═══════════════════════════════════════════════════════════════
        # BEAR REGIME (C/D) — Short entry-only
        # ═══════════════════════════════════════════════════════════════
        # Short EXIT logic was moved above (regime-independent dispatcher
        # at the top of on_bar). The bear branch is now entry-only:
        # force-close longs on bull→bear flip, then evaluate short entry.
        else:
            # Force-exit any longs left over from bull→bear transition
            if sym in self._open_positions and self._open_positions[sym].direction == "long":
                log.info(f"[V1.2][G1] Force-exit long {sym} — BTC bear regime")
                self._exit_position(sym, "g1_bear_force_exit_long")
                return

            # Check short entries — reverse Donchian: close < dc_low
            if dc_low is None:
                return
            if c >= dc_low:
                return

            # Bear persistence gate: require N consecutive bear days
            if not self._shorts_unlocked:
                return

            # F1: Per-pair trend gate — only short if pair close < pair EMA(200d)
            if self._cfg.short_pair_sma_gate:
                ema_val = self._pair_ema.get(sym, float("nan"))
                ema_cnt = self._pair_ema_count.get(sym, 0)
                min_warmup = self._cfg.short_pair_sma_bars // 2  # need ≥50% warmup
                if ema_cnt < min_warmup or math.isnan(ema_val) or c >= ema_val:
                    return

            # F2: BTC momentum gate — only short when BTC 7-day momentum is negative
            if self._cfg.btc_momentum_gate:
                btc_buf = self._close_buffers.get("BTC")
                n_mom = self._cfg.btc_momentum_bars
                if btc_buf and len(btc_buf) > n_mom:
                    btc_now = btc_buf[-1]
                    btc_past = btc_buf[-(n_mom + 1)]
                    if btc_now >= btc_past:
                        return  # BTC is rising — don't short

            # BTC itself is not a short candidate (it's the regime signal)
            if sym == "BTC":
                return

            # G9: volume gate (stricter for shorts)
            if self._cfg.g9_mode == "rolling":
                if not self._passes_short_volume_gate(sym, c):
                    return
            elif self._cfg.g9_mode == "monthly":
                month_key = bar_ts.strftime("%Y-%m")
                monthly_univ = self._g9_monthly_universes.get(month_key, [])
                if sym not in monthly_univ:
                    return

            # G2: funding crowding (short side — block when funding very negative)
            if self._is_funding_crowded_short(sym, bar_ts):
                return

            # Daily kill check  (N-12: reuse on_bar snapshot)
            if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
                return

            # SLBT: SLGateMixin entry stack (G-VWAP / S13/S14 / REG / VSCORE).
            # On the short leg the mixin's size scaler returns long_mult/short_mult;
            # we cache the long_mult and let _enter_short consume the short side
            # via _sl_regime_state() when the next iteration wires it in.
            _blocked, _gate_reason = self._sl_entry_blocked(sym)
            if _blocked:
                return
            self._sl_size_mult_cached = self._sl_size_mult(sym)

            # Compute stop fraction for short
            atr_val = self._atr_state.get(sym, float("nan"))
            stop_frac = self._cfg.short_stoploss
            if not math.isnan(atr_val) and c > 0:
                stop_frac = min(self._cfg.short_atr_mult * atr_val / c, self._cfg.short_stoploss)

            # Capacity check
            short_count = sum(1 for p in self._open_positions.values() if p.direction == "short")
            if short_count >= self._cfg.max_short_trades:
                return

            log.info(
                f"[V1.2] SHORT ENTRY: {sym} close={c:.4f} < dc_low={dc_low:.4f} | "
                f"stop={stop_frac:.4f} lev={self._short_leverage:.1f}x"
            )
            self._enter_short(sym, c, bar_ts, stop_frac)

    # ═══════════════════════════════════════════════════════════════════
    # Donchian Channel (extended: high + mid + low)
    # ═══════════════════════════════════════════════════════════════════

    def _compute_donchian_full(self, sym: str) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """
        Compute Donchian high, mid, and low from the close buffer.
        Uses max(donchian_n, short_donchian_n) bars for the window.
        Returns (dc_high, dc_mid, dc_low) or (None, None, None).
        """
        buf = self._close_buffers[sym]
        n_long  = self._cfg.donchian_n
        n_short = self._cfg.short_donchian_n
        n = max(n_long, n_short)

        if len(buf) < n:
            return None, None, None

        window = list(buf)[-n:]
        # Long signal uses last n_long bars
        long_window = window[-n_long:] if n_long <= len(window) else window
        # Short signal uses last n_short bars
        short_window = window[-n_short:] if n_short <= len(window) else window

        dc_high = max(long_window)
        dc_low  = min(short_window)
        dc_mid  = (dc_high + dc_low) / 2.0

        return dc_high, dc_mid, dc_low

    # ═══════════════════════════════════════════════════════════════════
    # Wilder ATR
    # ═══════════════════════════════════════════════════════════════════

    def _update_wilder_atr(self, sym: str, tr: float) -> None:
        alpha = 1.0 / self._cfg.atr_len
        self._atr_count[sym] = self._atr_count.get(sym, 0) + 1

        if self._atr_count[sym] < self._cfg.atr_len:
            if math.isnan(self._atr_state.get(sym, float("nan"))):
                self._atr_state[sym] = tr
            else:
                n = self._atr_count[sym]
                self._atr_state[sym] = self._atr_state[sym] * ((n - 1) / n) + tr / n
        elif self._atr_count[sym] == self._cfg.atr_len:
            n = self._cfg.atr_len
            self._atr_state[sym] = self._atr_state[sym] * ((n - 1) / n) + tr / n
        else:
            self._atr_state[sym] = (1.0 - alpha) * self._atr_state[sym] + alpha * tr

    # ═══════════════════════════════════════════════════════════════════
    # G1: BTC Regime
    # ═══════════════════════════════════════════════════════════════════

    def _update_btc_regime(self, btc_close: float, bar_ts: pd.Timestamp) -> None:
        buf = self._close_buffers.get("BTC")
        if buf is None or len(buf) < self._cfg.btc_sma_bars + 1:
            return

        sma_window = list(buf)[-(self._cfg.btc_sma_bars + 1):-1]
        self._btc_sma = sum(sma_window) / len(sma_window)
        self._btc_is_bull = btc_close > self._btc_sma

        bar_date = bar_ts.strftime("%Y-%m-%d")
        if bar_date != self._last_regime_date:
            self._compute_regime()
            self._last_regime_date = bar_date

            # ── Bear persistence filter ──────────────────────────────
            # Count consecutive bear-regime days. Reset on bull.
            if self._btc_is_bull:
                if self._bear_day_count > 0:
                    log.info(f"[V1.2] Bear persistence reset: {self._bear_day_count}d → 0 (bull)")
                self._bear_day_count = 0
                self._shorts_unlocked = False
            else:
                self._bear_day_count += 1
                threshold = self._cfg.bear_persist_days
                if not self._shorts_unlocked and self._bear_day_count >= threshold:
                    self._shorts_unlocked = True
                    log.info(
                        f"[V1.2] Shorts UNLOCKED: {self._bear_day_count}d bear "
                        f"(threshold={threshold}d) regime={self._regime_state}"
                    )

    def _compute_regime(self) -> None:
        fixed_state = str(getattr(self._cfg, "fixed_regime_state", "") or "")
        fixed_leverage = float(getattr(self._cfg, "fixed_regime_leverage", 0.0) or 0.0)
        if fixed_state and fixed_leverage > 0.0:
            self._regime_state = fixed_state
            self._regime_leverage = fixed_leverage
            self._short_leverage = fixed_leverage
            return

        buf_c = self._close_buffers.get("BTC")
        buf_h = self._high_buffers.get("BTC")
        buf_l = self._low_buffers.get("BTC")

        if buf_c is None or len(buf_c) < self._cfg.regime_sma_bars + 1:
            self._regime_state = "B"
            self._regime_leverage = self._cfg.leverage_b
            self._short_leverage = self._cfg.short_leverage_c
            return

        closes = list(buf_c)
        highs  = list(buf_h) if buf_h else closes
        lows   = list(buf_l) if buf_l else closes

        sma_window = closes[-(self._cfg.regime_sma_bars + 1):-1]
        sma200 = sum(sma_window) / len(sma_window)
        btc_last = closes[-2]
        is_bull = btc_last > sma200

        # ATR volatility percentile rank
        n = min(len(closes), self._cfg.regime_atr_hist_bars + self._cfg.regime_atr_bars + 1)
        recent_c = closes[-n:]
        recent_h = highs[-n:]
        recent_l = lows[-n:]

        tr_list = []
        for i in range(1, len(recent_c)):
            tr = max(
                recent_h[i] - recent_l[i],
                abs(recent_h[i] - recent_c[i - 1]),
                abs(recent_l[i] - recent_c[i - 1]),
            )
            tr_list.append(tr)

        if len(tr_list) < self._cfg.regime_atr_bars:
            self._regime_state = "B"
            self._regime_leverage = self._cfg.leverage_b
            self._short_leverage = self._cfg.short_leverage_c
            return

        alpha = 1.0 / self._cfg.regime_atr_bars
        atr_series = []
        atr_val = sum(tr_list[:self._cfg.regime_atr_bars]) / self._cfg.regime_atr_bars
        atr_series.append(atr_val)
        for i in range(self._cfg.regime_atr_bars, len(tr_list)):
            atr_val = (1.0 - alpha) * atr_val + alpha * tr_list[i]
            atr_series.append(atr_val)

        if not atr_series:
            self._regime_state = "B"
            self._regime_leverage = self._cfg.leverage_b
            self._short_leverage = self._cfg.short_leverage_c
            return

        current_atr = atr_series[-1]
        hist_window = atr_series[-self._cfg.regime_atr_hist_bars:]
        atr_rank = sum(1 for a in hist_window if a < current_atr) / len(hist_window)
        is_stable = atr_rank < self._cfg.regime_vol_threshold

        if   is_bull and is_stable:     state = "A"
        elif is_bull and not is_stable: state = "B"
        elif not is_bull and is_stable: state = "C"
        else:                           state = "D"

        long_leverage_map = {
            "A": self._cfg.leverage_a,
            "B": self._cfg.leverage_b,
            "C": self._cfg.leverage_c,
            "D": self._cfg.leverage_d,
        }
        short_leverage_map = {
            "C": self._cfg.short_leverage_c,
            "D": self._cfg.short_leverage_d,
        }

        leverage = min(long_leverage_map[state], self._cfg.max_leverage)
        short_lev = min(short_leverage_map.get(state, 1.0), self._cfg.max_leverage)

        regime_changed = state != self._regime_state
        if regime_changed:
            log.info(
                f"[V1.2] Regime: {self._regime_state} → {state} "
                f"(bull={is_bull}, atr_rank={atr_rank:.3f}, "
                f"long_lev={leverage:.1f}x, short_lev={short_lev:.1f}x)"
            )

        self._regime_state = state
        self._regime_leverage = leverage
        self._short_leverage = short_lev
        self._btc_is_bull = is_bull

        # B2 dynamic leverage: on a regime transition, re-apply leverage
        # to every subscribed symbol. The FuturesRiskClient cache is keyed
        # by (sym, lev, mt) so unchanged tuples are no-ops; new tuple
        # (e.g. A→C flipping from long 3× to short 1.5×) re-issues REST.
        if regime_changed and self._cfg.leverage_enabled and self._fr_ready:
            self._apply_regime_leverage_all()

    def _warmup_bear_persistence(self) -> None:
        """Replay recent BTC daily closes through bear persistence logic.

        Scans the last (bear_persist_days + 10) days of BTC 1h bars,
        takes one close per calendar day, computes SMA-200d, and counts
        consecutive bear days. This seeds _bear_day_count and
        _shorts_unlocked so the strategy can trade shorts immediately
        on startup if the market has already been bearish.
        """
        buf_c = self._close_buffers.get("BTC")
        buf_ts = self._ts_buffers.get("BTC")
        if buf_c is None or buf_ts is None:
            return

        sma_n = self._cfg.btc_sma_bars  # 4800 bars = 200 days at 1h
        if len(buf_c) < sma_n + 1:
            return

        closes = list(buf_c)
        timestamps = list(buf_ts)

        # Extract one close per calendar day (last bar of each day)
        lookback_days = self._cfg.bear_persist_days + 10
        lookback_bars = lookback_days * 24  # 1h bars
        start_idx = max(0, len(closes) - lookback_bars)

        daily: list[tuple[str, float, int]] = []  # (date_str, close, buf_idx)
        for i in range(start_idx, len(closes)):
            date_str = timestamps[i].strftime("%Y-%m-%d")
            if daily and daily[-1][0] == date_str:
                daily[-1] = (date_str, closes[i], i)  # update to latest bar of day
            else:
                daily.append((date_str, closes[i], i))

        # Replay bear persistence: for each day, compute SMA from buffer
        # up to that point and determine bull/bear
        bear_count = 0
        for date_str, close_val, buf_idx in daily:
            if buf_idx < sma_n:
                continue
            sma_window = closes[buf_idx - sma_n:buf_idx]
            sma_val = sum(sma_window) / len(sma_window)
            is_bull = close_val > sma_val
            if is_bull:
                bear_count = 0
            else:
                bear_count += 1

        self._bear_day_count = bear_count
        threshold = self._cfg.bear_persist_days
        self._shorts_unlocked = bear_count >= threshold

        if self._shorts_unlocked:
            log.info(
                f"[V1.2] Warmup: Shorts UNLOCKED from history — "
                f"{bear_count}d consecutive bear (threshold={threshold}d)"
            )
        else:
            log.info(
                f"[V1.2] Warmup: bear_day_count={bear_count} "
                f"(need {threshold}d to unlock shorts)"
            )

    # ═══════════════════════════════════════════════════════════════════
    # G2: Funding Rate Gates
    # ═══════════════════════════════════════════════════════════════════

    def _load_funding_rates(self) -> None:
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_funding_rates_s1 as _pg_fr
        except ImportError:
            log.warning("[V1.2][G2] pg_marketdata not available — G2 disabled")
            return

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[V1.2][G2] No PG DSN — G2 disabled")
            return

        try:
            df = _pg_fr(dsn)
        except Exception as e:
            log.error(f"[V1.2][G2] Failed to load funding: {e}")
            return

        if df.empty:
            return

        win = self._cfg.funding_rolling_win
        preload_end_ts_ns = getattr(self._cfg, "preload_end_ts_ns", None)
        funding_gate_contract = self._funding_gate_contract

        for db_sym, grp in df.groupby("symbol"):
            sym = _FUTURES_SYMBOL_REVERSE.get(db_sym, db_sym)
            ts_ns = grp["ts_ns"].astype(int).tolist()
            rates = grp["rate"].astype(float).tolist()
            if preload_end_ts_ns is None:
                historical_rates = rates
                future_ts_ns: list[int] = []
                future_rates: list[float] = []
            else:
                split_idx = 0
                while split_idx < len(ts_ns) and ts_ns[split_idx] < preload_end_ts_ns:
                    split_idx += 1
                historical_rates = rates[:split_idx]
                future_ts_ns = ts_ns[split_idx:]
                future_rates = rates[split_idx:]

            recent = historical_rates[-win:] if len(historical_rates) > win else historical_rates
            contract = funding_gate_contract.get(sym, {})
            self._funding_states[sym] = FundingState(
                rates=deque(recent, maxlen=win),
                persist_counter=0,
                future_ts_ns=future_ts_ns,
                future_rates=future_rates,
                pct99=float(contract["pct99"]) if "pct99" in contract else None,
                pct95=float(contract["pct95"]) if "pct95" in contract else None,
                is_median=float(contract["is_median"]) if "is_median" in contract else None,
            )

        self._funding_loaded = True
        log.info(f"[V1.2][G2] Loaded funding for {len(self._funding_states)} pairs")

    def _advance_funding_state(self, fs: FundingState, bar_ts_ns: int) -> None:
        while fs.next_rate_index < len(fs.future_ts_ns):
            if fs.future_ts_ns[fs.next_rate_index] > bar_ts_ns:
                break
            fs.rates.append(fs.future_rates[fs.next_rate_index])
            fs.next_rate_index += 1

    def _is_funding_crowded_long(self, sym: str, bar_ts: pd.Timestamp | None = None) -> bool:
        """G2 for longs: block when funding very high (crowded longs)."""
        if not self._funding_loaded or sym not in self._funding_states:
            return False

        fs = self._funding_states[sym]
        if bar_ts is not None:
            self._advance_funding_state(fs, int(bar_ts.value))
        if len(fs.rates) < 10 and (fs.pct99 is None or fs.pct95 is None or fs.is_median is None):
            return False

        rates = list(fs.rates)
        current_rate = rates[-1] if rates else 0.0

        if fs.pct99 is not None and fs.pct95 is not None and fs.is_median is not None:
            pct99 = fs.pct99
            pct95 = fs.pct95
            median = fs.is_median
        else:
            pct99 = float(np.percentile(rates, self._cfg.funding_pct * 100))
            pct95 = float(np.percentile(rates, self._cfg.funding_tight_pct * 100))
            median = float(np.median(rates))

        if current_rate > median:
            fs.persist_counter += 1
        else:
            fs.persist_counter = 0

        crowded = current_rate > pct99
        persistent = fs.persist_counter >= self._cfg.funding_persist
        tight_block = persistent and current_rate > pct95

        return crowded or tight_block

    def _is_funding_crowded_short(self, sym: str, bar_ts: pd.Timestamp | None = None) -> bool:
        """G2 for shorts: block when funding very negative (crowded shorts)."""
        if not self._funding_loaded or sym not in self._funding_states:
            return False

        fs = self._funding_states[sym]
        if bar_ts is not None:
            self._advance_funding_state(fs, int(bar_ts.value))
        if len(fs.rates) < 10:
            return False

        rates = list(fs.rates)
        current_rate = rates[-1] if rates else 0.0

        # For shorts: block when funding is very negative = everyone is short already
        pct1 = float(np.percentile(rates, self._cfg.short_funding_pct * 100))
        pct5 = float(np.percentile(rates, self._cfg.short_funding_tight_pct * 100))

        if current_rate < pct1:
            log.debug(f"[V1.2][G2-short] Funding blocked: {sym} rate={current_rate:.6f} < p1={pct1:.6f}")
            return True

        # Persistence for shorts: if funding below median for 6+ bars, tighten to 5th pctl
        median = float(np.median(rates))
        if current_rate < median:
            fs.persist_counter -= 1  # Reuse counter (negative direction)
        else:
            fs.persist_counter = max(fs.persist_counter, 0)

        if abs(fs.persist_counter) >= self._cfg.funding_persist and current_rate < pct5:
            return True

        return False

    # ═══════════════════════════════════════════════════════════════════
    # G9: Volume Universe Filter
    # ═══════════════════════════════════════════════════════════════════

    def _passes_volume_gate(self, sym: str, current_close: float) -> bool:
        """G9 for longs: avg daily notional >= min_daily_notional_usdt."""
        return self._check_volume(sym, self._cfg.min_daily_notional_usdt)

    def _passes_short_volume_gate(self, sym: str, current_close: float) -> bool:
        """G9 for shorts: stricter threshold (2× default) — shorts on illiquid alts are dangerous."""
        return self._check_volume(sym, self._cfg.short_min_daily_notional_usdt)

    def _check_volume(self, sym: str, threshold: float) -> bool:
        vol_buf = self._volume_buffers.get(sym)
        close_buf = self._close_buffers.get(sym)
        if vol_buf is None or close_buf is None:
            return False

        lookback_bars = self._cfg.volume_lookback_days * 24
        n = min(len(vol_buf), len(close_buf), lookback_bars)
        if n < 24:
            return False

        vols = list(vol_buf)[-n:]
        closes = list(close_buf)[-n:]
        total_notional = sum(c * v for c, v in zip(closes, vols))
        avg_daily = (total_notional / n) * 24

        return avg_daily >= threshold

    # ═══════════════════════════════════════════════════════════════════
    # G7: Volume-Sorted Deferred Signal Buffer
    # ═══════════════════════════════════════════════════════════════════

    def _flush_signal_queue(self, current_ts_nanos: int) -> None:
        stale_keys = [ts for ts in self._signal_queue if ts < current_ts_nanos]
        if not stale_keys:
            return

        pending: list[dict] = []
        for ts in stale_keys:
            pending.extend(self._signal_queue.pop(ts))

        pending.sort(key=lambda x: x["volume"], reverse=True)

        for sig in pending:
            direction = sig.get("direction", "long")
            sym = sig["sym"]

            if direction == "long":
                if not self._btc_is_bull:
                    break
                if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
                    continue
                long_count = sum(1 for p in self._open_positions.values() if p.direction == "long")
                if long_count >= self._cfg.max_open_trades:
                    break

                # N-02: queue flush must re-run the same safety gates as the direct entry
                # path. Without these, G7-deferred signals bypass daily kill + G9 + SLBT.
                # N-12: reuse on_bar snapshot — flush runs inside the same bar.
                if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
                    log.debug("[SL-G7] %s daily kill BLOCK (flush)", sym)
                    continue
                if not self._passes_volume_gate(sym, sig["price"]):
                    log.debug("[SL-G7] %s G9 volume BLOCK long (flush)", sym)
                    continue
                _blocked, _reason = self._sl_entry_blocked(sym)
                if _blocked:
                    log.debug("[SL-G7] %s _sl_entry_blocked BLOCK (flush): %s", sym, _reason)
                    continue

                self._enter_long(sig["sym"], sig["price"], sig["ts"], sig["stop_frac"])
            else:
                if self._btc_is_bull:
                    break
                if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
                    continue
                short_count = sum(1 for p in self._open_positions.values() if p.direction == "short")
                if short_count >= self._cfg.max_short_trades:
                    break

                # N-02: mirror the long-side gate stack for short flush.
                # N-12: reuse on_bar snapshot — flush runs inside the same bar.
                if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
                    log.debug("[SL-G7] %s daily kill BLOCK (flush)", sym)
                    continue
                if not self._passes_short_volume_gate(sym, sig["price"]):
                    log.debug("[SL-G7] %s G9 volume BLOCK short (flush)", sym)
                    continue
                _blocked, _reason = self._sl_entry_blocked(sym)
                if _blocked:
                    log.debug("[SL-G7] %s _sl_entry_blocked BLOCK (flush): %s", sym, _reason)
                    continue

                self._enter_short(sig["sym"], sig["price"], sig["ts"], sig["stop_frac"])

    # ═══════════════════════════════════════════════════════════════════
    # Position Management
    # ═══════════════════════════════════════════════════════════════════

    def _enter_long(self, sym: str, price: float, ts: pd.Timestamp, stop_frac: float) -> None:
        """Submit a market buy order for a long entry."""
        if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
            return

        # F08 recovery guard: refuse entries until on_start's state load
        # completes. Prevents a restart mid-fill from duplicating a
        # position before NT cache has reconciled open positions.
        if not self._recovery_complete:
            log.warning(f"[V1.2] Entry LONG {sym} skipped — recovery not complete")
            return

        iid = self._instrument_ids.get(sym)
        if iid is None:
            return

        equity_base = self._current_equity()
        deployable  = equity_base * (1.0 - self._cfg.leverage_buffer)
        slot_base   = deployable / max(self._cfg.max_open_trades, 1)
        size_usdt   = slot_base * self._regime_leverage * self._sl_size_mult_cached
        self._sl_size_mult_cached = 1.0

        if size_usdt <= 0:
            return

        if not self._cfg.dry_run:
            from nautilus_trader.model.orders import MarketOrder
            self._order_seq += 1
            order_id = ClientOrderId(f"V12-LENTRY-{sym}-{self._order_seq}")
            qty_base = size_usdt / price if price > 0 else 0

            instrument = self.cache.instrument(iid)
            if qty_base <= 0 or qty_base < float(instrument.size_increment):
                return

            # Floor qty_base to size_increment + min_quantity / min_notional.
            # See strategies/shared/order_sizing.py — landed 2026-05-03 after
            # ns4dca-ctl LOT_SIZE rejections on BABYUSDT. Always rounds DOWN.
            qty = quantize_qty_to_step(qty_base, instrument, price=price)
            if qty is None or qty <= 0:
                log.warning(
                    f"[V12.LONG] Entry skipped: {sym} qty_base={qty_base:.6f} "
                    f"doesn't satisfy LOT_SIZE/min_quantity/min_notional"
                )
                return

            # NTI-F1: HEDGING PositionId — suffix MUST end with LONG/SHORT,
            # not with a numeric sequence. The previous format
            # "V12-{sym}-LONG-{seq}" ended with a number -> Binance adapter
            # mis-routes reduces in HEDGING mode and leaks open quantity.
            position_id = build_hedging_position_id(
                prefix="V12",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.LONG,
            )
            self._pending_entries[order_id.value] = sym
            self._pending_entry_context[sym] = PendingEntryContext(
                entry_ts=ts, stop_fraction=stop_frac,
                leverage=self._regime_leverage, size_usdt=size_usdt,
                direction="long",
                nt_position_id=str(position_id),
            )
            order = MarketOrder(
                trader_id=self.trader_id,
                strategy_id=self.id,
                instrument_id=iid,
                client_order_id=order_id,
                order_side=OrderSide.BUY,
                quantity=qty,
                time_in_force=TimeInForce.IOC,
                init_id=UUID4(),
                ts_init=self.clock.timestamp_ns(),
            )
            self.submit_order(order, position_id=position_id)
        else:
            # Dry-run also mints a PID for parity with live flow so the
            # pg_dual_write row carries a usable nt_position_id key.
            self._order_seq += 1
            dry_pid = build_hedging_position_id(
                prefix="V12",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.LONG,
            )
            pos = OpenPosition(
                symbol=sym, direction="long",
                entry_price=price, entry_ts=ts,
                peak_price=price, trough_price=price,
                stop_fraction=stop_frac,
                leverage=self._regime_leverage,
                size_usdt=size_usdt,
                nt_position_id=str(dry_pid),
            )
            self._open_positions[sym] = pos
            log.info(
                f"[V1.2] DRY long: {sym} @ {price:.4f} "
                f"size=${size_usdt:,.0f} lev={self._regime_leverage:.1f}x stop={stop_frac:.4f}"
            )
            _pg_nt_pid = (
                str(dry_pid) if self._cfg.pg_nt_position_id_enabled else None
            )
            record_open(
                self._pg,
                symbol=sym, direction="long",
                entry_price=price,
                size_usdt=size_usdt,
                entry_time_ns=int(ts.value),
                strategy_version=self._cfg.nui_version,
                weight=size_usdt, dry_run=True,
                stop_at_entry=stop_frac,
                nt_position_id=_pg_nt_pid,
            )

    def _enter_short(self, sym: str, price: float, ts: pd.Timestamp, stop_frac: float) -> None:
        """Submit a market sell order for a short entry."""
        if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
            return

        # F08 recovery guard: refuse entries until on_start's state load
        # completes.
        if not self._recovery_complete:
            log.warning(f"[V1.2] Entry SHORT {sym} skipped — recovery not complete")
            return

        iid = self._instrument_ids.get(sym)
        if iid is None:
            return

        equity_base = self._current_equity()
        deployable  = equity_base * (1.0 - self._cfg.leverage_buffer)
        slot_base   = deployable / max(self._cfg.max_short_trades, 1)
        size_usdt   = slot_base * self._short_leverage * self._sl_size_mult_cached
        self._sl_size_mult_cached = 1.0

        if size_usdt <= 0:
            return

        if not self._cfg.dry_run:
            from nautilus_trader.model.orders import MarketOrder
            self._order_seq += 1
            order_id = ClientOrderId(f"V12-SENTRY-{sym}-{self._order_seq}")
            qty_base = size_usdt / price if price > 0 else 0

            instrument = self.cache.instrument(iid)
            if qty_base <= 0 or qty_base < float(instrument.size_increment):
                return

            # Floor to size_increment + min_quantity / min_notional gate.
            # See strategies/shared/order_sizing.py — landed 2026-05-03.
            # Always rounds DOWN; never crosses size_usdt budget.
            qty = quantize_qty_to_step(qty_base, instrument, price=price)
            if qty is None or qty <= 0:
                log.warning(
                    f"[V12.SHORT] Entry skipped: {sym} qty_base={qty_base:.6f} "
                    f"doesn't satisfy LOT_SIZE/min_quantity/min_notional"
                )
                return

            # NTI-F1: HEDGING PositionId — suffix MUST end with LONG/SHORT,
            # not a numeric sequence. Prior "V12-{sym}-SHORT-{seq}" ended
            # with a number and mis-routed HEDGING reduces.
            position_id = build_hedging_position_id(
                prefix="V12",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.SHORT,
            )
            self._pending_entries[order_id.value] = sym
            self._pending_entry_context[sym] = PendingEntryContext(
                entry_ts=ts, stop_fraction=stop_frac,
                leverage=self._short_leverage, size_usdt=size_usdt,
                direction="short",
                nt_position_id=str(position_id),
            )
            order = MarketOrder(
                trader_id=self.trader_id,
                strategy_id=self.id,
                instrument_id=iid,
                client_order_id=order_id,
                order_side=OrderSide.SELL,
                quantity=qty,
                time_in_force=TimeInForce.IOC,
                init_id=UUID4(),
                ts_init=self.clock.timestamp_ns(),
            )
            self.submit_order(order, position_id=position_id)
        else:
            # Dry-run PID parity so the pg_dual_write row carries a usable
            # nt_position_id key for downstream joins.
            self._order_seq += 1
            dry_pid = build_hedging_position_id(
                prefix="V12",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.SHORT,
            )
            pos = OpenPosition(
                symbol=sym, direction="short",
                entry_price=price, entry_ts=ts,
                peak_price=price, trough_price=price,
                stop_fraction=stop_frac,
                leverage=self._short_leverage,
                size_usdt=size_usdt,
                nt_position_id=str(dry_pid),
            )
            self._open_positions[sym] = pos
            log.info(
                f"[V1.2] DRY short: {sym} @ {price:.4f} "
                f"size=${size_usdt:,.0f} lev={self._short_leverage:.1f}x stop={stop_frac:.4f}"
            )
            _pg_nt_pid = (
                str(dry_pid) if self._cfg.pg_nt_position_id_enabled else None
            )
            record_open(
                self._pg,
                symbol=sym, direction="short",
                entry_price=price,
                size_usdt=size_usdt,
                entry_time_ns=int(ts.value),
                strategy_version=self._cfg.nui_version,
                weight=size_usdt, dry_run=True,
                stop_at_entry=stop_frac,
                nt_position_id=_pg_nt_pid,
            )

    # ═══════════════════════════════════════════════════════════════
    # Short exit dispatcher (regime-independent, ATR-trail variant)
    # ═══════════════════════════════════════════════════════════════

    def _check_short_exit(
        self,
        sym: str,
        c: float,
        dc_mid: float | None,
        bar_ts: pd.Timestamp,
    ) -> bool:
        """
        Dedicated short-exit path. Called every bar from on_bar regardless
        of BTC regime. Layered exit triggers (any one fires):
          1. exit_pending stale-watchdog (clear after 5 bars w/o resolution)
          2. Max-hold (if short_max_hold_gate enabled)
          3. ATR-trailing on trough: close >= trough × (1 + stop_fraction)
          4. Donchian-mid recovery: close > dc_mid

        Returns True if an exit was submitted (or watchdog cleared a stale
        pending). Caller's `return` after this prevents re-evaluating
        entries on the same bar for an exiting symbol.
        """
        pos = self._open_positions.get(sym)
        if pos is None or pos.direction != "short":
            return False

        # ── Stale watchdog ──────────────────────────────────────────
        # If close_position was submitted but the NT close-event never
        # arrived (engine quirk, partial fill, etc), exit_pending stays
        # True forever and the position is stuck. After 5 bars, clear
        # the flag and re-submit.
        if pos.exit_pending:
            stale_n = getattr(pos, "_short_exit_pending_bars", 0) + 1
            pos._short_exit_pending_bars = stale_n  # type: ignore[attr-defined]
            if stale_n > 5:
                log.warning(
                    f"[V1.2] short exit_pending stale-cleared for {sym} "
                    f"(no close event after {stale_n} bars) — re-submitting"
                )
                pos.exit_pending = False
                pos._short_exit_pending_bars = 0  # type: ignore[attr-defined]
                # fall through to re-evaluate exit triggers
            else:
                return False

        # ── Regime flip force-exit ──────────────────────────────────
        # Preserve original strategy intent: if BTC flips bull, close all
        # shorts immediately. Acts as a hard cap on bull-tail exposure.
        if self._btc_is_bull:
            log.info(f"[V1.2] Short regime-flip exit: {sym} (BTC bull)")
            self._exit_position(sym, "regime_bull_force_exit_short", exit_price=c)
            return True

        # ── Max-hold force exit ─────────────────────────────────────
        if self._cfg.short_max_hold_gate and pos.entry_ts is not None:
            held_h = (bar_ts - pos.entry_ts).total_seconds() / 3600.0
            if held_h >= self._cfg.short_max_hold_hours:
                log.info(
                    f"[V1.2] Short max-hold exit: {sym} held {held_h:.0f}h "
                    f">= {self._cfg.short_max_hold_hours}h"
                )
                self._exit_position(sym, "short_max_hold_exit", exit_price=c)
                return True

        # ── Update trough (used by stale-data fallback only) ───────
        if c < pos.trough_price:
            pos.trough_price = c

        # ── Chandelier short stop ──────────────────────────────────
        # Anchor: rolling low over chandelier_lookback_bars (22 by default,
        # Chande's original). Stop level = rolling_low + ATR × multiplier.
        # Stop fires when current close climbs above that band.
        # Falls back to trough × (1+stop_fraction) if ATR isn't ready yet
        # (warmup-safe — never opens a position to unbounded risk).
        low_buf = self._low_buffers.get(sym)
        atr_val = self._atr_state.get(sym, float("nan"))
        chand_lookback = max(1, int(getattr(self._cfg, "chandelier_lookback_bars", 22)))
        chand_mult = float(getattr(self._cfg, "chandelier_atr_mult", 3.0))

        if low_buf and len(low_buf) >= 1 and not math.isnan(atr_val) and atr_val > 0:
            window = list(low_buf)[-chand_lookback:]
            rolling_low = min(window)
            chand_stop = rolling_low + (atr_val * chand_mult)
            if c >= chand_stop:
                log.info(
                    f"[V1.2-Chand] Short Chandelier stop: {sym} close={c:.4f} >= "
                    f"chand={chand_stop:.4f} (low={rolling_low:.4f} ATR={atr_val:.4f}×{chand_mult})"
                )
                self._exit_position(sym, "short_chandelier_exit", exit_price=c)
                return True
        else:
            # Warmup fallback: use the trough × (1 + stop_fraction) formula
            # until ATR has enough TR history.
            short_stop = pos.trough_price * (1.0 + pos.stop_fraction)
            if c >= short_stop:
                log.info(
                    f"[V1.2-Chand] Short fallback stop (ATR warmup): {sym} "
                    f"close={c:.4f} >= {short_stop:.4f}"
                )
                self._exit_position(sym, "short_warmup_stop", exit_price=c)
                return True

        # ── Donchian-mid recovery exit ──────────────────────────────
        if dc_mid is not None and c > dc_mid:
            log.info(
                f"[V1.2] Short Donchian-mid exit: {sym} close={c:.4f} "
                f"> dc_mid={dc_mid:.4f}"
            )
            self._exit_position(sym, "short_donchian_mid_exit")
            return True

        return False

    def _exit_position(self, sym: str, reason: str, exit_price: float | None = None) -> bool:
        """Submit a market order to close a position (long or short)."""
        pos = self._open_positions.get(sym)
        if pos is None or pos.exit_pending:
            return False

        iid = self._instrument_ids.get(sym)
        last_close = self._close_buffers[sym][-1] if self._close_buffers[sym] else pos.entry_price
        effective_exit = exit_price if exit_price is not None else last_close

        # PnL: direction-aware
        if pos.direction == "long":
            pnl_pct = (effective_exit / pos.entry_price - 1.0) * pos.leverage * 100
            pnl_usdt = pos.size_usdt * (effective_exit / pos.entry_price - 1.0) * pos.leverage
        else:
            pnl_pct = (1.0 - effective_exit / pos.entry_price) * pos.leverage * 100
            pnl_usdt = pos.size_usdt * (1.0 - effective_exit / pos.entry_price) * pos.leverage

        if not self._cfg.dry_run and iid is not None:
            nt_positions = self.cache.positions_open(strategy_id=self.id, instrument_id=iid)
            if not nt_positions:
                self._open_positions.pop(sym, None)
                return False
            # HEDGING OMS may have both long+short legs open on the same
            # instrument. Pick the leg matching pos.direction; fall back to
            # first if no side info available.
            from nautilus_trader.model.enums import PositionSide as _PS
            _want_side = _PS.LONG if pos.direction == "long" else _PS.SHORT
            nt_position = next(
                (p for p in nt_positions if getattr(p, "side", _want_side) == _want_side),
                nt_positions[0],
            )
            self._pending_exit_reasons[sym] = reason
            pos.exit_pending = True
            # SLBT: bypass SDK log-truth gate in backtest mode (see SL-12).
            if self._cfg.backtest_mode:
                self.close_position(nt_position)
                return True
            # WS-2.1 Stage 3a (2026-05-01): route close through central
            # SDK API (L4 of the log-truth architecture). See
            # docs/RECONCILIATION_ARCHITECTURE.md section 13 and
            # VisionDonchianV1C_NT.py:1637 for the canonical comment.
            close_ok = False
            if self._nui_client is not None:
                try:
                    close_ok = self._nui_client.close_position(
                        str(nt_position.id),
                        order_type="market",
                        reduce_only=True,
                    )
                except Exception as exc:
                    log.error(
                        f"[V1.2] close via SDK raised for {sym} "
                        f"pos_id={nt_position.id}: {exc}"
                    )
                    close_ok = False
            if not close_ok:
                log.error(
                    f"[V1.2] close REJECTED by log-truth gate: {sym} "
                    f"pos_id={nt_position.id} -- not in live_trades for "
                    f"this strategy. NO order submitted; clearing exit_pending."
                )
                pos.exit_pending = False
                self._pending_exit_reasons.pop(sym, None)
                return False
            return True
        else:
            self._open_positions.pop(sym, None)
            self._equity += pnl_usdt
            self._realized_pnl_tally += pnl_usdt
            if self._equity > self._peak_equity:
                self._peak_equity = self._equity
                if self._cfg.risk_state_persistence_enabled:
                    save_peak(self._cfg.nui_strategy_id, self._peak_equity)
            log.info(
                f"[V1.2] DRY exit: {sym} dir={pos.direction} reason={reason} "
                f"entry={pos.entry_price:.4f} exit={effective_exit:.4f} "
                f"pnl={pnl_pct:+.2f}% (${pnl_usdt:+,.0f}) eq=${self._equity:,.0f}"
            )

        self._nui_report_close(sym, pos, pnl_pct, reason)
        if self._pg and self._cfg.dry_run:
            entry_ns = int(pos.entry_ts.value) if hasattr(pos.entry_ts, "value") else int(pos.entry_ts.timestamp() * 1e9)
            _pg_close_kwargs = {}
            if self._cfg.pg_nt_position_id_enabled and pos.nt_position_id:
                _pg_close_kwargs["nt_position_id"] = pos.nt_position_id
            self._pg.log_trade_close(
                symbol=sym, entry_time_ns=entry_ns,
                exit_price=effective_exit,
                exit_time_ns=self.clock.timestamp_ns(),
                exit_reason=reason, pnl_pct=pnl_pct / 100.0,
                **_pg_close_kwargs,
            )
        return True

    # ═══════════════════════════════════════════════════════════════════
    # Historical Data Loading
    # ═══════════════════════════════════════════════════════════════════

    def _load_historical_data(self) -> None:
        # SLBT: route to SQLite preload in backtest mode (mirrors SL-12).
        if self._cfg.backtest_mode:
            self._load_historical_data_sqlite()
            return

        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_s1_per_symbol as _pg_sym
        except ImportError:
            return

        dsn = _read_pg_dsn()
        if not dsn:
            return

        max_bars = self._cfg.regime_atr_hist_bars + self._cfg.regime_atr_bars + 200
        preload_end_ts_ns = getattr(self._cfg, "preload_end_ts_ns", None)
        loaded = 0

        for sym in self._bar_types:
            try:
                db_sym = _FUTURES_SYMBOL_MAP.get(sym, sym)
                df = _pg_sym(
                    dsn, db_sym,
                    venue=self._cfg.venue.upper(),
                    timeframe=self._cfg.timeframe,
                    max_bars=max_bars,
                    until_ns=preload_end_ts_ns,
                )
                if df.empty:
                    continue

                for _, row in df.iterrows():
                    c = float(row["close"])
                    h = float(row["high"])
                    lo = float(row["low"])
                    v = float(row["volume"])
                    ts = pd.Timestamp(int(row["ts_ns"]), unit="ns", tz="UTC")

                    prev_c = self._close_buffers[sym][-1] if self._close_buffers[sym] else c
                    self._close_buffers[sym].append(c)
                    self._high_buffers[sym].append(h)
                    self._low_buffers[sym].append(lo)
                    self._volume_buffers[sym].append(v)
                    self._ts_buffers[sym].append(ts)

                    tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
                    self._update_wilder_atr(sym, tr)

                loaded += 1
            except Exception as e:
                log.warning(f"[V1.2] Failed to load {sym}: {e}")

        log.info(f"[V1.2] Warmup: {loaded}/{len(self._bar_types)} symbols loaded")

    def _load_historical_data_sqlite(self) -> None:
        """SLBT backtest-mode preload (mirrors VisionDonchianV1C_SLBT)."""
        db_path = self._cfg.sl_candles_db_path or self._cfg.db_path
        if not db_path:
            log.error("[V1.2][SLBT] no sl_candles_db_path / db_path")
            return
        max_bars = self._cfg.regime_atr_hist_bars + self._cfg.regime_atr_bars + 200
        cutoff_ns = getattr(self._cfg, "preload_end_ts_ns", None)
        venue = self._cfg.venue.upper()
        timeframe = self._cfg.timeframe
        import sqlite3 as _sql
        try:
            con = _sql.connect(db_path)
        except Exception as exc:
            log.error(f"[V1.2][SLBT] connect failed: {exc}")
            return
        loaded = 0
        try:
            for sym in self._bar_types:
                try:
                    db_sym = _FUTURES_SYMBOL_MAP.get(sym, sym)
                    q = (
                        "SELECT ts_ns, high, low, close, volume FROM candles "
                        "WHERE symbol=? AND venue=? AND timeframe=? "
                        + ("AND ts_ns <= ? " if cutoff_ns else "")
                        + "ORDER BY ts_ns DESC LIMIT ?"
                    )
                    params = (
                        (db_sym, venue, timeframe, cutoff_ns, max_bars)
                        if cutoff_ns else (db_sym, venue, timeframe, max_bars)
                    )
                    rows = con.execute(q, params).fetchall()
                    if not rows:
                        continue
                    for ts_ns, hi, lo, cl, vl in reversed(rows):
                        c = float(cl); h = float(hi); l_ = float(lo); v = float(vl)
                        ts = pd.Timestamp(int(ts_ns), unit="ns", tz="UTC")
                        prev_c = (self._close_buffers[sym][-1]
                                  if self._close_buffers[sym] else c)
                        self._close_buffers[sym].append(c)
                        self._high_buffers[sym].append(h)
                        self._low_buffers[sym].append(l_)
                        self._volume_buffers[sym].append(v)
                        self._ts_buffers[sym].append(ts)
                        tr = max(h - l_, abs(h - prev_c), abs(l_ - prev_c))
                        self._update_wilder_atr(sym, tr)
                        # Item 13 (F-A17)
                        self._sl_observe_close(sym, c)
                    loaded += 1
                except Exception as exc:
                    log.warning(f"[V1.2][SLBT] Failed to load {sym}: {exc}")
        finally:
            con.close()
        log.info(f"[V1.2][SLBT] Warmup: {loaded}/{len(self._bar_types)} symbols loaded")

    # ═══════════════════════════════════════════════════════════════════
    # Event Handlers
    # ═══════════════════════════════════════════════════════════════════

    def on_order_filled(self, event: OrderFilled) -> None:
        super().on_order_filled(event)
        oid = event.client_order_id.value
        if oid in self._pending_entries:
            sym = self._pending_entries.pop(oid)
            log.info(f"[V1.2] FILLED entry: {sym} @ {float(event.last_px):.4f}")
        elif oid in self._pending_exits:
            sym = self._pending_exits.pop(oid)
            log.info(f"[V1.2] FILLED exit: {sym} @ {float(event.last_px):.4f}")

    def on_order_rejected(self, event: OrderRejected) -> None:
        super().on_order_rejected(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        reason = getattr(event, "reason", "unknown")
        log.warning(f"[V1.2] Order {oid} rejected: {sym} kind={kind} — {reason}")
        self._cleanup_pending_for_kind(sym, kind)
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self._cfg.nui_strategy_id)

    def on_order_denied(self, event: OrderDenied) -> None:
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        reason = getattr(event, "reason", "unknown")
        log.warning(f"[V1.2] Order {oid} denied: {sym} kind={kind} — {reason}")
        self._cleanup_pending_for_kind(sym, kind)
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self._cfg.nui_strategy_id)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """Cancel cleanup (G2 / K-08).

        Venue-emitted cancels bypass on_order_rejected/denied. Without this
        handler, pos.exit_pending stays True forever on a canceled exit and
        the position can never exit again. Cancels for close_position()
        live exits use NT-auto-generated cids, so we resolve the symbol via
        the cache when shadow maps miss.
        """
        super().on_order_canceled(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        log.info(f"[V1.2] Order {oid} canceled: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    def on_order_expired(self, event: OrderExpired) -> None:
        """TIF expiry cleanup — identical to cancel (terminal-but-not-filled)."""
        super().on_order_expired(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        log.info(f"[V1.2] Order {oid} expired: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    def _fetch_bnb_burn_status(self) -> dict:
        """Signed GET /sapi/v1/bnbBurn/status — HI-5 BNB-burn preflight.
        Returns a safe stub (burn disabled) for demo/testnet mode — Binance
        SAPI endpoints are not accessible with demo credentials. In live mode
        makes a real signed request via strategies/shared/signing.py.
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

    def _run_pg6_bootstrap(self) -> None:
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self._cfg.allow_bnb_discount,
        )
        self._init_nui()
        self._init_pg()

    # ── UPL-1: mark-price push handler ─────────────────────────────────
    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        """Cache latest mark price for push-driven uPnL.

        Binance USDT-M @markPrice@1s emits one update per symbol per
        second. Consumers (_current_equity, get_strategy_equity) read
        from _latest_mark without any additional I/O.
        """
        self._latest_mark[mark.instrument_id] = mark.value

    # ── B2 dynamic leverage: regime -> exchange-side leverage ─────────
    def _leverage_for_regime(self) -> int:
        """Map the current regime to an integer Binance leverage.

        V1.2 has both long leverage (_regime_leverage) and short leverage
        (_short_leverage). We take max() so the exchange-side cap is
        never smaller than either leg's internal sizing model —
        undersizing the exchange side would reject orders. Binance
        /fapi/v1/leverage accepts integer 1..125; ceil so fractional
        1.5× / 3.0× round UP.
        """
        import math
        lev = max(self._regime_leverage, self._short_leverage)
        try:
            lev_int = max(1, min(125, int(math.ceil(float(lev)))))
        except Exception:
            lev_int = 1
        return lev_int

    def _apply_regime_leverage_all(self) -> None:
        """Apply _leverage_for_regime() to every subscribed symbol.

        Idempotent: FuturesRiskClient's (sym, lev, margin_type) cache
        makes steady-state regimes a single REST round-trip per new
        symbol. Regime flips re-issue the REST call once per symbol.
        """
        lev = self._leverage_for_regime()
        mt = self._cfg.leverage_margin_type
        for sym, iid in self._instrument_ids.items():
            try:
                futures_sym = str(iid.symbol).split("-")[0]
                set_symbol_leverage(
                    symbol=futures_sym,
                    leverage=lev,
                    margin_type=mt,
                )
            except FuturesRiskError as exc:
                log.warning(f"[V1.2] set_symbol_leverage failed for {sym}: {exc}")
            except Exception as exc:
                log.warning(f"[V1.2] set_symbol_leverage unexpected error for {sym}: {exc}")

    def on_event(self, event) -> None:
        if isinstance(event, TimeEvent):
            if event.name == "s1v12_heartbeat":
                heartbeat()
                self._nui_heartbeat()

    def on_stop(self) -> None:
        log.info(
            f"[V1.2] on_stop — positions={self._current_open_position_count()} "
            f"equity=${self._current_equity():,.0f}"
        )
        # SLBT (2026-05-12): flush all open positions at engine stop so
        # the reported Sharpe / PnL reflects mark-to-market PnL on stuck
        # legs. Without this, V1.2's trailing-stop-only short exits leave
        # most shorts open in trending markets and biased the closed-only
        # Sharpe to +13 (see SL-13 W1 CFG-0 result).
        if self._cfg.backtest_mode:
            from nautilus_trader.model.enums import PositionSide as _PS
            stuck = list(self._open_positions.keys())
            for sym in stuck:
                pos = self._open_positions.get(sym)
                if pos is None or pos.exit_pending:
                    continue
                iid = self._instrument_ids.get(sym)
                if iid is None:
                    continue
                nt_positions = self.cache.positions_open(
                    strategy_id=self.id, instrument_id=iid,
                )
                if not nt_positions:
                    continue
                _want_side = _PS.LONG if pos.direction == "long" else _PS.SHORT
                nt_position = next(
                    (p for p in nt_positions
                     if getattr(p, "side", _want_side) == _want_side),
                    nt_positions[0],
                )
                self._pending_exit_reasons[sym] = "on_stop_flush"
                pos.exit_pending = True
                try:
                    self.close_position(nt_position)
                except Exception as exc:
                    log.warning(f"[V1.2] on_stop flush {sym} failed: {exc}")
        # UPL-1: symmetric mark-price teardown.
        if self._cfg.mark_price_enabled:
            for sym, iid in self._instrument_ids.items():
                try:
                    self.unsubscribe_mark_prices(iid)
                except Exception:
                    pass
        if self._signal_queue:
            self._signal_queue.clear()
        if self._pg:
            self._pg.close()
        heartbeat()

    def on_save(self) -> dict[str, bytes]:
        state: dict[str, bytes] = {
            "state_schema_version": str(_STATE_SCHEMA_VERSION).encode(),
        }
        allowed_symbols = set(self._cfg.universe)

        open_positions = {
            sym: {
                "symbol": pos.symbol,
                "direction": pos.direction,
                "entry_price": pos.entry_price,
                "entry_ts": pos.entry_ts.isoformat(),
                "peak_price": pos.peak_price,
                "trough_price": pos.trough_price,
                "stop_fraction": pos.stop_fraction,
                "leverage": pos.leverage,
                "size_usdt": pos.size_usdt,
                "exit_pending": pos.exit_pending,
            }
            for sym, pos in self._open_positions.items()
            if sym in allowed_symbols
        }
        if open_positions:
            state["open_positions"] = json.dumps(open_positions).encode()

        pending_entry_context = {
            sym: {
                "entry_ts": ctx.entry_ts.isoformat(),
                "stop_fraction": ctx.stop_fraction,
                "leverage": ctx.leverage,
                "size_usdt": ctx.size_usdt,
                "direction": ctx.direction,
            }
            for sym, ctx in self._pending_entry_context.items()
            if sym in allowed_symbols
        }
        if pending_entry_context:
            state["pending_entry_context"] = json.dumps(pending_entry_context).encode()

        pending_exit_reasons = {
            sym: reason
            for sym, reason in self._pending_exit_reasons.items()
            if sym in allowed_symbols
        }
        if pending_exit_reasons:
            state["pending_exit_reasons"] = json.dumps(pending_exit_reasons).encode()

        state["last_live_equity_snapshot"] = str(float(self._last_live_equity_snapshot)).encode()
        return state

    def on_load(self, state: dict[str, bytes]) -> None:
        if not state:
            return

        unknown_keys = sorted(set(state).difference(_PERSISTED_STATE_KEYS))
        if unknown_keys:
            raise RuntimeError("unknown persisted keys: " + ", ".join(unknown_keys))

        schema_version_raw = state.get("state_schema_version")
        if schema_version_raw is None:
            raise RuntimeError("missing state schema version")
        if schema_version_raw.decode() != str(_STATE_SCHEMA_VERSION):
            raise RuntimeError("unsupported state schema version: " + schema_version_raw.decode())

        allowed_symbols = set(self._cfg.universe)
        self._open_positions = {}
        self._pending_entry_context = {}
        self._pending_exit_reasons = {}

        open_positions_raw = state.get("open_positions")
        if open_positions_raw:
            for sym, payload in json.loads(open_positions_raw.decode()).items():
                if sym not in allowed_symbols:
                    continue
                entry_ts = pd.Timestamp(payload["entry_ts"])
                if entry_ts.tzinfo is None:
                    entry_ts = entry_ts.tz_localize("UTC")
                else:
                    entry_ts = entry_ts.tz_convert("UTC")
                self._open_positions[sym] = OpenPosition(
                    symbol=payload["symbol"],
                    direction=payload.get("direction", "long"),
                    entry_price=float(payload["entry_price"]),
                    entry_ts=entry_ts,
                    peak_price=float(payload["peak_price"]),
                    trough_price=float(payload.get("trough_price", payload["entry_price"])),
                    stop_fraction=float(payload["stop_fraction"]),
                    leverage=float(payload["leverage"]),
                    size_usdt=float(payload["size_usdt"]),
                    exit_pending=bool(payload["exit_pending"]),
                )

        pending_entry_context_raw = state.get("pending_entry_context")
        if pending_entry_context_raw:
            for sym, payload in json.loads(pending_entry_context_raw.decode()).items():
                if sym not in allowed_symbols:
                    continue
                entry_ts = pd.Timestamp(payload["entry_ts"])
                if entry_ts.tzinfo is None:
                    entry_ts = entry_ts.tz_localize("UTC")
                else:
                    entry_ts = entry_ts.tz_convert("UTC")
                self._pending_entry_context[sym] = PendingEntryContext(
                    entry_ts=entry_ts,
                    stop_fraction=float(payload["stop_fraction"]),
                    leverage=float(payload["leverage"]),
                    size_usdt=float(payload["size_usdt"]),
                    direction=payload.get("direction", "long"),
                )

        pending_exit_reasons_raw = state.get("pending_exit_reasons")
        if pending_exit_reasons_raw:
            self._pending_exit_reasons = {
                sym: str(reason)
                for sym, reason in json.loads(pending_exit_reasons_raw.decode()).items()
                if sym in allowed_symbols
            }

        last_live = state.get("last_live_equity_snapshot")
        if last_live:
            self._last_live_equity_snapshot = float(last_live.decode())

    def _reconcile_loaded_auxiliary_state(self) -> None:
        nt_open_positions: dict[str, object] = {}
        # WS-2.1 Stage 3b (2026-05-01): log-truth filter at the cache-read
        # population site. See docs/RECONCILIATION_ARCHITECTURE.md section 13
        # and VisionDonchianV1C_NT.py:_reconcile_loaded_auxiliary_state for
        # the canonical comment.
        log_keys = _fetch_log_truth_keys(
            getattr(self, "_pg", None),
            getattr(self._cfg, "nui_strategy_id", "") or "",
        )
        try:
            for position in self.cache.positions_open(strategy_id=getattr(self, "id", None)):
                if not _admit_cache_position(position, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                    pid_str = getattr(getattr(position, "id", None), "value", "") or str(getattr(position, "id", ""))
                    log.warning(
                        f"[V1.2] log-truth skip cache position during recon: "
                        f"pid={pid_str} -- no strategy prefix and not in "
                        f"live_trades log; refusing to seed strategy state"
                    )
                    continue
                sym = self._sym_from_instrument_id(position.instrument_id)
                if sym is not None:
                    nt_open_positions[sym] = position
        except Exception as exc:
            raise RuntimeError("unable to read NT open positions") from exc

        nt_open_symbols = set(nt_open_positions)

        for sym in list(self._pending_entry_context):
            if sym not in nt_open_symbols:
                continue
            pending = self._pending_entry_context.pop(sym)
            if sym in self._open_positions:
                continue
            position = nt_open_positions[sym]
            entry_price = float(getattr(position, "avg_px_open", 0.0))
            self._open_positions[sym] = OpenPosition(
                symbol=sym,
                direction=pending.direction,
                entry_price=entry_price,
                entry_ts=pending.entry_ts,
                peak_price=entry_price,
                trough_price=entry_price,
                stop_fraction=pending.stop_fraction,
                leverage=pending.leverage,
                size_usdt=pending.size_usdt,
            )

        unresolved = sorted(sym for sym in self._pending_entry_context if sym not in nt_open_symbols)
        if unresolved:
            raise RuntimeError("unresolved pending entries: " + ", ".join(unresolved))

        for sym in list(self._open_positions):
            if sym not in nt_open_symbols:
                self._open_positions.pop(sym, None)
                self._pending_exit_reasons.pop(sym, None)

        missing = sorted(nt_open_symbols.difference(self._open_positions))
        if missing:
            raise RuntimeError("NT positions missing auxiliary: " + ", ".join(missing))

    # ═══════════════════════════════════════════════════════════════════
    # Symbol Resolution
    # ═══════════════════════════════════════════════════════════════════

    def _sym_from_bar(self, bar: Bar) -> Optional[str]:
        raw = bar.bar_type.instrument_id.symbol.value
        return self._sym_from_instrument_id(raw)

    def _sym_from_instrument_id(self, instrument_id) -> Optional[str]:
        raw = instrument_id
        if hasattr(instrument_id, "symbol"):
            raw = instrument_id.symbol.value
        raw = str(raw)
        base = raw.replace("USDT-PERP", "")
        if base in _FUTURES_SYMBOL_REVERSE:
            return _FUTURES_SYMBOL_REVERSE[base]
        if base in self._bar_types:
            return base
        return None

    def _pop_pending_order_symbol(self, oid: str) -> Optional[str]:
        if oid in self._pending_entries:
            return self._pending_entries.pop(oid)
        if oid in self._pending_exits:
            return self._pending_exits.pop(oid)
        return None

    def _resolve_order_sym_and_kind(self, event) -> tuple[Optional[str], Optional[str]]:
        """Resolve (sym, kind) for an order lifecycle event.

        Shadow maps take priority (structured entry cids like
        ``V12-LENTRY-<sym>-<seq>`` / ``V12-SENTRY-...`` / ``V12-EXIT-...``
        live in ``_pending_entries`` / ``_pending_exits``). For unknown cids
        — notably the NT-auto-minted cids produced by ``close_position()``
        for live exits — the cache is authoritative:
        ``cache.order(cid).instrument_id`` maps to the symbol and
        ``is_reduce_only`` classifies entry vs exit (``close_position``
        sets ``reduce_only=True`` internally).

        Returns
        -------
        (sym, kind) : tuple[str | None, {'entry', 'exit'} | None]
            Both ``None`` when the event cannot be resolved (cache miss).
        """
        oid = event.client_order_id.value
        if oid in self._pending_entries:
            return self._pending_entries.pop(oid), "entry"
        if oid in self._pending_exits:
            return self._pending_exits.pop(oid), "exit"
        order = self.cache.order(event.client_order_id)
        if order is None:
            return None, None
        sym = self._sym_from_instrument_id(order.instrument_id)
        kind = "exit" if bool(getattr(order, "is_reduce_only", False)) else "entry"
        return sym, kind

    def _cleanup_pending_for_kind(self, sym: Optional[str], kind: Optional[str]) -> None:
        """Reset shadow state for a terminal-but-not-filled order.

        Shared by on_order_canceled / on_order_expired / on_order_rejected /
        on_order_denied — all four leave the order unfilled and must release
        pending-side locks (``_pending_entry_context`` for entries,
        ``_pending_exit_reasons`` + ``pos.exit_pending`` for exits).
        """
        if not sym or kind is None:
            return
        if kind == "entry":
            self._pending_entry_context.pop(sym, None)
        elif kind == "exit":
            self._pending_exit_reasons.pop(sym, None)
            pos = self._open_positions.get(sym)
            if pos is not None:
                pos.exit_pending = False

    # ═══════════════════════════════════════════════════════════════════
    # NautilusUI Integration
    # ═══════════════════════════════════════════════════════════════════

    def _init_nui(self) -> None:
        if not self._cfg.nui_db_path:
            return
        null_client = _NullNUIClient()
        try:
            for search in [_Path(__file__).parent.parent.parent, _Path("/app")]:
                sdk_dir = search / "sdk"
                if (sdk_dir / "client.py").exists():
                    if str(search) not in sys.path:
                        sys.path.insert(0, str(search))
                    from sdk.client import NautilusUIClient
                    self._nui_client = NautilusUIClient(
                        strategy_id=self._cfg.nui_strategy_id,
                        display_name=self._cfg.nui_display_name,
                        version=self._cfg.nui_version,
                        mode=self._cfg.nui_mode,
                        db_path=self._cfg.nui_db_path,
                        trades_db_path=self._cfg.trades_db_path,
                        venue="BINANCE",
                        poll_interval_s=self._cfg.nui_heartbeat_interval_m * 60,
                        data_interval_s=3600,
                        # Capital truth source: pass config-declared initial_equity
                        # so SDK.register() can detect mid-session capital edits and
                        # atomically reset equity_peak + peak_seeded_at. See
                        # ops/docs/system/CAPITAL_TRUTH_SOURCE.md.
                        initial_equity=float(self._cfg.initial_equity),
                    )
                    # actor=self auto-wires SDK default handlers for
                    # force_exit, reduce_position, resubmit_order via NT
                    # primitives. Custom callback below overwrites the
                    # force_exit default.
                    self._nui_client.register(actor=self)
                    self._nui_client.set_command_callback("force_exit", self._handle_force_exit_command)
                    # AUD-009 / W1.T3: seed canonical config_* metadata.
                    from strategies.shared.nui_pg_wiring import seed_strategy_config_metadata
                    seed_strategy_config_metadata(self._nui_client, self._cfg)
                    self._nui_client.set_metadata("cap_force_exit_all", "true")
                    # CAP-FLAG-RESTORE 2026-04-26: cap_pause_entries was set
                    # in V2; cutover dropped it → NUI Pause-Entries button
                    # greyed out. The pause command is handled natively by
                    # the SDK (no strategy callback needed).
                    self._nui_client.set_metadata("cap_pause_entries", "true")
                    # NT-V3 item 51-C/a: KILL SWITCH /risk/set-state was 409'ing
                    # because cap_reset_halt was unset. Bridge actor routes the
                    # state change into circuit_breaker.
                    self._nui_client.set_metadata("cap_reset_halt", "true")
                    return
        except Exception as e:
            log.warning(f"[V1.2] NUI init failed: {e}")
            self._nui_client = null_client
            return
        self._nui_client = null_client

    def _init_pg(self) -> None:
        """Initialize PostgreSQL trade writer (W2-004). Graceful fallback."""
        try:
            from sdk.pg_trade_writer import PgTradeWriter
            self._pg = PgTradeWriter(
                strategy_id=self._cfg.nui_strategy_id,
                venue=self._cfg.venue.upper(),
            )
            self._pg.connect()
            if not self._pg.connected:
                self._pg = None
        except Exception:
            self._pg = None

    def _nui_log(self, level: str, message: str) -> None:
        py_level = getattr(logging, level.upper(), logging.INFO)
        log.log(py_level, f"[V1.2] {message}")
        if self._nui_client:
            try:
                self._nui_client.log(level.upper(), message)
            except Exception:
                pass

    def _current_equity(self) -> float:
        if self._cfg.dry_run:
            return self._equity

        strategy_id = getattr(self, "id", None)
        equity = self._cfg.initial_equity
        try:
            for position in self.cache.positions(strategy_id=strategy_id):
                realized_pnl = getattr(position, "realized_pnl", None)
                if realized_pnl is not None:
                    equity += float(realized_pnl.as_double())
            for position in self.cache.positions_open(strategy_id=strategy_id):
                # UPL-1: prefer pushed mark price (subscribe_mark_prices)
                # over last close-bar. Mark cache is updated once per
                # second so uPnL tracks live market rather than the last
                # completed 1h bar — fixes the "stuck UPNL" bug family.
                mark_price = self._latest_mark.get(position.instrument_id)
                if mark_price is not None:
                    px = mark_price
                else:
                    sym = self._sym_from_instrument_id(position.instrument_id)
                    if sym is not None and self._close_buffers.get(sym):
                        last_close = self._close_buffers[sym][-1]
                    else:
                        last_close = float(getattr(position, "avg_px_open", 0.0))
                    px = self.cache.instrument(position.instrument_id).make_price(last_close)
                equity += float(position.unrealized_pnl(px).as_double())
        except Exception:
            return self._last_live_equity_snapshot

        self._last_live_equity_snapshot = equity
        return equity

    def _current_open_position_symbols(self) -> set[str]:
        # WS-2.1 audit H2 (2026-05-01): apply log-truth filter so foreign
        # cross-strategy phantoms do not pollute entry gating. See
        # docs/RECONCILIATION_ARCHITECTURE.md section 13 and
        # VisionDonchianV1C_NT.py for the canonical comment.
        #
        # SLBT (2026-05-12): in backtest_mode there is no PG and no
        # live_trades table, so the log-truth filter would return an
        # empty set and silently break entry/exit gating. Bypass.
        if getattr(self._cfg, "backtest_mode", False):
            return set(self._open_positions)
        if getattr(self, "is_running", False) and not self._cfg.dry_run:
            try:
                log_keys = _fetch_log_truth_keys(
                    getattr(self, "_pg", None),
                    getattr(self._cfg, "nui_strategy_id", "") or "",
                )
                result: set[str] = set()
                for pos in self.cache.positions_open(strategy_id=getattr(self, "id", None)):
                    if not _admit_cache_position(pos, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                        continue
                    sym = self._sym_from_instrument_id(pos.instrument_id)
                    if sym is not None:
                        result.add(sym)
                return result
            except Exception:
                return set(self._open_positions)
        return set(self._open_positions)

    def _current_open_position_count(self) -> int:
        # WS-2.1 audit H2 (2026-05-01): align count with the log-truth
        # admitted set used by _current_open_position_symbols. Used by
        # max_open_trades gating; phantom-inflated counts would falsely
        # trigger the cap.
        # SLBT (2026-05-12): see _current_open_position_symbols.
        if getattr(self._cfg, "backtest_mode", False):
            return len(self._open_positions)
        if getattr(self, "is_running", False) and not self._cfg.dry_run:
            return len(self._current_open_position_symbols())
        return len(self._open_positions)

    # ── Operator force_exit (restored from V2 — was dropped during NUI V3 cutover) ──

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
            pos = self._open_positions.get(sym)
            if pos is not None:
                px = float(getattr(pos, "entry_price", 0.0) or 0.0)
                if np.isfinite(px) and px > 0.0:
                    return px
        except Exception:
            pass
        return None

    def _handle_force_exit_command(self, payload: dict) -> None:
        """NautilusUI callback for force-exit — delegates to the central
        ``NautilusUIClient.close_position`` / ``close_all_positions`` API.

        Direction is resolved from PG ``live_trades.pos_dir`` inside the
        SDK helper. The strategy's own ``_exit_position`` remains for
        strategy-driven exits and is not consulted for operator force-exits,
        which eliminates the chance of the spot wrong-direction bug
        infecting operator actions on this bidirectional Donchian variant.
        """
        raw_tid = str(payload.get("tradeid", "all")).strip()
        order_type = str(payload.get("ordertype") or payload.get("order_type") or "market")
        try:
            limit_price: float | None = (
                float(payload["price"]) if payload.get("price") is not None
                else float(payload["limit_price"]) if payload.get("limit_price") is not None
                else None
            )
        except (TypeError, ValueError):
            limit_price = None

        if raw_tid.lower() == "all":
            try:
                n = self._nui_client.close_all_positions(
                    order_type=order_type,
                    symbol=payload.get("symbol"),
                )
            except Exception as exc:
                self._nui_log("ERROR", f"[CMD] force_exit ALL failed: {exc}")
                raise
            self._nui_log("INFO", f"[CMD] force_exit ALL submitted={n}")
            return

        try:
            ok = self._nui_client.close_position(
                raw_tid,
                order_type=order_type,
                limit_price=limit_price,
                reduce_only=False,
            )
        except Exception as exc:
            self._nui_log("ERROR", f"[CMD] force_exit {raw_tid} failed: {exc}")
            raise

        if not ok:
            raise RuntimeError(
                f"force_exit could not submit close for tradeid={raw_tid} "
                "(no matching open live_trades row)"
            )
        self._nui_log("INFO", f"[CMD] force_exit submitted=1 tradeid={raw_tid}")

    def _nui_heartbeat(self) -> None:
        if self._nui_client:
            try:
                long_count = sum(1 for p in self._open_positions.values() if p.direction == "long")
                short_count = sum(1 for p in self._open_positions.values() if p.direction == "short")
                self._nui_client.poll(
                    equity=self._current_equity(),
                    open_positions=self._current_open_position_count(),
                    extra=f"regime={self._regime_state} bull={self._btc_is_bull} L={long_count} S={short_count}",
                )
            except Exception:
                pass

    def on_position_opened(self, event) -> None:
        sym = self._sym_from_instrument_id(event.instrument_id)
        if sym is None:
            return

        pending = self._pending_entry_context.pop(sym, None)
        entry_ts = unix_nanos_to_dt(getattr(event, "ts_opened", 0))
        if pending is not None:
            entry_ts = pending.entry_ts
        entry_ts = pd.Timestamp(entry_ts)
        if entry_ts.tzinfo is None:
            entry_ts = entry_ts.tz_localize("UTC")
        else:
            entry_ts = entry_ts.tz_convert("UTC")

        fill_price = float(event.avg_px_open)
        direction = pending.direction if pending is not None else "long"
        pid_str = pending.nt_position_id if pending is not None else ""
        # Fallback: NT-side position_id from the event if the pending
        # context lost the mint.
        if not pid_str:
            evt_pid = getattr(event, "position_id", None)
            if evt_pid is not None:
                pid_str = str(evt_pid)
        self._open_positions[sym] = OpenPosition(
            symbol=sym,
            direction=direction,
            entry_price=fill_price,
            entry_ts=entry_ts,
            peak_price=fill_price,
            trough_price=fill_price,
            stop_fraction=pending.stop_fraction if pending else self._cfg.stoploss,
            leverage=pending.leverage if pending else self._regime_leverage,
            size_usdt=pending.size_usdt if pending else 0.0,
            nt_position_id=pid_str,
        )
        entry_ns = int(event.ts_opened) if hasattr(event, "ts_opened") else self.clock.timestamp_ns()
        _pg_nt_pid = (
            pid_str if self._cfg.pg_nt_position_id_enabled and pid_str else None
        )
        fill_qty = float(getattr(event, "last_qty", 0.0) or 0.0)
        record_open(
            self._pg,
            symbol=sym, direction=direction,
            entry_price=fill_price,
            qty=fill_qty,
            entry_time_ns=entry_ns,
            strategy_version=self._cfg.nui_version,
            weight=pending.size_usdt if pending else 0.0,
            dry_run=False,
            stop_at_entry=pending.stop_fraction if pending else None,
            nt_position_id=_pg_nt_pid,
        )

    def on_position_closed(self, event) -> None:
        sym = self._sym_from_instrument_id(event.instrument_id)
        if sym is None:
            return

        pos = self._open_positions.pop(sym, None)
        reason = self._pending_exit_reasons.pop(sym, None) or "nt_position_closed"
        if pos is None:
            return

        pnl_pct = float(getattr(event, "realized_return", 0.0)) * 100.0
        # Tally strategy-local realised PnL so get_strategy_equity can
        # isolate this strategy from others on the same sub-account.
        # Prefer NT Money object; fall back to pct × notional approximation.
        realized_money = getattr(event, "realized_pnl", None)
        if realized_money is not None:
            try:
                self._realized_pnl_tally += float(realized_money.as_double())
            except Exception:
                self._realized_pnl_tally += pos.size_usdt * (pnl_pct / 100.0)
        else:
            self._realized_pnl_tally += pos.size_usdt * (pnl_pct / 100.0)
        self._nui_report_close(sym, pos, pnl_pct, reason)
        if self._pg:
            entry_ns = int(pos.entry_ts.value) if hasattr(pos.entry_ts, "value") else int(pos.entry_ts.timestamp() * 1e9)
            exit_ns = int(getattr(event, "ts_closed", self.clock.timestamp_ns()))
            exit_price = self._close_buffers[sym][-1] if self._close_buffers.get(sym) else pos.entry_price
            _pg_close_kwargs = {}
            if self._cfg.pg_nt_position_id_enabled and pos.nt_position_id:
                _pg_close_kwargs["nt_position_id"] = pos.nt_position_id
            self._pg.log_trade_close(
                symbol=sym, entry_time_ns=entry_ns,
                exit_price=float(exit_price), exit_time_ns=exit_ns,
                exit_reason=reason, pnl_pct=pnl_pct / 100.0,
                **_pg_close_kwargs,
            )

    def _nui_report_close(self, sym: str, pos: OpenPosition, pnl_pct: float, reason: str) -> None:
        if self._nui_client:
            try:
                exit_price = self._close_buffers[sym][-1] if self._close_buffers[sym] else pos.entry_price
                now_str = datetime.now(timezone.utc).isoformat()
                entry_str = pos.entry_ts.isoformat() if hasattr(pos.entry_ts, 'isoformat') else str(pos.entry_ts)
                self._nui_client.report_closed_trade(
                    symbol=sym,
                    direction=pos.direction,
                    entry_price=pos.entry_price,
                    exit_price=exit_price,
                    entry_time=entry_str,
                    exit_time=now_str,
                    pnl_pct=pnl_pct,
                    hold_bars=0,
                    reason=reason,
                )
            except Exception:
                pass
