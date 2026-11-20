"""
MacheteV8b_NT.py — NautilusTrader port of SL-05 MacheteV8b_Fixed.

Alpha type:  Multi-signal 15m + 1h informative (SSL + Ichimoku)
Timeframe:   15m (signal bars) + 1h (informative filter/exit)
Venue:       BINANCE USDT-M Futures

Active buy sub-signals (6 default-True from buy_params):
  quickie     — ADX>30, TEMA(9)<BB_mid(20), TEMA rising, SMA200>close
  scalp       — open<EMA5(low), ADX>30, STOCHF fastK&D<30, fastK crossedAbove fastD
  adx_smas    — ADX>25, SMA3(close) crossedAbove SMA6(close)
  awesome_macd — MACD(12,26,9)>0, AO just crossed above 0
  gettin_moist — 3 consecutive green bars, MACD crossedAbove signal, ROC6>mean(ROC6,12),
                 close > mean(open, 12)
  hlhb        — RSI10(hl2) crossedAbove 50, EMA5(close) crossedAbove EMA10(close), ADX>25

Entry filter (1h informative):
  sslUp > sslDown  AND  up_trend > 0  AND  go_long > 0

Exit (1h informative):
  sslDown crossedAbove sslUp  AND  (tenkan crossed below kijun OR close < kijun)

Stop: -10% hard from entry price (stoploss = -0.10 in FT source).

Ichimoku params (1h):  conversion=20, base=60, senkou_b_period=120, displacement=30
SSL params (1h):       length=10, ATR(14) Wilder

Warmup: 500 15m bars + 200 1h bars (via DB preload in on_start).

Development log: Development/research/strategy_league/logs/SL-05_MacheteV8b.md
"""
from __future__ import annotations

import logging
import math
import sqlite3
import time as _time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path as _Path
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.model.data import Bar, BarSpecification, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import BarAggregation, OrderSide, PositionSide, PriceType, TimeInForce

from strategies.shared.position_id import build_hedging_position_id
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy
from strategies.shared.boot_checks import assert_bnb_burn_disabled
from strategies.shared.futures_risk import (
    get_strategy_equity,
    get_symbol_configs,
    prove_fenced_symbol_config,
)
from strategies.shared.hard_floor_stop import SAFETY_ORDER_TAG  # I-1 safety-order tag
from strategies.shared.nui_pg_wiring import init_nui_and_pg, register_force_exit_callback
from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg
from strategies.shared.position_recovery import load_open_positions_from_pg
from strategies.shared.order_sizing import fixed_capital_quantity_to_step
from strategies.shared.strategy_capital import (
    FixedCapitalAuthorizationDenied,
    authorize_fixed_capital_route,
    configured_capital_reservation_mode,
    configured_fixed_capital_owner_instance_id,
    configured_futures_risk_target,
    prepare_fixed_capital_entry,
    read_fixed_capital_authority,
    record_shadow_entry_intent,
)

# B-007 (S3, 5th fleet deletion): S3 no longer inherits the 4 shared mixins.
# All four CARRIED BEHAVIOR in S3 (like S5, unlike S6/S1V1C/S11 where SLGate +
# DailyKill were dormant) — S3 actively calls the SLGate entry-block / BTC-bar
# observe / size_mult / observe_close and the daily-PnL-kill baseline/check/block.
# They are now held by COMPOSITION via the faithful 1:1 services below. The
# strategy keeps thin shims under the exact mixin method/attr names
# (``_init_order_lifecycle`` / ``_init_metadata_mixin`` / the metadata surface /
# ``_sl_*`` / ``_daily_pnl_kill_*``) so S3's own call sites AND the fleet-wide
# shared module fill_handlers.py keep working unchanged. Behavior is byte-identical
# to the pre-migration 4-mixin class (proven by the LD-22 parity gate against
# ``_machete_v8b_v1_frozen.py``). The four mixin modules remain in
# strategies/shared/ as deprecated shims for the rest of the fleet migration.
from strategies.shared.services import (
    DailyPnLKillService,
    OrderEventLogForwarder,
    OrderLogService,
    PositionMetadataForwarder,
    PositionMetadataService,
    RiskGateForwarder,
    SLGateService,
)
# BaseEntryMetadata: S3 never overrode PositionMetadataMixin._metadata_class(),
# so its metadata class WAS the mixin default BaseEntryMetadata (S3 only ever
# registers _EntryMeta into the pending-entry dict and never round-trips it
# through attach_metadata / on_save / on_load). Pass it explicitly to the
# PositionMetadataService so the composed surface is byte-identical to what the
# mixin gave S3. BP-004: BaseEntryMetadata now lives in the live non-deprecated
# strategies.shared.entry_metadata module (the v1 mixin was retired to
# /retired). Same fields/behaviour; metadata round-trips by value, not identity.
from strategies.shared.entry_metadata import BaseEntryMetadata

log = logging.getLogger(__name__)

_HEALTH_FILE = _Path("/tmp/machete_15m_health")


def _write_health() -> None:
    _HEALTH_FILE.write_text(str(_time.time()))


@dataclass
class _EntryMeta:
    canon: str
    entry_price: float


# ── Symbol mapping ────────────────────────────────────────────────────────────
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
    "RATS": "1000RATS", "CAT": "1000CAT",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])

# ── EMA / Wilder alphas ───────────────────────────────────────────────────────
_A5  = 2.0 / 6    # EMA(5)
_A9  = 2.0 / 10   # EMA(9): TEMA, MACD signal
_A10 = 2.0 / 11   # EMA(10)
_A12 = 2.0 / 13   # MACD fast
_A26 = 2.0 / 27   # MACD slow
_W14 = 1.0 / 14   # Wilder(14): ATR, ADX, RSI


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class MacheteV8bConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    # ── Universe ──────────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"

    # ── DB ────────────────────────────────────────────────────────────────────
    db_path: str = ""
    preload_end_ts_ns: int = 0

    # ── Execution ─────────────────────────────────────────────────────────────
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    # ── Signal ────────────────────────────────────────────────────────────────
    startup_bars_15m: int = 500
    stoploss: float = 0.10     # hard stop (positive fraction = 10%)

    # ── G1: BTC SMA on 1h ────────────────────────────────────────────────────
    g1_enabled: bool = False
    btc_sma_bars: int = 4800   # 200 days × 24h bars

    # ── G9: Volume ────────────────────────────────────────────────────────────
    g9_enabled: bool = True
    min_daily_notional_usdt: float = 5_000_000.0  # $5M/day → ~185 symbols (calibrated 2026-05-18)
    volume_lookback_days: int = 30

    # ── G7: Volume-sorted signal queue ───────────────────────────────────────
    g7_volume_sort: bool = False

    # ── RC1: History age ──────────────────────────────────────────────────────
    rc1_enabled: bool = False
    min_history_months: int = 0

    # ── G2: Funding ───────────────────────────────────────────────────────────
    g2_enabled: bool = False
    g2_thresholds: dict = {}  # NOTE: msgspec.Struct — field() stores descriptor, not dict

    # ── Runner-compat (unused gate toggles) ──────────────────────────────────
    g9_liq_enabled: bool = False
    reg_v11_enabled: bool = False
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    # G-VWAP gates (3 layers — see strategies/GATE_REGISTRY.md). Unwired in S3 today.
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled:   bool = False
    gvwap_width_enabled: bool = False

    # ── NUI (no-op in backtest) ───────────────────────────────────────────────
    nui_db_path: str = ""
    nui_strategy_id: str = "s3_machete_v8b_binance_nt"
    nui_mode: str = "live"

    # ── Production runtime ────────────────────────────────────────────────
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S3-MACHETE-"
    pg_dsn: str = ""
    pg_marketdata_dsn: str = ""
    nui_display_name: str = "S3 MacheteV8b"
    nui_version: str = "1.0.0"
    # AUD-035 fleet remediation 2026-05-22: run.py:666-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_heartbeat_interval_m: int = 3
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True
    heartbeat_interval_secs: int = 180
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"
    risk_state_persistence_enabled: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol 15m indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S15:
    # ── ADX(14) — Wilder RMA ─────────────────────────────────────────────────
    adx_ph: Optional[float] = None  # prev high (for DM calc)
    adx_pl: Optional[float] = None
    adx_pc: Optional[float] = None
    adx_atr: float = 0.0     # Wilder-smoothed ATR
    adx_dmp: float = 0.0     # Wilder-smoothed +DM
    adx_dmm: float = 0.0     # Wilder-smoothed -DM
    adx_n: int = 0           # bars accumulated (seed phase: 0..13)
    adx_dx_sum: float = 0.0  # sum of first 14 DX values
    adx_dx_n: int = 0        # DX bars seen (seed: 0..13; then Wilder smoothing)
    adx_val: Optional[float] = None

    # ── MACD(12,26,9) — EMA from first close ─────────────────────────────────
    ema12: Optional[float] = None
    ema26: Optional[float] = None
    macd_sig: Optional[float] = None
    prev_macd: Optional[float] = None   # macd line at t-1
    prev_msig: Optional[float] = None   # macd signal at t-1

    # ── AO = SMA5(hl2) - SMA34(hl2) ─────────────────────────────────────────
    hl2_buf: deque = field(default_factory=lambda: deque(maxlen=34))
    prev_ao: Optional[float] = None

    # ── TEMA(9) on close ─────────────────────────────────────────────────────
    t1: Optional[float] = None   # EMA1
    t2: Optional[float] = None   # EMA(EMA1)
    t3: Optional[float] = None   # EMA(EMA(EMA1))
    prev_tema: Optional[float] = None

    # ── BB(20,2) on close ────────────────────────────────────────────────────
    c20: deque = field(default_factory=lambda: deque(maxlen=20))

    # ── SMA200 on close ──────────────────────────────────────────────────────
    c200: deque = field(default_factory=lambda: deque(maxlen=200))

    # ── EMA5(high/low) for scalp ─────────────────────────────────────────────
    e5h: Optional[float] = None
    e5l: Optional[float] = None

    # ── STOCHF(5,3) for scalp ────────────────────────────────────────────────
    st_h: deque = field(default_factory=lambda: deque(maxlen=5))  # rolling highs
    st_l: deque = field(default_factory=lambda: deque(maxlen=5))  # rolling lows
    fk_buf: deque = field(default_factory=lambda: deque(maxlen=3))  # fastK for SMA(3)=fastD
    prev_fk: Optional[float] = None
    prev_fd: Optional[float] = None

    # ── RSI(10) on hl2 — Wilder ──────────────────────────────────────────────
    rsi_g: Optional[float] = None   # avg gain (Wilder)
    rsi_l: Optional[float] = None   # avg loss (Wilder)
    rsi_prev_hl2: Optional[float] = None
    rsi_n: int = 0
    rsi_g_sum: float = 0.0
    rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None
    prev_rsi: Optional[float] = None

    # ── EMA5/EMA10 on close for hlhb cross ───────────────────────────────────
    e5c: Optional[float] = None
    e10c: Optional[float] = None
    prev_e5c: Optional[float] = None
    prev_e10c: Optional[float] = None

    # ── SMA3/SMA6 on close for adx_smas cross ────────────────────────────────
    c6: deque = field(default_factory=lambda: deque(maxlen=6))
    prev_sma3: Optional[float] = None
    prev_sma6: Optional[float] = None

    # ── gettin_moist helpers ─────────────────────────────────────────────────
    green: int = 0                # consecutive green (close > open) bars
    roc6_ma: deque = field(default_factory=lambda: deque(maxlen=12))
    opens12: deque = field(default_factory=lambda: deque(maxlen=12))
    c7: deque = field(default_factory=lambda: deque(maxlen=7))  # 7 closes for ROC6

    # ── G9: 30-day rolling notional (30 × 96 bars = 2880 15m bars) ───────────
    vol_not: deque = field(default_factory=lambda: deque(maxlen=2880))

    bar_count: int = 0
    entry_price: Optional[float] = None
    prev_close: Optional[float] = None
    prev_open: Optional[float] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol 1h informative state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S1h:
    # ── OHLC buffers (need 150 for Ichimoku senkou_b + 30 displacement) ───────
    highs: deque = field(default_factory=lambda: deque(maxlen=200))
    lows: deque = field(default_factory=lambda: deque(maxlen=200))
    closes: deque = field(default_factory=lambda: deque(maxlen=200))

    # ── SSL ATR Channel (length=10, ATR=Wilder(14)) ───────────────────────────
    s_pc: Optional[float] = None   # prev close (for ATR)
    s_ph: Optional[float] = None   # prev high
    s_pl: Optional[float] = None   # prev low
    s_atr: float = 0.0             # Wilder-smoothed ATR
    s_n: int = 0                   # ATR seed counter
    s_hlv: int = 1                 # +1=bullish, -1=bearish
    ssl_up: Optional[float] = None
    ssl_dn: Optional[float] = None
    prev_up: Optional[float] = None
    prev_dn: Optional[float] = None

    # ── Ichimoku — store tenkan/kijun history for senkou_a ───────────────────
    # senkou_a (current) = (tenkan_30_bars_ago + kijun_30_bars_ago) / 2
    tenkan_h: deque = field(default_factory=lambda: deque(maxlen=31))
    kijun_h: deque = field(default_factory=lambda: deque(maxlen=31))
    prev_tenkan: Optional[float] = None
    prev_kijun: Optional[float] = None
    prev_close_1h: Optional[float] = None

    bar_count: int = 0


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class MacheteV8b_NT(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    Strategy,
):
    """SL-05 MacheteV8b — 15m SSL+Ichimoku multi-signal (slot S3).

    B-007 (S3, 5th fleet deletion): this class no longer inherits
    OrderLifecycleMixin / PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin.
    Order-event logging is held by ``self._order_log`` (OrderLogService),
    position metadata by ``self._pos_meta`` (PositionMetadataService), the SL
    gate stack by ``self._sl_gate`` (SLGateService), and the daily-PnL kill by
    ``self._daily_kill`` (DailyPnLKillService). The strategy keeps thin
    delegating shims under the exact mixin method/attr names so (a) S3's own call
    sites and (b) the fleet-wide shared module fill_handlers.py keep working
    unchanged after the mixin inheritance is removed. Behavior is byte-identical
    to the pre-migration 4-mixin class (proven by the LD-22 parity gate against
    ``_machete_v8b_v1_frozen.py``).
    """

    # B-007 (S3) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), NT-V3 tests/test_mixin_mro_canonical.py,
    # and NS strategies/shared/tests/test_mixin_mro.py: a composed-service
    # strategy is asserted to hold these services and to NOT inherit the
    # deprecated 4-mixin chain, in place of matching the canonical 4-mixin MRO
    # tail. LIKE S5, S3 actively used SLGate + DailyKill, so all FOUR services
    # are listed.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
        "SLGateService",
        "DailyPnLKillService",
    )

    # ── BP-003: position-metadata (24-member), order-event-log (11 thin:
    # 9 info + cancel_rejected + modify_rejected) and the SL-gate core +
    # daily-PnL-kill surfaces are now inherited from the forwarder mixins
    # above (strategies/shared/services/forwarders.py). S3 keeps below ONLY
    # the surfaces the forwarders do NOT provide: _sl_observe_close (an
    # S3/S8-specific SL-gate shim), the thin on_order_denied (customized
    # across the fleet → kept local), and its own on_order_filled/_rejected/
    # _canceled/_expired fill-dispatch handlers (further below).

    def _sl_observe_close(self, canon: str, close: float) -> None:
        self._sl_gate._sl_observe_close(canon, close)

    def on_order_denied(self, event) -> None:
        # Pre-migration S3 did NOT override on_order_denied, so the mixin's
        # WARNING denial line fired then chained super()->Strategy. Preserve
        # that exact behavior. The forwarder omits denied (S4/S6 customize it).
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)

    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    def __init__(self, config: MacheteV8bConfig):
        super().__init__(config)
        self.cfg = config

        # B-007: the four composed services. PositionMetadataService +
        # SLGateService + DailyPnLKillService are constructed here (__init__),
        # where _init_metadata_mixin / _sl_gates_init's owner used to be
        # initialised. OrderLogService is constructed in on_start (after self.id
        # is valid), but seeded here too (fleet LOW-1 fix) so an order event
        # before on_start degrades gracefully instead of AttributeError.
        # S3 never overrode _metadata_class(), so it got the mixin's default
        # BaseEntryMetadata — pass it explicitly. The service constructor seeds
        # the _pending_entry_ctx / _pending_exit_ctx dicts that S3 used to seed
        # directly here (now exposed read-through via the shim properties above),
        # so fill_handlers sees them immediately.
        self._pos_meta = PositionMetadataService(self, BaseEntryMetadata)
        self._sl_gate = SLGateService(strategy=self, cfg=config)
        # LD-RD-2 INTENTIONAL FIX (operator 2026-06-19, "fix + record"): v1 (the
        # 4-mixin frozen) never assigned self.daily_kill_threshold from config, so
        # it hard-used the DailyPnLKillMixin class default 0.08 and config was DEAD.
        # v2 RESPECTS config.daily_kill_threshold (corrects the latent bug). No live
        # behavior change at the deployed YAML value 0.08; the divergence at any
        # other threshold is asserted intentionally in NT-V3
        # tests/migration/test_s3_machete_parity.py::test_s3_daily_kill_threshold_ld_rd2_intentional_divergence.
        self._daily_kill = DailyPnLKillService(threshold=config.daily_kill_threshold)
        self._order_log = OrderLogService(strategy_id="")

        self._s15: dict[str, _S15] = {}   # per-symbol 15m state
        self._s1h: dict[str, _S1h] = {}   # per-symbol 1h state

        # BTC 1h closes for G1 (btc_sma_bars = 4800)
        self._btc_1h: deque = deque(maxlen=config.btc_sma_bars + 1)

        # RC1: first-bar timestamps from DB
        self._first_bar_ns: dict[str, int] = {}

        # Open position tracking: canon → entry_price
        self._positions: dict[str, float] = {}
        self._pg_recovered_symbols: set[str] = set()
        self._last_pg_capacity_refresh_s: float = 0.0

        # Per-symbol monotonic entry counter → unique HEDGING PositionId per entry
        # so opens land under the strategy namespace (S3-MACHETE-…), matching
        # live_trades.nt_position_id and what force_exit / log-truth targets.
        # Without this, submit_order(order) has position_id=None which NT rejects
        # under the Binance HEDGING OMS ("position_id argument was None").
        self._entry_sequence: dict[str, int] = {}

        # Preload mode: suppress signals during warm-up
        self._preloading: bool = False
        self._latest_mark: dict = {}

        log.info(
            "[SL-05] MacheteV8b_NT init | universe=%d symbols | "
            "startup_15m=%d stoploss=%.1f%% g1=%s g9=%s rc1=%s",
            len(config.universe),
            config.startup_bars_15m,
            config.stoploss * 100,
            config.g1_enabled,
            config.g9_enabled,
            config.rc1_enabled,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        super().on_start()
        _write_health()
        # B-007: OrderLogService — re-assign with the real strategy id now that
        # self.id is valid (was OrderLifecycleMixin._init_order_lifecycle, which
        # set self._olm_strategy_id = str(self.id)). The __init__ seed with id=""
        # degrades gracefully for any order event arriving before on_start.
        self._order_log = OrderLogService(strategy_id=str(self.id))
        # B-007: the PositionMetadataService is already constructed (with its
        # _position_metadata / _pending_*_ctx dicts) in __init__ — what
        # PositionMetadataMixin._init_metadata_mixin used to do — so the pending
        # context store is available. No re-init needed here.
        self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)

        # Production L3 bootstrap: PgTradeWriter + NautilusUIClient + heartbeat.
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)
        recovered_open_symbols = self._seed_positions_from_pg()

        venue = self.cfg.venue
        btc_raw = _FM.get("BTC", "BTC")  # "BTC"

        # Subscribe BTC 1h bars (for G1 SMA)
        btc_1h_bt = BarType(
            instrument_id=InstrumentId.from_str(f"BTCUSDT-PERP.{venue}"),
            bar_spec=BarSpecification(1, BarAggregation.HOUR, PriceType.LAST),
        )
        self.subscribe_bars(btc_1h_bt)

        # ── Resolve dynamic universe ──────────────────────────────────────────
        if self.cfg.universe:
            _universe = [s for s in self.cfg.universe if s not in _BL and s != "BTC"]
        else:
            from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1, read_pg_dsn
            _raw = discover_symbols_from_pg()
            if not _raw:
                raise RuntimeError("[S3] Universe discovery returned 0 symbols — aborting on_start")
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(read_pg_dsn(), sorted(_raw), self.cfg.min_history_months))
            _universe = sorted(s for s in _raw if s not in _BL and s != "BTC")
            log.info("[S3] Dynamic universe: %d symbols after blacklist", len(_universe))

        if recovered_open_symbols:
            _universe = sorted(set(_universe) | recovered_open_symbols)
            log.info(
                "[S3] Added %d PG-recovered open symbols to subscription universe",
                len(recovered_open_symbols),
            )

        self._signal_queue: dict[int, list[dict]] = {}

        for sym in _universe:
            raw = _FM.get(sym, sym)
            inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{venue}")

            # Subscribe 15m bars
            bt_15m = BarType(
                instrument_id=inst_id,
                bar_spec=BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST),
            )
            self.subscribe_bars(bt_15m)

            # Subscribe 1h bars
            bt_1h = BarType(
                instrument_id=inst_id,
                bar_spec=BarSpecification(1, BarAggregation.HOUR, PriceType.LAST),
            )
            self.subscribe_bars(bt_1h)

            try:
                self.subscribe_mark_prices(inst_id)
            except Exception as exc:
                log.warning("[SL-05] mark_price subscribe failed for %s: %s", sym, exc)

            self._s15[sym] = _S15()
            self._s1h[sym] = _S1h()

        # RC1: load first-bar timestamps
        if self.cfg.rc1_enabled and self.cfg.db_path:
            self._load_first_bar_times()

        # Preload historical bars for warm-up.
        # E.4 fix (2026-07-10): previously this only fired when both db_path and
        # preload_end_ts_ns were set (backtest replay). Live config has
        # preload_end_ts_ns=0 and no sqlite file, so S3 booted cold on every
        # restart and never warmed — its 15m indicators (500-bar warmup) and the
        # G1 BTC-SMA gate (fails CLOSED until 4800 1h BTC bars) never populated,
        # so it never traded. Now fire when a live PG marketdata DSN resolves
        # too, warming from PG (1h direct, 15m aggregated 3:1 from 5m). Mirrors
        # S4/S5's _marketdata_dsn()-gated preload.
        if self._marketdata_dsn() or (
            self.cfg.preload_end_ts_ns and self.cfg.db_path
        ):
            self._run_cold_start_preload()

        self._sl_gates_init()
        log.info(
            "[SL-05] on_start: %d symbols subscribed (15m+1h each), "
            "g1=%s g9=%s rc1=%s",
            len(self._s15),
            "ON" if self.cfg.g1_enabled else "off",
            "ON" if self.cfg.g9_enabled else "off",
            "ON" if self.cfg.rc1_enabled else "off",
        )

    # ── Cold-start preload ────────────────────────────────────────────────────

    def _marketdata_dsn(self) -> str:
        # PG marketdata DSN for cold-start preload: explicit config wins, else
        # fall back to the shared universe-discovery PG DSN (POSTGRES_DSN_FILE).
        # Mirrors S4/S5/S8 so live/paper preload fires without a separate
        # pg_marketdata_dsn secret. E.4 fix (2026-07-10).
        dsn = str(self.cfg.pg_marketdata_dsn or "").strip()
        if dsn:
            return dsn
        try:
            from strategies.shared.universe_discovery import read_pg_dsn
        except Exception:
            return ""
        return read_pg_dsn()

    def _run_cold_start_preload(self) -> None:
        """Warm 15m + 1h indicators and the G1 BTC-SMA gate before live trading.

        Backtest point-in-time replay stays on the proven SQLite path
        (``_preload_from_db``, unchanged). Live/paper warms from PG: 1h bars are
        read directly; 15m bars are aggregated COUNT-BASED from 5m (3 consecutive
        5m bars -> 1 15m bar, timestamps ignored, mirroring the reviewed S5
        ``Agg5to30``). PG carries 5m + 1h candles but not 15m, hence the
        aggregation. E.4 fix (2026-07-10) — see on_start guard note.
        """
        # Backtest replay: delegate to the proven SQLite path unchanged.
        if self.cfg.preload_end_ts_ns and self.cfg.db_path:
            self._preload_from_db()
            return

        # A point-in-time cutoff was requested but there is no sqlite db_path to
        # honour it — do NOT fall through to the live PG path, which loads the
        # most-recent N bars with no cutoff (would inject lookahead in a
        # backtest). Skip preload instead.
        if self.cfg.preload_end_ts_ns:
            log.warning(
                "[SL-05] preload_end_ts_ns set without db_path — skipping "
                "preload (no point-in-time PG path)"
            )
            return

        dsn = self._marketdata_dsn()
        if not dsn:
            log.warning("[SL-05] cold-start preload skipped: no marketdata DSN")
            return

        # 5m bars requested = (15m warmup + buffer) * 3, so the 3:1 aggregation
        # yields ~startup_bars_15m+100 warmed 15m bars per symbol.
        n_5m = (self.cfg.startup_bars_15m + 100) * 3
        bar_specs: dict[tuple[str, str], int] = {
            ("BTC", "1h"): self.cfg.btc_sma_bars + 100,
        }
        for canon in self._s15:
            bar_specs[(canon, "1h")] = 250
            bar_specs[(canon, "5m")] = n_5m

        # Per-symbol 5m accumulator: 3 consecutive 5m bars -> one 15m bar.
        # Count-based (timestamps ignored) — preload_indicators_from_pg delivers
        # each (sym,tf)'s bars contiguously in chronological order, so a plain
        # 3-bar rolling emit is correct.
        agg: dict[str, list[dict]] = {}

        def _bar_cb(sym: str, tf: str, bar: dict) -> None:
            if sym == "BTC" and tf == "1h":
                self._btc_1h.append(float(bar["close"]))
                return
            if sym not in self._s15:
                return
            if tf == "1h":
                self._apply_1h_bar(
                    sym, float(bar["high"]), float(bar["low"]), float(bar["close"])
                )
                return
            if tf == "5m":
                buf = agg.setdefault(sym, [])
                buf.append(bar)
                if len(buf) < 3:
                    return
                first, last = buf[0], buf[2]
                self._apply_15m_bar(
                    sym,
                    open_=float(first["open"]),
                    high=max(float(b["high"]) for b in buf),
                    low=min(float(b["low"]) for b in buf),
                    close=float(last["close"]),
                    vol=sum(float(b["volume"]) for b in buf),
                )
                # Parity with the sqlite _preload_from_db path (F-A17): seed the
                # mixin-owned VSCORE/basket close buffer per 15m bar. No-op while
                # vscore_enabled=False, but keeps live-preload behaviour identical.
                self._sl_observe_close(sym, float(last["close"]))
                buf.clear()

        self._preloading = True
        try:
            from strategies.shared.pg_cold_start_preload import (
                preload_indicators_from_pg,
            )
            preload_indicators_from_pg(
                dsn=dsn,
                bar_specs=bar_specs,
                bar_callback=_bar_cb,
                timeout_sec=600,
            )
        except Exception as e:
            # Preload is a warm-up optimisation, not a correctness gate. A
            # failure here (PG unavailable, timeout, sdk import gap) must NOT
            # crash-loop the strategy. Degrade to a cold boot: indicators warm
            # from live bars and the per-symbol warmup gate + G1 fail-closed
            # block entries until ready. E.4 (2026-07-10).
            log.error(
                "[SL-05] cold-start preload FAILED (%s); booting cold — "
                "warming from live bars instead", e
            )
        finally:
            self._preloading = False

        warmed_15m = sum(1 for st in self._s15.values() if st.bar_count > 0)
        log.info(
            "[SL-05] cold-start preload complete: BTC 1h buffer=%d, "
            "%d/%d symbols 15m-warmed",
            len(self._btc_1h), warmed_15m, len(self._s15),
        )

    def on_stop(self) -> None:
        log.info("[SL-05] on_stop")
        if hasattr(self, "_signal_queue"):
            self._signal_queue.clear()

    # ── Bar handler ───────────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        _write_health()
        # F-A14 (Item 1): anchor funding-rate lookups to this bar's timestamp.
        self._sl_current_bar_ts_ns = bar.ts_event
        # N-12: capture equity once per bar so reset + blocks_entry see the
        # same snapshot even if a fill arrives between the two mixin calls.
        self._equity_snap = get_strategy_equity(self)
        # Daily kill — reset baseline at 00:00 UTC (must run every bar).
        self._daily_pnl_kill_check_reset(current_equity=self._equity_snap)
        if self.cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)
        spec = bar.bar_type.spec
        sym_str = bar.bar_type.instrument_id.symbol.value  # "ETHUSDT-PERP"
        sym = sym_str.replace("-PERP", "")                  # "ETHUSDT"
        if not sym.endswith("USDT"):
            return
        base = sym[:-4]           # "ETH" or "1000PEPE"
        canon = _FR.get(base, base)  # "ETH" or "PEPE"

        agg = spec.aggregation

        # BTC 1h → G1 buffer
        if canon == "BTC" and agg == BarAggregation.HOUR:
            self._btc_1h.append(float(bar.close))
            self._sl_on_btc_bar(float(bar.high), float(bar.low))
            return

        if agg == BarAggregation.HOUR:
            if canon not in self._s1h:
                return
            self._process_1h(canon, bar)
        elif agg == BarAggregation.MINUTE:
            if canon not in self._s15:
                return
            self._process_15m(canon, bar)

    # ── 1h bar processor ──────────────────────────────────────────────────────

    def _process_1h(self, canon: str, bar: Bar) -> None:
        st = self._s1h[canon]
        high  = float(bar.high)
        low   = float(bar.low)
        close = float(bar.close)

        # Append to OHLC buffers
        st.highs.append(high)
        st.lows.append(low)
        st.closes.append(close)
        st.bar_count += 1

        # ── SSL ATR Channel ───────────────────────────────────────────────────
        # ATR(14) Wilder; smaHigh = mean(high,10)+ATR; smaLow = mean(low,10)-ATR
        if st.s_pc is not None:
            tr = max(high - low, abs(high - st.s_pc), abs(low - st.s_pc))
            if st.s_n < 14:
                st.s_n += 1
                st.s_atr += tr / 14.0   # accumulate as sum/14
            else:
                st.s_atr = st.s_atr * (1 - _W14) + tr * _W14

            if st.s_n == 14 and len(st.highs) >= 10:
                sma_hi = sum(list(st.highs)[-10:]) / 10
                sma_lo = sum(list(st.lows)[-10:]) / 10
                sma_high = sma_hi + st.s_atr
                sma_low  = sma_lo - st.s_atr

                if close > sma_high:
                    st.s_hlv = 1
                elif close < sma_low:
                    st.s_hlv = -1
                # else carry forward

                st.prev_up = st.ssl_up
                st.prev_dn = st.ssl_dn
                if st.s_hlv < 0:
                    st.ssl_up = sma_low
                    st.ssl_dn = sma_high
                else:
                    st.ssl_up = sma_high
                    st.ssl_dn = sma_low
        else:
            st.s_n = 0
            st.s_atr = 0.0

        st.s_pc = close
        st.s_ph = high
        st.s_pl = low

        # ── Ichimoku — compute tenkan/kijun and track history ─────────────────
        tenkan: Optional[float] = None
        kijun: Optional[float] = None

        if len(st.highs) >= 20:
            tenkan = (max(list(st.highs)[-20:]) + min(list(st.lows)[-20:])) / 2
        if len(st.highs) >= 60:
            kijun = (max(list(st.highs)[-60:]) + min(list(st.lows)[-60:])) / 2

        if tenkan is not None:
            st.tenkan_h.append(tenkan)
        if kijun is not None:
            st.kijun_h.append(kijun)

        st.prev_tenkan = st.tenkan_h[-1] if st.tenkan_h else None
        st.prev_kijun  = st.kijun_h[-1]  if st.kijun_h  else None
        st.prev_close_1h = close

        log.debug(
            "[SL-05] %s 1h bar#%d close=%.4f ssl_up=%s ssl_dn=%s tenkan=%s kijun=%s",
            canon, st.bar_count, close,
            f"{st.ssl_up:.4f}" if st.ssl_up else "None",
            f"{st.ssl_dn:.4f}" if st.ssl_dn else "None",
            f"{tenkan:.4f}" if tenkan else "None",
            f"{kijun:.4f}" if kijun else "None",
        )

    # ── 15m bar processor ─────────────────────────────────────────────────────

    def _process_15m(self, canon: str, bar: Bar) -> None:
        st = self._s15[canon]
        high  = float(bar.high)
        low   = float(bar.low)
        close = float(bar.close)
        open_ = float(bar.open)
        vol   = float(bar.volume)
        # FIX-SL05-A: FT line 214 uses (close+open)/2, NOT (high+low)/2.
        # This affects RSI(10) input for hlhb sub-signal and AO calculation.
        hl2   = (close + open_) / 2.0

        # F2 — feed close into mixin-owned VSCORE buffer
        self._sl_observe_close(canon, close)

        st.bar_count += 1
        st.vol_not.append(close * vol)
        st.opens12.append(open_)
        st.c7.append(close)
        st.c20.append(close)
        st.c200.append(close)
        st.c6.append(close)
        st.hl2_buf.append(hl2)
        st.st_h.append(high)
        st.st_l.append(low)

        # ── ADX(14) ───────────────────────────────────────────────────────────
        adx = self._update_adx(st, high, low, close)

        # ── MACD(12,26,9) ─────────────────────────────────────────────────────
        st.prev_macd = (st.ema12 - st.ema26) if (st.ema12 and st.ema26) else None
        st.prev_msig = st.macd_sig
        if st.ema12 is None:
            st.ema12 = close; st.ema26 = close
        else:
            st.ema12 = _A12 * close + (1 - _A12) * st.ema12
            st.ema26 = _A26 * close + (1 - _A26) * st.ema26
        macd_line = st.ema12 - st.ema26
        if st.macd_sig is None:
            st.macd_sig = macd_line
        else:
            st.macd_sig = _A9 * macd_line + (1 - _A9) * st.macd_sig

        # ── AO ────────────────────────────────────────────────────────────────
        ao: Optional[float] = None
        if len(st.hl2_buf) >= 34:
            buf = list(st.hl2_buf)
            ao = sum(buf[-5:]) / 5 - sum(buf) / 34

        # ── TEMA(9) ───────────────────────────────────────────────────────────
        st.prev_tema = (3 * st.t1 - 3 * st.t2 + st.t3) if (st.t1 and st.t2 and st.t3) else None
        if st.t1 is None:
            st.t1 = close; st.t2 = close; st.t3 = close
        else:
            st.t1 = _A9 * close + (1 - _A9) * st.t1
            st.t2 = _A9 * st.t1  + (1 - _A9) * st.t2
            st.t3 = _A9 * st.t2  + (1 - _A9) * st.t3
        tema = 3 * st.t1 - 3 * st.t2 + st.t3

        # ── BB(20,2) ──────────────────────────────────────────────────────────
        bb_mid: Optional[float] = None
        if len(st.c20) == 20:
            c20 = list(st.c20)
            bb_mid = sum(c20) / 20
            std20  = math.sqrt(sum((c - bb_mid) ** 2 for c in c20) / 20)

        # ── SMA200 ────────────────────────────────────────────────────────────
        sma200: Optional[float] = None
        if len(st.c200) == 200:
            sma200 = sum(st.c200) / 200

        # ── EMA5(high/low) for scalp ──────────────────────────────────────────
        if st.e5h is None:
            st.e5h = high; st.e5l = low
        else:
            st.e5h = _A5 * high + (1 - _A5) * st.e5h
            st.e5l = _A5 * low  + (1 - _A5) * st.e5l

        # ── STOCHF(5,3) ───────────────────────────────────────────────────────
        st.prev_fk = st.fk_buf[-1] if st.fk_buf else None
        st.prev_fd = (sum(st.fk_buf) / len(st.fk_buf)) if len(st.fk_buf) == 3 else None
        fk: Optional[float] = None; fd: Optional[float] = None
        if len(st.st_h) == 5:
            hh = max(st.st_h); ll = min(st.st_l)
            fk = 50.0 if hh == ll else (close - ll) / (hh - ll) * 100
            st.fk_buf.append(fk)
        if len(st.fk_buf) == 3:
            fd = sum(st.fk_buf) / 3

        # ── RSI(10) on hl2 ────────────────────────────────────────────────────
        st.prev_rsi = st.rsi_val
        if st.rsi_prev_hl2 is not None:
            chg = hl2 - st.rsi_prev_hl2
            g = max(chg, 0.0); l = max(-chg, 0.0)
            st.rsi_n += 1
            if st.rsi_n <= 10:
                st.rsi_g_sum += g; st.rsi_l_sum += l
                if st.rsi_n == 10:
                    st.rsi_g = st.rsi_g_sum / 10
                    st.rsi_l = st.rsi_l_sum / 10
            elif st.rsi_g is not None:
                st.rsi_g = (st.rsi_g * 9 + g) / 10
                st.rsi_l = (st.rsi_l * 9 + l) / 10
            if st.rsi_g is not None and st.rsi_l is not None:
                rs = st.rsi_g / st.rsi_l if st.rsi_l > 0 else 100.0
                st.rsi_val = 100 - 100 / (1 + rs)
        st.rsi_prev_hl2 = hl2

        # ── EMA5/EMA10(close) for hlhb ────────────────────────────────────────
        st.prev_e5c = st.e5c; st.prev_e10c = st.e10c
        if st.e5c is None:
            st.e5c = close; st.e10c = close
        else:
            st.e5c  = _A5  * close + (1 - _A5)  * st.e5c
            st.e10c = _A10 * close + (1 - _A10) * st.e10c

        # ── SMA3/SMA6(close) for adx_smas ────────────────────────────────────
        st.prev_sma3 = sum(list(st.c6)[-3:]) / 3 if len(st.c6) >= 3 else None
        st.prev_sma6 = sum(st.c6) / 6 if len(st.c6) == 6 else None

        sma3 = sum(list(st.c6)[-3:]) / 3 if len(st.c6) >= 3 else None
        sma6 = sum(st.c6) / 6 if len(st.c6) == 6 else None

        # ── gettin_moist helpers ──────────────────────────────────────────────
        is_green = close > open_
        st.green = (st.green + 1) if is_green else 0
        roc6: Optional[float] = None
        if len(st.c7) == 7:
            roc6 = (list(st.c7)[-1] / list(st.c7)[0] - 1) * 100
            st.roc6_ma.append(roc6)

        # ── Stop check ────────────────────────────────────────────────────────
        if canon in self._positions:
            entry_px = self._positions[canon]
            if close <= entry_px * (1 - self.cfg.stoploss):
                log.info(
                    "[SL-05] %s STOP close=%.4f entry=%.4f dd=%.2f%%",
                    canon, close, entry_px, (close / entry_px - 1) * 100,
                )
                self._close_position(canon, bar, "STOP")
                st.prev_close = close
                st.prev_open = open_
                return

        # ── Exit via 1h signal ────────────────────────────────────────────────
        if canon in self._positions and not self._preloading:
            if self._exit_signal_1h(canon):
                log.info("[SL-05] %s EXIT_1H close=%.4f", canon, close)
                self._close_position(canon, bar, "EXIT_1H")
                st.prev_close = close
                st.prev_open = open_
                return

        # ── Warmup guard ──────────────────────────────────────────────────────
        if st.bar_count < self.cfg.startup_bars_15m:
            log.debug("[SL-05] %s warmup %d/%d", canon, st.bar_count, self.cfg.startup_bars_15m)
            st.prev_close = close; st.prev_open = open_
            return

        if self._preloading:
            st.prev_close = close; st.prev_open = open_
            return

        # ── 1h entry filter ───────────────────────────────────────────────────
        if not self._entry_filter_1h(canon):
            log.debug("[SL-05] %s 1h filter BLOCK", canon)
            st.prev_close = close; st.prev_open = open_
            return

        # ── G1: BTC 1h SMA ───────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            if canon in self._positions:
                log.info("[SL-05] G1 force-exit %s — BTC bear regime", canon)
                self._close_position(canon, bar, "g1_bear_force_exit")
            st.prev_close = close; st.prev_open = open_
            return

        # ── G9: Volume ────────────────────────────────────────────────────────
        if self.cfg.g9_enabled and not self._g9_ok_15m(st):
            log.debug("[SL-05] %s G9 BLOCK", canon)
            st.prev_close = close; st.prev_open = open_
            return

        # ── Daily kill check ──────────────────────────────────────────────────
        # N-12: reuse the snapshot captured at on_bar top.
        if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
            log.debug("[SL-05] %s daily kill BLOCK", canon)
            st.prev_close = close; st.prev_open = open_
            return

        # ── Extended gates (S13/S14/G2/G9-LIQ/GAMMA via mixin) ──────────────
        _blocked, _reason = self._sl_entry_blocked(canon)
        if _blocked:
            log.debug("[SL-05] %s %s BLOCK", canon, _reason)
            st.prev_close = close; st.prev_open = open_
            return

        # ── 6 sub-signals (OR logic) ──────────────────────────────────────────
        quickie      = self._sig_quickie(st, adx, tema, bb_mid, sma200)
        scalp        = self._sig_scalp(st, adx, open_, fk, fd)
        adx_smas     = self._sig_adx_smas(st, adx, sma3, sma6)
        awesome_macd_ = self._sig_awesome_macd(st, macd_line, ao)
        gettin_moist = self._sig_gettin_moist(st, macd_line, roc6, close, open_)
        hlhb         = self._sig_hlhb(st, adx)

        entry_signal = quickie or scalp or adx_smas or awesome_macd_ or gettin_moist or hlhb

        # N-01: persist AO for next bar; MUST stay after signal eval or zero-crossing breaks.
        if ao is not None:
            st.prev_ao = ao

        log.debug(
            "[SL-05] %s bar#%d signals: quickie=%s scalp=%s adx_smas=%s "
            "aw_macd=%s g_moist=%s hlhb=%s → entry=%s in_pos=%s",
            canon, st.bar_count,
            quickie, scalp, adx_smas, awesome_macd_, gettin_moist, hlhb,
            entry_signal, self._has_open_or_pending(canon),
        )

        if entry_signal and self._entries_paused():
            log.debug("[SL-05] %s entry skip — entries paused by operator", canon)
            st.prev_close = close
            st.prev_open = open_
            return

        # ── Entry ─────────────────────────────────────────────────────────────
        if entry_signal and not self._has_open_or_pending(canon):
            # NT cache sync (HEDGING guard — BUG-3 pattern)
            raw = _FM.get(canon, canon)
            inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
            nt_has_pos = bool(
                self.cache.positions_open(strategy_id=self.id, instrument_id=inst_id)
            )
            if nt_has_pos:
                self._positions[canon] = close

            elif self._rc1_ok(canon, bar.ts_event):
                open_count = self._effective_open_count()
                if open_count < self.cfg.max_open_trades:
                    log.info(
                        "[SL-05] %s ENTRY close=%.4f bar#%d open=%d/%d "
                        "(q=%s sc=%s as=%s am=%s gm=%s hl=%s)",
                        canon, close, st.bar_count,
                        open_count + 1, self.cfg.max_open_trades,
                        quickie, scalp, adx_smas, awesome_macd_, gettin_moist, hlhb,
                    )
                    if self.cfg.g7_volume_sort:
                        ts_key = int(bar.ts_event)
                        if ts_key not in self._signal_queue:
                            self._signal_queue[ts_key] = []
                        self._signal_queue[ts_key].append({
                            "sym": canon, "bar": bar,
                            "volume": float(bar.close) * float(bar.volume),
                        })
                    else:
                        self._open_position(canon, bar)
                else:
                    log.debug("[SL-05] %s capacity BLOCK (%d/%d)", canon, open_count, self.cfg.max_open_trades)
            else:
                log.debug("[SL-05] %s RC1 BLOCK", canon)

        st.prev_close = close
        st.prev_open  = open_

    # ── Sub-signal methods ────────────────────────────────────────────────────

    def _sig_quickie(self, st: _S15, adx, tema, bb_mid, sma200) -> bool:
        if adx is None or bb_mid is None or sma200 is None or st.prev_tema is None:
            return False
        return (
            adx > 30
            and tema < bb_mid
            and tema > st.prev_tema        # TEMA rising
            and sma200 > (st.c200[-1] if st.c200 else 0)
        )

    def _sig_scalp(self, st: _S15, adx, open_: float, fk, fd) -> bool:
        if adx is None or st.e5l is None or fk is None or fd is None:
            return False
        if st.prev_fk is None or st.prev_fd is None:
            return False
        fk_crossed_above_fd = st.prev_fk <= st.prev_fd and fk > fd
        return (
            open_ < st.e5l
            and adx > 30
            and fk < 30 and fd < 30
            and fk_crossed_above_fd
        )

    def _sig_adx_smas(self, st: _S15, adx, sma3, sma6) -> bool:
        if adx is None or sma3 is None or sma6 is None:
            return False
        if st.prev_sma3 is None or st.prev_sma6 is None:
            return False
        cross_above = st.prev_sma3 <= st.prev_sma6 and sma3 > sma6
        return adx > 25 and cross_above

    def _sig_awesome_macd(self, st: _S15, macd_line: float, ao) -> bool:
        if ao is None or st.prev_ao is None:
            return False
        ao_crossed_above = st.prev_ao <= 0 < ao
        return macd_line > 0 and ao_crossed_above

    def _sig_gettin_moist(self, st: _S15, macd_line: float, roc6, close: float, open_: float) -> bool:
        if st.prev_macd is None or st.prev_msig is None:
            return False
        primed = st.green >= 3
        macd_sig = st.macd_sig or 0.0
        moist = st.prev_macd <= st.prev_msig and macd_line > macd_sig
        if roc6 is None or len(st.roc6_ma) < 2:
            throbbing = False
        else:
            throbbing = roc6 > (sum(st.roc6_ma) / len(st.roc6_ma))
        ready_to_go = (close > (sum(st.opens12) / len(st.opens12))) if st.opens12 else False
        return primed and moist and throbbing and ready_to_go

    def _sig_hlhb(self, st: _S15, adx) -> bool:
        if adx is None or st.rsi_val is None or st.prev_rsi is None:
            return False
        if st.e5c is None or st.e10c is None or st.prev_e5c is None or st.prev_e10c is None:
            return False
        rsi_cross = st.prev_rsi <= 50 < st.rsi_val
        ema_cross = st.prev_e5c <= st.prev_e10c and st.e5c > st.e10c
        return rsi_cross and ema_cross and adx > 25

    # ── 1h filter / exit ──────────────────────────────────────────────────────

    def _entry_filter_1h(self, canon: str) -> bool:
        """
        True if 1h informative conditions allow entry:
          sslUp > sslDown  AND  up_trend > 0  AND  go_long > 0
        """
        st = self._s1h.get(canon)
        if st is None or st.ssl_up is None or st.ssl_dn is None:
            return False
        if len(st.highs) < 20:
            return False

        # SSL must be bullish
        if st.ssl_up <= st.ssl_dn:
            return False

        # up_trend: any higher-high in last 5 bars
        h = list(st.highs); l = list(st.lows)
        if len(h) < 6:
            return False
        upper = sum(1 for i in range(-5, 0) if h[i] > h[i - 1])
        if upper == 0:
            return False

        # go_long: tenkan > kijun AND close above cloud
        tenkan = st.tenkan_h[-1] if st.tenkan_h else None
        kijun  = st.kijun_h[-1]  if st.kijun_h  else None
        if tenkan is None or kijun is None:
            return False
        if tenkan <= kijun:
            return False

        # Cloud: senkou_a = (tenkan_30ago + kijun_30ago)/2
        #        senkou_b = (max_high_120_to_30 + min_low_120_to_30)/2
        close_1h = st.closes[-1] if st.closes else None
        if close_1h is None:
            return False

        senkou_a: Optional[float] = None
        if len(st.tenkan_h) >= 31:
            senkou_a = (list(st.tenkan_h)[0] + list(st.kijun_h)[0]) / 2

        senkou_b: Optional[float] = None
        if len(h) >= 150:
            window_h = h[-150:-30]
            window_l = l[-150:-30]
            senkou_b = (max(window_h) + min(window_l)) / 2

        if senkou_a is None or senkou_b is None:
            return True  # not enough 1h history yet — let through

        return close_1h > senkou_a and close_1h > senkou_b

    def _exit_signal_1h(self, canon: str) -> bool:
        """
        True if 1h informative triggers exit:
          sslDown crossedAbove sslUp  AND  (tenkan crossed below kijun OR close < kijun)
        """
        st = self._s1h.get(canon)
        if st is None:
            return False
        if st.ssl_up is None or st.ssl_dn is None:
            return False
        if st.prev_up is None or st.prev_dn is None:
            return False

        ssl_cross = st.prev_dn <= st.prev_up and st.ssl_dn > st.ssl_up
        if not ssl_cross:
            return False

        tenkan = st.tenkan_h[-1] if st.tenkan_h else None
        kijun  = st.kijun_h[-1]  if st.kijun_h  else None
        close_1h = st.closes[-1] if st.closes else None

        if tenkan is None or kijun is None or close_1h is None:
            return True   # ssl crossed — conservative exit

        ichi_exit = (
            (st.prev_tenkan is not None and st.prev_tenkan >= kijun and tenkan < kijun)
            or close_1h < kijun
        )
        return ichi_exit

    # ── ADX helper ────────────────────────────────────────────────────────────

    def _update_adx(self, st: _S15, high: float, low: float, close: float) -> Optional[float]:
        """Update ADX(14) Wilder state. Returns current ADX or None if not ready."""
        if st.adx_ph is None:
            st.adx_ph = high; st.adx_pl = low; st.adx_pc = close
            return None

        tr  = max(high - low, abs(high - st.adx_pc), abs(low - st.adx_pc))
        up  = high - st.adx_ph
        dn  = st.adx_pl - low
        dmp = up  if up  > dn  and up  > 0 else 0.0
        dmm = dn  if dn  > up  and dn  > 0 else 0.0

        st.adx_n += 1
        if st.adx_n <= 14:
            st.adx_atr += tr / 14; st.adx_dmp += dmp / 14; st.adx_dmm += dmm / 14
        else:
            st.adx_atr = st.adx_atr * (1 - _W14) + tr  * _W14
            st.adx_dmp = st.adx_dmp * (1 - _W14) + dmp * _W14
            st.adx_dmm = st.adx_dmm * (1 - _W14) + dmm * _W14

        st.adx_ph = high; st.adx_pl = low; st.adx_pc = close

        if st.adx_n < 14:
            return None

        if st.adx_atr == 0:
            return st.adx_val

        di_p = 100 * st.adx_dmp / st.adx_atr
        di_m = 100 * st.adx_dmm / st.adx_atr
        di_s = di_p + di_m
        dx   = 100 * abs(di_p - di_m) / di_s if di_s > 0 else 0.0

        # Seed ADX with first 14 DX values, then Wilder-smooth
        if st.adx_dx_n < 14:
            st.adx_dx_sum += dx
            st.adx_dx_n += 1
            if st.adx_dx_n == 14:
                st.adx_val = st.adx_dx_sum / 14
        elif st.adx_val is not None:
            st.adx_val = (st.adx_val * 13 + dx) / 14

        return st.adx_val

    # ── L1 event hooks ────────────────────────────────────────────────────────

    def on_order_filled(self, event) -> None:
        # B-007: was OrderLifecycleMixin.on_order_filled via super() (logged the
        # structured DEBUG line then chained to the NT base). Now the log is
        # emitted by the composed OrderLogService and super() reaches Strategy
        # directly (mixin no longer in the MRO).
        self._order_log.log_event(event, "FILLED")
        super().on_order_filled(event)
        from strategies.shared import fill_handlers
        coid = event.client_order_id.value
        if coid in self._pending_entry_ctx:
            fill_handlers.handle_entry_fill(self, event)
        elif coid in self._pending_exit_ctx:
            canon = self._canon_from_symbol(self._pending_exit_ctx.get(coid))
            fill_handlers.handle_exit_fill(self, event)
            if canon:
                self._positions.pop(canon, None)

    def on_order_rejected(self, event) -> None:
        # B-007: mixin logged the WARNING denial line then chained super();
        # OrderLogService now emits the (byte-identical) line, super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
        coid = event.client_order_id.value
        if coid in self._pending_exit_ctx:
            canon = self._canon_from_symbol(self._pending_exit_ctx.get(coid))
            if canon and canon not in self._positions:
                self._positions[canon] = 0.0
                log.warning(
                    "[SL-05] restored %s as open after rejected pending exit; "
                    "capacity remains consumed until confirmed close",
                    canon,
                )
        from strategies.shared import fill_handlers
        fill_handlers.handle_rejection(self, event)

    def on_order_canceled(self, event) -> None:
        # B-007: mixin logged CANCELED (DEBUG) then chained super(); preserved.
        self._order_log.log_event(event, "CANCELED")
        super().on_order_canceled(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def on_order_expired(self, event) -> None:
        # B-007: mixin logged EXPIRED (DEBUG) then chained super(); preserved.
        self._order_log.log_event(event, "EXPIRED")
        super().on_order_expired(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def _run_pg6_bootstrap(self) -> None:
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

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

    def _count_open_positions(self) -> int:
        return self._effective_open_count()

    def _cache_open_count(self) -> int:
        try:
            return len(self.cache.positions_open(strategy_id=self.id))
        except Exception:
            return 0

    def _effective_open_symbols(self) -> set[str]:
        symbols = set(self._positions)
        for symbol in self._pending_exit_ctx.values():
            canon = self._canon_from_symbol(symbol)
            if canon:
                symbols.add(canon)
        return symbols

    def _effective_open_count(self) -> int:
        self._refresh_pg_recovered_positions()
        cache_and_pending = self._cache_open_count() + len(
            getattr(self, "_pending_entry_ctx", {})
        )
        return max(cache_and_pending, len(self._effective_open_symbols()))

    def _has_open_or_pending(self, canon: str) -> bool:
        return canon in self._effective_open_symbols()

    def _cache_has_open_symbol(self, canon: str) -> bool:
        raw = _FM.get(canon, canon)
        try:
            inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
            return bool(
                self.cache.positions_open(strategy_id=self.id, instrument_id=inst_id)
            )
        except Exception:
            return False

    def _pending_exit_canons(self) -> set[str]:
        return {
            canon
            for canon in (self._canon_from_symbol(symbol) for symbol in self._pending_exit_ctx.values())
            if canon
        }

    @staticmethod
    def _canon_from_symbol(symbol: object) -> str:
        text = str(symbol or "").upper().strip()
        if not text:
            return ""
        text = text.split(".", 1)[0]
        if text.endswith("-PERP"):
            text = text[:-5]
        if text.endswith("USDT"):
            text = text[:-4]
        return _FR.get(text, text)

    def _seed_positions_from_pg(self) -> set[str]:
        pg = getattr(self, "_pg", None)
        conn = getattr(pg, "_conn", None)
        if conn is None:
            log.warning("[SL-05] PG open-position seed skipped: PgTradeWriter has no connection")
            return set()

        try:
            recovered = load_open_positions_from_pg(conn, self.cfg.nui_strategy_id)
        except Exception as exc:
            log.warning("[SL-05] PG open-position seed failed: %s", exc)
            return set()

        recovered_symbols: set[str] = set()
        short_rows: list[str] = []
        for row in recovered:
            canon = self._canon_from_symbol(row.symbol)
            if not canon or canon == "BTC":
                continue
            recovered_symbols.add(canon)
            self._pg_recovered_symbols.add(canon)
            self._positions[canon] = row.entry_price if row.entry_price > 0 else 0.0
            if row.pos_dir < 0 or row.side.lower() == "sell":
                short_rows.append(canon)

        if recovered_symbols:
            log.warning(
                "[SL-05] seeded %d open S3 positions from PG live_trades for "
                "capacity fidelity: %s",
                len(recovered_symbols),
                sorted(recovered_symbols),
            )
        if short_rows:
            log.error(
                "[SL-05] PG shows short rows for long-only S3; leaving them counted "
                "against capacity and requiring operator reconciliation: %s",
                sorted(set(short_rows)),
            )
        effective_count = max(self._cache_open_count(), len(self._effective_open_symbols()))
        if effective_count > self.cfg.max_open_trades:
            log.error(
                "[SL-05] live open count %d exceeds max_open_trades=%d; new entries "
                "will be blocked until confirmed closes reduce exposure",
                effective_count,
                self.cfg.max_open_trades,
            )
        return recovered_symbols

    def _refresh_pg_recovered_positions(self) -> None:
        if not self._pg_recovered_symbols:
            return
        now = _time.time()
        if now - self._last_pg_capacity_refresh_s < 30.0:
            return
        self._last_pg_capacity_refresh_s = now

        pg = getattr(self, "_pg", None)
        conn = getattr(pg, "_conn", None)
        if conn is None:
            return

        try:
            recovered = load_open_positions_from_pg(conn, self.cfg.nui_strategy_id)
        except Exception as exc:
            log.warning("[SL-05] PG capacity refresh failed: %s", exc)
            return

        pg_symbols: set[str] = set()
        for row in recovered:
            canon = self._canon_from_symbol(row.symbol)
            if not canon or canon == "BTC":
                continue
            pg_symbols.add(canon)
            self._pg_recovered_symbols.add(canon)
            if canon not in self._positions:
                self._positions[canon] = row.entry_price if row.entry_price > 0 else 0.0

        pending_exits = self._pending_exit_canons()
        stale_symbols = self._pg_recovered_symbols - pg_symbols
        released: list[str] = []
        for canon in sorted(stale_symbols):
            if canon in pending_exits or self._cache_has_open_symbol(canon):
                continue
            self._positions.pop(canon, None)
            self._pg_recovered_symbols.discard(canon)
            released.append(canon)

        if released:
            log.info(
                "[SL-05] released %d stale PG-recovered capacity slots after "
                "PG/cache confirmed closed: %s",
                len(released),
                released,
            )

    def _nui_heartbeat(self, _) -> None:
        try:
            self._nui_client.poll(
                equity=get_strategy_equity(self),
                open_pnl=get_strategy_open_upnl_from_pg(self),
                open_positions=self._count_open_positions(),
                drawdown_pct=0.0,
            )
        except Exception:
            pass

    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        self._latest_mark[mark.instrument_id] = mark.value

    # ── Order helpers ─────────────────────────────────────────────────────────

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            log.warning("[SL-05] instrument not found: %sUSDT-PERP.%s", raw, self.cfg.venue)
            return

        # Guard: NT cache check (HEDGING accumulation — BUG-3 pattern)
        if self.cache.positions_open(strategy_id=self.id, instrument_id=inst_id):
            self._positions[canon] = float(bar.close)
            return

        try:
            equity = float(get_strategy_equity(self))
        except Exception:
            equity = 0.0
        if equity <= 0:
            equity = self.cfg.initial_equity

        price   = float(bar.close)
        size_mult = self._sl_size_mult(canon)
        qty_raw = (equity / self.cfg.max_open_trades) / price
        qty_raw *= size_mult
        try:
            qty = instrument.make_qty(qty_raw)
        except ValueError:
            return  # qty rounds to 0 for integer-lot instruments after VSCORE scaling

        if float(qty) <= 0:
            log.warning("[SL-05] %s qty=0 after make_qty", canon)
            return

        reservation_mode = configured_capital_reservation_mode()
        if reservation_mode != "off":
            current_basis = Decimal(str(equity))
            shadow_multiplier = (
                Decimal(str(size_mult)) / Decimal(str(self.cfg.max_open_trades))
            )
            price_decimal = Decimal(str(price))
            submitted_qty = qty
            desired_capital = current_basis * shadow_multiplier
            client_order_id = self.order_factory.generate_client_order_id()
            coid = client_order_id.value
            authority = None
            leverage = None
            margin_mode = None
            params = None
            try:
                authority = read_fixed_capital_authority(self)
                if authority is not None:
                    sizing = fixed_capital_quantity_to_step(
                        fixed_basis=authority.frozen_allocated_budget,
                        multiplier=shadow_multiplier,
                        price=price_decimal,
                        instrument=instrument,
                    )
                    if reservation_mode == "enforce":
                        if sizing.quantity is None:
                            raise FixedCapitalAuthorizationDenied(
                                "fixed capital quantity is below venue filters",
                            )
                        submitted_qty = sizing.quantity
                        desired_capital = sizing.desired_capital

                leverage = None
                margin_mode = None
                venue_symbol = inst_id.symbol.value.removesuffix("-PERP")
                target = configured_futures_risk_target(self, venue_symbol)
                observed = None
                if target is None or target.leverage is None or target.margin_mode is None:
                    configs = get_symbol_configs(venue_symbol)
                    if len(configs) != 1 or configs[0].symbol != venue_symbol:
                        raise FixedCapitalAuthorizationDenied(
                            "fresh symbol risk configuration is unavailable",
                        )
                    observed = configs[0]
                leverage = (
                    target.leverage
                    if target is not None and target.leverage is not None
                    else Decimal(observed.leverage)
                )
                margin_mode = (
                    target.margin_mode
                    if target is not None and target.margin_mode is not None
                    else observed.margin_type
                )
                if leverage <= 0:
                    raise FixedCapitalAuthorizationDenied(
                        "observed leverage is not initialized",
                    )
            except Exception as exc:
                if reservation_mode == "enforce":
                    log.warning(
                        "[SL-05] %s fixed-capital entry denied (%s)",
                        canon,
                        type(exc).__name__,
                    )
                    return
                log.warning(
                    "[SL-05] %s observe accounting unavailable (%s); "
                    "submission unchanged",
                    canon,
                    type(exc).__name__,
                )
                submitted_qty = qty
                desired_capital = current_basis * shadow_multiplier
                authority = None
                leverage = None
                margin_mode = None

            try:
                prepared = prepare_fixed_capital_entry(
                    self,
                    client_order_id=coid,
                    instrument_id=str(inst_id),
                    side="BUY",
                    position_side="LONG",
                    desired_quantity=Decimal(str(submitted_qty)),
                    desired_capital=desired_capital,
                    price_evidence=price_decimal,
                    price_evidence_source="strategy_bar_close",
                    leverage=leverage,
                    margin_mode=margin_mode,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                    authority=authority,
                )
                if reservation_mode == "enforce":
                    owner_instance_id = configured_fixed_capital_owner_instance_id(self)
                    route = authorize_fixed_capital_route(
                        self,
                        prepared=prepared,
                        client_order_id=coid,
                        instrument_id=str(inst_id),
                        position_side="LONG",
                        owner_instance_id=owner_instance_id,
                        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
                        prove_risk_configuration=lambda lease: prove_fenced_symbol_config(
                            sdk_client=self._nui_client,
                            lease=lease,
                            owner_instance_id=owner_instance_id,
                            instrument_id=str(inst_id),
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
                        "[SL-05] %s fixed-capital entry denied (%s)",
                        canon,
                        type(exc).__name__,
                    )
                    return
                log.warning(
                    "[SL-05] %s observe intent persistence unavailable (%s); "
                    "submission unchanged",
                    canon,
                    type(exc).__name__,
                )
                submitted_qty = qty
                params = None

            order = self.order_factory.market(
                instrument_id=inst_id,
                order_side=OrderSide.BUY,
                quantity=submitted_qty,
                time_in_force=TimeInForce.IOC,
                client_order_id=client_order_id,
            )

            self._entry_sequence[canon] = self._entry_sequence.get(canon, 0) + 1
            pid = build_hedging_position_id(
                self.cfg.position_id_prefix.rstrip("-"),
                inst_id.symbol.value,
                self._entry_sequence[canon],
                PositionSide.LONG,
            )
            self.register_pending_entry(
                order.client_order_id.value,
                _EntryMeta(canon=canon, entry_price=price),
            )
            self.submit_order(order, position_id=pid, params=params)
            self._positions[canon] = price
            return

        log.info("[SL-05] submitting BUY %s qty=%s price=%.4f", canon, qty, price)
        order = self.order_factory.market(
            instrument_id=inst_id, order_side=OrderSide.BUY,
            quantity=qty, time_in_force=TimeInForce.IOC,
        )
        self._entry_sequence[canon] = self._entry_sequence.get(canon, 0) + 1
        pid = build_hedging_position_id(
            self.cfg.position_id_prefix.rstrip("-"),
            inst_id.symbol.value,
            self._entry_sequence[canon],
            PositionSide.LONG,
        )
        current_basis = Decimal(str(equity))
        shadow_multiplier = Decimal(str(size_mult)) / Decimal(str(self.cfg.max_open_trades))
        record_shadow_entry_intent(
            self,
            client_order_id=order.client_order_id.value,
            instrument_id=str(inst_id),
            side="BUY",
            position_side="LONG",
            desired_quantity=Decimal(str(qty)),
            price_evidence=Decimal(str(price)),
            price_evidence_source="strategy_bar_close",
            current_basis=current_basis,
            current_desired_capital=current_basis * shadow_multiplier,
            shadow_multiplier=shadow_multiplier,
            leverage=None,
            margin_mode=None,
        )
        self.register_pending_entry(order.client_order_id.value, _EntryMeta(canon=canon, entry_price=price))
        self.submit_order(order, position_id=pid)
        self._positions[canon] = price

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")

        open_positions = self.cache.positions_open(
            strategy_id=self.id,
            instrument_id=inst_id,
        )
        if not open_positions:
            log.warning(
                "[SL-05] close requested for %s but NT cache has no open position; "
                "keeping capacity slot consumed until PG/venue reconciliation "
                "confirms close",
                canon,
            )
            return

        for pos in open_positions:
            log.info(
                "[SL-05] closing %s qty=%s reason=%s",
                canon, pos.quantity, reason,
            )
            close_order = self.order_factory.market(
                instrument_id=inst_id, order_side=OrderSide.SELL,
                quantity=pos.quantity, time_in_force=TimeInForce.IOC, reduce_only=True,
                tags=[SAFETY_ORDER_TAG],  # I-1: protective exit must never be throttle-dropped
            )
            self.register_pending_exit(close_order.client_order_id.value, inst_id.symbol.value)
            self.submit_order(close_order, position_id=pos.id)

    # ── Gate helpers ──────────────────────────────────────────────────────────

    def _g1_ok(self) -> bool:
        n = self.cfg.btc_sma_bars
        if len(self._btc_1h) < n:
            return False
        closes = list(self._btc_1h)
        sma = sum(closes[-n:]) / n
        return closes[-1] > sma

    def _g9_ok_15m(self, st: _S15) -> bool:
        lookback = self.cfg.volume_lookback_days * 96  # 15m bars/day
        n = min(len(st.vol_not), lookback)
        if n < 96:
            return True  # less than 1 full day → fail-open during warmup
        avg_daily = (sum(list(st.vol_not)[-n:]) / n) * 96
        return avg_daily >= self.cfg.min_daily_notional_usdt

    def _entries_paused(self) -> bool:
        nui_client = getattr(self, "_nui_client", None)
        return bool(nui_client is not None and getattr(nui_client, "is_paused", False))

    def _flush_signal_queue(self, current_ts_nanos: int) -> None:
        stale_keys = [ts for ts in self._signal_queue if ts < current_ts_nanos]
        if not stale_keys:
            return
        if self._entries_paused():
            dropped = sum(len(self._signal_queue.get(ts, [])) for ts in stale_keys)
            for ts in stale_keys:
                self._signal_queue.pop(ts, None)
            log.info(
                "[SL-05] G7 flush: dropped %d queued signal(s) while entries paused",
                dropped,
            )
            return
        pending: list[dict] = []
        for ts in stale_keys:
            pending.extend(self._signal_queue.pop(ts))
        pending.sort(key=lambda x: x["volume"], reverse=True)
        log.info("[SL-05] G7 flush: %d signals pending (sorted by USDT notional)", len(pending))
        for sig in pending:
            if self._entries_paused():
                log.info("[SL-05] G7 flush halted — entries paused by operator")
                break
            sym = sig["sym"]
            if self._has_open_or_pending(sym):
                continue
            if not self._entry_filter_1h(sym):
                log.info("[SL-05] G7 flush: dropped %s queued signal — 1h entry filter no longer passes", sym)
                continue
            if self._exit_signal_1h(sym):
                log.info("[SL-05] G7 flush: dropped %s queued signal — 1h exit signal active", sym)
                continue
            if self.cfg.g1_enabled and not self._g1_ok():
                log.info("[SL-05] G7 flush: dropped %s queued signal — G1 no longer passes", sym)
                continue
            st = self._s15.get(sym)
            if st is not None and self.cfg.g9_enabled and not self._g9_ok_15m(st):
                log.debug("[SL-05] G7 flush: dropped %s queued signal — G9 no longer passes", sym)
                continue
            if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
                log.debug("[SL-05] G7 flush halted — daily kill blocks new entries")
                break
            _blocked, _reason = self._sl_entry_blocked(sym)
            if _blocked:
                log.debug("[SL-05] G7 flush: dropped %s queued signal — %s BLOCK", sym, _reason)
                continue
            if not self._rc1_ok(sym, sig["bar"].ts_event):
                log.debug("[SL-05] G7 flush: dropped %s queued signal — RC1 BLOCK", sym)
                continue
            if self._effective_open_count() >= self.cfg.max_open_trades:
                break
            self._open_position(sym, sig["bar"])

    def _rc1_ok(self, canon: str, ts_ns: int) -> bool:
        if not self.cfg.rc1_enabled:
            return True
        first = self._first_bar_ns.get(canon)
        if first is None:
            return False
        cutoff_ns = ts_ns - int(self.cfg.min_history_months * 30.44 * 86400 * 1e9)
        return first <= cutoff_ns

    # ── DB preload helpers ────────────────────────────────────────────────────

    def _load_first_bar_times(self) -> None:
        try:
            con = sqlite3.connect(self.cfg.db_path)
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='15m' GROUP BY symbol"
            ).fetchall()
            con.close()
            for db_sym, first_ns in rows:
                canon = _FR.get(db_sym, db_sym)
                self._first_bar_ns[canon] = first_ns
            log.info("[SL-05] RC1 first_bar loaded for %d symbols", len(self._first_bar_ns))
        except Exception as e:
            log.warning("[SL-05] _load_first_bar_times failed: %s", e)

    def _preload_from_db(self) -> None:
        """
        Pre-populate 15m and 1h indicator state from DB.
        Process in time order so all indicators converge before live bars arrive.
        """
        self._preloading = True
        cutoff = self.cfg.preload_end_ts_ns
        n_15m  = self.cfg.startup_bars_15m + 100   # buffer
        n_1h   = 250                                # 200 + buffer

        log.info("[SL-05] preloading: %d 15m + %d 1h bars per symbol (cutoff ns=%d)", n_15m, n_1h, cutoff)

        try:
            con = sqlite3.connect(self.cfg.db_path)

            # Also preload BTC 1h for G1
            btc_rows = con.execute(
                "SELECT ts_ns, close FROM candles "
                "WHERE symbol='BTC' AND venue='BINANCE' AND timeframe='1h' "
                "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                (cutoff, self.cfg.btc_sma_bars + 100),
            ).fetchall()
            for _, cl in reversed(btc_rows):
                self._btc_1h.append(float(cl))

            total_15m = 0; total_1h = 0
            for canon in list(self._s15.keys()):
                db_sym = _FM.get(canon, canon)

                # Preload 1h bars first (larger lookback window)
                rows_1h = con.execute(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1h' "
                    "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                    (db_sym, cutoff, n_1h),
                ).fetchall()
                for ts_ns, op, hi, lo, cl, vl in reversed(rows_1h):
                    self._apply_1h_bar(canon, hi, lo, cl)
                if rows_1h:
                    total_1h += 1

                # Preload 15m bars
                rows_15m = con.execute(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='15m' "
                    "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                    (db_sym, cutoff, n_15m),
                ).fetchall()
                for ts_ns, op, hi, lo, cl, vl in reversed(rows_15m):
                    self._apply_15m_bar(canon, op, hi, lo, cl, vl)
                    # Item 13 (F-A17): seed VSCORE + basket buffers from preload.
                    # SL-05 doesn't currently consume DEV/WIDTH but the basket
                    # accumulators (Item 12) and VSCORE close buffer benefit.
                    self._sl_observe_close(canon, float(cl))
                if rows_15m:
                    total_15m += 1

            con.close()
            log.info("[SL-05] preload done: %d/%d 15m, %d/%d 1h symbols warmed",
                     total_15m, len(self._s15), total_1h, len(self._s1h))
        except Exception as e:
            log.warning("[SL-05] _preload_from_db failed: %s", e)
        finally:
            self._preloading = False

    def _apply_1h_bar(self, canon: str, high: float, low: float, close: float) -> None:
        """Apply one 1h bar directly (used for preload)."""
        st = self._s1h[canon]
        st.highs.append(high); st.lows.append(low); st.closes.append(close)
        st.bar_count += 1

        # ATR + SSL
        if st.s_pc is not None:
            tr = max(high - low, abs(high - st.s_pc), abs(low - st.s_pc))
            if st.s_n < 14:
                st.s_n += 1
                st.s_atr += tr / 14.0
            else:
                st.s_atr = st.s_atr * (1 - _W14) + tr * _W14

            if st.s_n == 14 and len(st.highs) >= 10:
                sma_hi = sum(list(st.highs)[-10:]) / 10
                sma_lo = sum(list(st.lows)[-10:]) / 10
                sma_high = sma_hi + st.s_atr
                sma_low  = sma_lo - st.s_atr
                if close > sma_high:
                    st.s_hlv = 1
                elif close < sma_low:
                    st.s_hlv = -1
                st.prev_up = st.ssl_up; st.prev_dn = st.ssl_dn
                st.ssl_up = sma_high if st.s_hlv > 0 else sma_low
                st.ssl_dn = sma_low  if st.s_hlv > 0 else sma_high
        st.s_pc = close; st.s_ph = high; st.s_pl = low

        # Ichimoku tenkan/kijun history
        h = list(st.highs); l = list(st.lows)
        if len(h) >= 20:
            tenkan = (max(h[-20:]) + min(l[-20:])) / 2
            st.tenkan_h.append(tenkan)
        if len(h) >= 60:
            kijun = (max(h[-60:]) + min(l[-60:])) / 2
            st.kijun_h.append(kijun)

        st.prev_tenkan = st.tenkan_h[-1] if st.tenkan_h else None
        st.prev_kijun  = st.kijun_h[-1]  if st.kijun_h  else None
        st.prev_close_1h = close

    def _apply_15m_bar(self, canon: str, open_: float, high: float, low: float, close: float, vol: float) -> None:
        """Apply one 15m bar directly (used for preload — no signals)."""
        st  = self._s15[canon]
        # FIX-SL05-A: match FT line 214: (close+open)/2, not (high+low)/2
        hl2 = (close + open_) / 2.0

        st.bar_count += 1
        st.vol_not.append(close * vol)
        st.opens12.append(open_)
        st.c7.append(close); st.c20.append(close); st.c200.append(close)
        st.c6.append(close); st.hl2_buf.append(hl2)
        st.st_h.append(high); st.st_l.append(low)

        self._update_adx(st, high, low, close)

        if st.ema12 is None:
            st.ema12 = close; st.ema26 = close; st.macd_sig = 0.0
        else:
            st.prev_macd = st.ema12 - st.ema26
            st.prev_msig = st.macd_sig
            st.ema12 = _A12 * close + (1 - _A12) * st.ema12
            st.ema26 = _A26 * close + (1 - _A26) * st.ema26
            ml = st.ema12 - st.ema26
            st.macd_sig = _A9 * ml + (1 - _A9) * st.macd_sig

        if len(st.hl2_buf) >= 34:
            buf = list(st.hl2_buf)
            st.prev_ao = sum(buf[-5:]) / 5 - sum(buf) / 34

        if st.t1 is None:
            st.t1 = st.t2 = st.t3 = close
        else:
            st.prev_tema = 3 * st.t1 - 3 * st.t2 + st.t3
            st.t1 = _A9 * close + (1 - _A9) * st.t1
            st.t2 = _A9 * st.t1  + (1 - _A9) * st.t2
            st.t3 = _A9 * st.t2  + (1 - _A9) * st.t3

        if st.e5h is None:
            st.e5h = high; st.e5l = low
        else:
            st.e5h = _A5 * high + (1 - _A5) * st.e5h
            st.e5l = _A5 * low  + (1 - _A5) * st.e5l

        if len(st.st_h) == 5:
            hh = max(st.st_h); ll = min(st.st_l)
            fk = 50.0 if hh == ll else (close - ll) / (hh - ll) * 100
            st.prev_fk = st.fk_buf[-1] if st.fk_buf else None
            st.prev_fd = sum(st.fk_buf) / len(st.fk_buf) if len(st.fk_buf) == 3 else None
            st.fk_buf.append(fk)

        if st.rsi_prev_hl2 is not None:
            chg = hl2 - st.rsi_prev_hl2
            g = max(chg, 0.0); l = max(-chg, 0.0)
            st.rsi_n += 1
            if st.rsi_n <= 10:
                st.rsi_g_sum += g; st.rsi_l_sum += l
                if st.rsi_n == 10:
                    st.rsi_g = st.rsi_g_sum / 10; st.rsi_l = st.rsi_l_sum / 10
            elif st.rsi_g is not None:
                st.rsi_g = (st.rsi_g * 9 + g) / 10; st.rsi_l = (st.rsi_l * 9 + l) / 10
            if st.rsi_g is not None:
                rs = st.rsi_g / st.rsi_l if st.rsi_l and st.rsi_l > 0 else 100.0
                st.prev_rsi = st.rsi_val
                st.rsi_val = 100 - 100 / (1 + rs)
        st.rsi_prev_hl2 = hl2

        st.prev_e5c = st.e5c; st.prev_e10c = st.e10c
        if st.e5c is None:
            st.e5c = close; st.e10c = close
        else:
            st.e5c  = _A5  * close + (1 - _A5)  * st.e5c
            st.e10c = _A10 * close + (1 - _A10) * st.e10c

        prev_sma3 = sum(list(st.c6)[-3:]) / 3 if len(st.c6) >= 3 else None
        prev_sma6 = sum(st.c6) / 6 if len(st.c6) == 6 else None
        st.prev_sma3 = prev_sma3; st.prev_sma6 = prev_sma6

        is_green = close > open_
        st.green = (st.green + 1) if is_green else 0

        if len(st.c7) == 7:
            roc6 = (list(st.c7)[-1] / list(st.c7)[0] - 1) * 100
            st.roc6_ma.append(roc6)

        st.prev_close = close; st.prev_open = open_
