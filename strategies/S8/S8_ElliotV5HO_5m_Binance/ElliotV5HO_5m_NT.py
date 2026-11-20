"""
ElliotV5HO_NT.py — NautilusTrader port of SL-04 ElliotV5HO.

S8 role (operator decision 2026-06-14): this is the FAITHFUL 5-minute
ElliotV5HO port — the plain/aggressive 5m variant, kept as distinct alpha.
The intended 30m "Neel" variant is a SEPARATE strategy, fully implemented as
S5 (ElliotV5HO_30m_NT) — do NOT rebuild S8 as 30m (that would duplicate S5).
The original freqtrade `ElliotV5HO` is a single 5m strategy (one md5-identical
source file), merely benchmarked at 5m/15m/30m/1h; the
`ElliotV5HO-spot-30m_Neel.py` file the old banner cited never existed on disk.

Faithfulness to the freqtrade source (freqtrade_sources/SL-04_ElliotV5HO/
ElliotV5HO.py): EWO dip-buy + EMA(39) sell signal + hard stop (-18.9%) +
trailing (positive 0.005 / offset 0.03) + ROI table {0:0.215, 40:0.132,
87:0.086, 201:0.03}. custom_stoploss is `use_custom_stoploss=False` in the
source → disabled here by default (custom_stoploss_enabled=False) to match.
The 30m-only features (dynamic offset, 1h/BTC trend filters, time exit,
health filters) belong to S5 and are intentionally ABSENT here.

Source:  Strategy League / 2025.43f.ElliotV5HO_DONE/ElliotV5HO.py
Alpha:   EWO dip-buy with EMA offset + trailing profit stop
TF:      5m (informative_tf='1h' declared in FT source but NOT used in entry/exit logic — pure 5m)
Venue:   BINANCE USDT-M Futures

Signal logic:
  EWO = (EMA(50) - EMA(200)) / close * 100
  Entry 1: close < EMA(17) * 0.978  AND  EWO > 3.34   AND  RSI(14) < 60
  Entry 2: close < EMA(17) * 0.978  AND  EWO < -17.457
  Exit:    close > EMA(39) * 1.011  (sell signal)
  ROI:     {0min:21.5%, 40min:13.2%, 87min:8.6%, 201min:3.0%}  (FT minimal_roi)
           ignore_roi_if_buy_signal=True → skip ROI exit while a buy signal is live
  Stop:    -18.9% hard (stoploss = -0.189 in FT source)
  Trailing: FT uses trailing_stop=True (positive=0.005, offset=0.03, only_offset_is_reached=True)
            In NT port: hard stoploss at -18.9%; trailing from +3% profit (0.5% trail)

Params (default from buy_params / sell_params):
  base_nb_candles_buy  = 17   (EMA for entry)
  base_nb_candles_sell = 39   (EMA for exit)
  low_offset           = 0.978
  high_offset          = 1.011
  ewo_high             = 3.34
  ewo_low              = -17.457
  rsi_buy              = 60
  fast_ewo             = 50
  slow_ewo             = 200
  stoploss             = -0.189
  startup_candle_count = 79

Development log: Development/research/strategy_league/logs/SL-04_ElliotV5HO.md
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import sqlite3
import time as _time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path as _Path
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import BarAggregation, OrderSide, PositionSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy
from strategies.shared.boot_checks import assert_bnb_burn_disabled
from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.hard_floor_stop import SAFETY_ORDER_TAG  # I-1 safety-order tag
from strategies.shared.futures_risk import (
    get_futures_risk_client,
    get_strategy_equity,
    prove_fenced_symbol_config,
)
from strategies.shared.nui_pg_wiring import init_nui_and_pg, register_force_exit_callback
from strategies.shared.position_recovery import load_open_positions_from_pg
from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg
from strategies.shared.order_sizing import fixed_capital_quantity_to_step
from strategies.shared.strategy_capital import (
    FixedCapitalAuthorizationDenied,
    authorize_fixed_capital_route,
    configured_capital_reservation_mode,
    configured_fixed_capital_owner_instance_id,
    prepare_fixed_capital_entry,
    read_fixed_capital_authority,
    record_shadow_entry_intent,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_leverage import (
    S8LeverageController,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_tracker import (
    RegimeSnapshot,
    S8RegimeTracker,
)

# B-007 (S8, 8th fleet deletion): S8 no longer inherits the 4 shared mixins.
# All four CARRIED BEHAVIOR in S8 (like S5/S3, unlike S6/S1V1C/S11 where SLGate +
# DailyKill were dormant) — S8 actively calls the SLGate entry-block / BTC-bar
# observe / observe-close / size_mult and the daily-PnL-kill baseline/check/block.
# They are now held by COMPOSITION via the faithful 1:1 services below. The
# strategy keeps thin shims under the exact mixin method/attr names
# (``_init_order_lifecycle`` / ``_init_metadata_mixin`` / the metadata surface /
# ``_sl_*`` / ``_daily_pnl_kill_*``) so S8's own call sites AND the fleet-wide
# shared module fill_handlers.py keep working unchanged. Behavior is byte-identical
# to the pre-migration 4-mixin class (proven by the LD-22 parity gate against
# ``_elliotv5ho_5m_v1_frozen.py``). The four mixin modules remain in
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
# BaseEntryMetadata: S8 never overrode PositionMetadataMixin._metadata_class(),
# so its metadata class WAS the mixin default BaseEntryMetadata (S8 only ever
# registers _EntryMeta into the pending-entry dict and never round-trips it
# through attach_metadata / on_save / on_load). Pass it explicitly to the
# PositionMetadataService so the composed surface is byte-identical to what the
# mixin gave S8. BP-004: BaseEntryMetadata now lives in the live non-deprecated
# strategies.shared.entry_metadata module (the v1 mixin was retired to
# /retired). Same fields/behaviour; metadata round-trips by value, not identity.
from strategies.shared.entry_metadata import BaseEntryMetadata

log = logging.getLogger(__name__)

_HEALTH_FILE = _Path("/tmp/elliotv5ho_5m_health")
_REGIME_NULLABLE_METADATA_KEYS = frozenset(
    {
        "regime_source_open_ts",
        "regime_last_confirmed_at",
        "regime_last_error",
    }
)
_REGIME_SENSITIVE_LOG_VALUE = re.compile(
    r"(?i)\b(api[_-]?key|signature|secret|token|password)\b(\s*[:=]\s*)([^,\s;&]+)"
)


def _heartbeat() -> None:
    try:
        _HEALTH_FILE.write_text(str(_time.time()))
    except OSError:
        pass


@dataclass
class _EntryMeta:
    canon: str
    entry_price: float


_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


def _wilder_rsi(prev_g: float, prev_l: float,
                gain: float, loss: float, k: int = 14) -> tuple[float, float, float]:
    alpha = 1.0 / k
    g  = (1 - alpha) * prev_g + alpha * gain
    l_ = (1 - alpha) * prev_l + alpha * loss
    rs = g / l_ if l_ > 1e-10 else 1e9
    return g, l_, 100.0 - 100.0 / (1.0 + rs)


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV5HOConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    startup_bars: int = 79
    base_nb_candles_buy: int = 17
    base_nb_candles_sell: int = 39
    low_offset: float = 0.978
    high_offset: float = 1.011
    ewo_high: float = 3.34
    ewo_low: float = -17.457
    rsi_buy: int = 60
    stoploss: float = 0.189   # 18.9% hard stop

    # Trailing: activate once profit >= trail_offset, trail at trail_positive
    trailing_positive: float = 0.005
    trailing_offset: float = 0.03

    # ── Faithful freqtrade minimal_roi {minutes: min_profit} ──────────────
    # Exit at market once profit >= the threshold for the elapsed holding
    # time. Scalar fields (not a dict) to avoid the msgspec.Struct dict
    # descriptor pitfall noted on g2_thresholds below.
    roi_0:   float = 0.215   # 0–39 min
    roi_40:  float = 0.132   # 40–86 min
    roi_87:  float = 0.086   # 87–200 min
    roi_201: float = 0.03    # 201+ min
    ignore_roi_if_buy_signal: bool = True  # FT: ignore_roi_if_buy_signal=True
    # Original FT source sets use_custom_stoploss=False → OFF by default to
    # stay faithful. Enable to apply the FT custom_stoploss (-0.5% once a
    # loser has been open > custom_stoploss_after_mins with profit < 0.1%).
    custom_stoploss_enabled: bool = False
    custom_stoploss_after_mins: int = 140
    custom_stoploss_value: float = 0.005

    g1_enabled: bool = False
    btc_sma_bars: int = 4800
    g9_enabled: bool = False
    min_daily_notional_usdt: float = 5_000_000.0  # $5M/day → ~185 symbols (calibrated 2026-05-18)
    volume_lookback_days: int = 30
    g7_volume_sort: bool = False
    rc1_enabled: bool = False
    min_history_months: int = 0

    g2_enabled: bool = False
    g2_thresholds: dict = {}  # NOTE: msgspec.Struct — field() stores descriptor, not dict
    g9_liq_enabled: bool = False
    reg_v11_enabled: bool = False
    regime_leverage_enabled: bool = False
    regime_leverage_stale_grace_s: int = 900
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    # G-VWAP gates (3 layers — see strategies/GATE_REGISTRY.md). Unwired in S8 today.
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled:   bool = False
    gvwap_width_enabled: bool = False
    nui_db_path: str = ""
    nui_strategy_id: str = "s8_elliotv5ho_5m_binance_nt"
    nui_mode: str = "live"

    # ── Production runtime ────────────────────────────────────────────────
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S8-ELLIOT-"
    pg_dsn: str = ""
    pg_marketdata_dsn: str = ""
    nui_display_name: str = "S8 ElliotV5HO-5m"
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
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    ema_buy: Optional[float] = None
    ema_sell: Optional[float] = None
    ema50: Optional[float] = None
    ema200: Optional[float] = None

    rsi_g: Optional[float] = None
    rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0
    rsi_g_sum: float = 0.0
    rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))

    bar_count: int = 0
    entry_price: Optional[float] = None
    peak_price: Optional[float] = None    # for trailing stop tracking
    first_bar_ts_ns: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV5HO_NT(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    Strategy,
):
    """SL-04 ElliotV5HO — 5m EWO dip-buy (slot S8).

    B-007 (S8, 8th fleet deletion): this class no longer inherits
    OrderLifecycleMixin / PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin.
    Order-event logging is held by ``self._order_log`` (OrderLogService),
    position metadata by ``self._pos_meta`` (PositionMetadataService), the SL
    gate stack by ``self._sl_gate`` (SLGateService), and the daily-PnL kill by
    ``self._daily_kill`` (DailyPnLKillService). The strategy keeps thin
    delegating shims under the exact mixin method/attr names so (a) S8's own call
    sites and (b) the fleet-wide shared module fill_handlers.py keep working
    unchanged after the mixin inheritance is removed. Behavior is byte-identical
    to the pre-migration 4-mixin class (proven by the LD-22 parity gate against
    ``_elliotv5ho_5m_v1_frozen.py``).

    NOTE (Phase E.5, NOT this migration): the class name ``ElliotV5HO_NT`` is
    shared with S5's pre-rename history (the ``ElliotV5HO_NT-000`` commingled
    strategy-id concern). That is a SEPARATE Phase E.5 item and is intentionally
    LEFT UNCHANGED here — the class name + ``nui_strategy_id`` are preserved
    exactly so this is a pure structural rebase with zero identity change.
    """

    # B-007 (S8) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), NT-V3 tests/test_mixin_mro_canonical.py,
    # and NS strategies/shared/tests/test_mixin_mro.py: a composed-service
    # strategy is asserted to hold these services and to NOT inherit the
    # deprecated 4-mixin chain, in place of matching the canonical 4-mixin MRO
    # tail. LIKE S5/S3, S8 actively used SLGate + DailyKill, so all FOUR services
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
    # above (strategies/shared/services/forwarders.py). S8 keeps below ONLY
    # the surfaces the forwarders do NOT provide: _sl_observe_close (an
    # S3/S8-specific SL-gate shim), the thin on_order_denied (customized
    # across the fleet → kept local), and its own on_order_filled/_rejected/
    # _canceled/_expired fill-dispatch handlers (further below).

    def _sl_observe_close(self, canon: str, close: float) -> None:
        self._sl_gate._sl_observe_close(canon, close)

    def on_order_denied(self, event) -> None:
        # Pre-migration S8 did NOT override on_order_denied, so the mixin's
        # WARNING denial line fired then chained super()->Strategy. Preserve
        # that exact behavior. The forwarder omits denied (S4/S6 customize it).
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)

    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    def __init__(self, config: ElliotV5HOConfig) -> None:
        super().__init__(config)
        self.cfg = config

        # B-007: the four composed services. PositionMetadataService +
        # SLGateService + DailyPnLKillService are constructed here (__init__),
        # where _init_metadata_mixin / _sl_gates_init's owner used to be
        # initialised. OrderLogService is constructed in on_start (after self.id
        # is valid), but seeded here too (fleet LOW-1 fix) so an order event
        # before on_start degrades gracefully instead of AttributeError.
        # S8 never overrode _metadata_class(), so it got the mixin's default
        # BaseEntryMetadata — pass it explicitly. The service constructor seeds
        # the _pending_entry_ctx / _pending_exit_ctx dicts that S8 used to seed
        # directly here (now exposed read-through via the shim properties above),
        # so fill_handlers sees them immediately.
        self._pos_meta = PositionMetadataService(self, BaseEntryMetadata)
        self._sl_gate = SLGateService(strategy=self, cfg=config)
        # LD-RD-2 INTENTIONAL FIX (operator-recorded, "fix + record" — see the S8
        # HIGH-1 note in the migration report): v1 (the 4-mixin frozen) never
        # assigned self.daily_kill_threshold from config, so it hard-used the
        # DailyPnLKillMixin class default 0.08 and config.daily_kill_threshold was
        # DEAD. v2 RESPECTS config.daily_kill_threshold (corrects the latent bug).
        # No live behavior change at the deployed YAML value 0.08 (== the old
        # default); the divergence at any other threshold is asserted intentionally
        # in NT-V3 tests/migration/test_s8_elliot_5m_parity.py::
        # test_s8_daily_kill_threshold_ld_rd2_intentional_divergence.
        self._daily_kill = DailyPnLKillService(threshold=config.daily_kill_threshold)
        self._order_log = OrderLogService(strategy_id="")

        self._st: dict[str, _S5m] = {}
        self._positions: dict[str, float] = {}
        self._peak: dict[str, float] = {}   # peak price since entry (for trailing)
        self._entry_ts: dict[str, int] = {}  # entry bar ts_event (ns) for ROI clock

        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}
        # Per-symbol monotonic entry counter → unique hedging PositionId per entry
        # so opens land under the strategy namespace (S8-ELLIOT-…), matching
        # live_trades.nt_position_id and what force_exit targets.
        self._entry_sequence: dict[str, int] = {}
        self._latest_mark: dict = {}

        # Independent BTC-6h regime leverage is opt-in.  Keep disabled mode as
        # plain state initialization: no DB access, client lookup, or executor.
        self._regime_tracker: S8RegimeTracker | None = None
        self._regime_controller: S8LeverageController | None = None
        self._regime_snapshot: RegimeSnapshot | None = None
        self._regime_setup_error: str | None = None
        self._regime_owned_symbols: tuple[str, ...] = ()

        self._a_buy  = 2.0 / (config.base_nb_candles_buy + 1)
        self._a_sell = 2.0 / (config.base_nb_candles_sell + 1)
        self._a50    = 2.0 / 51
        self._a200   = 2.0 / 201

        log.info(
            "[SL-04] init: %d symbols, startup=%d bars, stop=%.1f%%, "
            "buy_n=%d sell_n=%d ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d",
            len(config.universe), config.startup_bars, config.stoploss * 100,
            config.base_nb_candles_buy, config.base_nb_candles_sell,
            config.ewo_high, config.ewo_low, config.rsi_buy,
        )

    def on_start(self) -> None:
        super().on_start()
        _heartbeat()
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
        self._seed_positions_from_pg()
        register_force_exit_callback(self)

        # ── Resolve dynamic universe ──────────────────────────────────────────
        if self.cfg.universe:
            syms = [s for s in self.cfg.universe if s not in _BL]
        else:
            from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1, read_pg_dsn
            _raw = discover_symbols_from_pg()
            if not _raw:
                raise RuntimeError("[S8] Universe discovery returned 0 symbols — aborting on_start")
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(read_pg_dsn(), sorted(_raw), self.cfg.min_history_months))
            syms = sorted(s for s in _raw if s not in _BL)
            log.info("[S8] Dynamic universe: %d symbols after blacklist", len(syms))

        self._signal_queue: dict[int, list[dict]] = {}

        for canon in syms:
            raw = _FM.get(canon, canon)
            self._st[canon] = _S5m()
            bt = BarType.from_str(
                f"{raw}USDT-PERP.{self.cfg.venue}-5-MINUTE-LAST-EXTERNAL"
            )
            self.subscribe_bars(bt)
            iid = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
            try:
                self.subscribe_mark_prices(iid)
            except Exception as exc:
                log.warning("[SL-04] mark_price subscribe failed for %s: %s", canon, exc)

        if self.cfg.g1_enabled or self.cfg.reg_v11_enabled:
            self.subscribe_bars(BarType.from_str(
                f"BTCUSDT-PERP.{self.cfg.venue}-1-HOUR-LAST-EXTERNAL"
            ))

        self._load_first_bar_ts()
        if self.cfg.preload_end_ts_ns or self.cfg.pg_marketdata_dsn or self._marketdata_dsn():
            self._preload_from_db()
        self._sl_gates_init()
        try:
            self._setup_regime_leverage()
        except Exception as exc:
            self._set_regime_fail_safe(
                f"regime leverage startup failed ({type(exc).__name__})"
            )
            self._publish_regime_metadata()
            log.error(
                "[S8-REGIME] startup boundary failed (%s)",
                type(exc).__name__,
            )
        log.info("[SL-04] on_start: %d symbols subscribed", len(syms))

    def on_stop(self) -> None:
        log.info("[SL-04] on_stop")
        controller = getattr(self, "_regime_controller", None)
        if controller is not None:
            try:
                controller.close()
            except Exception as exc:
                log.error(
                    "[S8-REGIME] controller close failed (%s)",
                    type(exc).__name__,
                )
        if hasattr(self, "_signal_queue"):
            self._signal_queue.clear()

    def on_bar(self, bar: Bar) -> None:
        _heartbeat()
        # F-A14 (Item 1): anchor funding-rate lookups to this bar's timestamp.
        self._sl_current_bar_ts_ns = bar.ts_event
        # N-12: capture equity once per bar so reset + blocks_entry see the
        # same snapshot even if a fill arrives between the two mixin calls.
        self._equity_snap = get_strategy_equity(self)
        # Daily kill — reset baseline at 00:00 UTC (must run every bar).
        self._daily_pnl_kill_check_reset(current_equity=self._equity_snap)
        if self.cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)
        symbol_str = bar.bar_type.instrument_id.symbol.value
        sym = symbol_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        base  = sym[:-4]
        canon = _FR.get(base, base)

        spec = bar.bar_type.spec
        # NT BarAggregation.HOUR has int value 13 — string check was broken
        if canon == "BTC" and spec.aggregation == BarAggregation.HOUR:
            self._btc_sma_buf.append(float(bar.close))
            self._sl_on_btc_bar(float(bar.high), float(bar.low))
            self._recompute_btc_sma()
            return

        if canon not in self._st:
            return
        self._process_5m(canon, bar)

    def _process_5m(self, canon: str, bar: Bar) -> None:
        st     = self._st[canon]
        close  = float(bar.close)
        high   = float(bar.high)
        low    = float(bar.low)
        volume = float(bar.volume)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        self._update_indicators(st, close, high, low, volume)
        # F2 — feed close into mixin-owned VSCORE buffer
        self._sl_observe_close(canon, close)
        st.bar_count += 1

        if self._preloading:
            return
        if st.bar_count < self.cfg.startup_bars:
            return

        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(
            self.cache.positions_open(strategy_id=self.id, instrument_id=inst_id)
        )

        # ── Trailing stop update ──────────────────────────────────────────────
        if canon in self._positions:
            if close > self._peak.get(canon, close):
                self._peak[canon] = close
            entry = self._positions[canon]
            peak  = self._peak.get(canon, close)
            profit = (close - entry) / entry

            # Hard stop
            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-04] %s HARD-STOP close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, reason="hard_stop")
                return

            # Trailing stop: once peak profit >= trail_offset, trail at trail_positive
            if profit >= self.cfg.trailing_offset:
                trail_level = peak * (1.0 - self.cfg.trailing_positive)
                if close < trail_level:
                    log.info("[SL-04] %s TRAIL-STOP close=%.4f trail=%.4f peak=%.4f",
                             canon, close, trail_level, peak)
                    self._close_position(canon, bar, reason="trail_stop")
                    return

            # Custom stoploss (FT custom_stoploss — use_custom_stoploss=False → OFF by default)
            entry_ts = self._entry_ts.get(canon)
            if (self.cfg.custom_stoploss_enabled and entry_ts is not None
                    and profit < 0.001):
                held_min = (bar.ts_event - entry_ts) / 6.0e10
                if (held_min > self.cfg.custom_stoploss_after_mins
                        and close <= entry * (1.0 - self.cfg.custom_stoploss_value)):
                    log.info("[SL-04] %s CUSTOM-SL close=%.4f entry=%.4f held=%.0fm",
                             canon, close, entry, held_min)
                    self._close_position(canon, bar, reason="custom_stop")
                    return

            # ROI table exit (faithful FT minimal_roi); skip while a buy signal is live
            if entry_ts is not None:
                held_min = (bar.ts_event - entry_ts) / 6.0e10
                roi_thr = self._roi_threshold(held_min)
                if profit >= roi_thr and not (
                        self.cfg.ignore_roi_if_buy_signal
                        and self._buy_signal_active(st, close)):
                    log.info("[SL-04] %s ROI-EXIT close=%.4f profit=%.3f thr=%.3f held=%.0fm",
                             canon, close, profit, roi_thr, held_min)
                    self._close_position(canon, bar, reason="roi")
                    return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close
            self._peak[canon] = close
            # FIX (audit S8R-1/S8R-2): seed the ROI clock from the venue
            # position's real open time (ts_opened), and OVERWRITE rather than
            # setdefault so a stale _entry_ts left by a prior rejected entry can
            # never apply. Falls back to the current bar only if ts_opened is
            # unavailable.
            self._entry_ts[canon] = self._adopted_entry_ts(inst_id, bar.ts_event)

        # ── Exit signal ───────────────────────────────────────────────────────
        if canon in self._positions and st.ema_sell is not None:
            if close > st.ema_sell * self.cfg.high_offset:
                log.info("[SL-04] %s EXIT signal close=%.4f ema_sell=%.4f",
                         canon, close, st.ema_sell)
                self._close_position(canon, bar, reason="signal")
                return

        # ── Gate checks ───────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            if canon in self._positions:
                log.info("[SL-04] G1 force-exit %s — BTC bear regime", canon)
                self._close_position(canon, bar, "g1_bear_force_exit")
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Daily kill check ──────────────────────────────────────────────────
        # N-12: reuse the snapshot captured at on_bar top.
        if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
            log.debug("[SL-04] %s daily kill BLOCK", canon)
            return

        # ── Extended gates (S13/S14/G2/G9-LIQ/GAMMA via mixin) ──────────────
        _blocked, _reason = self._sl_entry_blocked(canon)
        if _blocked:
            log.debug("[SL-04] %s %s BLOCK", canon, _reason)
            return

        # ── Entry ─────────────────────────────────────────────────────────────
        if self._entries_paused():
            log.debug("[SL-04] %s entry skip — entries paused by operator", canon)
            return

        if (canon not in self._positions and not nt_has_pos
                and st.ema_buy is not None and st.ema50 is not None
                and st.ema200 is not None and st.rsi_val is not None):

            ewo  = (st.ema50 - st.ema200) / close * 100.0
            sig1 = (close < st.ema_buy * self.cfg.low_offset
                    and ewo > self.cfg.ewo_high
                    and st.rsi_val < self.cfg.rsi_buy)
            sig2 = (close < st.ema_buy * self.cfg.low_offset
                    and ewo < self.cfg.ewo_low)

            if (sig1 or sig2):
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    return
                open_count = self._count_open_positions()
                if open_count < self.cfg.max_open_trades:
                    log.info(
                        "[SL-04] %s ENTRY close=%.4f ewo=%.3f rsi=%.1f "
                        "sig1=%s sig2=%s open=%d/%d",
                        canon, close, ewo, st.rsi_val,
                        sig1, sig2, open_count + 1, self.cfg.max_open_trades,
                    )
                    if self.cfg.g7_volume_sort:
                        ts_key = int(bar.ts_event)
                        if ts_key not in self._signal_queue:
                            self._signal_queue[ts_key] = []
                        self._signal_queue[ts_key].append({
                            "sym": canon, "bar": bar,
                            "volume": close * float(bar.volume),
                        })
                    else:
                        self._open_position(canon, bar)
                        self._peak[canon] = close

    def _update_indicators(self, st: _S5m, close: float, high: float,
                           low: float, volume: float) -> None:
        if st.ema_buy is None:
            st.ema_buy = st.ema_sell = st.ema50 = st.ema200 = close
        else:
            st.ema_buy  += self._a_buy  * (close - st.ema_buy)
            st.ema_sell += self._a_sell * (close - st.ema_sell)
            st.ema50    += self._a50    * (close - st.ema50)
            st.ema200   += self._a200   * (close - st.ema200)

        if st.rsi_prev is not None:
            chg  = close - st.rsi_prev
            gain = max(chg, 0.0)
            loss = max(-chg, 0.0)
            if st.rsi_n < 14:
                st.rsi_g_sum += gain
                st.rsi_l_sum += loss
                st.rsi_n += 1
                if st.rsi_n == 14:
                    st.rsi_g = st.rsi_g_sum / 14
                    st.rsi_l = st.rsi_l_sum / 14
                    rs = st.rsi_g / st.rsi_l if st.rsi_l > 1e-10 else 1e9
                    st.rsi_val = 100.0 - 100.0 / (1.0 + rs)
            else:
                st.rsi_g, st.rsi_l, st.rsi_val = _wilder_rsi(st.rsi_g, st.rsi_l, gain, loss)
        st.rsi_prev = close
        st.vol_not.append(close * volume)

    def _adopted_entry_ts(self, inst_id, fallback_ns: int) -> int:
        """FIX (audit S8R-1/S8R-2): resolve the real entry time for an
        adopted/reconciled position so the ROI clock reflects true holding
        time. Returns the venue position's ts_opened when available; otherwise
        the fallback (current bar). Used at the cache-sync / already-open
        adoption sites, where the prior code started the clock at the current
        bar (over-holding adopted winners) and a setdefault could retain a
        stale timestamp from an earlier rejected entry on the same symbol.
        """
        try:
            # FIX (audit R2 F1): scope to THIS strategy's positions (HEDGING OMS
            # can have multiple positions per instrument) and take the OLDEST
            # real open time — avoids seeding the clock from another position's
            # ts_opened and biases toward ROI-eligibility (never over-holds).
            positions = self.cache.positions_open(
                strategy_id=self.id, instrument_id=inst_id,
            )
            opened = [
                int(getattr(p, "ts_opened", 0) or 0) for p in positions
            ]
            opened = [t for t in opened if t > 0]
            if opened:
                return min(opened)
        except Exception:
            pass
        return fallback_ns

    def _roi_threshold(self, held_min: float) -> float:
        """FT minimal_roi step function: min profit to ROI-exit at held_min."""
        if held_min >= 201:
            return self.cfg.roi_201
        if held_min >= 87:
            return self.cfg.roi_87
        if held_min >= 40:
            return self.cfg.roi_40
        return self.cfg.roi_0

    def _buy_signal_active(self, st: _S5m, close: float) -> bool:
        """Mirror of the entry-block buy signal (sig1 | sig2), for
        ignore_roi_if_buy_signal. Keep in sync with the entry block below."""
        if (st.ema_buy is None or st.ema50 is None
                or st.ema200 is None or st.rsi_val is None):
            return False
        ewo   = (st.ema50 - st.ema200) / close * 100.0
        below = close < st.ema_buy * self.cfg.low_offset
        sig1  = below and ewo > self.cfg.ewo_high and st.rsi_val < self.cfg.rsi_buy
        sig2  = below and ewo < self.cfg.ewo_low
        return bool(sig1 or sig2)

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
            fill_handlers.handle_exit_fill(self, event)

    def on_order_rejected(self, event) -> None:
        # B-007: mixin logged the WARNING denial line then chained super();
        # OrderLogService now emits the (byte-identical) line, super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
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
        pending_entries = len(getattr(self, "_pending_entry_ctx", {}))
        try:
            cache_and_pending = (
                len(self.cache.positions_open(strategy_id=self.id))
                + pending_entries
            )
            return max(cache_and_pending, len(self._positions))
        except Exception:
            return len(self._positions)

    def _seed_positions_from_pg(self) -> int:
        """Restore S8-owned open symbols when NT reconciles them as EXTERNAL."""
        pg = getattr(self, "_pg", None)
        conn = getattr(pg, "_conn", None)
        if conn is None:
            log.warning("[SL-04] PG capacity seed skipped: writer has no connection")
            return 0
        try:
            recovered = load_open_positions_from_pg(
                conn,
                self.cfg.nui_strategy_id,
            )
        except Exception as exc:
            log.warning("[SL-04] PG capacity seed failed: %s", exc)
            return 0

        seeded = 0
        for row in recovered:
            symbol = str(row.symbol or "").upper().strip().split(".", 1)[0]
            if symbol.endswith("-PERP"):
                symbol = symbol[:-5]
            if symbol.endswith("USDT"):
                symbol = symbol[:-4]
            canon = _FR.get(symbol, symbol)
            if not canon:
                continue
            if canon not in self._positions:
                seeded += 1
            self._positions[canon] = row.entry_price if row.entry_price > 0 else 0.0

        if seeded:
            log.warning(
                "[SL-04] seeded %d open S8 position(s) from PG for restart "
                "capacity enforcement",
                seeded,
            )
        return seeded

    def _regime_enabled(self) -> bool:
        return bool(getattr(self.cfg, "regime_leverage_enabled", False))

    @staticmethod
    def _regime_fail_safe(detail: str) -> RegimeSnapshot:
        return RegimeSnapshot(
            state="D",
            target_leverage=1,
            source_open_ts=None,
            calculated_at=datetime.now(timezone.utc),
            data_status="missing",
            detail=detail,
        )

    @staticmethod
    def _regime_venue_symbol_text(symbol: object) -> str:
        normalized = str(symbol).strip().upper()
        if "." in normalized:
            normalized = normalized.split(".", 1)[0]
        if normalized.endswith("-PERP"):
            normalized = normalized[:-5]
        if normalized.endswith("USDT"):
            normalized = normalized[:-4]
        canonical = _FR.get(normalized, normalized)
        return f"{_FM.get(canonical, canonical)}USDT"

    @classmethod
    def _regime_venue_symbol(cls, position: object) -> str:
        instrument_id = getattr(position, "instrument_id")
        symbol = getattr(getattr(instrument_id, "symbol"), "value")
        return cls._regime_venue_symbol_text(symbol)

    def _scan_owned_regime_symbols(self) -> tuple[str, ...]:
        """Return cache + canonical PG-open Binance symbols owned by S8."""

        previous = set(self._regime_owned_symbols)
        cache_symbols: set[str] = set()
        try:
            positions = self.cache.positions_open(strategy_id=self.id)
            cache_symbols = {self._regime_venue_symbol(pos) for pos in positions}
        except Exception as exc:
            log.warning(
                "[S8-REGIME] owned-position scan failed (%s)",
                type(exc).__name__,
            )

        pg_symbols: set[str] = set()
        pg_complete = False
        writer = getattr(self, "_pg", None)
        connection = getattr(writer, "_conn", None)
        if connection is not None and not getattr(connection, "closed", True):
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT DISTINCT symbol FROM live_trades "
                        "WHERE status = 'open' AND strategy_id = %s",
                        (self.cfg.nui_strategy_id,),
                    )
                    pg_symbols = {
                        self._regime_venue_symbol_text(row[0])
                        for row in cursor.fetchall()
                    }
                pg_complete = True
            except Exception as exc:
                log.warning(
                    "[S8-REGIME] PG-owned-position scan failed (%s)",
                    type(exc).__name__,
                )

        symbols = tuple(
            sorted(cache_symbols | pg_symbols | (set() if pg_complete else previous))
        )
        self._regime_owned_symbols = symbols
        return symbols

    @staticmethod
    def _regime_iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    def _fallback_regime_metadata(self) -> dict[str, object]:
        snapshot = self._regime_snapshot or self._regime_fail_safe(
            "regime leverage has not initialized"
        )
        return {
            "regime_state": snapshot.state,
            "regime_source_open_ts": self._regime_iso(snapshot.source_open_ts),
            "regime_calculated_at": self._regime_iso(snapshot.calculated_at),
            "regime_target_leverage": snapshot.target_leverage,
            "regime_data_status": snapshot.data_status,
            "regime_last_confirmed_at": None,
            "regime_unconfirmed_symbols": json.dumps(
                self._regime_owned_symbols,
                separators=(",", ":"),
            ),
            "regime_last_error": self._regime_setup_error or snapshot.detail,
        }

    @staticmethod
    def _regime_metadata_wire_value(key: str, value: object) -> object:
        if key in _REGIME_NULLABLE_METADATA_KEYS and value is None:
            return "null"
        return value

    @staticmethod
    def _regime_log_error(error: object) -> str:
        if error is None:
            return "null"
        text = _REGIME_SENSITIVE_LOG_VALUE.sub(r"\1\2[redacted]", str(error))
        return text[:512]

    def _regime_grace_precondition_error(self) -> str | None:
        grace = self.cfg.regime_leverage_stale_grace_s
        if isinstance(grace, bool) or not isinstance(grace, int) or not 60 <= grace <= 3600:
            return (
                "regime_leverage_stale_grace_s must be an integer between "
                "60 and 3600 seconds"
            )
        return None

    def _publish_regime_metadata(self) -> None:
        if not self._regime_enabled():
            return
        client = getattr(self, "_nui_client", None)
        if client is None:
            return
        controller = self._regime_controller
        snapshot = self._regime_snapshot
        if controller is not None and snapshot is not None:
            try:
                metadata = controller.metadata(snapshot, self._regime_owned_symbols)
            except Exception as exc:
                log.warning(
                    "[S8-REGIME] metadata projection failed (%s)",
                    type(exc).__name__,
                )
                metadata = self._fallback_regime_metadata()
        else:
            metadata = self._fallback_regime_metadata()
        for key, value in metadata.items():
            try:
                client.set_metadata(
                    key,
                    self._regime_metadata_wire_value(key, value),
                )
            except Exception as exc:
                log.warning(
                    "[S8-REGIME] metadata write failed key=%s (%s)",
                    key,
                    type(exc).__name__,
                )

    def _set_regime_fail_safe(self, detail: str) -> None:
        self._regime_setup_error = detail
        self._regime_snapshot = self._regime_fail_safe(detail)
        if self._regime_controller is not None:
            try:
                self._regime_controller.set_target(1)
            except Exception as exc:
                log.warning(
                    "[S8-REGIME] fail-safe target update failed (%s)",
                    type(exc).__name__,
                )
        self._log_regime_snapshot("fail_safe")

    def _log_regime_snapshot(self, context: str) -> None:
        snapshot = self._regime_snapshot
        if snapshot is None:
            return
        log.info(
            "[S8-REGIME] context=%s state=%s target=%sx data_status=%s "
            "source_open_ts=%s independent_s8=true",
            context,
            snapshot.state,
            snapshot.target_leverage,
            snapshot.data_status,
            self._regime_iso(snapshot.source_open_ts),
        )

    def _reconcile_regime_positions(self) -> None:
        symbols = self._scan_owned_regime_symbols()
        if self._regime_controller is None:
            return
        try:
            self._regime_controller.enqueue_open_symbols(symbols)
        except Exception as exc:
            log.warning(
                "[S8-REGIME] open-position reconciliation enqueue failed (%s)",
                type(exc).__name__,
            )

    def _setup_regime_leverage(self) -> None:
        """Best-effort startup/recovery wiring for independent S8 leverage."""

        if not self._regime_enabled():
            return
        grace_error = self._regime_grace_precondition_error()
        if grace_error is not None:
            self._set_regime_fail_safe(grace_error)
            self._reconcile_regime_positions()
            self._publish_regime_metadata()
            return
        if os.environ.get("FUTURES_DEFAULT_MARGIN_TYPE") != "ISOLATED":
            self._set_regime_fail_safe(
                "FUTURES_DEFAULT_MARGIN_TYPE must be exactly ISOLATED"
            )
            self._reconcile_regime_positions()
            self._publish_regime_metadata()
            return

        if self._regime_controller is None:
            try:
                client = get_futures_risk_client()
                self._regime_controller = S8LeverageController(client)
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"configured futures-risk client unavailable ({type(exc).__name__})"
                )
                self._reconcile_regime_positions()
                self._publish_regime_metadata()
                return

        if self._regime_tracker is None:
            try:
                dsn = self._marketdata_dsn()
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"BTC regime database DSN unavailable ({type(exc).__name__})"
                )
                self._reconcile_regime_positions()
                self._publish_regime_metadata()
                return
            if not dsn:
                self._set_regime_fail_safe("BTC regime database DSN unavailable")
                self._reconcile_regime_positions()
                self._publish_regime_metadata()
                return
            try:
                self._regime_tracker = S8RegimeTracker(
                    dsn,
                    stale_grace_s=self.cfg.regime_leverage_stale_grace_s,
                    logger=log,
                )
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"BTC regime tracker unavailable ({type(exc).__name__})"
                )
                self._reconcile_regime_positions()
                self._publish_regime_metadata()
                return

        try:
            self._regime_snapshot = self._regime_tracker.refresh()
            self._regime_setup_error = None
            self._regime_controller.set_target(self._regime_snapshot.target_leverage)
        except Exception as exc:
            self._set_regime_fail_safe(
                f"BTC regime startup refresh failed ({type(exc).__name__})"
            )
        self._log_regime_snapshot("startup")
        self._reconcile_regime_positions()
        self._publish_regime_metadata()

    def _regime_heartbeat(self) -> None:
        if not self._regime_enabled():
            return
        controller = self._regime_controller
        tracker = self._regime_tracker
        if controller is not None:
            try:
                harvested = controller.harvest_background()
                for record in harvested:
                    if record.confirmed:
                        log.info(
                            "[S8-REGIME] background symbol=%s target=%sx "
                            "confirmed=true account_symbol_scoped=true",
                            record.item.symbol,
                            record.item.leverage,
                        )
                    else:
                        log.warning(
                            "[S8-REGIME] background symbol=%s target=%sx "
                            "confirmed=false error=%s account_symbol_scoped=true",
                            record.item.symbol,
                            record.item.leverage,
                            self._regime_log_error(record.error),
                        )
            except Exception as exc:
                log.warning(
                    "[S8-REGIME] background harvest failed (%s)",
                    type(exc).__name__,
                )
        if controller is None or tracker is None:
            self._setup_regime_leverage()
            return

        if os.environ.get("FUTURES_DEFAULT_MARGIN_TYPE") != "ISOLATED":
            self._set_regime_fail_safe(
                "FUTURES_DEFAULT_MARGIN_TYPE must be exactly ISOLATED"
            )
        else:
            try:
                self._regime_snapshot = tracker.refresh()
                self._regime_setup_error = None
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"BTC regime heartbeat refresh failed ({type(exc).__name__})"
                )

        try:
            controller.set_target(self._regime_snapshot.target_leverage)
        except Exception as exc:
            self._set_regime_fail_safe(
                f"regime target update failed ({type(exc).__name__})"
            )
        self._log_regime_snapshot("heartbeat")
        self._reconcile_regime_positions()
        self._publish_regime_metadata()

    def _nui_heartbeat(self, _) -> None:
        _heartbeat()
        try:
            self._regime_heartbeat()
        except Exception as exc:
            log.error(
                "[S8-REGIME] heartbeat boundary failed (%s)",
                type(exc).__name__,
            )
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

    def _confirm_regime_before_entry(self, instrument_symbol: str) -> bool:
        """Confirm current isolated leverage before a genuinely new entry."""

        self._entry_leverage_evidence = None

        if not self._regime_enabled():
            return True
        grace_error = self._regime_grace_precondition_error()
        if grace_error is not None:
            self._set_regime_fail_safe(grace_error)
            self._publish_regime_metadata()
            return False
        if os.environ.get("FUTURES_DEFAULT_MARGIN_TYPE") != "ISOLATED":
            self._set_regime_fail_safe(
                "FUTURES_DEFAULT_MARGIN_TYPE must be exactly ISOLATED"
            )
            self._publish_regime_metadata()
            return False
        if self._regime_tracker is None or self._regime_controller is None:
            try:
                self._setup_regime_leverage()
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"regime leverage recovery failed ({type(exc).__name__})"
                )
                self._publish_regime_metadata()
                return False
        tracker = self._regime_tracker
        controller = self._regime_controller
        if controller is None:
            return False

        if tracker is not None:
            try:
                if not tracker.is_current_for_expected_interval():
                    self._regime_snapshot = tracker.refresh()
                    self._regime_setup_error = None
                    controller.set_target(self._regime_snapshot.target_leverage)
                    self._log_regime_snapshot("pre_entry_refresh")
            except Exception as exc:
                self._set_regime_fail_safe(
                    f"BTC regime pre-entry refresh failed ({type(exc).__name__})"
                )
                self._publish_regime_metadata()
                return False

        snapshot = self._regime_snapshot
        if snapshot is None:
            self._publish_regime_metadata()
            log.warning(
                "[S8-REGIME] entry blocked symbol=%s reason=regime-snapshot-unavailable",
                instrument_symbol,
            )
            return False

        venue_symbol = str(instrument_symbol).strip().upper()
        if venue_symbol.endswith("-PERP"):
            venue_symbol = venue_symbol[:-5]
        if configured_capital_reservation_mode() == "enforce":
            self._entry_leverage_evidence = (
                Decimal(str(snapshot.target_leverage)),
                "ISOLATED",
            )
            self._publish_regime_metadata()
            log.info(
                "[S8-REGIME] pre_entry symbol=%s state=%s target=%sx "
                "fenced_confirmation=pending",
                venue_symbol,
                snapshot.state,
                snapshot.target_leverage,
            )
            return True
        try:
            record = controller.confirm_before_entry(venue_symbol)
        except Exception as exc:
            log.warning(
                "[S8-REGIME] entry confirmation failed symbol=%s (%s)",
                venue_symbol,
                type(exc).__name__,
            )
            self._publish_regime_metadata()
            return False
        self._publish_regime_metadata()
        log.info(
            "[S8-REGIME] pre_entry symbol=%s state=%s target=%sx confirmed=%s "
            "account_symbol_scoped=true",
            venue_symbol,
            snapshot.state,
            snapshot.target_leverage,
            record.confirmed,
        )
        if not record.confirmed:
            log.warning(
                "[S8-REGIME] entry blocked symbol=%s state=%s target=%sx "
                "reason=venue-unconfirmed error=%s",
                venue_symbol,
                snapshot.state,
                snapshot.target_leverage,
                self._regime_log_error(record.error),
            )
            return False
        self._entry_leverage_evidence = (
            Decimal(str(record.item.leverage)),
            record.item.margin_type,
        )
        return True

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        if self.cache.positions_open(strategy_id=self.id, instrument_id=inst_id):
            self._positions[canon] = float(bar.close)
            # FIX (audit S8R-1/S8R-2): adopted position — seed ROI clock from the
            # venue ts_opened, overwriting any stale value (see _adopted_entry_ts).
            self._entry_ts[canon] = self._adopted_entry_ts(inst_id, bar.ts_event)
            return
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            return
        if not self._confirm_regime_before_entry(inst_id.symbol.value):
            return
        size_mult = self._sl_size_mult(canon)
        qty_raw = (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)) \
            * (1 - self.cfg.fee) / float(bar.close)
        qty_raw *= size_mult
        try:
            qty = instrument.make_qty(qty_raw)
        except ValueError:
            return  # qty rounds to 0 for integer-lot instruments after VSCORE scaling
        reservation_mode = configured_capital_reservation_mode()
        if reservation_mode != "off":
            multiplier = (
                (Decimal("1") - Decimal(str(self.cfg.fee)))
                * Decimal(str(size_mult))
                / Decimal(str(max(self.cfg.max_open_trades, 1)))
            )
            submitted_qty = qty
            desired_capital = Decimal(str(self.cfg.initial_equity)) * multiplier
            leverage_evidence = getattr(self, "_entry_leverage_evidence", None)
            client_order_id = self.order_factory.generate_client_order_id()
            coid = client_order_id.value
            authority = None
            params = None
            try:
                authority = read_fixed_capital_authority(self)
                if authority is not None:
                    sizing = fixed_capital_quantity_to_step(
                        fixed_basis=authority.frozen_allocated_budget,
                        multiplier=multiplier,
                        price=Decimal(str(bar.close)),
                        instrument=instrument,
                    )
                    if reservation_mode == "enforce":
                        if sizing.quantity is None:
                            raise FixedCapitalAuthorizationDenied(
                                "fixed capital quantity is below venue filters",
                            )
                        submitted_qty = sizing.quantity
                        desired_capital = sizing.desired_capital
                if reservation_mode == "enforce" and not leverage_evidence:
                    raise FixedCapitalAuthorizationDenied(
                        "S8 policy risk target is unavailable",
                    )
            except Exception as exc:
                if reservation_mode == "enforce":
                    log.warning(
                        "[SL-04] %s fixed-capital entry denied (%s)",
                        canon,
                        type(exc).__name__,
                    )
                    return
                log.warning(
                    "[SL-04] %s observe accounting unavailable (%s); "
                    "submission unchanged",
                    canon,
                    type(exc).__name__,
                )
                submitted_qty = qty
                desired_capital = Decimal(str(self.cfg.initial_equity)) * multiplier
                authority = None

            try:
                prepared = prepare_fixed_capital_entry(
                    self,
                    client_order_id=coid,
                    instrument_id=str(inst_id),
                    side="BUY",
                    position_side="LONG",
                    desired_quantity=Decimal(str(submitted_qty)),
                    desired_capital=desired_capital,
                    price_evidence=Decimal(str(bar.close)),
                    price_evidence_source="strategy_bar_close",
                    leverage=leverage_evidence[0] if leverage_evidence else None,
                    margin_mode=leverage_evidence[1] if leverage_evidence else None,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                    authority=authority,
                )
                if reservation_mode == "enforce":
                    owner = configured_fixed_capital_owner_instance_id(self)
                    venue_symbol = inst_id.symbol.value.removesuffix("-PERP")
                    route = authorize_fixed_capital_route(
                        self,
                        prepared=prepared,
                        client_order_id=coid,
                        instrument_id=str(inst_id),
                        position_side="LONG",
                        owner_instance_id=owner,
                        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
                        prove_risk_configuration=lambda lease: prove_fenced_symbol_config(
                            sdk_client=self._nui_client,
                            lease=lease,
                            owner_instance_id=owner,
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
                        "[SL-04] %s fixed-capital entry denied (%s)",
                        canon,
                        type(exc).__name__,
                    )
                    return
                log.warning(
                    "[SL-04] %s observe intent persistence unavailable (%s); "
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
                _EntryMeta(canon=canon, entry_price=float(bar.close)),
            )
            self.submit_order(order, position_id=pid, params=params)
            self._positions[canon] = float(bar.close)
            self._entry_ts[canon] = bar.ts_event
            return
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
        current_basis = Decimal(str(self.cfg.initial_equity))
        shadow_multiplier = (
            (Decimal("1") - Decimal(str(self.cfg.fee)))
            * Decimal(str(size_mult))
            / Decimal(str(max(self.cfg.max_open_trades, 1)))
        )
        leverage_evidence = getattr(self, "_entry_leverage_evidence", None)
        record_shadow_entry_intent(
            self,
            client_order_id=order.client_order_id.value,
            instrument_id=str(inst_id),
            side="BUY",
            position_side="LONG",
            desired_quantity=Decimal(str(qty)),
            price_evidence=Decimal(str(bar.close)),
            price_evidence_source="strategy_bar_close",
            current_basis=current_basis,
            current_desired_capital=current_basis * shadow_multiplier,
            shadow_multiplier=shadow_multiplier,
            leverage=leverage_evidence[0] if leverage_evidence else None,
            margin_mode=leverage_evidence[1] if leverage_evidence else None,
        )
        self.register_pending_entry(order.client_order_id.value, _EntryMeta(canon=canon, entry_price=float(bar.close)))
        self.submit_order(order, position_id=pid)
        self._positions[canon] = float(bar.close)
        self._entry_ts[canon] = bar.ts_event

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(
            strategy_id=self.id,
            instrument_id=inst_id,
        )
        if not positions:
            self._positions.pop(canon, None)
            self._peak.pop(canon, None)
            self._entry_ts.pop(canon, None)
            return
        for pos in positions:
            close_order = self.order_factory.market(
                instrument_id=inst_id, order_side=OrderSide.SELL,
                quantity=pos.quantity, time_in_force=TimeInForce.IOC, reduce_only=True,
                tags=[SAFETY_ORDER_TAG],  # I-1: protective exit must never be throttle-dropped
            )
            self.register_pending_exit(close_order.client_order_id.value, inst_id.symbol.value)
            self.submit_order(close_order, position_id=pos.id)
        self._positions.pop(canon, None)
        self._peak.pop(canon, None)
        self._entry_ts.pop(canon, None)
        log.info("[SL-04] %s CLOSE reason=%s", canon, reason)

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _S5m) -> bool:
        lookback = self.cfg.volume_lookback_days * 288  # 5m bars/day
        n = min(len(st.vol_not), lookback)
        if n < 288:
            return True  # less than 1 full day → fail-open during warmup
        avg_daily = (sum(list(st.vol_not)[-n:]) / n) * 288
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
                "[SL-04] G7 flush: dropped %d queued signal(s) while entries paused",
                dropped,
            )
            return
        pending: list[dict] = []
        for ts in stale_keys:
            pending.extend(self._signal_queue.pop(ts))
        pending.sort(key=lambda x: x["volume"], reverse=True)
        log.info("[SL-04] G7 flush: %d signals pending (sorted by USDT notional)", len(pending))
        for sig in pending:
            if self._entries_paused():
                log.info("[SL-04] G7 flush halted — entries paused by operator")
                break
            sym = sig["sym"]
            if sym in self._positions:
                continue
            if self._count_open_positions() >= self.cfg.max_open_trades:
                break
            self._open_position(sym, sig["bar"])
            self._peak[sym] = float(sig["bar"].close)

    def _rc1_ok(self, canon: str, ts_event_ns: int) -> bool:
        first = self._first_bar_ts.get(canon)
        if first is None:
            return True
        return ts_event_ns >= first + self.cfg.min_history_months * 30 * 86400 * 1_000_000_000

    def _marketdata_dsn(self) -> str:
        # PG marketdata DSN for first-bar history + cold-start preload: explicit
        # config wins, else fall back to the shared universe-discovery PG DSN.
        dsn = str(self.cfg.pg_marketdata_dsn or "").strip()
        if dsn:
            return dsn
        try:
            from strategies.shared.universe_discovery import read_pg_dsn
        except Exception:
            return ""
        return read_pg_dsn()

    def _load_first_bar_ts(self) -> None:
        # PG-primary: first-bar history comes from PG marketdata. SQLite is used
        # ONLY for explicit point-in-time backtest replay (preload_end_ts_ns + db_path).
        if self.cfg.preload_end_ts_ns and self.cfg.db_path:
            self._load_first_bar_ts_from_sqlite()
            return
        dsn = self._marketdata_dsn()
        if not dsn:
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                raise RuntimeError("[SL-04] RC1 history gate requires PG marketdata DSN")
            log.info("[SL-04] first-bar history skipped: PG marketdata DSN not configured")
            return
        try:
            from sdk.pg_marketdata import load_first_bar_per_symbol_s1
            first_by_symbol = load_first_bar_per_symbol_s1(dsn, self.cfg.venue, "5m")
        except Exception as exc:
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                raise RuntimeError("[SL-04] _load_first_bar_ts PG failed") from exc
            log.warning("[SL-04] _load_first_bar_ts PG skipped: %s", exc)
            return
        for sym, ts in first_by_symbol.items():
            base = str(sym).replace("USDT", "")
            canon = _FR.get(base, base)
            self._first_bar_ts[base] = ts
            self._first_bar_ts[canon] = ts
        log.info("[SL-04] first-bar history loaded from PG: %d symbols", len(first_by_symbol))

    def _load_first_bar_ts_from_sqlite(self) -> None:
        if not self.cfg.db_path:
            return
        con = sqlite3.connect(self.cfg.db_path)
        try:
            for sym, ts in con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='5m' GROUP BY symbol"
            ).fetchall():
                base = sym.replace("USDT", "")
                canon = _FR.get(base, base)
                self._first_bar_ts[base] = ts
                self._first_bar_ts[canon] = ts
        finally:
            con.close()

    def _preload_from_db(self) -> None:
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        try:
            if cutoff:
                log.info("[SL-04] SQLite point-in-time preload: %d 5m bars per symbol", n_bars)
                con = sqlite3.connect(self.cfg.db_path)
                try:
                    total = 0
                    for canon in list(self._st.keys()):
                        raw = _FM.get(canon, canon)
                        db_sym = raw  # DB stores bare symbol (ETH, not ETHUSDT)
                        query = (
                            "SELECT ts_ns, open, high, low, close, volume FROM candles "
                            "WHERE symbol=? AND venue='BINANCE' AND timeframe='5m' "
                            "AND ts_ns <= ? "
                            "ORDER BY ts_ns DESC LIMIT ?"
                        )
                        rows = con.execute(query, (db_sym, cutoff, n_bars)).fetchall()
                        for _, op, hi, lo, cl, vl in reversed(rows):
                            self._update_indicators(self._st[canon], cl, hi, lo, vl)
                            self._st[canon].bar_count += 1
                            self._sl_observe_close(canon, float(cl))
                        total += len(rows)
                finally:
                    con.close()
                log.info("[SL-04] preload complete from SQLite: %d rows", total)
                return

            dsn = self._marketdata_dsn()
            if not dsn:
                raise RuntimeError("[SL-04] PG marketdata DSN required for live preload")

            from strategies.shared.pg_cold_start_preload import preload_indicators_from_pg

            specs = {(_FM.get(canon, canon), "5m"): n_bars for canon in self._st}

            def _bar_callback(sym: str, tf: str, bar: dict) -> None:
                if tf != "5m":
                    return
                base = str(sym).replace("USDT", "")
                canon = _FR.get(base, base)
                st = self._st.get(canon)
                if st is None:
                    return
                self._update_indicators(
                    st,
                    float(bar["close"]),
                    float(bar["high"]),
                    float(bar["low"]),
                    float(bar["volume"]),
                )
                st.bar_count += 1
                self._sl_observe_close(canon, float(bar["close"]))

            log.info("[SL-04] PG preloading %d 5m bars per symbol", n_bars)
            counts = preload_indicators_from_pg(
                dsn=dsn,
                bar_specs=specs,
                bar_callback=_bar_callback,
                venue=self.cfg.venue,
                timeout_sec=600,
            )
            total = sum(int(v or 0) for v in counts.values())
            log.info("[SL-04] preload complete from PG: %d rows", total)

            # G1 (and REG-V11) gate on a 4800-bar BTC 1h SMA. Seed it from PG in a
            # SEPARATE, guarded call so a BTC-1h read failure degrades G1 to its
            # pre-seed fail-open behavior instead of aborting the boot of this
            # live strategy and discarding the 5m warmup above (MEDIUM-4).
            if self.cfg.g1_enabled or self.cfg.reg_v11_enabled:
                self._preload_btc_sma(dsn)
        finally:
            self._preloading = False

    def _recompute_btc_sma(self) -> None:
        """Recompute G1's 4800-bar BTC 1h SMA from the trailing window.

        `_sl_gates_init` expands `_btc_sma_buf.maxlen` to `btc_sma_bars + 9000`
        for REG-V11, so once live bars accrue the deque holds MORE than
        `btc_sma_bars` closes. Always divide the trailing `btc_sma_bars` slice
        (mirrors REG-V11's own windowing at sl_gate_service.py:148) so the SMA
        stays a true 4800-bar mean instead of an ever-inflating `sum(buf)/4800`
        that would drift G1 toward permanent false-bear force-exits.
        """
        n = self.cfg.btc_sma_bars
        if len(self._btc_sma_buf) >= n:
            self._btc_sma = sum(list(self._btc_sma_buf)[-n:]) / n

    def _preload_btc_sma(self, dsn: str) -> None:
        """Seed the G1 BTC-1h SMA buffer from PG (guarded, non-fatal).

        Runs BEFORE `_sl_gates_init` (maxlen still `btc_sma_bars`), so the deque
        fills to exactly `btc_sma_bars` and `_recompute_btc_sma` yields the true
        trailing mean. A failure here leaves `_btc_sma=None` → `_g1_ok()` returns
        True (fail-open, same as pre-seed) rather than crashing the live boot.
        """
        n_btc = self.cfg.btc_sma_bars + 100
        seeded_ts: list = []

        def _btc_cb(sym: str, tf: str, bar: dict) -> None:
            if sym != "BTC" or tf != "1h":
                return
            seeded_ts.append(int(bar["ts_ns"]))
            self._btc_sma_buf.append(float(bar["close"]))
            self._recompute_btc_sma()

        try:
            from strategies.shared.pg_cold_start_preload import preload_indicators_from_pg
            log.info("[SL-04] PG preloading %d BTC 1h bars (G1 SMA seed)", n_btc)
            preload_indicators_from_pg(
                dsn=dsn,
                bar_specs={("BTC", "1h"): n_btc},
                bar_callback=_btc_cb,
                venue=self.cfg.venue,
                timeout_sec=600,
            )
        except Exception as exc:
            log.error(
                "[SL-04] BTC 1h G1 seed FAILED (%s) — G1 stays fail-open until "
                "live 1h bars accrue", exc,
            )

        # Contiguity guard: the SMA is 4800 ROWS, not 200 calendar days. If PG's
        # BTC 1h history is gappy the trailing-4800 window spans far more than
        # 200d, anchoring the SMA to stale prices and biasing G1 toward a
        # wrongful bear force-exit — and that does NOT trip the len<n fail-open
        # path. Fail OPEN on a stale window rather than trust a mis-windowed SMA
        # on the live account (G1's safe direction is to NOT force-exit).
        n = self.cfg.btc_sma_bars
        if self._btc_sma is not None and len(seeded_ts) >= n:
            span_days = (seeded_ts[-1] - seeded_ts[-n]) / 1e9 / 86400.0
            max_days = n / 24.0 * 1.10  # 200d contiguous + 10% gap tolerance
            if span_days > max_days:
                log.error(
                    "[SL-04] BTC 1h G1 seed REJECTED: trailing %d bars span "
                    "%.1fd (> %.1fd cap) — gappy history; G1 fail-open",
                    n, span_days, max_days,
                )
                self._btc_sma = None

        verdict = "n/a(fail-open)"
        if self._btc_sma is not None and self._btc_sma_buf:
            verdict = (
                "bull/allow" if self._btc_sma_buf[-1] > self._btc_sma
                else "BEAR/force-exit-on-restart"
            )
        log.info(
            "[SL-04] G1 seed: BTC 1h buffer=%d/%d g1_sma=%s last_close=%s verdict=%s "
            "(G1 verdict is live on the NEXT 5m bar, not the next 1h bar)",
            len(self._btc_sma_buf),
            self.cfg.btc_sma_bars,
            f"{self._btc_sma:.2f}" if self._btc_sma is not None else "None",
            f"{self._btc_sma_buf[-1]:.2f}" if self._btc_sma_buf else "n/a",
            verdict,
        )
