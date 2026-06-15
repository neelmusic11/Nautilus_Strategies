# ruff: noqa: ERA001
# ============================================================================
# S1V12 SHORT-LEG CORRECTIONS — v2-FIXED REFERENCE SNAPSHOT (DO NOT EDIT).
#
# VERBATIM copy of VisionDonchianV1_2_NT.py as it stands AFTER the 6 confirmed
# short-leg corrections (FIX-1 native short stop, FIX-2 pair-EMA seeding, FIX-3
# leverage [YAML only], FIX-4 split funding counter, FIX-5 venue-inferred
# adopted direction, FIX-6 regime-independent short-exit dispatcher), with the
# single mechanical change of renaming the strategy + config classes
#   VisionDonchianV1_2_NTStrategy -> VisionDonchianV1_2_NTStrategyV2Fixed
#   VisionDonchianV1_2_NTConfig   -> VisionDonchianV1_2_NTConfigV2Fixed
# so the pre-fix frozen anchor (_visiondonchian_v1_2_v1_frozen.py) and this
# post-fix reference can both be imported in one test process.
#
# PURPOSE: SHORT-LEG reference for the parity discipline. The LD-22 long-leg
# golden-parity gate (NT-V3 tests/migration/test_s1_vd_v12_parity.py) continues
# to assert v1-frozen == live for the LONG leg (forced bull regime), proving the
# long leg is byte-identical. Intentional short-leg divergences from the frozen
# anchor are documented in DRIFT_NOTE_short_leg_fixes.md in this directory. NOT
# wired into any container; delete once the short-leg fixes are R1/R2-signed-off.
# ============================================================================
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

HEALTH_FILE  = _Path("/tmp/s1_vd_v12_bidir_health")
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


class VisionDonchianV1_2_NTConfigV2Fixed(StrategyConfig, frozen=True, forbid_unknown_fields=True):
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

    # ── FIX-1: native exchange catastrophic stop (survives container death) ──
    # short_native_stop_enabled: on every SHORT entry fill, submit a reduce-only
    #   StopMarketOrder (BUY) at entry_price × (1 + short_native_stop_pct) so the
    #   position is protected ON THE VENUE even if the strategy process dies
    #   between bars. The in-memory software trailing stop in _check_short_exit
    #   remains the primary, tighter exit; this is the crash-survival backstop.
    #   Default True — the YAML declares capabilities:[native_stop].
    # long_native_stop_enabled: the symmetric long-side floor. Default FALSE and
    #   left OFF pending an explicit operator decision, because adding it changes
    #   the long-leg order flow and would break the LD-22 long-leg golden-parity
    #   gate (which exercises only the long leg). Flip to True only after the
    #   operator accepts a re-baselined long-leg parity artifact.
    # *_native_stop_pct: catastrophic floor distance. Defaults to the existing
    #   hard stoploss (0.20) so the native stop sits at/with the software floor.
    short_native_stop_enabled: bool = True
    long_native_stop_enabled:  bool = False
    short_native_stop_pct: float = 0.20
    long_native_stop_pct:  float = 0.20

    # ── SLBT Gate Stack (canonical schema — see strategies/GATE_REGISTRY.md) ──
    # Schema is fleet-uniform; presence ≠ wired. In V1.2 today:
    #   - g7_volume_sort: live (defined above at L134, wired at L747/852).
    #   - g1/g9 hardcoded inline (same as V1C); g1_enabled/g9_enabled toggles
    #     below are fleet aliases and do not affect the inline implementations.
    #   - rc1 effective via min_history_months > 0; rc1_enabled toggle below
    #     is the fleet alias. Setting it does nothing unless V1.2 is later
    #     refactored to consult the boolean.
    #   - All other *_enabled toggles: unwired in V1.2 — fields present so
    #     NUI sees the same toggle menu as the SLGateMixin strategies.
    g1_enabled:          bool = False
    g2_enabled:          bool = False
    g9_enabled:          bool = False
    g9_liq_enabled:      bool = False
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
    nui_strategy_id:  str = "s1_vd_v12_bidir_binance_nt"
    nui_display_name: str = "VisionDonchian V1.2 (NT)"
    nui_version:      str = "1.2.0"
    nui_mode:         str = "dry"
    nui_heartbeat_interval_m: int = 3
    # AUD-035 fleet remediation 2026-05-22: run.py:667-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True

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
# FIX-1 (short-leg correction): exchange-level catastrophic stop. Reuses the
# established fleet pattern in strategies/shared/hard_floor_stop.py (AL-P1-ORD-001),
# the same StopMarketOrder(reduce_only=True) helper other strategies use. The
# native stop survives a container death between bars; the in-memory software
# trailing stop in _check_short_exit stays the primary (tighter) exit.
from strategies.shared.hard_floor_stop import (
    submit_hard_floor_stop as _submit_hard_floor_stop,
    cancel_hard_floor_stop as _cancel_hard_floor_stop,
)
# B-007 (5th deletion): S1V12 no longer inherits the 4 shared mixins. The two
# that carried behavior (OrderLifecycle = pure logging+super-chain;
# PositionMetadata = stateful overlay) are now held by COMPOSITION via the
# faithful 1:1 services below (the SAME services proven by B-006/S6 and the
# B-007 S1V1C/S11/S5 migrations). SLGateMixin + DailyPnLKillMixin were DORMANT
# in S1V12 (zero call sites; all gate toggles default-false; S1V12 uses its own
# inline G1/G2/G9 gates + regime leverage) and are dropped entirely — their
# config fields stay on the dataclass above for NUI schema parity. The four
# mixin modules remain in strategies/shared/ as deprecated shims for the rest of
# the fleet migration.
from strategies.shared.services import (
    OrderLogService,
    PositionMetadataService,
)
from strategies.shared.futures_risk import (
    FuturesRiskError,
    configure as _fr_configure,
    get_strategy_equity,
    set_symbol_leverage,
)
from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.risk_state import load_peak, save_peak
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


BLACKLIST = frozenset(["LUNA", "LUNC", "USTC", "BNB"])  # operates on LOGICAL symbols (e.g. "BNB") — universe-level hard exclusion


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
    # FIX-4 (short-leg correction): the funding crowding persistence used to be
    # ONE shared `persist_counter` that the LONG check drove positive (bars
    # above median) and the SHORT check drove negative (bars below median).
    # Because both legs mutated the same int, a long-accumulated count leaked
    # into short crowding logic (and vice versa) — e.g. a symbol that had been
    # long-crowded for many bars carried a large positive counter into the bear
    # regime, where the short check's `max(persist_counter, 0)` /
    # `abs(persist_counter)` arithmetic mis-read it. Split into two independent
    # per-leg counters; each leg's threshold semantics are preserved exactly.
    long_persist_counter:  int = 0
    short_persist_counter: int = 0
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


@dataclass
class _V12EntryMetadata:
    """Per-position metadata for V1.2 — long/short bidirectional positions.

    Stored via PositionMetadataMixin; read by L2 fill_handlers on exit fill.
    Fields align with the L2 _resolve_close_pnl contract.
    """
    direction: str = "long"        # "long" or "short"
    entry_price: float = 0.0       # actual fill price
    size_usdt: float = 0.0
    entry_time_ns: int = 0

    def to_dict(self) -> dict:
        from dataclasses import asdict
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "_V12EntryMetadata":
        return cls(
            direction=str(d.get("direction", "long")),
            entry_price=float(d.get("entry_price", 0.0)),
            size_usdt=float(d.get("size_usdt", 0.0)),
            entry_time_ns=int(d.get("entry_time_ns", 0)),
        )


# ═══════════════════════════════════════════════════════════════════════════
# SECTION D — NautilusTrader Strategy
# ═══════════════════════════════════════════════════════════════════════════

class VisionDonchianV1_2_NTStrategyV2Fixed(Strategy):
    """
    VisionDonchian V1.2 — Donchian Breakout with Bear-Regime Short Leg.

    Bull regimes (A/B): long-only Donchian breakout (identical to V1C)
    Bear regimes (C/D): short-only reverse Donchian breakdown

    Flow per bar:
      1. Buffer bar, compute Donchian high/mid/low, update ATR
      2. If BTC bar: update SMA and regime
      3. If bull regime: check long exits, then long entries (V1C logic)
      4. If bear regime: force-exit all LONGS, then check short exits, then short entries

    B-007 (5th deletion): this class no longer inherits OrderLifecycleMixin /
    PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin. Order-event logging is
    held by ``self._order_log`` (OrderLogService) and position metadata by
    ``self._pos_meta`` (PositionMetadataService); the strategy keeps thin
    delegating shims (``attach_metadata`` / ``detach_metadata`` / ``get_metadata`` /
    ``has_metadata`` / ``iter_open_positions`` / ``open_position_count`` /
    ``reconcile_metadata_with_cache`` / ``_save_metadata_state`` /
    ``_load_metadata_state`` …) so any fleet-wide shared module that introspects
    these methods keeps working unchanged. SLGateMixin + DailyPnLKillMixin were
    DORMANT in S1V12 (zero call sites) and are dropped entirely. Behavior is
    byte-identical to the pre-migration 4-mixin class (proven by the LD-22 parity
    gate against ``_visiondonchian_v1_2_v1_frozen.py``).
    """

    # B-007 migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), NT-V3 tests/test_mixin_mro_canonical.py, and
    # NS strategies/shared/tests/test_mixin_mro.py: a composed-service strategy is
    # asserted to hold these services and to NOT inherit the deprecated 4-mixin
    # chain, in place of matching the canonical 4-mixin MRO tail.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
    )

    # ── B-007: composed-service delegating shims ────────────────────────
    # These thin shims preserve the exact method/property surface that the
    # 4-mixin chain used to provide, so that any defensive getattr introspection
    # by fleet-wide shared code keeps working after the mixin inheritance is
    # removed. Each delegates to self._pos_meta (PositionMetadataService), the
    # faithful 1:1 extraction of PositionMetadataMixin. self._pos_meta is
    # constructed in __init__ (where _init_metadata_mixin used to run, H8).
    # NOTE: S1V12 itself never calls these (it tracks positions in its own
    # _open_positions / _pending_entry_context / _pending_exit_reasons dicts and
    # the metadata store stays empty in production) — the shims exist for
    # surface parity exactly as in the V1C migration.

    def attach_metadata(self, position_id_value: str, metadata) -> None:
        self._pos_meta.attach_metadata(position_id_value, metadata)

    def detach_metadata(self, position_id_value: str):
        return self._pos_meta.detach_metadata(position_id_value)

    def get_metadata(self, position_id_value: str):
        # H2: returns the LIVE mutable reference.
        return self._pos_meta.get_metadata(position_id_value)

    def has_metadata(self, position_id_value: str) -> bool:
        return self._pos_meta.has_metadata(position_id_value)

    @property
    def open_metadata_count(self) -> int:
        return self._pos_meta.open_metadata_count

    def all_metadata(self) -> dict:
        return self._pos_meta.all_metadata()

    def open_position_count(self) -> int:
        return self._pos_meta.open_position_count()

    def is_flat_for(self, instrument_id) -> bool:
        return self._pos_meta.is_flat_for(instrument_id)

    def get_open_position_for(self, instrument_id):
        return self._pos_meta.get_open_position_for(instrument_id)

    def iter_open_positions(self):
        return self._pos_meta.iter_open_positions()

    def reconcile_metadata_with_cache(self) -> tuple[int, int]:
        return self._pos_meta.reconcile_metadata_with_cache()

    def register_pending_entry(self, client_order_id_value: str, metadata) -> None:
        self._pos_meta.register_pending_entry(client_order_id_value, metadata)

    def register_pending_exit(self, client_order_id_value: str, symbol: str) -> None:
        self._pos_meta.register_pending_exit(client_order_id_value, symbol)

    def pop_pending_entry_context(self, client_order_id_value: str):
        return self._pos_meta.pop_pending_entry_context(client_order_id_value)

    def pop_pending_exit_context(self, client_order_id_value: str):
        return self._pos_meta.pop_pending_exit_context(client_order_id_value)

    def clear_pending_order(self, client_order_id_value: str) -> None:
        self._pos_meta.clear_pending_order(client_order_id_value)

    def _save_metadata_state(self) -> dict:
        # H3: same on_save key "position_metadata" as the mixin.
        return self._pos_meta.save_state()

    def _load_metadata_state(self, state: dict) -> int:
        return self._pos_meta.load_state(state)

    @property
    def _position_metadata(self) -> dict:
        return self._pos_meta._position_metadata

    def _metadata_class(self) -> type:
        return _V12EntryMetadata

    def __init__(self, config: VisionDonchianV1_2_NTConfigV2Fixed) -> None:
        super().__init__(config)
        self._cfg = config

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
        # B-007: the composed PositionMetadataService replaces the
        # PositionMetadataMixin; constructed here, where _init_metadata_mixin
        # used to run (H8). Holds the _position_metadata / _pending_*_ctx dicts.
        # S1V12 tracks positions in its own _open_positions shadow dict; the
        # service's metadata store stays empty in production (no attach calls).
        self._pos_meta = PositionMetadataService(self, _V12EntryMetadata)
        self._open_positions: dict[str, OpenPosition] = {}

        # ── B-007: order-event logging service (LOW-1 template fix) ─────
        # Seed with id="" here so the attribute exists before any order event
        # can arrive; on_start re-assigns it with the real strategy id once
        # self.id is bound, exactly as the V1C/S11/S5 migrations do.
        self._order_log = OrderLogService(strategy_id="")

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

        # G7-2: order-event logging service (needed before first order submit).
        # B-007: the composed OrderLogService replaces the OrderLifecycleMixin;
        # re-assigned here (where _init_order_lifecycle used to run, H8) with the
        # real strategy id now that self.id is bound. It emits the byte-identical
        # structured log lines from the order-event handlers below.
        self._order_log = OrderLogService(strategy_id=str(self.id))

        # ── Resolve universe ──────────────────────────────────────────
        self._nui_log("INFO", "[1/6] Discovering universe...")
        if self._cfg.universe:
            universe = [s for s in self._cfg.universe if s not in BLACKLIST]
            self._nui_log("INFO", f"  Config universe: {len(universe)} symbols")
        else:
            universe = self._discover_universe_from_db()
            self._nui_log("INFO", f"  Auto-discovered: {len(universe)} symbols from DB")

        if self._cfg.min_history_months > 0:
            universe = self._filter_universe_by_history(universe)
            self._nui_log("INFO", f"  RC1 history filter ({self._cfg.min_history_months}m): {len(universe)} retained")

        if "BTC" in universe:
            universe.remove("BTC")
        universe.insert(0, "BTC")

        # ── Subscribe to bar streams ──────────────────────────────────
        self._nui_log("INFO", f"[2/6] Subscribing to 1h bar streams ({len(universe)} candidates)...")
        bar_spec = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)

        skipped_syms = []
        for i, sym in enumerate(universe):
            futures_base = to_futures_ticker(sym)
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
            heartbeat()

        # ═══════════════════════════════════════════════════════════════
        # SHORT EXIT PATH — regime-independent, evaluated every bar
        # ═══════════════════════════════════════════════════════════════
        # FIX-6 (short-leg correction): shorts must be managed regardless of
        # BTC regime so a bull-flip does not leave a short stuck open. Before
        # this fix the short-exit logic lived INSIDE the bear branch (it only
        # ran while `not _btc_is_bull`), so a short held when BTC flipped bull
        # could only be closed by the coarse "force-exit short" line in the
        # bull branch — which itself never re-pegged the trailing stop or ran
        # the max-hold / watchdog logic. The dedicated `_check_short_exit`
        # method (ported from the league SLBT twin, SL-13) handles ATR-trailing
        # on trough, Donchian-mid recovery, max-hold, an UNCONDITIONAL bull-flip
        # force-exit ("if BTC flips bull, close all shorts immediately"), and a
        # stale-watchdog for a stuck exit_pending. On any open SHORT we run it
        # here and RETURN — this both guarantees exit management every bar and
        # prevents a same-bar short re-entry on the symbol just exited.
        if sym in self._open_positions and self._open_positions[sym].direction == "short":
            self._check_short_exit(sym, c, dc_mid, bar_ts)
            return

        # ═══════════════════════════════════════════════════════════════
        # BULL REGIME (A/B) — Long only (V1C behavior)
        # ═══════════════════════════════════════════════════════════════
        if self._btc_is_bull:
            # NOTE (FIX-6): the leftover-short force-exit that used to live here
            # is now handled by the regime-independent _check_short_exit
            # dispatcher above (its unconditional bull-flip branch). Any open
            # short returns before reaching this point.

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
        # BEAR REGIME (C/D) — Short only
        # ═══════════════════════════════════════════════════════════════
        else:
            # Force-exit any longs left over from bull→bear transition
            if sym in self._open_positions and self._open_positions[sym].direction == "long":
                log.info(f"[V1.2][G1] Force-exit long {sym} — BTC bear regime")
                self._exit_position(sym, "g1_bear_force_exit_long")
                return

            # NOTE (FIX-6): short-EXIT management was moved OUT of this bear
            # branch and into the regime-independent _check_short_exit
            # dispatcher at the top of on_bar. Any symbol with an open short
            # returns before reaching the bear branch, so the block below is
            # ENTRY-only. (Previously the short ATR-trailing / Donchian-mid /
            # max-hold logic lived here and could not run after a bull flip.)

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
            sym = from_futures_ticker(db_sym)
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
                long_persist_counter=0,
                short_persist_counter=0,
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

        # FIX-4: long leg uses its OWN counter (consecutive bars above median).
        if current_rate > median:
            fs.long_persist_counter += 1
        else:
            fs.long_persist_counter = 0

        crowded = current_rate > pct99
        persistent = fs.long_persist_counter >= self._cfg.funding_persist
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

        # Persistence for shorts: if funding below median for 6+ bars, tighten
        # to 5th pctl. FIX-4: short leg uses its OWN counter (consecutive bars
        # below median), no longer borrowing/reusing the long leg's int. The
        # threshold semantics are identical to the prior `abs(counter) >=
        # funding_persist` test — count up while below median, reset otherwise.
        median = float(np.median(rates))
        if current_rate < median:
            fs.short_persist_counter += 1
        else:
            fs.short_persist_counter = 0

        if fs.short_persist_counter >= self._cfg.funding_persist and current_rate < pct5:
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
                self._enter_long(sig["sym"], sig["price"], sig["ts"], sig["stop_frac"])
            else:
                if self._btc_is_bull:
                    break
                if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
                    continue
                short_count = sum(1 for p in self._open_positions.values() if p.direction == "short")
                if short_count >= self._cfg.max_short_trades:
                    break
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
        size_usdt   = slot_base * self._regime_leverage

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
        size_usdt   = slot_base * self._short_leverage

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
        """FIX-6: dedicated short-exit path. Called every bar from on_bar
        REGARDLESS of BTC regime (ported faithfully from the league SLBT twin,
        SL-13). Layered exit triggers (any one fires):
          1. exit_pending stale-watchdog (clear after 5 bars w/o resolution,
             then re-submit — prevents a stuck short when an NT close-event
             never arrives)
          2. UNCONDITIONAL bull-flip force-exit ("if BTC flips bull, close all
             shorts immediately" — the documented original intent)
          3. Max-hold (if short_max_hold_gate enabled)
          4. ATR-trailing on trough: close >= trough × (1 + stop_fraction)
          5. Donchian-mid recovery: close > dc_mid

        Returns True if an exit was submitted (or watchdog cleared a stale
        pending). The caller `return`s after this so the same bar does not also
        evaluate a new short entry on a symbol that just exited.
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

        # ── Update trough (lowest price since short entry) ─────────
        if c < pos.trough_price:
            pos.trough_price = c

        # ── ATR-trailing stop ───────────────────────────────────────
        short_stop = pos.trough_price * (1.0 + pos.stop_fraction)
        if c >= short_stop:
            log.info(
                f"[V1.2] Short ATR stop: {sym} close={c:.4f} >= "
                f"stop={short_stop:.4f} (trough={pos.trough_price:.4f})"
            )
            self._exit_position(sym, "short_atr_trailing_stop", exit_price=c)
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
            nt_position = nt_positions[0]
            self._pending_exit_reasons[sym] = reason
            pos.exit_pending = True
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
    # Universe Discovery
    # ═══════════════════════════════════════════════════════════════════

    def _discover_universe_from_db(self) -> list[str]:
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_s1 as _pg_s1
        except ImportError:
            return []

        dsn = _read_pg_dsn()
        if not dsn:
            return []

        try:
            all_syms_set, _ = _pg_s1(dsn, self._cfg.db_path, max_bars=0)
            all_syms = sorted(all_syms_set)
        except Exception:
            return []

        return [s for s in all_syms if s not in BLACKLIST]

    def _filter_universe_by_history(self, universe: list[str]) -> list[str]:
        min_months = self._cfg.min_history_months
        if min_months <= 0:
            return universe
        ref_dt = self.clock.utc_now()
        cutoff = pd.Timestamp(ref_dt).tz_convert("UTC") - pd.DateOffset(months=min_months)

        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_first_bar_per_symbol_s1 as _pg_first
        except ImportError:
            return universe

        dsn = _read_pg_dsn()
        if not dsn:
            return universe

        try:
            first_ts_ns_map = _pg_first(dsn, venue="BINANCE", timeframe="1h")
        except Exception:
            return universe

        first_bar: dict[str, pd.Timestamp] = {
            sym: pd.Timestamp(ns, unit="ns", tz="UTC")
            for sym, ns in first_ts_ns_map.items()
        }
        kept = []
        for sym in universe:
            db_sym = to_futures_ticker(sym)
            first = first_bar.get(sym) or first_bar.get(db_sym)
            if first is not None and first <= cutoff:
                kept.append(sym)
        return kept

    # ═══════════════════════════════════════════════════════════════════
    # Historical Data Loading
    # ═══════════════════════════════════════════════════════════════════

    def _load_historical_data(self) -> None:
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
                db_sym = to_futures_ticker(sym)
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

                    # FIX-2 (short-leg correction): SEED the per-pair short-trend
                    # EMA from warmup history, exactly mirroring the live on_bar
                    # recursion. Before this, _pair_ema / _pair_ema_count were
                    # in-memory only and started empty on EVERY (re)start, so the
                    # F1 short gate (which needs ema_cnt >= short_pair_sma_bars//2
                    # = 2400 bars = ~100 days of live uptime) re-imposed a ~100-day
                    # short blackout after each container restart. Seeding the EMA
                    # from real history (the way the BTC SMA is already seeded by
                    # filling the close buffer) preserves the 200-day trend-filter
                    # intent while removing the restart blackout. Updated for ALL
                    # symbols except BTC and only when the gate is enabled — same
                    # condition as the live per-bar update.
                    if sym != "BTC" and self._cfg.short_pair_sma_gate:
                        n = self._cfg.short_pair_sma_bars
                        cnt = self._pair_ema_count.get(sym, 0)
                        if cnt == 0:
                            self._pair_ema[sym] = c
                        else:
                            alpha = 2.0 / (n + 1)
                            self._pair_ema[sym] = alpha * c + (1 - alpha) * self._pair_ema[sym]
                        self._pair_ema_count[sym] = cnt + 1

                loaded += 1
            except Exception as e:
                log.warning(f"[V1.2] Failed to load {sym}: {e}")

        log.info(f"[V1.2] Warmup: {loaded}/{len(self._bar_types)} symbols loaded")

    # ═══════════════════════════════════════════════════════════════════
    # Event Handlers
    # ═══════════════════════════════════════════════════════════════════

    def on_order_filled(self, event: OrderFilled) -> None:
        # B-007: the OrderLifecycleMixin used to emit this DEBUG line from
        # super().on_order_filled(); the composed OrderLogService now emits the
        # byte-identical line, then super() reaches Strategy directly.
        self._order_log.log_event(event, "FILLED")
        super().on_order_filled(event)
        oid = event.client_order_id.value
        if oid in self._pending_entries:
            sym = self._pending_entries.pop(oid)
            log.info(f"[V1.2] FILLED entry: {sym} @ {float(event.last_px):.4f}")
        elif oid in self._pending_exits:
            sym = self._pending_exits.pop(oid)
            log.info(f"[V1.2] FILLED exit: {sym} @ {float(event.last_px):.4f}")

    def on_order_rejected(self, event: OrderRejected) -> None:
        # B-007: OrderLogService emits the (byte-identical) WARNING line the
        # mixin used to emit via super(), then super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        reason = getattr(event, "reason", "unknown")
        log.warning(f"[V1.2] Order {oid} rejected: {sym} kind={kind} — {reason}")
        self._cleanup_pending_for_kind(sym, kind)
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self._cfg.nui_strategy_id)

    def on_order_denied(self, event: OrderDenied) -> None:
        # B-007 / H5 — PRESERVE the v1 asymmetry EXACTLY: S1V12's pre-migration
        # on_order_denied OVERRODE the mixin handler WITHOUT calling super(), so
        # the OrderLifecycleMixin's DENIED log NEVER fired for denied events.
        # We therefore intentionally do NOT call self._order_log.log_denial(...)
        # here and do NOT call super() — byte-identical to v1.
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
        # B-007: OrderLogService emits the DEBUG line the mixin used to emit.
        self._order_log.log_event(event, "CANCELED")
        super().on_order_canceled(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        log.info(f"[V1.2] Order {oid} canceled: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    def on_order_expired(self, event: OrderExpired) -> None:
        """TIF expiry cleanup — identical to cancel (terminal-but-not-filled)."""
        # B-007: OrderLogService emits the DEBUG line the mixin used to emit.
        self._order_log.log_event(event, "EXPIRED")
        super().on_order_expired(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        log.info(f"[V1.2] Order {oid} expired: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    # ── B-007: thin order-event overrides (H1) ──────────────────────────
    # In v1 the OrderLifecycleMixin provided a handler for ALL 16 order events
    # — each emitting a structured log line and chaining super() to the NT base.
    # S1V12 overrode only the 5 above. Now that the mixin is removed from the
    # MRO, re-add thin overrides for the 11 events S1V12 did NOT override so
    # their DEBUG/WARNING log lines stay byte-identical to v1. Each logs via the
    # OrderLogService then calls super() → Strategy (the no-op base handler).
    def on_order_initialized(self, event) -> None:
        self._order_log.log_event(event, "INITIALIZED")
        super().on_order_initialized(event)

    def on_order_emulated(self, event) -> None:
        self._order_log.log_event(event, "EMULATED")
        super().on_order_emulated(event)

    def on_order_released(self, event) -> None:
        self._order_log.log_event(event, "RELEASED")
        super().on_order_released(event)

    def on_order_submitted(self, event) -> None:
        self._order_log.log_event(event, "SUBMITTED")
        super().on_order_submitted(event)

    def on_order_accepted(self, event) -> None:
        self._order_log.log_event(event, "ACCEPTED")
        super().on_order_accepted(event)

    def on_order_triggered(self, event) -> None:
        self._order_log.log_event(event, "TRIGGERED")
        super().on_order_triggered(event)

    def on_order_pending_update(self, event) -> None:
        self._order_log.log_event(event, "PENDING_UPDATE")
        super().on_order_pending_update(event)

    def on_order_pending_cancel(self, event) -> None:
        self._order_log.log_event(event, "PENDING_CANCEL")
        super().on_order_pending_cancel(event)

    def on_order_updated(self, event) -> None:
        self._order_log.log_event(event, "UPDATED")
        super().on_order_updated(event)

    def on_order_cancel_rejected(self, event) -> None:
        self._order_log.log_denial(event, "CANCEL_REJECTED", str(event.reason))
        super().on_order_cancel_rejected(event)

    def on_order_modify_rejected(self, event) -> None:
        self._order_log.log_denial(event, "MODIFY_REJECTED", str(event.reason))
        super().on_order_modify_rejected(event)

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
        logical = from_futures_ticker(base)
        if logical != base:
            return logical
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
        pid_str = pending.nt_position_id if pending is not None else ""
        # Fallback: NT-side position_id from the event if the pending
        # context lost the mint.
        if not pid_str:
            evt_pid = getattr(event, "position_id", None)
            if evt_pid is not None:
                pid_str = str(evt_pid)
        # FIX-5 (short-leg correction): direction for an ADOPTED / reconstructed
        # position (one with no pending entry context — e.g. a venue-reconciled
        # position recovered on restart) must come from the VENUE side, not a
        # bare "long" default. A mis-classified short would invert the PnL sign
        # in _exit_position (pnl is direction-aware) AND pick the wrong HEDGING
        # leg to close. We infer from the position's venue side / the V12 SHORT-
        # suffixed PositionId, and keep "long" only as a last-resort fallback
        # with a WARN so the case is visible in the logs.
        if pending is not None:
            direction = pending.direction
        else:
            direction = self._infer_adopted_direction(event, pid_str, sym)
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

        # FIX-1: submit the exchange-level catastrophic stop on entry fill.
        # Short side is enabled by default; long side is gated OFF pending an
        # operator decision (would change long-leg parity). Live-mode only —
        # dry-run never submits real orders. Best-effort: a failure here must
        # NOT abort position bookkeeping (the software stop still protects us).
        self._maybe_submit_native_stop(event, sym, direction, fill_price, fill_qty)

    def _maybe_submit_native_stop(
        self, event, sym: str, direction: str, fill_price: float, fill_qty: float,
    ) -> None:
        """FIX-1: submit a reduce-only catastrophic StopMarketOrder on the venue.

        Mirrors the established fleet pattern (strategies/shared/hard_floor_stop.py,
        AL-P1-ORD-001): reduce_only StopMarketOrder, BUY to close a short / SELL
        to close a long, triggered at entry × (1 ± floor_pct), tracked in
        ``self._hard_floor_stops`` keyed by symbol and canceled on normal close.
        The software trailing stop in ``_check_short_exit`` stays the primary,
        tighter exit; this only fires if the strategy process dies and price
        runs to the catastrophic floor.
        """
        if self._cfg.dry_run:
            return
        if direction == "short":
            if not self._cfg.short_native_stop_enabled:
                return
            floor_pct = self._cfg.short_native_stop_pct
        else:
            # Long-side native stop is OFF by default (parity gate). Operator
            # flips long_native_stop_enabled after re-baselining LD-22.
            if not self._cfg.long_native_stop_enabled:
                return
            floor_pct = self._cfg.long_native_stop_pct
        if fill_qty <= 0.0 or fill_price <= 0.0:
            return
        try:
            _submit_hard_floor_stop(
                strategy=self,
                instrument_id=event.instrument_id,
                direction=direction,
                entry_price=fill_price,
                quantity=fill_qty,
                position_id=getattr(event, "position_id", None),
                position_key=sym,
                floor_pct=floor_pct,
                reduce_only=True,
                account_type="futures",
            )
        except Exception as exc:
            log.warning(
                f"[V1.2][FIX-1] native stop submit failed for {sym} "
                f"dir={direction}: {exc} — software stop remains in force"
            )

    def _infer_adopted_direction(self, event, pid_str: str, sym: str) -> str:
        """FIX-5: infer the direction of an adopted/reconstructed position.

        Resolution order (most authoritative first):
          1. The venue PositionSide on the NT cache position, looked up by the
             event's PositionId (SHORT -> "short", LONG -> "long").
          2. The PositionSide carried on the event itself, if present.
          3. The OrderSide that opened the position (event.entry): SELL -> short.
          4. The V12 HEDGING PositionId suffix ("...-SHORT" / "...-LONG").
        Falls back to "long" only as a LAST RESORT, with a WARN so the
        unresolved case is visible in the logs (it would otherwise silently
        mis-sign PnL and close the wrong HEDGING leg).
        """
        from nautilus_trader.model.enums import PositionSide as _PS, OrderSide as _OS

        def _from_side(side) -> str | None:
            if side == _PS.SHORT:
                return "short"
            if side == _PS.LONG:
                return "long"
            return None

        # 1. Authoritative: the NT cache position's venue side.
        try:
            evt_pid = getattr(event, "position_id", None)
            if evt_pid is not None:
                cache_pos = self.cache.position(evt_pid)
                if cache_pos is not None:
                    d = _from_side(getattr(cache_pos, "side", None))
                    if d is not None:
                        return d
        except Exception:
            pass

        # 2. A PositionSide carried directly on the event, if any. (On a
        #    PositionOpened the opening side is `event.entry`, an OrderSide,
        #    handled in step 3; `event.side` is only treated as a PositionSide.)
        try:
            d = _from_side(getattr(event, "side", None))
            if d is not None:
                return d
        except Exception:
            pass

        # 3. The opening OrderSide (PositionOpened.entry is an OrderSide).
        try:
            entry_side = getattr(event, "entry", None)
            if entry_side == _OS.SELL:
                return "short"
            if entry_side == _OS.BUY:
                return "long"
        except Exception:
            pass

        # 4. The V12 HEDGING PositionId suffix.
        pid_upper = (pid_str or "").upper()
        if pid_upper.endswith("-SHORT") or "SHORT" in pid_upper:
            return "short"
        if pid_upper.endswith("-LONG") or "LONG" in pid_upper:
            return "long"

        # Last resort.
        log.warning(
            f"[V1.2][FIX-5] adopted position {sym} pid={pid_str!r} — could not "
            f"infer venue direction; defaulting to 'long'. Verify the venue "
            f"PositionSide for this symbol; a mis-signed short corrupts PnL."
        )
        return "long"

    def on_position_closed(self, event) -> None:
        sym = self._sym_from_instrument_id(event.instrument_id)
        if sym is None:
            return

        # FIX-1: the position closed (by the software stop, Donchian exit, or
        # the native catastrophic stop itself) — cancel any outstanding native
        # stop so it does not linger on the venue. Safe no-op if none tracked
        # or already filled/canceled. Done BEFORE the pos guard so the stop is
        # always cleaned up even on a position we no longer track in-memory.
        if not self._cfg.dry_run:
            try:
                _cancel_hard_floor_stop(strategy=self, position_key=sym)
            except Exception as exc:
                log.warning(f"[V1.2][FIX-1] native stop cancel failed for {sym}: {exc}")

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
