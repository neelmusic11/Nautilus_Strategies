from __future__ import annotations

"""
VisionDonchianV1C_NT.py — NautilusTrader Strategy S1, Option C: Close-based ATR trailing stop.
Stop exit: bar close ≤ peak × (1 - atr_fraction) → submit MarketOrder (CLOSE-based trigger).

Original module: VisionDonchianV1_NT.py — NautilusTrader Strategy for S1 VisionDonchian.

Ported from VBT validated code:
  - Signal: wf_backtest.py (compute_signals, compute_atr_stop)
  - Gates: gates.py (G1 BTC SMA-200d, G2 Funding crowding)
  - Universe: universe.py (G9 volume filter)
  - Leverage: VisionDonchian_Prod_V1.py (regime-adaptive 1x-3x)

This NT file is the canonical implementation. See STRATEGY.md for audit history.

Architecture:
  - Self-contained: ALL signal logic inline (no external signal delegate)
  - Event-driven: deque buffers replace vectorized shift(1).rolling(N)
  - Long-only: can_short = False (Binance USDT-M Futures, buy PERP only)
  - 1h timeframe: 24 bars/day, buffers sized for BTC SMA-200d (4800 bars)

Signal (Donchian breakout):
  Entry: close[t] > max(close[t-N..t-1])     where N=1200 (50 days at 1h)
  Exit:  close[t] < mid(close[t-N..t-1])     where mid = (max+min)/2

Stop (ATR trailing):
  ATR    = Wilder EWM (alpha=1/72)
  Stop   = min(3.5 × ATR / close, 0.20)      peak tracking per position
  Exit when: close <= peak_price × (1 - stop_fraction)

Gates (NT production stack — G1 → G9 → G2 → max_open_trades → entry):
  G1: BTC close < SMA(4800) → block ALL entries + FORCE-EXIT all open positions
      DISCREPANCY NOTE: FT V2 only blocks entries. VBT (validated) force-exits.
      This port uses VBT behavior (force-exit). See audit doc.
  G9: Universe = all pairs with avg daily notional ≥ $1M over 30-day lookback
      Blacklist: LUNA, LUNC, USTC
  G2: Funding rate > 99th IS-pctl → block entry for that pair
      Persistence: if funding > median for 6+ bars → tighten to 95th pctl
      Live mode: rolling 2000-bar window (matches FT V2, not WF IS-cycle)
  max_open_trades: Config-level capacity constraint (last gate before order submission).
      Blocks entry when open positions >= max_open_trades (default: 10).
      Equivalent to Freqtrade config-level max_open_trades.
      G7 (volume-burst filter) is implemented via 1-bar deferred signal buffer:
      signals from bar T are queued and flushed at bar T+1 sorted by T's volume.
      Enabled via g7_volume_sort=True in config (default False for backward compat).

VBT production stack (for reference): G1 → G9 → G2 → G7 → max_open_trades → entry

Leverage (regime-adaptive, computed at deployment start, held fixed):
  State A (Bull+Stable):  3.0× — BTC > SMA200, ATR rank < 40th pctl
  State B (Bull+Chaotic): 1.5× — BTC > SMA200, ATR rank ≥ 40th pctl
  State C (Bear+Stable):  1.5× — BTC < SMA200, ATR rank < 40th pctl
  State D (Bear+Chaotic): 1.0× — BTC < SMA200, ATR rank ≥ 40th pctl

Walk-forward validated results (VBT G1+G2+G7 stack, regime leverage, $10k compounding):
  Holdout (2024-12→2026-03): Sharpe 0.888, MDD -4.0%, 745 trades

DO NOT CHANGE without full WF revalidation:
  - N = 1200 (Donchian window)
  - ATR_LEN = 72, ATR_MULT = 3.5, STOPLOSS = 0.20
  - BTC_SMA_BARS = 4800
  - FUNDING_PCT = 0.99, FUNDING_PERSIST = 6, FUNDING_TIGHT_PCT = 0.95
  - Regime leverage: A=3.0, B=1.5, C=1.5, D=1.0
  - Wilder ATR alpha = 1/ATR_LEN (never 2/(ATR_LEN+1))
  - G1 force-exit behavior (never entry-block only)
"""

# ═══════════════════════════════════════════════════════════════════════════
# SECTION A — Health
# ═══════════════════════════════════════════════════════════════════════════
import time as _time
from pathlib import Path as _Path

HEALTH_FILE  = _Path("/tmp/s1_vd_nt_health")
MAX_AGE_SECS = 7200   # 2h — 1h bars + 1h buffer (6× more frequent than S6's 7h)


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
from dataclasses import field

from nautilus_trader.config import StrategyConfig


class VisionDonchianV1C_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """
    Configuration for VisionDonchian V1C on NautilusTrader.
    All fields map to s1_vd_nt_config.yaml.
    """

    # ── Universe ─────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()
    venue:    str = "binance"
    timeframe: str = "1h"

    # ── DB paths ─────────────────────────────────────────────────────────
    db_path:        str = ""    # OHLCV 1h candles (binance_1h.sqlite or binance_master_data.sqlite)
    funding_db_path: str = ""   # Funding rates (binance_master_data.sqlite)
    trades_db_path: str = ""    # Trade logging
    preload_end_ts_ns: int | None = None  # Backtest-only preload cutoff for SQLite startup data
    fixed_regime_state: str = ""
    fixed_regime_leverage: float = 0.0
    funding_gate_contract: dict[str, dict[str, float]] | None = None

    # G9 universe gate mode: "rolling" (per-bar 720-bar avg), "monthly" (reselect each month),
    # "none" (no G9 gate).  "rolling" is the NT-native live behavior.
    g9_mode: str = "rolling"
    # For g9_mode="monthly": precomputed {YYYY-MM: [canonical_symbols]} dict.
    # Built by s1_backtest_run.py from the same DB used for backtest data.
    g9_monthly_universes: dict | None = None

    # ── Execution ────────────────────────────────────────────────────────
    initial_equity: float = 1000.0
    dry_run:        bool  = True

    # ── Donchian signal ──────────────────────────────────────────────────
    donchian_n:  int   = 1200   # 50 days at 1h
    atr_len:     int   = 72     # 3 days at 1h
    atr_mult:    float = 3.5
    stoploss:    float = 0.20   # hard floor 20%
    fee:         float = 0.0005 # 0.05% per side (Binance taker)

    # ── G1: BTC SMA regime ───────────────────────────────────────────────
    btc_sma_bars: int = 4800    # 200 days × 24h

    # ── G2: Funding crowding ─────────────────────────────────────────────
    funding_pct:         float = 0.99
    funding_persist:     int   = 6
    funding_tight_pct:   float = 0.95
    funding_rolling_win: int   = 2000   # rolling lookback for percentile (live mode)

    # ── max_open_trades (engine-level capacity — NOT a signal filter) ───────
    # Equivalent to Freqtrade's config-level max_open_trades setting.
    # NautilusTrader has no native position-count limit in RiskEngine, so this
    # is enforced in the strategy as the last check before order submission.
    # G7 (volume-burst filter) is a separate signal-quality gate — see gates.py.
    max_open_trades: int = 10

    # ── RC1: Minimum history age filter ──────────────────────────────────
    # Exclude symbols whose first bar in the DB is less than this many months
    # before the trading start date. Set to 0 to disable.
    # 18m recommended: excludes new listings that lack sufficient IS history.
    # Validated: NT-only symbols (newer listings) avg -$3.28/trade vs +$0.83 for
    # IS-period symbols. Full analysis: memory/s1_vbt_nt_divergence.md RC1.
    min_history_months: int = 12

    # ── G7: Volume-sorted deferred signal buffer ─────────────────────────
    # When True, breakout signals are buffered for 1 bar then flushed sorted
    # by bar volume descending.  Highest-volume breakouts get slot priority.
    # Emulates VBT's vectorized same-bar volume-rank burst filter (G7).
    g7_volume_sort: bool = False

    # ── Capital allocation ────────────────────────────────────────────────
    # Fraction of equity kept as margin buffer when using leverage.
    # Deployable = equity × (1 - leverage_buffer). Each slot gets:
    #   size_usdt = deployable / max_open_trades  (base notional, 1× equiv)
    # leverage_buffer=0.20 → 80% deployed; 20% buffer absorbs drawdown before
    # margin call when positions are leveraged 2-3×.
    leverage_buffer: float = 0.20

    # ── G9: Volume universe ──────────────────────────────────────────────
    min_daily_notional_usdt: float = 1_000_000.0
    volume_lookback_days:    int   = 30

    # ── Regime leverage ──────────────────────────────────────────────────
    leverage_a: float = 3.0   # Bull + Stable
    leverage_b: float = 1.5   # Bull + Chaotic  (reduced — choppy markets amplify losses)
    leverage_c: float = 1.5   # Bear + Stable
    leverage_d: float = 1.0   # Bear + Chaotic
    max_leverage: float = 3.0

    # ── Regime ATR params ────────────────────────────────────────────────
    regime_sma_bars:      int   = 4800   # BTC 200-day SMA (same as btc_sma_bars)
    regime_atr_bars:      int   = 168    # 7 days at 1h
    regime_vol_threshold: float = 0.40   # < 40th pctl = "stable"
    regime_atr_hist_bars: int   = 8760   # 1 year at 1h

    # ── Risk state persistence (P02 / G4) ────────────────────────────────
    # When True, _peak_equity is persisted to Redis so that container
    # restarts do not reset the drawdown HWM baseline. Default False;
    # flag-gated per-strategy for independent canaries.
    risk_state_persistence_enabled: bool = False

    # ── SLBT Gate Stack (canonical schema — see strategies/GATE_REGISTRY.md) ──
    # Schema is fleet-uniform; presence ≠ wired. In V1C today:
    #   - g7_volume_sort: live (defined above at the G7 section, L165).
    #   - rc1 effective via min_history_months > 0 (defined at L159) — the
    #     rc1_enabled toggle below is the fleet alias; V1C still reads the
    #     min_history_months threshold directly. Setting rc1_enabled does
    #     nothing unless V1C is later refactored to consult the boolean.
    #   - g1/g9 are hardcoded in V1C (inline _btc_is_bull + g9_mode rolling).
    #   - All other *_enabled toggles: unwired in V1C — fields present so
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
    nui_strategy_id:  str = "s1_vd_binance_nt"
    nui_display_name: str = "VisionDonchian V1 (NT)"
    nui_version:      str = "1.0.0"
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
    #   with the strategy's notional sizing model.
    # leverage_margin_type: ISOLATED | CROSSED. ISOLATED is safer for
    #   multi-strategy sub-accounts (per-symbol margin pool).
    # pg_nt_position_id_enabled: thread nt_position_id through pg_dual_write
    #   calls so the PG trades table can join to NT's PositionId.
    mark_price_enabled: bool = True
    leverage_enabled: bool = True
    leverage_margin_type: str = "ISOLATED"
    pg_nt_position_id_enabled: bool = True

    # ── AL-P1-ORD-001: Hard floor stop (exchange-level catastrophic protection) ──
    # Fraction of entry price for the hard floor stop. 0.20 = 20% from entry.
    # Set to 0.0 to disable. The stop lives on the exchange and survives
    # process crashes.
    hard_floor_pct: float = 0.20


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

from strategies.shared.hard_floor_stop import (
    submit_hard_floor_stop,
    cancel_hard_floor_stop,
)
from strategies.shared.log_truth import (
    admit_cache_position as _admit_cache_position,
    fetch_log_truth_keys as _fetch_log_truth_keys,
)

# Per-strategy prefix tokens for log-truth admission. Narrowing the fleet-wide
# default prevents cross-strategy phantom adoption (e.g. V1C admitting an
# AT-V11 or ns4dca cache position that happens to carry a generic prefix).
_STRATEGY_PREFIX_TOKENS = frozenset({"S1-", "VISION", "-EXTERNAL"})

from strategies.shared.order_sizing import quantize_qty_to_step
# B-007 (M6, 2nd deletion): S1V1C no longer inherits the 4 shared mixins. The two
# that carried behavior (OrderLifecycle = pure logging+super-chain;
# PositionMetadata = stateful overlay) are now held by COMPOSITION via the
# faithful 1:1 services below (the SAME services proven by B-006/S6). SLGateMixin
# + DailyPnLKillMixin were dormant in S1V1C (zero call sites; all gate toggles
# default-false; S1V1C uses its own inline G1/G2/G9 gates + regime leverage) and
# are dropped entirely — their config fields stay on the dataclass above for NUI
# schema parity. The four mixin modules remain in strategies/shared/ as
# deprecated shims for the rest of the fleet migration.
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
    base_url defaults to production fapi; override via BINANCE_FAPI_BASE_URL
    (e.g. testnet: https://testnet.binancefuture.com). Returns ("","","")
    if nothing is available — leverage configuration is then SKIPPED so the
    strategy can still boot in dry-run/backtest containers.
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

    def set_command_callback(self, *args, **kwargs) -> None:
        return None

# Permanently excluded — degenerate price collapses (same as VBT universe.py)
BLACKLIST = frozenset(["LUNA", "LUNC", "USTC"])

# Binance Futures symbol mapping (same as S6 AdaptiveTrendV11_NT.py)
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
    """DEPRECATED — kept for dry-run mode only. Live mode uses PositionMetadataMixin."""
    symbol:           str
    entry_price:      float
    entry_ts:         pd.Timestamp
    peak_price:       float        # highest price since entry (for trailing stop)
    stop_fraction:    float        # current ATR-based stop fraction
    leverage:         float        # regime leverage at entry time
    size_usdt:        float        # notional position size in USDT
    exit_pending:     bool = False
    nt_position_id:   str = ""     # HEDGING PositionId (NTI-F1) for PG dual-write join


@dataclass
class _S1EntryMetadata:
    """RR-W1-001: Strategy-specific metadata for open positions.

    NT Position provides: instrument_id, avg_px_open, quantity, ts_opened, side.
    This dataclass stores only what NT doesn't track natively.
    """
    entry_tag:      str = "donchian"   # signal tag
    peak_price:     float = 0.0        # running max for trailing stop
    stop_fraction:  float = 0.0        # ATR-based stop fraction at entry
    leverage:       float = 1.0        # regime leverage at entry time
    size_usdt:      float = 0.0        # notional at entry
    exit_pending:   bool = False        # prevents duplicate exit submissions


@dataclass
class FundingState:
    """Per-pair funding rate gate state."""
    rates:           deque       # rolling funding rate history (maxlen=rolling_win)
    persist_counter: int = 0     # consecutive bars above median
    future_ts_ns:    list[int] = field(default_factory=list)
    future_rates:    list[float] = field(default_factory=list)
    next_rate_index: int = 0
    pct99:           float | None = None
    pct95:           float | None = None
    is_median:       float | None = None


@dataclass
class PendingEntryContext:
    """Track live entry intent until Nautilus confirms the opened position."""
    entry_ts:      pd.Timestamp
    stop_fraction: float
    leverage:      float
    size_usdt:     float
    nt_position_id: str = ""


_STATE_SCHEMA_VERSION = 2   # v2: RR-W1-001 mixin metadata persistence
_PERSISTED_STATE_KEYS = frozenset(
    {
        "state_schema_version",
        "open_positions",            # dry-run only (v1 compat)
        "position_metadata",         # v2: mixin metadata for live mode
        "pending_entry_context",
        "pending_exit_reasons",
        "last_live_equity_snapshot",
    },
)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION D — NautilusTrader Strategy
# ═══════════════════════════════════════════════════════════════════════════

class VisionDonchianV1C_NTStrategy(Strategy):
    """
    NautilusTrader execution for S1 VisionDonchian V1.

    Self-contained: all signal logic is inline (no external delegate).
    This is a direct event-driven port of the VBT vectorized backtest.

    B-007 (M6, 2nd deletion): this class no longer inherits OrderLifecycleMixin /
    PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin. Order-event logging is
    held by ``self._order_log`` (OrderLogService) and position metadata by
    ``self._pos_meta`` (PositionMetadataService); the strategy keeps thin
    delegating shims (``attach_metadata`` / ``detach_metadata`` / ``get_metadata`` /
    ``has_metadata`` / ``iter_open_positions`` / ``open_position_count`` /
    ``reconcile_metadata_with_cache`` / ``_save_metadata_state`` /
    ``_load_metadata_state`` …) so S1V1C's own call sites and the fleet-wide
    shared modules keep working unchanged. Behavior is byte-identical to the
    pre-migration 4-mixin class (proven by the LD-22 parity gate against
    ``_visiondonchian_v1c_v1_frozen.py``).

    Flow per bar:
      1. Buffer the bar (close, high, low, volume)
      2. Compute indicators: Donchian high/mid, Wilder ATR, BTC SMA
      3. G1 check: if BTC bear → force-exit all positions, block entries
      4. For each open position: update peak, check ATR trailing stop + Donchian mid exit
      5. For no-position symbols: G9 volume → G2 funding → max_open_trades capacity → Donchian entry signal → open if clear
    """

    # B-007 (M6) migration marker. Recognized by nui/sdk/strategy_checks.py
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
    # 4-mixin chain used to provide, so that S1V1C's own call sites — and any
    # defensive getattr introspection by fleet-wide shared code — keep working
    # unchanged after the mixin inheritance is removed. Each delegates to
    # self._pos_meta (PositionMetadataService), the faithful 1:1 extraction of
    # PositionMetadataMixin. self._pos_meta is constructed in __init__ (where
    # _init_metadata_mixin used to run, H8).

    def attach_metadata(self, position_id_value: str, metadata) -> None:
        self._pos_meta.attach_metadata(position_id_value, metadata)

    def detach_metadata(self, position_id_value: str):
        return self._pos_meta.detach_metadata(position_id_value)

    def get_metadata(self, position_id_value: str):
        # H2: returns the LIVE mutable reference — on_bar mutates
        # meta.peak_price / exit_pending in place via _get_sym_metadata.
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

    # Read-through views of the service's internal dicts under the exact
    # attribute names the mixin exposed, in case any defensive fleet code
    # introspects them via getattr (S1V1C itself uses its own
    # _pending_entry_context / _pending_exit_reasons, not the mixin's).
    @property
    def _position_metadata(self) -> dict:
        return self._pos_meta._position_metadata

    def _metadata_class(self) -> type:
        return _S1EntryMetadata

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

    def _get_sym_metadata(self, sym: str) -> _S1EntryMetadata | None:
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return None
            return _S1EntryMetadata(
                peak_price=pos.peak_price,
                stop_fraction=pos.stop_fraction,
                leverage=pos.leverage,
                size_usdt=pos.size_usdt,
                exit_pending=pos.exit_pending,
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

    def __init__(self, config: VisionDonchianV1C_NTConfig) -> None:
        super().__init__(config)
        self._cfg = config

        # ── Bar buffers (per symbol) ────────────────────────────────────
        # BTC needs 4800 bars for SMA-200d + 8760 for regime ATR history
        # Other symbols need 1200 bars for Donchian + 72 for ATR
        self._close_buffers:  dict[str, deque[float]] = {}
        self._high_buffers:   dict[str, deque[float]] = {}
        self._low_buffers:    dict[str, deque[float]] = {}
        self._volume_buffers: dict[str, deque[float]] = {}
        self._ts_buffers:     dict[str, deque[pd.Timestamp]] = {}

        # ── Wilder ATR state (running EWM, no full buffer needed) ───────
        self._atr_state: dict[str, float] = {}          # current ATR value
        self._atr_count: dict[str, int]   = {}           # bars processed for min_periods

        # ── BTC regime state ────────────────────────────────────────────
        self._btc_sma:        float = float("nan")       # current BTC SMA(4800)
        self._btc_is_bull:    bool  = True                # True = BTC above SMA
        self._regime_state:   str   = "B"                 # default until computed
        self._regime_leverage: float = config.leverage_b  # default 1.5×

        # ── Open positions (RR-W1-001) ─────────────────────────────────
        # Live: NT cache is canonical truth. Service stores metadata only.
        # Dry-run: still uses _open_positions dict.
        # B-007: the composed PositionMetadataService replaces the
        # PositionMetadataMixin; constructed here, where _init_metadata_mixin
        # used to run (H8). Holds the _position_metadata / _pending_*_ctx dicts.
        self._pos_meta = PositionMetadataService(self, _S1EntryMetadata)
        self._open_positions: dict[str, OpenPosition] = {}  # dry-run only

        # ── G2: Funding rate state (per pair) ───────────────────────────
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
        self._pending_entries: dict[str, str] = {}   # client_order_id -> sym
        self._pending_exits:  dict[str, str] = {}
        self._pending_entry_context: dict[str, PendingEntryContext] = {}
        self._pending_exit_reasons: dict[str, str] = {}
        self._order_seq: int = 0   # monotonic counter — ensures unique ClientOrderIds

        # ── NautilusUI ──────────────────────────────────────────────────
        self._nui_client = None
        self._nui_sdk    = None

        # ── Regime recompute tracking ───────────────────────────────────
        self._last_regime_date: str = ""

        # ── G7: deferred signal buffer ──────────────────────────────────
        # Key = bar ts_event nanos (int).  Value = list of pending signal dicts.
        # Each dict: {sym, price, ts, stop_frac, volume}
        self._signal_queue: dict[int, list[dict]] = {}

        # ── PostgreSQL dual-write (DBA C4 — fire-and-forget) ──────────
        self._pg = None

        # ── UPL-1 + B2 + NTI-F1 state ───────────────────────────────────
        # _latest_mark: push-driven mark cache keyed by InstrumentId.
        #   Updated by on_mark_price (@markPrice@1s). Preferred over
        #   _close_buffers[-1] when scoring uPnL — marks drift from last
        #   close whenever volatility is non-trivial.
        # _realized_pnl_tally: strategy-local realised PnL since boot.
        #   Used by get_strategy_equity to isolate this strategy's pool
        #   from other strategies sharing the same Binance sub-account.
        # _recovery_complete: flipped True at the end of on_start once
        #   all state-loading is finished. _enter_position refuses
        #   entries until this flag is set so a restart mid-fill does
        #   not duplicate positions before NT cache reconciles.
        # _fr_ready: True after configure() succeeded. Guards the
        #   set_symbol_leverage calls against credential-missing envs.
        self._latest_mark: dict[InstrumentId, Price] = {}
        self._realized_pnl_tally: float = 0.0
        self._recovery_complete: bool = False
        self._fr_ready: bool = False

    # ═══════════════════════════════════════════════════════════════════
    # on_start
    # ═══════════════════════════════════════════════════════════════════

    # Max symbols to subscribe per batch (avoids overwhelming WebSocket)
    SUBSCRIBE_BATCH_SIZE = 50

    def on_start(self) -> None:
        """
        Startup sequence — NUI registration first, then sequential data loading.

        Order:
          1. Register with NautilusUI (enables logging + Telegram notifications)
          2. Discover universe (config override or auto-discover from DB)
          3. Subscribe to bar streams (batched, 50 at a time)
          4. Load historical data from SQLite (warmup buffers)
          5. Load funding rates for G2 gate
          6. Compute initial regime state
          7. Start heartbeat timer
          8. Notify startup complete via Telegram
        """
        import time as _t
        t0 = _t.time()
        heartbeat()

        # ── STEP 1: Register NUI FIRST (enables dashboard logging) ────
        self._init_nui()
        self._nui_log("INFO", "━━━ STARTUP BEGIN ━━━")
        self._nui_log("INFO", f"Strategy: {self._cfg.nui_display_name} v{self._cfg.nui_version}")
        self._nui_log("INFO", f"Mode: {self._cfg.nui_mode.upper()} | Venue: {self._cfg.venue} | TF: {self._cfg.timeframe}")
        self._nui_log("INFO", f"Initial equity: ${self._cfg.initial_equity:,.0f}")

        # Init PostgreSQL dual-write (DBA C4)
        self._init_pg()

        # G7-2: order-event logging service (needed before first order submit).
        # B-007: the composed OrderLogService replaces the OrderLifecycleMixin;
        # constructed here, where _init_order_lifecycle used to run (H8). It
        # holds _olm_strategy_id and emits the byte-identical structured log
        # lines from the order-event handlers below.
        self._order_log = OrderLogService(strategy_id=str(self.id))

        # ── STEP 2: Resolve universe ──────────────────────────────────
        self._nui_log("INFO", "[1/6] Discovering universe...")
        if self._cfg.universe:
            universe = [s for s in self._cfg.universe if s not in BLACKLIST]
            self._nui_log("INFO", f"  Config universe: {len(universe)} symbols (explicit override)")
        else:
            universe = self._discover_universe_from_db()
            self._nui_log("INFO", f"  Auto-discovered: {len(universe)} symbols from DB (blacklist: {len(BLACKLIST)} removed)")

        # RC1: minimum history age filter (excludes new listings lacking IS history)
        if self._cfg.min_history_months > 0:
            universe = self._filter_universe_by_history(universe)
            self._nui_log("INFO", f"  RC1 history filter ({self._cfg.min_history_months}m): {len(universe)} symbols retained")

        # Ensure BTC is first (regime gate depends on it)
        if "BTC" in universe:
            universe.remove("BTC")
        universe.insert(0, "BTC")

        # ── STEP 3: Subscribe to bar streams ──────────────────────────
        self._nui_log("INFO", f"[2/6] Subscribing to 1h bar streams ({len(universe)} candidates)...")
        bar_spec = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)

        skipped_syms = []
        for i, sym in enumerate(universe):
            futures_base = _FUTURES_SYMBOL_MAP.get(sym, sym)
            iid = InstrumentId.from_str(f"{futures_base}USDT-PERP.BINANCE")

            # Validate instrument exists on exchange (loaded by load_all=True)
            instrument = self.cache.instrument(iid)
            if instrument is None:
                skipped_syms.append(sym)
                continue
            if instrument.is_spread():
                raise RuntimeError(
                    f"[S1] Spread instrument is not supported for this strategy: {iid}",
                )

            bar_type = BarType(iid, bar_spec)
            self._bar_types[sym] = bar_type
            self._instrument_ids[sym] = iid

            # BTC needs largest buffer: regime_atr_hist_bars (8760) for ATR percentile
            buf_size = self._cfg.regime_atr_hist_bars + 100 if sym == "BTC" else self._cfg.donchian_n + 100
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
                    log.warning(f"[S1] mark_price subscribe failed for {sym}: {exc}")

            # Log per-batch progress
            if (i + 1) % self.SUBSCRIBE_BATCH_SIZE == 0:
                self._nui_log("INFO", f"  Subscribed: {len(self._bar_types)}/{len(universe)} ({i+1} processed)")

        self._nui_log("INFO", f"  Subscriptions complete: {len(self._bar_types)} active, {len(skipped_syms)} skipped (not on exchange)")
        if skipped_syms:
            self._nui_log("DEBUG", f"  Skipped symbols: {', '.join(skipped_syms[:20])}{'...' if len(skipped_syms) > 20 else ''}")

        # ── STEP 4: Load historical data ──────────────────────────────
        self._nui_log("INFO", f"[3/6] Loading historical data (max {self._cfg.regime_atr_hist_bars + self._cfg.regime_atr_bars + 200} bars/symbol)...")
        self._load_historical_data()
        btc_bars = len(self._close_buffers.get("BTC", []))
        self._nui_log("INFO", f"  Warmup complete: {len(self._bar_types)} symbols loaded | BTC buffer: {btc_bars} bars")

        # ── STEP 5: Load funding rates ────────────────────────────────
        self._nui_log("INFO", "[4/6] Loading funding rates for G2 gate...")
        self._load_funding_rates()
        self._nui_log("INFO", f"  Funding loaded: {len(self._funding_states)} pairs (window={self._cfg.funding_rolling_win})")

        # ── STEP 6: Compute regime ────────────────────────────────────
        self._nui_log("INFO", "[5/6] Computing initial regime state...")
        self._compute_regime()
        self._nui_log("INFO", f"  Regime: {self._regime_state} | BTC bull={self._btc_is_bull} | Leverage={self._regime_leverage:.1f}x")

        # ── B2 dynamic leverage: configure FuturesRiskClient ──────────
        # Credentials resolved from Docker secrets / env. Missing ->
        # leverage configuration is SKIPPED (strategy boots at venue
        # default leverage). Idempotent: the cached (sym, lev, mt) keys
        # make steady-state regimes send zero REST requests after boot.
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
                    log.warning(f"[S1] FuturesRiskClient configure failed: {exc}")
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

        # ── STEP 7: Start heartbeat timer ─────────────────────────────
        hb_m = self._cfg.nui_heartbeat_interval_m
        self._nui_log("INFO", f"[6/6] Starting heartbeat timer ({hb_m}min interval)...")
        self.clock.set_timer(name="s1_heartbeat", interval=pd.Timedelta(minutes=hb_m))

        # Force initial heartbeat so NUI shows green immediately
        self._nui_heartbeat()

        # ── STARTUP COMPLETE ──────────────────────────────────────────
        elapsed = _t.time() - t0
        current_equity = self._current_equity()
        open_count = self._current_open_position_count()
        summary = (
            f"━━━ STARTUP COMPLETE ({elapsed:.1f}s) ━━━\n"
            f"Subscriptions: {len(self._bar_types)} symbols\n"
            f"Regime: {self._regime_state} (leverage {self._regime_leverage:.1f}x)\n"
            f"BTC trend: {'BULL' if self._btc_is_bull else 'BEAR'} | BTC buffer: {btc_bars} bars\n"
            f"Funding pairs: {len(self._funding_states)} | Equity: ${current_equity:,.0f}"
        )
        self._nui_log("INFO", summary)

        # Send Telegram notification for startup completion
        if self._nui_client:
            try:
                self._nui_client.queue_notification("startup_complete", {
                    "strategy":      self._cfg.nui_display_name,
                    "mode":          self._cfg.nui_mode,
                    "subscriptions": len(self._bar_types),
                    "regime":        self._regime_state,
                    "leverage":      f"{self._regime_leverage:.1f}x",
                    "btc_trend":     "BULL" if self._btc_is_bull else "BEAR",
                    "warmup_s":      round(elapsed, 1),
                    "equity":        current_equity,
                })
            except Exception:
                pass

        # ── F08 recovery guard: flip AFTER all state-loading finishes ──
        # _enter_position refuses entries while False; prevents a restart
        # mid-fill from duplicating a position before NT cache catches up.
        self._recovery_complete = True
        self._nui_log("INFO", "[S1] recovery_complete = True")

    # ═══════════════════════════════════════════════════════════════════
    # on_bar — Main processing loop
    # ═══════════════════════════════════════════════════════════════════

    def on_bar(self, bar: Bar) -> None:
        """
        Process each 1h bar.

        Flow:
          0. G7: flush any signals queued on prior bars (volume-sorted)
          1. Identify symbol, buffer the bar data
          2. Update Wilder ATR (running EWM)
          3. If BTC: update SMA and regime gate
          4. G1 check: BTC bear → force-exit all, block entries
          5. For open positions: check ATR trailing stop + Donchian mid exit
          6. For no-position: G9 volume → G2 funding → max_open_trades → Donchian entry → open if clear
        """
        # G7 step 0: flush signals from prior bars, sorted by volume
        if self._cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)

        sym = self._sym_from_bar(bar)
        if sym is None:
            return

        # Safety guard: buffer must exist (set up in on_start). If missing, the
        # symbol was not in the subscribed universe — skip with debug log.
        if sym not in self._close_buffers:
            log.warning(
                f"[S1][DEBUG] on_bar: sym={sym} not in _close_buffers — skipped "
                f"(instrument={bar.bar_type.instrument_id}, ts={bar.ts_event})"
            )
            return

        bar_ts = unix_nanos_to_dt(bar.ts_event)
        o = float(bar.open)  # noqa: F841 — OHLC tuple kept for symmetry with debug-log paths
        h = float(bar.high)
        l = float(bar.low)
        c = float(bar.close)
        v = float(bar.volume)

        # ── Step 1: Buffer (BEFORE signal computation — so Donchian uses [t-N..t-1]) ──
        # The Donchian channel is computed on the buffer BEFORE appending current bar.
        # This replicates the VBT shift(1) behavior: signal at bar t uses [t-N..t-1].
        #
        # CRITICAL: compute signals BEFORE append to replicate shift(1)

        # ── Step 2: Compute Donchian channel on buffer (excludes current bar) ─────
        dc_high, dc_mid = self._compute_donchian(sym)

        # ── Step 3: Compute ATR trailing stop (Wilder EWM, excludes current bar) ──
        # We need the previous close for True Range computation, which is the
        # LAST element currently in the buffer (before we append current bar)
        prev_close = self._close_buffers[sym][-1] if self._close_buffers[sym] else c

        # NOW append current bar to buffers
        self._close_buffers[sym].append(c)
        self._high_buffers[sym].append(h)
        self._low_buffers[sym].append(l)
        self._volume_buffers[sym].append(v)
        self._ts_buffers[sym].append(bar_ts)

        # Update Wilder ATR with current bar's True Range
        tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        self._update_wilder_atr(sym, tr)

        # ── Step 4: If BTC, update SMA and regime ────────────────────────────────
        if sym == "BTC":
            self._update_btc_regime(c, bar_ts)
            heartbeat()

        # ── Step 5: G1 — BTC bear regime check ──────────────────────────────────
        if not self._btc_is_bull:
            # FORCE-EXIT all open positions (VBT validated behavior, NOT FT entry-block)
            for exit_sym in list(self._current_open_position_symbols()):
                log.info(f"[S1][G1] Force-exit {exit_sym} — BTC bear regime")
                self._exit_position(exit_sym, "g1_bear_force_exit")
            return   # block ALL entries during bear regime

        # ── Step 6: Open position → check exits ─────────────────────────────────
        open_symbols = self._current_open_position_symbols()
        if sym in open_symbols:
            # RR-W1-001: dry-run uses OpenPosition (mutable ref in dict),
            # live uses _S1EntryMetadata from mixin (mutable ref in _position_metadata).
            # Both have peak_price and stop_fraction — duck-typed for the exit check.
            if self._cfg.dry_run:
                _exit_ref = self._open_positions.get(sym)
            else:
                _exit_ref = self._get_sym_metadata(sym)
            if _exit_ref is None:
                return

            # Update peak price (for trailing stop)
            if c > _exit_ref.peak_price:
                _exit_ref.peak_price = c

            # Stop fraction is FIXED at entry (VBT validated behavior).
            # VBT's sl_trail uses the entry bar's sl_stop for the entire trade.
            # Do NOT update dynamically — all backtest results are based on fixed stops.

            new_stop = _exit_ref.peak_price * (1.0 - _exit_ref.stop_fraction)
            if c <= new_stop:
                log.info(
                    f"[S1] ATR stop hit: {sym} close={c:.4f} <= "
                    f"stop={new_stop:.4f} (peak={_exit_ref.peak_price:.4f}, "
                    f"frac={_exit_ref.stop_fraction:.4f})"
                )
                self._exit_position(sym, "atr_trailing_stop", exit_price=c)
                return

            # Check Donchian midpoint exit: close < dc_mid
            if dc_mid is not None and c < dc_mid:
                log.info(
                    f"[S1] Donchian mid exit: {sym} close={c:.4f} < "
                    f"dc_mid={dc_mid:.4f}"
                )
                self._exit_position(sym, "donchian_mid_exit")
                return

            return   # position still open, no action needed

        # ── Step 7: No position → check entry ───────────────────────────────────

        # Gate: insufficient data for Donchian
        if dc_high is None:
            return

        # Gate: Donchian entry signal — close must be above prior N-bar high
        if c <= dc_high:
            return

        # G9: Universe gate — mode-dependent
        if self._cfg.g9_mode == "rolling":
            if not self._passes_volume_gate(sym, c):
                return
        elif self._cfg.g9_mode == "monthly":
            month_key = bar_ts.strftime("%Y-%m")
            monthly_univ = (self._cfg.g9_monthly_universes or {}).get(month_key, [])
            if sym not in monthly_univ:
                return
        # g9_mode == "none": pass through unconditionally

        # G2: Funding crowding gate
        if self._is_funding_crowded(sym, bar_ts):
            return

        # All gates passed — compute stop fraction
        atr_val = self._atr_state.get(sym, float("nan"))
        stop_frac = self._cfg.stoploss
        if not math.isnan(atr_val) and c > 0:
            stop_frac = min(self._cfg.atr_mult * atr_val / c, self._cfg.stoploss)

        if self._cfg.g7_volume_sort:
            # G7: defer entry — queue with current bar's volume as sort key.
            # Will be flushed at start of first bar with ts > bar_ts, sorted
            # by volume descending so highest-volume breakouts get slots first.
            ts_key = int(bar.ts_event)
            if ts_key not in self._signal_queue:
                self._signal_queue[ts_key] = []
            self._signal_queue[ts_key].append({
                "sym": sym, "price": c, "ts": bar_ts,
                "stop_frac": stop_frac, "volume": v,
            })
        else:
            # Immediate entry (no G7): capacity check then enter
            if self._current_open_position_count() >= self._cfg.max_open_trades:
                return
            log.info(
                f"[S1] ENTRY: {sym} close={c:.4f} > dc_high={dc_high:.4f} | "
                f"stop_frac={stop_frac:.4f} leverage={self._regime_leverage:.1f}×"
            )
            self._enter_position(sym, c, bar_ts, stop_frac)

    # ═══════════════════════════════════════════════════════════════════
    # Donchian Channel Computation
    # ═══════════════════════════════════════════════════════════════════

    def _compute_donchian(self, sym: str) -> tuple[Optional[float], Optional[float]]:
        """
        Compute Donchian high and mid from the close buffer.

        The buffer contains bars [t-N, ..., t-1] at this point (current bar
        has NOT been appended yet). This replicates VBT's shift(1).rolling(N).

        Returns (dc_high, dc_mid) or (None, None) if insufficient data.
        """
        buf = self._close_buffers[sym]
        n = self._cfg.donchian_n

        if len(buf) < n:
            return None, None

        # Use last N bars in buffer (these are bars [t-N, ..., t-1])
        window = list(buf)[-n:]   # avoids deque slicing issues
        dc_high = max(window)
        dc_low  = min(window)
        dc_mid  = (dc_high + dc_low) / 2.0

        return dc_high, dc_mid

    # ═══════════════════════════════════════════════════════════════════
    # Wilder ATR (running EWM — no full buffer needed)
    # ═══════════════════════════════════════════════════════════════════

    def _update_wilder_atr(self, sym: str, tr: float) -> None:
        """
        Update Wilder EWM ATR for a symbol.

        Wilder ATR formula:
          alpha = 1 / ATR_LEN
          atr[t] = (1 - alpha) × atr[t-1] + alpha × tr[t]

        Matches VBT: ewm(alpha=1.0/atr_len, min_periods=atr_len, adjust=False).mean()

        DO NOT use 2/(ATR_LEN+1) — that is standard EMA, not Wilder.
        """
        alpha = 1.0 / self._cfg.atr_len
        self._atr_count[sym] = self._atr_count.get(sym, 0) + 1

        if self._atr_count[sym] < self._cfg.atr_len:
            # Warmup: accumulate simple mean
            if math.isnan(self._atr_state.get(sym, float("nan"))):
                self._atr_state[sym] = tr
            else:
                n = self._atr_count[sym]
                self._atr_state[sym] = self._atr_state[sym] * ((n - 1) / n) + tr / n
        elif self._atr_count[sym] == self._cfg.atr_len:
            # First valid ATR: simple mean of first ATR_LEN TRs, then switch to EWM
            n = self._cfg.atr_len
            self._atr_state[sym] = self._atr_state[sym] * ((n - 1) / n) + tr / n
        else:
            # Wilder EWM update
            self._atr_state[sym] = (1.0 - alpha) * self._atr_state[sym] + alpha * tr

    # ═══════════════════════════════════════════════════════════════════
    # G1: BTC Regime (SMA-200d + ATR volatility)
    # ═══════════════════════════════════════════════════════════════════

    def _update_btc_regime(self, btc_close: float, bar_ts: pd.Timestamp) -> None:
        """
        Update BTC regime state on every BTC bar.

        G1 gate: btc_close > SMA(4800) → bull, else bear.
        Regime (for leverage): also considers ATR percentile rank.

        SMA uses the buffer which contains [t-N..t-1] + current bar (just appended).
        We compute SMA on all but the last bar to replicate shift(1) behavior.
        """
        buf = self._close_buffers.get("BTC")
        if buf is None or len(buf) < self._cfg.btc_sma_bars + 1:
            return   # not enough data yet

        # SMA on [t-4800..t-1] — exclude current bar (last element)
        sma_window = list(buf)[-(self._cfg.btc_sma_bars + 1):-1]
        self._btc_sma = sum(sma_window) / len(sma_window)
        self._btc_is_bull = btc_close > self._btc_sma

        # Recompute full regime state once per day (not every bar — too expensive)
        bar_date = bar_ts.strftime("%Y-%m-%d")
        if bar_date != self._last_regime_date:
            self._compute_regime()
            self._last_regime_date = bar_date

    def _compute_regime(self) -> None:
        """
        Compute 4-state regime from BTC data in buffer.

        State A: Bull + Stable  → leverage_a (3.0×)
        State B: Bull + Chaotic → leverage_b (1.5×)
        State C: Bear + Stable  → leverage_c (1.5×)
        State D: Bear + Chaotic → leverage_d (1.0×)

        Identical logic to VisionDonchian_Prod_V1.py:compute_regime_at()
        """
        fixed_state = str(getattr(self._cfg, "fixed_regime_state", "") or "")
        fixed_leverage = float(getattr(self._cfg, "fixed_regime_leverage", 0.0) or 0.0)
        if fixed_state and fixed_leverage > 0.0:
            self._regime_state = fixed_state
            self._regime_leverage = fixed_leverage
            return

        buf_c = self._close_buffers.get("BTC")
        buf_h = self._high_buffers.get("BTC")
        buf_l = self._low_buffers.get("BTC")

        if buf_c is None or len(buf_c) < self._cfg.regime_sma_bars + 1:
            log.debug(f"[S1] Insufficient BTC history ({len(buf_c) if buf_c else 0}) for regime — default B")
            self._regime_state = "B"
            self._regime_leverage = self._cfg.leverage_b
            return

        # Trend: BTC close vs SMA(4800) — use all but last bar
        closes = list(buf_c)
        highs  = list(buf_h) if buf_h else closes
        lows   = list(buf_l) if buf_l else closes

        sma_window = closes[-(self._cfg.regime_sma_bars + 1):-1]
        sma200 = sum(sma_window) / len(sma_window)
        btc_last = closes[-2]   # t-1 (shift(1) equivalent)
        is_bull = btc_last > sma200

        # Volatility: Wilder ATR(168) percentile rank over trailing 8760 bars
        # Compute True Range series for BTC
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
            return

        # Compute Wilder ATR series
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
            return

        # Percentile rank: current ATR vs trailing history
        current_atr = atr_series[-1]
        hist_window = atr_series[-self._cfg.regime_atr_hist_bars:]
        atr_rank = sum(1 for a in hist_window if a < current_atr) / len(hist_window)
        is_stable = atr_rank < self._cfg.regime_vol_threshold

        # State assignment (identical to VisionDonchian_Prod_V1.py)
        if   is_bull and is_stable:     state = "A"
        elif is_bull and not is_stable: state = "B"
        elif not is_bull and is_stable: state = "C"
        else:                           state = "D"

        leverage_map = {
            "A": self._cfg.leverage_a,
            "B": self._cfg.leverage_b,
            "C": self._cfg.leverage_c,
            "D": self._cfg.leverage_d,
        }
        leverage = min(leverage_map[state], self._cfg.max_leverage)

        regime_changed = state != self._regime_state

        if regime_changed:
            log.info(
                f"[S1] Regime change: {self._regime_state} → {state} "
                f"(bull={is_bull}, atr_rank={atr_rank:.3f}, "
                f"leverage={leverage:.1f}×)"
            )

        self._regime_state = state
        self._regime_leverage = leverage
        self._btc_is_bull = is_bull

        # B2 dynamic leverage: on a regime transition, re-apply leverage
        # to every subscribed symbol. The FuturesRiskClient cache is keyed
        # by (sym, lev, mt) so unchanged symbols are no-ops; the new
        # leverage tuple re-issues the REST call once per symbol.
        if regime_changed and self._cfg.leverage_enabled and self._fr_ready:
            self._apply_regime_leverage_all()

    # ═══════════════════════════════════════════════════════════════════
    # G2: Funding Rate Crowding Gate
    # ═══════════════════════════════════════════════════════════════════

    def _load_funding_rates(self) -> None:
        """
        Load funding rates from PostgreSQL into per-pair FundingState objects.

        In live mode, uses a rolling window of funding_rolling_win (2000) bars
        for percentile computation. This matches FT V2's FUND_WIN=2000 approach
        rather than the WF IS-cycle recalibration. In backtests, preload is
        bounded by `preload_end_ts_ns` and later funding observations are
        advanced as replay time progresses.
        """
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_funding_rates_s1 as _pg_fr
        except ImportError:
            log.warning("[S1][G2] pg_marketdata not available — G2 disabled (all pairs pass)")
            return

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[S1][G2] No PG DSN configured — G2 disabled (all pairs pass)")
            return

        try:
            df = _pg_fr(dsn)
        except Exception as e:
            log.error(f"[S1][G2] Failed to load funding rates from PG: {e} | strategy_id={self._cfg.nui_strategy_id} error_code=PG_FUNDING_LOAD_FAIL component=G2_FundingGate error_description={str(e)} severity=ERROR")
            return

        if df.empty:
            log.warning("[S1][G2] No funding rate data — G2 disabled")
            return

        win = self._cfg.funding_rolling_win
        preload_end_ts_ns = getattr(self._cfg, "preload_end_ts_ns", None)
        funding_gate_contract = getattr(self._cfg, "funding_gate_contract", None) or {}

        for db_sym, grp in df.groupby("symbol"):
            # Map DB name to canonical name: 1000SHIB → SHIB, so keys match on_bar sym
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
        log.info(f"[S1][G2] Loaded funding for {len(self._funding_states)} pairs (window={win})")

    def _advance_funding_state(self, fs: FundingState, bar_ts_ns: int) -> None:
        while fs.next_rate_index < len(fs.future_ts_ns):
            next_ts_ns = fs.future_ts_ns[fs.next_rate_index]
            if next_ts_ns > bar_ts_ns:
                break
            fs.rates.append(fs.future_rates[fs.next_rate_index])
            fs.next_rate_index += 1

    def _is_funding_crowded(self, sym: str, bar_ts: pd.Timestamp | None = None) -> bool:
        """
        G2: Check if funding rate is crowded for a given symbol.

        Returns True if entry should be BLOCKED.

        Logic (from gates.py make_gate_funding):
          1. Compute 99th percentile of rolling funding history
          2. If current funding > 99th pctl → block (crowded longs)
          3. Persistence: if funding > median for 6+ consecutive bars,
             tighten threshold to 95th pctl
          4. If current funding > 95th pctl AND persistent → block

        Pairs without funding data PASS through (same as VBT: fillna(False) on block mask).
        """
        if not self._funding_loaded or sym not in self._funding_states:
            return False   # no data → pass through (VBT convention)

        fs = self._funding_states[sym]
        if bar_ts is not None:
            self._advance_funding_state(fs, int(bar_ts.value))
        if len(fs.rates) < 10 and (
            fs.pct99 is None or fs.pct95 is None or fs.is_median is None
        ):
            return False   # too few data points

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

        # Update persistence counter
        if current_rate > median:
            fs.persist_counter += 1
        else:
            fs.persist_counter = 0

        # Check crowding
        crowded = current_rate > pct99
        persistent = fs.persist_counter >= self._cfg.funding_persist
        tight_block = persistent and current_rate > pct95

        if crowded or tight_block:
            log.debug(
                f"[S1][G2] Funding blocked: {sym} rate={current_rate:.6f} "
                f"p99={pct99:.6f} p95={pct95:.6f} persist={fs.persist_counter}"
            )
            return True

        return False

    # ═══════════════════════════════════════════════════════════════════
    # G9: Volume Universe Filter
    # ═══════════════════════════════════════════════════════════════════

    def _passes_volume_gate(self, sym: str, current_close: float) -> bool:
        """
        G9: Check if a symbol passes the volume universe filter.

        Returns True if the pair is liquid enough for entry.

        Logic (from universe.py:select_active_pairs_vol_only):
          1. Compute avg hourly notional = mean(close * volume) over trailing 30d
          2. Scale to daily: avg_daily = avg_hourly * 24
          3. Pass if avg_daily >= min_daily_notional_usdt ($1M default)

        Pairs with insufficient history FAIL (conservative — no entry without data).
        """
        vol_buf = self._volume_buffers.get(sym)
        close_buf = self._close_buffers.get(sym)
        if vol_buf is None or close_buf is None:
            return False

        lookback_bars = self._cfg.volume_lookback_days * 24   # 30d × 24h = 720 bars
        n = min(len(vol_buf), len(close_buf), lookback_bars)
        if n < 24:   # need at least 1 day of data
            return False

        # Compute avg hourly notional over trailing window
        vols = list(vol_buf)[-n:]
        closes = list(close_buf)[-n:]
        total_notional = sum(c * v for c, v in zip(closes, vols))
        avg_hourly = total_notional / n
        avg_daily = avg_hourly * 24

        if avg_daily < self._cfg.min_daily_notional_usdt:
            log.debug(
                f"[S1][G9] Volume blocked: {sym} avg_daily=${avg_daily:,.0f} < "
                f"${self._cfg.min_daily_notional_usdt:,.0f}"
            )
            return False

        return True

    # ═══════════════════════════════════════════════════════════════════
    # G7: Volume-Sorted Deferred Signal Buffer
    # ═══════════════════════════════════════════════════════════════════

    def _flush_signal_queue(self, current_ts_nanos: int) -> None:
        """
        Flush all signals queued on bars older than current_ts_nanos.

        Signals are sorted by their bar's volume descending so the highest-volume
        breakouts take slots first.  This emulates VBT's vectorized G7 volume-rank
        burst filter using the 1-bar deferred execution model.

        Called at the start of every on_bar when g7_volume_sort=True.
        """
        stale_keys = [ts for ts in self._signal_queue if ts < current_ts_nanos]
        if not stale_keys:
            return

        pending: list[dict] = []
        for ts in stale_keys:
            pending.extend(self._signal_queue.pop(ts))

        # Sort descending by volume — highest-volume breakout gets priority
        pending.sort(key=lambda x: x["volume"], reverse=True)

        for sig in pending:
            # G1: if BTC turned bear since signal was queued, stop all entries
            if not self._btc_is_bull:
                break
            sym = sig["sym"]
            # Skip if already in position (from earlier signal in this flush)
            if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
                continue
            # Capacity: stop if slots full
            if self._current_open_position_count() >= self._cfg.max_open_trades:
                break
            log.info(
                f"[S1][G7] ENTRY (vol-sorted): {sym} price={sig['price']:.4f} "
                f"vol={sig['volume']:.0f} stop_frac={sig['stop_frac']:.4f}"
            )
            self._enter_position(sig["sym"], sig["price"], sig["ts"], sig["stop_frac"])

    # ═══════════════════════════════════════════════════════════════════
    # Position Management
    # ═══════════════════════════════════════════════════════════════════

    def _enter_position(
        self, sym: str, price: float, ts: pd.Timestamp, stop_frac: float,
    ) -> None:
        """Submit a market buy order for a long entry."""
        if sym in self._current_open_position_symbols() or sym in self._pending_entry_context:
            return   # already in position

        # F08 recovery guard: refuse entries until on_start's state load
        # completes. Prevents a restart mid-fill from duplicating a
        # position before NT cache has reconciled open positions.
        if not self._recovery_complete:
            log.warning(f"[S1] Entry {sym} skipped — recovery not complete | strategy_id={self._cfg.nui_strategy_id} instrument_id={sym} error_code=ENTRY_BLOCKED_RECOVERY component=EntryGate severity=WARNING")
            return

        iid = self._instrument_ids.get(sym)
        if iid is None:
            log.warning(f"[S1] No instrument ID for {sym} — cannot enter | strategy_id={self._cfg.nui_strategy_id} instrument_id={sym} error_code=NO_INSTRUMENT_ID component=EntryGate severity=WARNING")
            return

        # Position size: compounding equal-weight with regime leverage and buffer.
        #   deployable = equity × (1 - leverage_buffer)    — reserve buffer for margin calls
        #   slot_base  = deployable / max_open_trades        — 1× capital allocated per slot
        #   size_usdt  = slot_base × regime_leverage        — NOTIONAL controlled per slot
        #
        # regime_leverage scales how much notional each slot controls:
        #   State A (3×): slot controls 3× its base capital → aggressive in bull+stable
        #   State B (2×): slot controls 2× base capital     → moderate in bull+chaotic
        #   State C (1.5×): 1.5× base                       → cautious in bear+stable
        #   State D (1×): 1× base (no leverage)              → defensive in bear+chaotic
        #
        # e.g. equity=$4000, buffer=0.20, State A (3×), 10 positions:
        #   deployable = $4000 × 0.80 = $3200
        #   slot_base  = $3200 / 10   = $320  (margin posted per slot)
        #   size_usdt  = $320 × 3.0   = $960  (notional controlled)
        #   buffer     = $800 absorbs up to 25% adverse move before margin call
        #
        # As equity compounds, all three scale proportionally.
        equity_base = self._current_equity()
        deployable  = equity_base * (1.0 - self._cfg.leverage_buffer)
        slot_base   = deployable / max(self._cfg.max_open_trades, 1)
        size_usdt   = slot_base * self._regime_leverage

        # Submit order via NautilusTrader
        if not self._cfg.dry_run:
            from nautilus_trader.model.orders import MarketOrder
            self._order_seq += 1
            order_id = ClientOrderId(f"S1-ENTRY-{sym}-{self._order_seq}")
            qty_base = size_usdt / price if price > 0 else 0

            # Guard: reject entry if quantity would round to zero.
            # Happens when equity is low, leverage is low (State D=1×), and
            # the universe is large — e.g. SOL at $173 with size_precision=0
            # requires qty_base >= 1.0.  make_qty() raises ValueError if qty
            # rounds to zero, which crashes on_bar for the entire strategy.
            instrument = self.cache.instrument(iid)
            if qty_base <= 0 or qty_base < float(instrument.size_increment):
                log.warning(
                    f"[S1] Entry skipped: {sym} qty_base={qty_base:.6f} < "
                    f"size_increment={instrument.size_increment} "
                    f"(equity={equity_base:.0f}, lev={self._regime_leverage:.1f}x, "
                    f"universe={len(self._cfg.universe)})"
                )
                return

            # Floor qty_base to size_increment + enforce min_quantity / min_notional.
            # See strategies/shared/order_sizing.py for why make_qty alone is
            # insufficient on instruments where size_precision != size_increment
            # (BABYUSDT et al — fix landed 2026-05-03). Always rounds DOWN —
            # never crosses the size_usdt budget.
            qty = quantize_qty_to_step(qty_base, instrument, price=price)
            if qty is None or qty <= 0:
                log.warning(
                    f"[S1] Entry skipped: {sym} qty_base={qty_base:.6f} "
                    f"doesn't satisfy LOT_SIZE/min_quantity/min_notional"
                )
                return

            # Use unique PositionId per entry. NTI-F1 helper enforces
            # the Binance adapter contract: suffix MUST end with LONG or
            # SHORT, not with a numeric sequence. The previous format
            # "S1-{sym}-LONG-{seq}" ended with a number -> adapter
            # mis-routes reduces in HEDGING mode and leaks open quantity.
            position_id = build_hedging_position_id(
                prefix="S1",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.LONG,
            )
            # IMPORTANT: set pending context BEFORE submit_order.
            # BacktestEngine fires on_position_opened synchronously during submit_order.
            # If context is set after, on_position_opened.pop() returns None → size_usdt=0.
            self._pending_entries[order_id.value] = sym
            self._pending_entry_context[sym] = PendingEntryContext(
                entry_ts=ts,
                stop_fraction=stop_frac,
                leverage=self._regime_leverage,
                size_usdt=size_usdt,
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
            log.info(f"[S1] Order submitted: BUY {sym} qty={qty_base:.6f} @ ~{price:.4f}")
        else:
            # Dry-run also mints a PID for parity with live flow so the
            # pg_dual_write row carries a usable nt_position_id key.
            self._order_seq += 1
            dry_pid = build_hedging_position_id(
                prefix="S1",
                symbol=sym,
                sequence=self._order_seq,
                side=PositionSide.LONG,
            )
            pos = OpenPosition(
                symbol=sym,
                entry_price=price,
                entry_ts=ts,
                peak_price=price,
                stop_fraction=stop_frac,
                leverage=self._regime_leverage,
                size_usdt=size_usdt,
                nt_position_id=str(dry_pid),
            )
            self._open_positions.update({sym: pos})
            log.info(
                f"[S1] DRY-RUN entry: {sym} price={price:.4f} "
                f"size=${size_usdt:,.0f} leverage={self._regime_leverage:.1f}× "
                f"stop={stop_frac:.4f}"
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
                weight=size_usdt,
                dry_run=True, stop_at_entry=stop_frac,
                nt_position_id=_pg_nt_pid,
            )

    def _exit_position(self, sym: str, reason: str, exit_price: float | None = None) -> bool:
        """Submit a market sell order to close a long position.

        exit_price: if provided (e.g. stop_price for a stop hit), use this as the
        fill price for dry-run P&L. This approximates a stop-limit fill at the stop
        level rather than the bar close, matching real execution more closely.
        """
        iid = self._instrument_ids.get(sym)

        # ── RR-W1-001: get position state ────────────────────────────────
        # Dry-run: OpenPosition from dict.  Live: NT Position + metadata.
        if self._cfg.dry_run:
            pos = self._open_positions.get(sym)
            if pos is None:
                return False
            if pos.exit_pending:
                return False
            _entry_price = pos.entry_price
            _leverage = pos.leverage
            _size_usdt = pos.size_usdt
            _entry_ts = pos.entry_ts
        else:
            nt_pos, meta = self._get_sym_position_and_metadata(sym)
            if meta is None:
                return False
            if meta.exit_pending:
                return False
            _entry_price = float(nt_pos.avg_px_open)
            _leverage = meta.leverage
            _size_usdt = meta.size_usdt
            _entry_ts = pd.Timestamp(
                getattr(nt_pos, "ts_opened", 0), unit="ns", tz="UTC"
            )

        # Compute PnL using effective exit price:
        # - For stop hits: exit_price = stop_price (intrabar fill approximation)
        # - For other exits (Donchian mid, G1 force): fill at bar close
        last_close = self._close_buffers[sym][-1] if self._close_buffers[sym] else _entry_price
        effective_exit = exit_price if exit_price is not None else last_close
        pnl_pct = (effective_exit / _entry_price - 1.0) * _leverage * 100
        pnl_usdt = _size_usdt * (effective_exit / _entry_price - 1.0) * _leverage

        if not self._cfg.dry_run and iid is not None:
            # Get the actual open position from NT cache (authoritative)
            nt_positions = self.cache.positions_open(strategy_id=self.id, instrument_id=iid)
            if not nt_positions:
                log.warning(f"[S1] Exit {sym}: no NT open position found — detaching metadata")
                # RR-W1-001: detach stale metadata instead of popping from dict
                if nt_pos is not None:
                    self.detach_metadata(nt_pos.id.value)
                return False
            nt_position = nt_positions[0]
            # IMPORTANT: set exit reason BEFORE close_position.
            # BacktestEngine fires on_position_closed synchronously inside close_position.
            # on_position_closed uses _pending_exit_reasons[sym] for NUI reporting.
            self._pending_exit_reasons[sym] = reason
            meta.exit_pending = True
            log.info(
                f"[S1] Submitting close: {sym} pos_id={nt_position.id} "
                f"qty={nt_position.quantity} reason={reason}"
            )
            # WS-2.1 Stage 3a (2026-05-01): route close through central
            # SDK API (L4 of the log-truth architecture). The SDK looks up
            # nt_position.id in PG live_trades for THIS strategy and
            # rejects (returns False) if no matching open row exists --
            # blocking any cache-derived phantom from becoming a venue
            # order. See docs/RECONCILIATION_ARCHITECTURE.md section 13.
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
                        f"[S1] close via SDK raised for {sym} "
                        f"pos_id={nt_position.id}: {exc}"
                    )
                    close_ok = False
            if not close_ok:
                log.error(
                    f"[S1] close REJECTED by log-truth gate: {sym} "
                    f"pos_id={nt_position.id} -- not in live_trades for "
                    f"this strategy (likely cross-strategy phantom). "
                    f"NO order submitted; clearing exit_pending."
                )
                meta.exit_pending = False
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
                f"[S1] DRY-RUN exit: {sym} reason={reason} "
                f"entry={_entry_price:.4f} exit={effective_exit:.4f} "
                f"pnl={pnl_pct:+.2f}% (${pnl_usdt:+,.0f}) "
                f"equity=${self._equity:,.0f}"
            )

        # Report to NautilusUI
        self._nui_report_close(sym, _entry_price, _entry_ts, pnl_pct, reason)
        if self._pg and self._cfg.dry_run:
            entry_ns = int(pos.entry_ts.value) if hasattr(pos.entry_ts, "value") else int(pos.entry_ts.timestamp() * 1e9)
            exit_ns = self.clock.timestamp_ns()
            _pg_close_kwargs = {}
            if self._cfg.pg_nt_position_id_enabled and pos.nt_position_id:
                _pg_close_kwargs["nt_position_id"] = pos.nt_position_id
            self._pg.log_trade_close(
                symbol=sym,
                entry_time_ns=entry_ns,
                exit_price=effective_exit,
                exit_time_ns=exit_ns,
                exit_reason=reason,
                pnl_pct=pnl_pct / 100.0,
                **_pg_close_kwargs,
            )
        return True

    # ═══════════════════════════════════════════════════════════════════
    # Dynamic Universe Discovery
    # ═══════════════════════════════════════════════════════════════════

    def _discover_universe_from_db(self) -> list[str]:
        """
        Auto-discover trading universe from PostgreSQL.

        Queries all distinct symbols with 1h candle data.
        Filters out blacklisted symbols. Does NOT check exchange availability
        here — that's done in on_start() via cache.instrument().

        This mirrors VBT's dynamic universe: the DB is the source of truth
        for which symbols have data, and G9 volume gate filters at runtime.
        """
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_s1 as _pg_s1
        except ImportError:
            log.warning("[S1] pg_marketdata not available — universe discovery failed")
            return []

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[S1] No PG DSN configured — universe discovery failed")
            return []

        try:
            all_syms_set, _ = _pg_s1(dsn, self._cfg.db_path, max_bars=0)
            all_syms = sorted(all_syms_set)
        except Exception as e:
            log.warning(f"[S1] PG universe discovery failed: {e} | strategy_id={self._cfg.nui_strategy_id} error_code=PG_UNIVERSE_FAIL component=UniverseDiscovery error_description={str(e)} severity=WARNING")
            return []

        # Filter blacklist
        universe = [s for s in all_syms if s not in BLACKLIST]
        log.info(
            f"[S1] DB discovery: {len(all_syms)} symbols in DB, "
            f"{len(universe)} after blacklist filter"
        )
        return universe

    def _filter_universe_by_history(self, universe: list[str]) -> list[str]:
        """RC1: drop symbols whose first bar is < min_history_months before now.

        Works for both canonical names (from explicit config universe, e.g. "SHIB")
        and raw DB names (from auto-discovery, e.g. "1000SHIB").
        Symbols not found in DB are dropped (treated as insufficient history).
        """
        min_months = self._cfg.min_history_months
        if min_months <= 0:
            return universe
        ref_dt = self.clock.utc_now()
        cutoff = pd.Timestamp(ref_dt).tz_convert("UTC") - pd.DateOffset(months=min_months)

        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_first_bar_per_symbol_s1 as _pg_first
        except ImportError:
            log.warning("[S1 RC1] pg_marketdata not available — history filter skipped")
            return universe

        dsn = _read_pg_dsn()
        if not dsn:
            log.warning("[S1 RC1] No PG DSN configured — history filter skipped")
            return universe

        try:
            first_ts_ns_map = _pg_first(dsn, venue="BINANCE", timeframe="1h")
        except Exception as e:
            log.warning(f"[S1 RC1] PG first-bar query failed: {e} — history filter skipped")
            return universe

        first_bar: dict[str, pd.Timestamp] = {
            sym: pd.Timestamp(ns, unit="ns", tz="UTC")
            for sym, ns in first_ts_ns_map.items()
        }
        kept = []
        for sym in universe:
            db_sym = _FUTURES_SYMBOL_MAP.get(sym, sym)
            first = first_bar.get(sym) or first_bar.get(db_sym)
            if first is not None and first <= cutoff:
                kept.append(sym)
        dropped = len(universe) - len(kept)
        log.info(
            f"[S1 RC1] history filter ({min_months}m): {len(universe)} → {len(kept)} symbols"
            f" ({dropped} dropped)"
        )
        return kept

    # ═══════════════════════════════════════════════════════════════════
    # Historical Data Loading
    # ═══════════════════════════════════════════════════════════════════

    def _load_historical_data(self) -> None:
        """
        Load historical 1h bars from PostgreSQL to warm up buffers.

        Loads the most recent N bars per symbol from the OHLCV DB. In
        backtests, preload is bounded by `preload_end_ts_ns` so startup
        cannot see bars after the replay start.
        N = max(btc_sma_bars, donchian_n, regime_atr_hist_bars) + safety margin.
        """
        sys.path.insert(0, "/app/sdk")
        try:
            from pg_marketdata import load_candles_s1_per_symbol as _pg_sym
        except ImportError:
            log.error("[S1] pg_marketdata not available — no warmup possible")
            return

        dsn = _read_pg_dsn()
        if not dsn:
            log.error("[S1] No PG DSN configured — no warmup possible")
            return

        # How many bars to load per symbol (BTC needs most)
        max_bars = self._cfg.regime_atr_hist_bars + self._cfg.regime_atr_bars + 200
        preload_end_ts_ns = getattr(self._cfg, "preload_end_ts_ns", None)
        log.info(f"[S1] Loading historical data ({max_bars} bars max per symbol) from PostgreSQL")

        loaded = 0

        for sym in self._bar_types:
            try:
                # DB stores 1000SHIB, 1000PEPE, etc. — map canonical sym to DB name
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
                    l = float(row["low"])
                    v = float(row["volume"])
                    ts = pd.Timestamp(int(row["ts_ns"]), unit="ns", tz="UTC")

                    # Compute True Range and update ATR
                    prev_c = self._close_buffers[sym][-1] if self._close_buffers[sym] else c
                    self._close_buffers[sym].append(c)
                    self._high_buffers[sym].append(h)
                    self._low_buffers[sym].append(l)
                    self._volume_buffers[sym].append(v)
                    self._ts_buffers[sym].append(ts)

                    tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
                    self._update_wilder_atr(sym, tr)

                loaded += 1
                log.debug(f"[S1] Loaded {len(df)} bars for {sym}")

            except Exception as e:
                log.warning(f"[S1] Failed to load {sym}: {e}")

        log.info(
            f"[S1] Historical warmup complete: {loaded}/{len(self._bar_types)} symbols | "
            f"BTC buffer: {len(self._close_buffers.get('BTC', []))} bars"
        )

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
            log.info(f"[S1] FILLED entry: {sym} @ {float(event.last_px):.4f}")
        elif oid in self._pending_exits:
            sym = self._pending_exits.pop(oid)
            log.info(f"[S1] FILLED exit: {sym} @ {float(event.last_px):.4f}")

    def on_order_rejected(self, event: OrderRejected) -> None:
        # B-007: OrderLogService emits the (byte-identical) WARNING line the
        # mixin used to emit via super(), then super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        reason = getattr(event, "reason", "unknown")
        log.warning(f"[S1] Order {oid} rejected: {sym} kind={kind} — {reason} | strategy_id={self._cfg.nui_strategy_id} order_id={oid} instrument_id={sym} error_code=ORDER_REJECTED error_description={reason} severity=WARNING")
        self._cleanup_pending_for_kind(sym, kind)
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self._cfg.nui_strategy_id)

    def on_order_denied(self, event: OrderDenied) -> None:
        # B-007 / H5 — PRESERVE the v1 asymmetry EXACTLY: S1V1C's pre-migration
        # on_order_denied OVERRODE the mixin handler WITHOUT calling super(), so
        # the OrderLifecycleMixin's DENIED log NEVER fired for denied events.
        # We therefore intentionally do NOT call self._order_log.log_denial(...)
        # here and do NOT call super() — byte-identical to v1.
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        reason = getattr(event, "reason", "unknown")
        log.warning(f"[S1] Order {oid} denied: {sym} kind={kind} — {reason} | strategy_id={self._cfg.nui_strategy_id} order_id={oid} instrument_id={sym} error_code=ORDER_DENIED error_description={reason} severity=WARNING")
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
        log.info(f"[S1] Order {oid} canceled: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    def on_order_expired(self, event: OrderExpired) -> None:
        """TIF expiry cleanup — identical to cancel (terminal-but-not-filled)."""
        # B-007: OrderLogService emits the DEBUG line the mixin used to emit.
        self._order_log.log_event(event, "EXPIRED")
        super().on_order_expired(event)
        oid = event.client_order_id.value
        sym, kind = self._resolve_order_sym_and_kind(event)
        log.info(f"[S1] Order {oid} expired: {sym} kind={kind}")
        self._cleanup_pending_for_kind(sym, kind)

    # ── B-007: thin order-event overrides (H1) ──────────────────────────
    # In v1 the OrderLifecycleMixin provided a handler for ALL 16 order events
    # — each emitting a structured log line and chaining super() to the NT base.
    # S1V1C overrode only the 5 above. Now that the mixin is removed from the
    # MRO, re-add thin overrides for the 11 events S1V1C did NOT override so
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
        """Cache the latest mark price for push-driven uPnL.

        Binance USDT-M @markPrice@1s emits one update per symbol per
        second. Consumers (_current_equity, get_strategy_equity) read
        from _latest_mark without any additional I/O; the dashboard
        heartbeat emits at its own cadence so the 1 Hz mark-price stream
        never pressures the UI path.
        """
        self._latest_mark[mark.instrument_id] = mark.value

    # ── B2 dynamic leverage: regime -> exchange-side leverage ─────────
    def _leverage_for_regime(self) -> int:
        """Map the current regime state to an integer Binance leverage.

        Binance /fapi/v1/leverage accepts integer leverage 1..125; the
        strategy's internal regime leverage is a float (e.g. 1.5×, 3.0×).
        Round up (ceil) so the exchange-side cap is never smaller than
        the strategy's sizing model — undersizing the exchange side would
        reject orders.
        """
        import math
        lev = self._regime_leverage
        try:
            lev_int = max(1, min(125, int(math.ceil(float(lev)))))
        except Exception:
            lev_int = 1
        return lev_int

    def _apply_regime_leverage_all(self) -> None:
        """Apply _leverage_for_regime() to every subscribed symbol.

        Idempotent: FuturesRiskClient's (sym, lev, margin_type) cache
        makes steady-state regime transitions a single REST round-trip
        per new symbol. Regime flips produce a new tuple and re-issue.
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
                log.warning(f"[S1] set_symbol_leverage failed for {sym}: {exc}")
            except Exception as exc:
                log.warning(f"[S1] set_symbol_leverage unexpected error for {sym}: {exc}")

    def on_event(self, event) -> None:
        """Handle timer-driven events."""
        if isinstance(event, TimeEvent):
            if event.name == "s1_heartbeat":
                heartbeat()
                self._nui_heartbeat()

    def on_stop(self) -> None:
        """Graceful shutdown."""
        log.info(
            f"[S1] on_stop — positions={self._current_open_position_count()} "
            f"equity=${self._current_equity():,.0f}"
        )
        # UPL-1: symmetric mark-price teardown. Avoids stale subscriptions
        # on a hot-restart pointing at a fresh strategy instance.
        if self._cfg.mark_price_enabled:
            for sym, iid in self._instrument_ids.items():
                try:
                    self.unsubscribe_mark_prices(iid)
                except Exception:
                    pass
        # Discard any pending G7 signals — do not enter after OOS end
        if self._signal_queue:
            log.info(f"[S1][G7] Discarding {sum(len(v) for v in self._signal_queue.values())} queued signals at stop")
            self._signal_queue.clear()
        if self._pg:
            self._pg.close()
        heartbeat()

    def on_save(self) -> dict[str, bytes]:
        """Persist only the auxiliary live state NT cannot reconstruct itself.

        RR-W1-001 v2: saves mixin metadata (live mode) alongside legacy
        open_positions dict (dry-run mode). Both are serialized so that
        downgrade to v1 or rollback doesn't lose dry-run data.
        """
        state: dict[str, bytes] = {
            "state_schema_version": str(_STATE_SCHEMA_VERSION).encode(),
        }
        allowed_symbols = set(self._cfg.universe)

        # Dry-run: save legacy OpenPosition dict
        open_positions = {
            sym: {
                "symbol": pos.symbol,
                "entry_price": pos.entry_price,
                "entry_ts": pos.entry_ts.isoformat(),
                "peak_price": pos.peak_price,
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

        # RR-W1-001: save mixin metadata (live mode)
        state.update(self._save_metadata_state())

        pending_entry_context = {
            sym: {
                "entry_ts": ctx.entry_ts.isoformat(),
                "stop_fraction": ctx.stop_fraction,
                "leverage": ctx.leverage,
                "size_usdt": ctx.size_usdt,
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

        state["last_live_equity_snapshot"] = str(
            float(self._last_live_equity_snapshot),
        ).encode()
        return state

    def on_load(self, state: dict[str, bytes]) -> None:
        """Restore only the auxiliary live state NT cannot reconstruct itself.

        RR-W1-001 v2: accepts both v1 (legacy open_positions only) and v2
        (mixin metadata + legacy open_positions). Schema version 1 is
        transparently upgraded: open_positions are loaded for dry-run compat.
        """
        if not state:
            return

        unknown_keys = sorted(set(state).difference(_PERSISTED_STATE_KEYS))
        if unknown_keys:
            raise RuntimeError(
                "unknown persisted keys: " + ", ".join(unknown_keys),
            )

        schema_version_raw = state.get("state_schema_version")
        if schema_version_raw is None:
            raise RuntimeError("missing state schema version")
        schema_version = int(schema_version_raw.decode())
        if schema_version not in (1, 2):
            raise RuntimeError(
                "unsupported state schema version: " + str(schema_version),
            )

        allowed_symbols = set(self._cfg.universe)

        self._open_positions = {}
        self._pending_entry_context = {}
        self._pending_exit_reasons = {}

        # Load legacy open_positions dict (dry-run, or v1 compat)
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
                    entry_price=float(payload["entry_price"]),
                    entry_ts=entry_ts,
                    peak_price=float(payload["peak_price"]),
                    stop_fraction=float(payload["stop_fraction"]),
                    leverage=float(payload["leverage"]),
                    size_usdt=float(payload["size_usdt"]),
                    exit_pending=bool(payload["exit_pending"]),
                )

        # RR-W1-001 v2: load mixin metadata (live mode)
        if schema_version >= 2:
            meta_count = self._load_metadata_state(state)
            if meta_count:
                log.info(f"[S1] Restored {meta_count} position metadata entries from v2 state")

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
                )

        pending_exit_reasons_raw = state.get("pending_exit_reasons")
        if pending_exit_reasons_raw:
            pending_exit_reasons = json.loads(pending_exit_reasons_raw.decode())
            self._pending_exit_reasons = {
                sym: str(reason)
                for sym, reason in pending_exit_reasons.items()
                if sym in allowed_symbols
            }

        last_live_equity_snapshot_raw = state.get("last_live_equity_snapshot")
        if last_live_equity_snapshot_raw:
            self._last_live_equity_snapshot = float(last_live_equity_snapshot_raw.decode())

    def _reconcile_loaded_auxiliary_state(self) -> None:
        """Align restored auxiliary state with NT-reported open positions.

        RR-W1-001: dry-run reconciles _open_positions dict (v1 behavior).
        Live reconciles mixin metadata with NT cache. Supports v1→v2
        upgrade path by converting legacy _open_positions to metadata.
        """
        nt_open_positions: dict[str, object] = {}
        # WS-2.1 Stage 3b (2026-05-01): apply log-truth filter at the
        # population site so foreign cache positions never seed the
        # strategy's _open_positions / metadata. See
        # docs/RECONCILIATION_ARCHITECTURE.md section 13.
        log_keys = _fetch_log_truth_keys(
            getattr(self, "_pg", None),
            getattr(self._cfg, "nui_strategy_id", "") or "",
        )
        try:
            for position in self.cache.positions_open(strategy_id=getattr(self, "id", None)):
                if not _admit_cache_position(position, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                    pid_str = getattr(getattr(position, "id", None), "value", "") or str(getattr(position, "id", ""))
                    log.warning(
                        f"[S1] log-truth skip cache position during recon: "
                        f"pid={pid_str} -- no strategy prefix and not in "
                        f"live_trades log; refusing to seed strategy state"
                    )
                    continue
                sym = self._sym_from_instrument_id(position.instrument_id)
                if sym is not None:
                    nt_open_positions[sym] = position
        except Exception as exc:
            raise RuntimeError(
                "unable to read NT open positions for reconciliation",
            ) from exc

        nt_open_symbols = set(nt_open_positions)

        if self._cfg.dry_run:
            # ── Dry-run reconciliation (unchanged from v1) ──────────────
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
                    entry_price=entry_price,
                    entry_ts=pending.entry_ts,
                    peak_price=entry_price,
                    stop_fraction=pending.stop_fraction,
                    leverage=pending.leverage,
                    size_usdt=pending.size_usdt,
                    exit_pending=False,
                )

            unresolved_pending_entries = sorted(
                sym for sym in self._pending_entry_context if sym not in nt_open_symbols
            )
            if unresolved_pending_entries:
                raise RuntimeError(
                    "unresolved pending entry state: "
                    + ", ".join(unresolved_pending_entries),
                )

            for sym in list(self._open_positions):
                if sym in nt_open_symbols:
                    continue
                self._open_positions.pop(sym, None)
                self._pending_exit_reasons.pop(sym, None)

            missing_auxiliary_symbols = sorted(nt_open_symbols.difference(self._open_positions))
            if missing_auxiliary_symbols:
                raise RuntimeError(
                    "NT open positions missing auxiliary state: "
                    + ", ".join(missing_auxiliary_symbols),
                )

            unresolved_exit_pending = sorted(
                sym for sym, pos in self._open_positions.items() if pos.exit_pending
            )
            if unresolved_exit_pending:
                raise RuntimeError(
                    "unresolved exit_pending state: "
                    + ", ".join(unresolved_exit_pending),
                )
        else:
            # ── Live reconciliation: mixin metadata vs NT cache ─────────

            # Step 1: Promote pending_entry_context to metadata for confirmed positions
            for sym in list(self._pending_entry_context):
                if sym not in nt_open_symbols:
                    continue
                pending = self._pending_entry_context.pop(sym)
                position = nt_open_positions[sym]
                pid_str = str(position.id) if hasattr(position, "id") else ""
                if not pid_str or self.has_metadata(pid_str):
                    continue
                entry_price = float(getattr(position, "avg_px_open", 0.0))
                self.attach_metadata(pid_str, _S1EntryMetadata(
                    entry_tag="donchian",
                    peak_price=entry_price,
                    stop_fraction=pending.stop_fraction,
                    leverage=pending.leverage,
                    size_usdt=pending.size_usdt,
                    exit_pending=False,
                ))
                log.info(f"[S1] Reconcile: promoted pending entry {sym} to metadata pid={pid_str}")

            unresolved_pending_entries = sorted(
                sym for sym in self._pending_entry_context if sym not in nt_open_symbols
            )
            if unresolved_pending_entries:
                raise RuntimeError(
                    "unresolved pending entry state: "
                    + ", ".join(unresolved_pending_entries),
                )

            # Step 2: v1→v2 upgrade — convert legacy _open_positions to metadata
            for sym, position in nt_open_positions.items():
                pid_str = str(position.id) if hasattr(position, "id") else ""
                if not pid_str or self.has_metadata(pid_str):
                    continue
                legacy_pos = self._open_positions.get(sym)
                if legacy_pos is not None:
                    self.attach_metadata(pid_str, _S1EntryMetadata(
                        entry_tag="donchian",
                        peak_price=legacy_pos.peak_price,
                        stop_fraction=legacy_pos.stop_fraction,
                        leverage=legacy_pos.leverage,
                        size_usdt=legacy_pos.size_usdt,
                        exit_pending=legacy_pos.exit_pending,
                    ))
                    log.info(f"[S1] v1→v2 upgrade: converted {sym} to mixin metadata pid={pid_str}")

            # Step 3: Reconcile metadata with cache (remove stale, log orphans)
            stale, orphans = self.reconcile_metadata_with_cache()
            if stale:
                log.info(f"[S1] Reconciliation: removed {stale} stale metadata entries")
            if orphans:
                raise RuntimeError(
                    f"NT has {orphans} open position(s) with no metadata after reconciliation"
                )

            # Step 4: Verify no unresolved exit_pending
            for nt_pos, meta in self.iter_open_positions():
                if meta is not None and meta.exit_pending:
                    raise RuntimeError(
                        f"unresolved exit_pending state for position {nt_pos.id}"
                    )

    # ═══════════════════════════════════════════════════════════════════
    # Helper — Symbol Resolution
    # ═══════════════════════════════════════════════════════════════════

    def _sym_from_bar(self, bar: Bar) -> Optional[str]:
        """Extract logical symbol name from a NautilusTrader Bar."""
        raw = bar.bar_type.instrument_id.symbol.value   # e.g. "1000PEPEUSDT-PERP"
        return self._sym_from_instrument_id(raw)

    def _sym_from_instrument_id(self, instrument_id) -> Optional[str]:
        """Extract logical symbol name from a NautilusTrader instrument identifier."""
        raw = instrument_id
        if hasattr(instrument_id, "symbol"):
            raw = instrument_id.symbol.value
        raw = str(raw)
        base = raw.replace("USDT-PERP", "")

        # Check reverse map first (1000PEPE → PEPE)
        if base in _FUTURES_SYMBOL_REVERSE:
            return _FUTURES_SYMBOL_REVERSE[base]

        # Direct match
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
        ``S1-ENTRY-<sym>-<seq>`` are minted by the strategy and live in
        ``_pending_entries``). For unknown cids — notably the NT-auto-minted
        cids produced by ``close_position()`` for live exits — the cache is
        authoritative: ``cache.order(cid).instrument_id`` maps to the symbol
        and ``is_reduce_only`` classifies entry vs exit (close_position sets
        ``reduce_only=True`` internally).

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
            # RR-W1-001: reset exit_pending on metadata (live) or OpenPosition (dry-run)
            if self._cfg.dry_run:
                pos = self._open_positions.get(sym)
                if pos is not None:
                    pos.exit_pending = False
            else:
                meta = self._get_sym_metadata(sym)
                if meta is not None:
                    meta.exit_pending = False

    # ═══════════════════════════════════════════════════════════════════
    # NautilusUI Integration (optional)
    # ═══════════════════════════════════════════════════════════════════

    def _init_nui(self) -> None:
        """Initialize NautilusUI SDK if available."""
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
                    # AUD-009 / W1.T3: seed the 6 canonical config_* metadata
                    # keys so telegram-relay /strategy_config returns a 7-key
                    # reply (was {} due to dead-code YAML reparse).
                    from strategies.shared.nui_pg_wiring import seed_strategy_config_metadata
                    seed_strategy_config_metadata(self._nui_client, self._cfg)
                    self._nui_client.set_metadata("cap_force_exit_all", "true")
                    self._nui_client.set_metadata("cap_pause_entries", "true")
                    # NT-V3 item 51-C/a: KILL SWITCH cap.
                    self._nui_client.set_metadata("cap_reset_halt", "true")
                    log.info(f"[S1] NautilusUI registered: {self._cfg.nui_strategy_id}")
                    return
        except Exception as e:
            log.warning(f"[S1] NautilusUI init failed: {e} | strategy_id={self._cfg.nui_strategy_id} error_code=SDK_INIT_FAIL component=NautilusUISDK error_description={str(e)} severity=WARNING")
            self._nui_client = null_client
            return

        log.warning("[S1] NautilusUI SDK not available — using null client")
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
            if self._pg.connected:
                log.info(f"[S1][PG] Trade writer enabled for {self._cfg.nui_strategy_id}")
            else:
                log.info("[S1][PG] No PG DSN configured — trade writer disabled")
                self._pg = None
        except ImportError:
            log.info("[S1][PG] pg_trade_writer module not available — trade writer disabled")
            self._pg = None
        except Exception as exc:
            log.warning(f"[S1][PG] Init failed: {exc} — trade writer disabled")
            self._pg = None

    def _nui_log(self, level: str, message: str) -> None:
        """Dual log: Python logger + NautilusUI dashboard logs table."""
        # Python logger
        py_level = getattr(logging, level.upper(), logging.INFO)
        log.log(py_level, f"[S1] {message}")
        # NUI dashboard
        if self._nui_client:
            try:
                self._nui_client.log(level.upper(), message)
            except Exception:
                pass

    def _current_equity(self) -> float:
        """Return current strategy equity, using NT cache as the live source of truth."""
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
                # UPL-1: prefer pushed mark price (NT subscribe_mark_prices)
                # over last bar close. Marks tick every second whereas the
                # 1h bar close lags by up to 59 min; using the mark keeps
                # the heartbeat's uPnL column in sync with actual PnL.
                mark_price = self._latest_mark.get(position.instrument_id)
                if mark_price is not None:
                    equity += float(position.unrealized_pnl(mark_price).as_double())
                    continue

                sym = self._sym_from_instrument_id(position.instrument_id)
                last_close = None
                if sym is not None and self._close_buffers.get(sym):
                    last_close = self._close_buffers[sym][-1]
                else:
                    last_close = float(getattr(position, "avg_px_open", 0.0))
                equity += float(
                    position.unrealized_pnl(
                        self.cache.instrument(position.instrument_id).make_price(last_close),
                    ).as_double(),
                )
        except Exception:
            return self._last_live_equity_snapshot

        self._last_live_equity_snapshot = equity
        return equity

    def _current_open_position_symbols(self) -> set[str]:
        """Return set of symbols with open positions from NT cache (live mode) or local dict (dry-run).

        RR-W1-001: Live mode reads NT cache (canonical). Dry-run reads _open_positions dict.
        Exception fallback returns empty set in live mode (conservative — blocks all trading).

        WS-2.1 audit H2 (2026-05-01): apply log-truth filter so foreign
        cross-strategy phantoms in cache do not contribute symbols to the
        entry-gating set. Without this, a phantom DOGE in S1's cache
        would cause `if sym in open_symbols: skip_entry` to falsely block
        a legitimate DOGE entry. Conservative outcome (missed trade, not
        wrong trade), but it muddies entry-decision telemetry.
        """
        if getattr(self, "is_running", False) and not self._cfg.dry_run:
            try:
                strategy_id = getattr(self, "id", None)
                log_keys = _fetch_log_truth_keys(
                    getattr(self, "_pg", None),
                    getattr(self._cfg, "nui_strategy_id", "") or "",
                )
                result: set[str] = set()
                for pos in self.cache.positions_open(strategy_id=strategy_id):
                    if not _admit_cache_position(pos, log_keys, prefix_tokens=_STRATEGY_PREFIX_TOKENS):
                        continue
                    sym = self._sym_from_instrument_id(pos.instrument_id)
                    if sym is not None:
                        result.add(sym)
                return result
            except Exception:
                return set()  # live: _open_positions is empty; return empty (safe)
        return set(self._open_positions)  # dry-run: dict is canonical

    def _current_open_position_count(self) -> int:
        """Return count of open positions from NT cache (live mode) or local dict (dry-run).

        RR-W1-001: Live mode reads NT cache. Dry-run reads _open_positions dict.

        WS-2.1 audit H2 (2026-05-01): aligned with _current_open_position_symbols
        — count only log-truth-admitted positions. Used by max_open_trades
        gating (line ~1428); a phantom-inflated count would falsely
        trigger the cap and block legitimate entries.
        """
        if getattr(self, "is_running", False) and not self._cfg.dry_run:
            return len(self._current_open_position_symbols())
        return len(self._open_positions)  # dry-run: dict is canonical

    # ── Operator force_exit (restored from V2 2026-04-26) ────────────────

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
        """NautilusUI callback for force-exit (V1C) — delegates to the
        central ``NautilusUIClient.close_position`` / ``close_all_positions``
        API. Direction is resolved from PG ``live_trades.pos_dir`` inside
        the SDK helper, so operator force-exits cannot inherit the spot
        wrong-direction bug seen in strategy-side close logic on Apr 27 2026.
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
                self._nui_client.poll(
                    equity=self._current_equity(),
                    open_positions=self._current_open_position_count(),
                    extra=f"regime={self._regime_state}  btc_bull={self._btc_is_bull}",
                )
            except Exception:
                pass

    def on_position_opened(self, event) -> None:
        """Promote pending live entry context once Nautilus confirms the position.

        RR-W1-001: on_position_opened only fires when NT engine manages fills
        (live or BacktestEngine, NOT dry_run=True). Uses attach_metadata()
        instead of writing to _open_positions dict.
        """
        sym = self._sym_from_instrument_id(event.instrument_id)
        if sym is None:
            return

        pending = self._pending_entry_context.pop(sym, None)
        fill_price = float(event.avg_px_open)

        # Resolve position_id for mixin key and PG dual-write
        evt_pid = getattr(event, "position_id", None)
        pid_str = str(evt_pid) if evt_pid is not None else ""
        if not pid_str and pending is not None:
            pid_str = pending.nt_position_id

        # RR-W1-001: attach metadata via mixin (keyed by NT PositionId)
        self.attach_metadata(pid_str, _S1EntryMetadata(
            entry_tag="donchian",
            peak_price=fill_price,
            stop_fraction=pending.stop_fraction if pending is not None else self._cfg.stoploss,
            leverage=pending.leverage if pending is not None else self._regime_leverage,
            size_usdt=pending.size_usdt if pending is not None else 0.0,
            exit_pending=False,
        ))

        entry_ns = int(event.ts_opened) if hasattr(event, "ts_opened") else self.clock.timestamp_ns()
        _pg_nt_pid = (
            pid_str if self._cfg.pg_nt_position_id_enabled and pid_str else None
        )
        fill_qty = float(getattr(event, "last_qty", 0.0) or 0.0)
        record_open(
            self._pg,
            symbol=sym, direction="long",
            entry_price=fill_price,
            qty=fill_qty,
            entry_time_ns=entry_ns,
            strategy_version=self._cfg.nui_version,
            weight=pending.size_usdt if pending is not None else 0.0,
            dry_run=False,
            stop_at_entry=pending.stop_fraction if pending is not None else None,
            nt_position_id=_pg_nt_pid,
            opening_order_id=(
                str(getattr(event, "opening_order_id", "") or "") or None
            ),
            account_id=str(event.account_id) if event.account_id is not None else None,
            declared_position_mode=(
                str(getattr(self._cfg, "oms_type", "") or "").strip().upper()
                or None
            ),
            position_mode_source="runner_config",
            instrument_id=str(event.instrument_id),
            nt_strategy_id=str(self.id),
        )

        # AL-P1-ORD-001: Submit exchange-level hard floor stop (catastrophic protection)
        if self._cfg.hard_floor_pct > 0:
            _stop_pid = PositionId(pid_str) if pid_str else None
            submit_hard_floor_stop(
                strategy=self,
                instrument_id=event.instrument_id,
                direction="long",
                entry_price=fill_price,
                quantity=fill_qty,
                position_id=_stop_pid,
                position_key=sym,
                floor_pct=self._cfg.hard_floor_pct,
                reduce_only=True,
            )

    def on_position_closed(self, event) -> None:
        """Clear local auxiliary state only after Nautilus confirms the close.

        RR-W1-001: Uses detach_metadata() instead of popping from _open_positions.
        NT event carries avg_px_open, realized_return, ts_opened/ts_closed —
        no need to read from shadow dict.
        """
        sym = self._sym_from_instrument_id(event.instrument_id)
        if sym is None:
            return

        # AL-P1-ORD-001: Cancel hard floor stop on normal position close
        cancel_hard_floor_stop(strategy=self, position_key=sym)

        # RR-W1-001: detach metadata keyed by NT PositionId
        evt_pid = getattr(event, "position_id", None)
        pid_str = str(evt_pid) if evt_pid is not None else ""
        meta = self.detach_metadata(pid_str) if pid_str else None

        reason = self._pending_exit_reasons.pop(sym, None) or "nt_position_closed"
        if meta is None:
            log.warning(f"[S1] on_position_closed: no metadata for {sym} pid={pid_str} | strategy_id={self._cfg.nui_strategy_id} instrument_id={sym} error_code=MISSING_METADATA component=PositionMetadata severity=WARNING")
            return

        # NT event is authoritative for PnL and prices
        _entry_price = float(getattr(event, "avg_px_open", 0.0))
        _entry_ts = pd.Timestamp(getattr(event, "ts_opened", 0), unit="ns", tz="UTC")
        pnl_pct = float(getattr(event, "realized_return", 0.0)) * 100.0

        # Tally the strategy-local realised PnL so get_strategy_equity
        # can isolate this strategy from others on the same sub-account.
        # NT's event exposes realized_pnl as a Money object; fall back
        # to the pct × notional approximation when it is unavailable.
        realized_money = getattr(event, "realized_pnl", None)
        if realized_money is not None:
            try:
                self._realized_pnl_tally += float(realized_money.as_double())
            except Exception:
                self._realized_pnl_tally += meta.size_usdt * (pnl_pct / 100.0)
        else:
            self._realized_pnl_tally += meta.size_usdt * (pnl_pct / 100.0)

        self._nui_report_close(sym, _entry_price, _entry_ts, pnl_pct, reason)
        if self._pg:
            entry_ns = int(getattr(event, "ts_opened", self.clock.timestamp_ns()))
            exit_ns = int(getattr(event, "ts_closed", self.clock.timestamp_ns()))
            exit_price = self._close_buffers[sym][-1] if self._close_buffers.get(sym) else _entry_price
            _pg_close_kwargs = {}
            if self._cfg.pg_nt_position_id_enabled and pid_str:
                _pg_close_kwargs["nt_position_id"] = pid_str
            self._pg.log_trade_close(
                symbol=sym,
                entry_time_ns=entry_ns,
                exit_price=float(exit_price),
                exit_time_ns=exit_ns,
                exit_reason=reason,
                pnl_pct=pnl_pct / 100.0,
                **_pg_close_kwargs,
            )

    def _nui_report_close(self, sym: str, entry_price: float, entry_ts, pnl_pct: float, reason: str) -> None:
        """Report a closed trade to NautilusUI.

        RR-W1-001: Signature changed from (pos: OpenPosition) to explicit
        (entry_price, entry_ts) so both dry-run (OpenPosition) and live
        (NT Position + metadata) callers can provide the values.
        """
        if self._nui_client:
            try:
                exit_price = self._close_buffers[sym][-1] if self._close_buffers[sym] else entry_price
                now_str = datetime.now(timezone.utc).isoformat()
                entry_str = entry_ts.isoformat() if hasattr(entry_ts, 'isoformat') else str(entry_ts)
                self._nui_client.report_closed_trade(
                    symbol=sym,
                    direction="long",
                    entry_price=entry_price,
                    exit_price=exit_price,
                    entry_time=entry_str,
                    exit_time=now_str,
                    pnl_pct=pnl_pct,
                    hold_bars=0,
                    reason=reason,
                )
            except Exception:
                pass
