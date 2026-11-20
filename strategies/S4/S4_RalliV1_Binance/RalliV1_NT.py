"""RalliV1_NT — NautilusTrader port of SL-08 RalliV1 for slot S4.

Base (B-007, 6th + final fleet deletion): just ``Strategy``. The former 4-mixin
chain (OrderLifecycle / PositionMetadata / SLGate / DailyPnLKill) is held by
COMPOSITION via the four faithful 1:1 services in strategies/shared/services/;
thin shims under the mixin method/attr names keep S4's call sites + the shared
fill_handlers/entry_finalize callers byte-identical. UNLIKE S6/S1V1C/S11/S1V12,
S4 ACTIVELY used SLGate + DailyKill (BTC-bar observe, entry-block, daily-PnL
baseline/check/block), so all FOUR services are constructed and held.

Pure 5m signal (no aggregation needed). BTC 1h subscribed only for SLGate
G1 / S13/S14. Per-pair 1h declared in SLBT source but unused — not
subscribed.

Gate-3 patterns from Phase G3 (SL-11) inherited:
  - Live equity via get_strategy_equity (I-1)
  - NT-cache-backed open-position count (I-5)
  - startup_bars gate enforced (I-3)
  - G1 / G9 / RC1 private methods (I-2)
  - Order routing via order_factory.market + submit_order (HEDGING pid)
  - Hard-floor stop via shared/hard_floor_stop on entry; cancel on exit
"""
import logging
import time as _time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path as _Path
from typing import Optional

from nautilus_trader.model.data import Bar, BarSpecification, BarType
from nautilus_trader.model.enums import (
    BarAggregation,
    OrderSide,
    PositionSide,
    PriceType,
    TimeInForce,
)
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from strategies.shared.boot_checks import (
    BootCheckError,
    assert_bnb_burn_disabled,
)
from strategies.shared.daily_kill import get_strategy_realized_pnl_today
from strategies.shared.futures_risk import (
    get_strategy_equity,
    get_symbol_configs,
    prove_fenced_symbol_config,
)
from strategies.shared.hard_floor_stop import cancel_hard_floor_stop, SAFETY_ORDER_TAG
from strategies.shared.indicator_health import IndicatorRegistry
from strategies.shared.nui_pg_wiring import (
    init_nui_and_pg,
    register_force_exit_callback,
)
from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg
from strategies.shared.position_id import build_hedging_position_id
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
from strategies.shared import recon_health
from strategies.shared import health_state
from strategies.shared.risk_state import load_peak, save_peak
from strategies.shared.seq_recovery import (
    hedging_position_id_parser,
    recover_max_position_id_seq,
)

# B-007 (S4, 6th + final fleet deletion): S4 no longer inherits the 4 shared
# mixins. All four CARRIED BEHAVIOR in S4 (like S5; unlike S6/S1V1C/S11/S1V12
# where SLGate + DailyKill were dormant) — S4 actively calls the SLGate
# entry-block / BTC-bar observe and the daily-PnL-kill baseline/check/block.
# They are now held by COMPOSITION via the faithful 1:1 services below. The
# strategy keeps thin shims under the exact mixin method/attr names
# (``_init_order_lifecycle`` / ``_init_metadata_mixin`` / the metadata surface /
# ``_sl_*`` / ``_daily_pnl_kill_*``) so S4's own call sites AND the fleet-wide
# shared modules (fill_handlers.py / entry_finalize.py) keep working unchanged.
# Behavior is byte-identical to the pre-migration 4-mixin class (proven by the
# LD-22 parity gate against ``_ralli_v1_v1_frozen.py``). The four mixin modules
# remain in strategies/shared/ as deprecated shims for the rest of the fleet.
from strategies.shared.services import (
    DailyPnLKillService,
    OrderEventLogForwarder,
    OrderLogService,
    PositionMetadataForwarder,
    PositionMetadataService,
    RiskGateForwarder,
    SLGateService,
)

from strategies.S4.S4_RalliV1_Binance.core.config import (
    RalliV1_NTConfig,
    S4EntryMetadata,
)
from strategies.S4.S4_RalliV1_Binance.core.decisions import (
    evaluate_entry,
    evaluate_exit,
)
from strategies.S4.S4_RalliV1_Binance.core.indicators import (
    register_pair_with_registry,
)

log = logging.getLogger(__name__)


def _prepare_accounted_entry_order(
    strategy, *, instrument_id, instrument, legacy_quantity, price, multiplier,
):
    """Prepare one non-off long Futures entry before strategy state changes."""
    mode = configured_capital_reservation_mode()
    price_decimal = Decimal(str(price))
    submitted = legacy_quantity
    desired_capital = Decimal(str(strategy.cfg.initial_equity)) * multiplier
    client_order_id = strategy.order_factory.generate_client_order_id()
    coid = client_order_id.value
    authority = None
    leverage = None
    margin_mode = None
    params = None
    try:
        authority = read_fixed_capital_authority(strategy)
        if authority is not None:
            sizing = fixed_capital_quantity_to_step(
                fixed_basis=authority.frozen_allocated_budget,
                multiplier=multiplier,
                price=price_decimal,
                instrument=instrument,
            )
            if mode == "enforce":
                if sizing.quantity is None:
                    raise FixedCapitalAuthorizationDenied(
                        "fixed capital quantity is below venue filters",
                    )
                submitted = sizing.quantity
                desired_capital = sizing.desired_capital

        leverage = None
        margin_mode = None
        venue_symbol = instrument_id.symbol.value.removesuffix("-PERP")
        target = configured_futures_risk_target(strategy, venue_symbol)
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
        if mode == "enforce":
            log.warning(
                "fixed-capital entry denied for %s (%s)",
                instrument_id,
                type(exc).__name__,
            )
            return None
        log.warning(
            "observe accounting unavailable for %s (%s); submission unchanged",
            instrument_id,
            type(exc).__name__,
        )
        submitted = legacy_quantity
        desired_capital = Decimal(str(strategy.cfg.initial_equity)) * multiplier
        authority = None
        leverage = None
        margin_mode = None

    try:
        prepared = prepare_fixed_capital_entry(
            strategy,
            client_order_id=coid,
            instrument_id=str(instrument_id),
            side="BUY",
            position_side="LONG",
            desired_quantity=Decimal(str(submitted)),
            desired_capital=desired_capital,
            price_evidence=price_decimal,
            price_evidence_source="strategy_entry_price",
            leverage=leverage,
            margin_mode=margin_mode,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
            authority=authority,
        )
        if mode == "enforce":
            owner = configured_fixed_capital_owner_instance_id(strategy)
            route = authorize_fixed_capital_route(
                strategy,
                prepared=prepared,
                client_order_id=coid,
                instrument_id=str(instrument_id),
                position_side="LONG",
                owner_instance_id=owner,
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
                prove_risk_configuration=lambda lease: prove_fenced_symbol_config(
                    sdk_client=strategy._nui_client,
                    lease=lease,
                    owner_instance_id=owner,
                    instrument_id=str(instrument_id),
                    symbol=venue_symbol,
                    leverage=int(prepared.desired_leverage),
                    margin_type=prepared.desired_margin_type,
                ),
            )
            if Decimal(str(submitted)) != route.submitted_quantity:
                raise FixedCapitalAuthorizationDenied(
                    "route quantity differs from fixed sizing",
                )
            params = route.params
    except Exception as exc:
        if mode == "enforce":
            log.warning(
                "fixed-capital entry denied for %s (%s)",
                instrument_id,
                type(exc).__name__,
            )
            return None
        log.warning(
            "observe intent persistence unavailable for %s (%s); submission unchanged",
            instrument_id,
            type(exc).__name__,
        )
        submitted = legacy_quantity
        params = None
    order = strategy.order_factory.market(
        instrument_id=instrument_id,
        order_side=OrderSide.BUY,
        quantity=submitted,
        time_in_force=TimeInForce.IOC,
        client_order_id=client_order_id,
    )
    return order, params


# Container healthcheck heartbeat.
_HEALTH_FILE = _Path("/tmp/ralliv1_5m_health")


def _heartbeat(payload: "dict | None" = None) -> None:
    """Write the liveness/recon heartbeat file.

    RC-004: the body is now JSON ``{ts, recon_state, mismatches}`` (was a bare
    timestamp). ``ts`` stays a top-level float so the container healthcheck
    reads liveness without parsing recon detail — a degraded recon_state does
    NOT flip the container unhealthy (operator decision 2026-06-11). The
    overlay healthcheck reader is JSON-aware with a bare-float fallback. A
    ``None`` payload (e.g. an early call before the first recon compute)
    degrades safely to a liveness-only ``recon_state="unknown"`` body.
    """
    try:
        import json as _json
        import os as _os
        if not isinstance(payload, dict):
            payload = recon_health.health_payload(_time.time(), None)
        body = _json.dumps(payload, separators=(",", ":"))
        # RC-004 R1 audit M1: atomic write — the JSON body (esp. with a
        # mismatches list) is larger than the old bare timestamp, widening the
        # window where a healthcheck could read a truncated file. Write to a
        # temp sibling + os.replace() so the reader only ever sees a complete
        # body.
        tmp = _Path(str(_HEALTH_FILE) + ".tmp")
        tmp.write_text(body)
        _os.replace(tmp, _HEALTH_FILE)
    except Exception:
        # Best-effort liveness write — must NEVER propagate into the bar /
        # heartbeat path (R2 audit R2-2: on_bar's caller is not wrapped, so a
        # serialise/replace error here would otherwise kill the bar handler).
        pass


# Symbol mapping (same convention as SL-11) — 1000* prefixed pairs.
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


@dataclass
class _SymState:
    indicators: dict = field(default_factory=dict)
    # SL-08 G9 uses 30-day window of 5m c*v notional (8640 bars), projected
    # daily via /288. Critical: NOT 48 like SL-11 — SL-08 is 5m signal
    # with monthly liquidity check.
    quote_vol_buf: deque = field(default_factory=lambda: deque(maxlen=8640))
    instrument_id: Optional[InstrumentId] = None
    bar_type_5m: Optional[BarType] = None
    bar_count_5m: int = 0
    # Position state
    entry_price: Optional[float] = None
    entry_tag: str = ""
    entry_bar_count: int = 0
    position_id: Optional[PositionId] = None
    entry_sequence: int = 0


class RalliV1_NTStrategy(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    Strategy,
):
    """SL-08 RalliV1 — long-only 5m EWO dip-buy with HMA50-based exit.

    B-007 (S4, 6th + final fleet deletion): this class no longer inherits
    OrderLifecycleMixin / PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin.
    Order-event logging is held by ``self._order_log`` (OrderLogService),
    position metadata by ``self._pos_meta`` (PositionMetadataService), the SL
    gate stack by ``self._sl_gate`` (SLGateService), and the daily-PnL kill by
    ``self._daily_kill`` (DailyPnLKillService). The strategy keeps thin
    delegating shims under the exact mixin method/attr names so (a) S4's own call
    sites and (b) the fleet-wide shared modules (fill_handlers.py /
    entry_finalize.py) keep working unchanged after the mixin inheritance is
    removed. Behavior is byte-identical to the pre-migration 4-mixin class
    (proven by the LD-22 parity gate against ``_ralli_v1_v1_frozen.py``).
    """

    _STATE_SCHEMA_VERSION: int = 1

    # B-007 (S4) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), NT-V3 tests/test_mixin_mro_canonical.py,
    # and NS strategies/shared/tests/test_mixin_mro.py: a composed-service
    # strategy is asserted to hold these services and to NOT inherit the
    # deprecated 4-mixin chain, in place of matching the canonical 4-mixin MRO
    # tail. LIKE S5 (and UNLIKE S6/S1V1C/S11/S1V12), S4 actively used SLGate +
    # DailyKill, so all FOUR services are listed.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
        "SLGateService",
        "DailyPnLKillService",
    )

    # Retained for the PositionMetadataService construction below + any caller
    # introspecting the mixin's old subclass hook. The service takes the class
    # in its constructor (H4), so this is informational parity only.
    def _metadata_class(self) -> type:
        return S4EntryMetadata

    # ── BP-003: position-metadata (24-member), order-event-log (11 thin:
    # 9 info + cancel_rejected + modify_rejected) and the SL-gate core +
    # daily-PnL-kill surfaces are now inherited from the forwarder mixins
    # above (strategies/shared/services/forwarders.py). S4 keeps below ONLY
    # the surfaces the forwarders do NOT provide: the read-only
    # _today_baseline_equity property (S4's on_bar reads it directly on the
    # F-002 day-rollover path) — plus, further below, its CUSTOM
    # on_order_denied (log_denial + super() + _dispatch_order_failure; the
    # forwarder omits denied precisely so this does NOT double-log) and its
    # own filled/rejected/canceled/expired fill-dispatch handlers.

    @property
    def _today_baseline_equity(self):
        return self._daily_kill._today_baseline_equity

    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    def __init__(self, config: RalliV1_NTConfig) -> None:
        super().__init__(config)
        self.cfg = config

        # B-007: the four composed services. PositionMetadataService +
        # SLGateService + DailyPnLKillService are constructed here (__init__),
        # where _init_metadata_mixin / _sl_gates_init's owner used to be
        # initialised. OrderLogService is constructed in on_start (after self.id
        # is valid), but seeded here too (fleet LOW-1 fix) so an order event
        # before on_start degrades gracefully instead of AttributeError.
        self._pos_meta = PositionMetadataService(self, S4EntryMetadata)
        self._sl_gate = SLGateService(strategy=self, cfg=config)
        self._daily_kill = DailyPnLKillService(threshold=config.daily_kill_threshold)
        self._order_log = OrderLogService(strategy_id="")

        self._registry = IndicatorRegistry()
        self._states: dict[str, _SymState] = {}
        self._btc_bar_type_1h: Optional[BarType] = None
        self._preloading: bool = False

        # P7-L (2026-06-06): per-symbol consecutive reduce-only rejection
        # counter. Resets on (a) cache-confirmed FLAT after rejection
        # (silent success), (b) successful exit fill (handle_exit_fill),
        # or (c) NT-core close_position() fallback after 3 retries.
        # In-memory only — survives within-process retries; container
        # restart resets all counters, which is correct semantics
        # (post-restart reconciliation re-discovers position state).
        self._pending_exit_retries: dict[str, int] = {}
        self._hard_floor_stops: dict = {}

        # Phase 3c PG-8: PG-primary get_strategy_realized_pnl_today is the
        # durable source for daily-kill equity; the volatile tally is gone.
        self._latest_mark: dict = {}

        # RC-004 (2026-06-11): last computed cross-view reconciliation health
        # ({recon_state, mismatches}). Recomputed on the periodic NUI
        # heartbeat (which already touches PG); on_bar reuses the cached value
        # so the bar path stays cheap. ``None`` until first compute → the
        # heartbeat reports recon_state="unknown" rather than a false "ok".
        self._last_recon: "dict | None" = None
        # RC-004 R1 audit H2: require N consecutive degraded periodic computes
        # before the loud WARN, so the transient ok<->degraded oscillation of
        # the post-restart reconciliation window and the open/fill window does
        # not WARN-storm. The health file still reports the instantaneous
        # state; only the operator alert is gated.
        self._recon_degraded_streak: int = 0
        self._recon_warned: bool = False

        # RC-005 (2026-06-11): structured-health tracker. Holds the mutable
        # health signals (nt_node_started, last_bar_ts per timeframe, bridge
        # poll status, last critical error) and renders the explicit
        # health-state contract (strategies/shared/health_state.py) written
        # into the heartbeat file alongside the RC-004 recon fields. The
        # framework-free tracker keeps the recovery/snapshot logic unit-provable
        # offline.
        self._health = health_state.HealthTracker()

        # G1 / G9 / RC1 state.
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._first_bar_ts: dict[str, int] = {}

        # ROI table sorted descending by bar threshold.
        self._roi_table: list[tuple[int, float]] = sorted(
            [
                (0, config.roi_0),
                (40, config.roi_40),
                (87, config.roi_87),
                (201, config.roi_201),
            ],
            key=lambda x: x[0],
            reverse=True,
        )

        self.daily_kill_threshold = config.daily_kill_threshold

        log.info(
            "[SL-08] init: %d symbols, startup=%d bars(5m), stop=%.1f%%, "
            "ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d daily_kill=%.1f%%",
            len(config.universe), config.startup_bars,
            config.stoploss * 100, config.ewo_high, config.ewo_low,
            config.rsi_buy, config.daily_kill_threshold * 100,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def on_start(self) -> None:
        super().on_start()
        # B-007: OrderLogService — re-assign with the real strategy id now that
        # self.id is valid (was OrderLifecycleMixin._init_order_lifecycle, which
        # set self._olm_strategy_id = str(self.id)). The __init__ seed with id=""
        # degrades gracefully for any order event arriving before on_start.
        self._order_log = OrderLogService(strategy_id=str(self.id))
        # B-007: the PositionMetadataService is already constructed (with its
        # _position_metadata / _pending_*_ctx dicts) in __init__ — what
        # PositionMetadataMixin._init_metadata_mixin used to do — so the recon
        # helpers + metadata surface have their store available. No re-init.
        # SLGate per-strategy state (funding rates, BTC SMA buffer, etc.).
        self._sl_gates_init()
        _baseline_eq = (
            load_peak(self.cfg.nui_strategy_id, fallback=self.cfg.initial_equity)
            if self.cfg.risk_state_persistence_enabled
            else self.cfg.initial_equity
        )
        self._daily_pnl_kill_reset_baseline(_baseline_eq)
        # F-002: persist the daily-kill baseline so an intraday restart reloads
        # the real day-start anchor instead of re-anchoring to current equity
        # (which would erase the day's drawdown memory and defeat the daily
        # kill). Flag-gated (risk_state_persistence_enabled, default False →
        # inert until the operator flips it at Re-Arm).
        #
        # SEMANTIC NOTE (R1 audit F002-1): S4 has no trailing high-water-mark;
        # it reuses the shared `risk_state.peak_equity` column to store its
        # DAILY-KILL BASELINE (which re-anchors DOWN each UTC midnight), unlike
        # every other strategy which stores a monotonic HWM there. Rows are
        # strategy_id-keyed (no collision) and no generic peak_equity HWM
        # reader exists today (verified). Do NOT add a fleet-wide "peak equity"
        # consumer of this column without special-casing S4 — or migrate S4 to
        # a dedicated daily_kill_baseline column (deferred: schema change, out
        # of F-002 scope).
        #
        # CROSS-MIDNIGHT (R1 audit F002-2): on_start stamps the loaded baseline
        # as today's anchor without a boot rollover check. If S4 was down across
        # a UTC midnight, yesterday's anchor is used until the next rollover —
        # this OVER-counts drawdown (blocks entries more aggressively), the SAFE
        # fail direction for a loss kill. Date-precise re-anchoring needs a
        # persisted date column (deferred follow-up).
        if self.cfg.risk_state_persistence_enabled:
            save_peak(self.cfg.nui_strategy_id, _baseline_eq)

        # Phase 3c PG-6: HI-5 BNB-burn preflight + L3 SDK bootstrap.
        self._run_pg6_bootstrap()

        venue = self.cfg.venue
        # ── Resolve dynamic universe (mirrors S2/S3/S7/S8 pattern) ──────
        # When `cfg.universe` is empty, discover the active futures
        # universe from PG candles (G9 liquidity gate), optionally pass
        # it through the RC1 history-length filter. Avoids the
        # "empty universe → NT-core load_all=True" anti-pattern that
        # blew Redis to 970 MiB in the 2026-05-31 memory audit.
        if self.cfg.universe:
            syms = [s for s in self.cfg.universe if s not in _BL]
            log.info("[S4] Config universe: %d symbols after blacklist", len(syms))
        else:
            from strategies.shared.universe_discovery import (
                discover_symbols_from_pg,
                filter_by_rc1,
                read_pg_dsn,
            )
            _raw = discover_symbols_from_pg(account_type="futures")
            if not _raw:
                raise RuntimeError(
                    "[S4] Universe discovery returned 0 symbols — aborting on_start"
                )
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(
                    read_pg_dsn(), sorted(_raw), self.cfg.min_history_months,
                    account_type="futures",
                ))
            syms = sorted(s for s in _raw if s not in _BL)
            log.info(
                "[S4] Dynamic universe: %d symbols after RC1+blacklist (rc1_enabled=%s)",
                len(syms), self.cfg.rc1_enabled,
            )

        # BTC 1h for SLGate (G1, S13/S14)
        bar_spec_1h = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)
        btc_iid = InstrumentId.from_str(f"BTCUSDT-PERP.{venue}")
        self._btc_bar_type_1h = BarType(btc_iid, bar_spec_1h)
        self.subscribe_bars(self._btc_bar_type_1h)

        # Per-pair 5m subscriptions
        bar_spec_5m = BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST)
        for canon in syms:
            raw = _FM.get(canon, canon)
            iid = InstrumentId.from_str(f"{raw}USDT-PERP.{venue}")
            st = _SymState()
            st.instrument_id = iid
            st.bar_type_5m = BarType(iid, bar_spec_5m)
            st.indicators = register_pair_with_registry(self._registry, canon, self.cfg)
            self._states[canon] = st
            self.subscribe_bars(st.bar_type_5m)

        log.info(
            "[SL-08] on_start: %d pairs (5m only); %d indicators registered",
            len(self._states), sum(1 for _ in self._registry.items()),
        )
        # RC-005: NT node + strategy on_start reached this point.
        self._health.mark_started()

        # P7-I (2026-06-07): seed entry_sequence per symbol from NT-core
        # cache to survive container restart. After restart, in-memory
        # ``_SymState.entry_sequence`` resets to 0; if existing positions
        # occupy seq 0, 1, 2, ..., the next ``build_hedging_position_id``
        # call would mint a colliding PositionId.
        #
        # R1-C1 (2026-06-07): PositionIds are minted with the venue-form
        # symbol (e.g. ``BTCUSDT-PERP`` per line 1066-1067 via
        # ``st.instrument_id.symbol.value``), so the parser extracts a
        # venue-form key. But ``_states`` is keyed by ``canon`` (e.g.
        # ``BTC`` per line 239 ``_states[canon] = st``). Without
        # translating venue → canon, the ``_states.get(sym)`` lookup
        # always returned None and the seeding was a silent no-op.
        prefix = self.cfg.position_id_prefix.rstrip("-")
        recovered = recover_max_position_id_seq(
            self,
            parse_position_id=hedging_position_id_parser(prefix),
        )
        actually_seeded: dict[str, int] = {}
        unseeded_keys: list[str] = []
        for venue_sym, max_seq in recovered.items():
            # Translate venue-form back to canon. Strip the USDT-PERP
            # suffix, then reverse the futures-prefix map (e.g.
            # ``1000PEPE`` → ``PEPE``). For S4 futures the venue form is
            # always ``{base}USDT-PERP``.
            base = venue_sym
            if base.endswith("USDT-PERP"):
                base = base[: -len("USDT-PERP")]
            canon = _FR.get(base, base)
            st = self._states.get(canon)
            if st is not None:
                st.entry_sequence = max_seq + 1
                actually_seeded[canon] = max_seq + 1
            else:
                unseeded_keys.append(venue_sym)

        # Loud-fail visibility (R1-H1 + R1-A1 cross-strategy parity 2026-06-07):
        #  - Full mismatch (recovered non-empty, actually_seeded empty) →
        #    signals canon/venue-form key-shape bug. Original R1-H1 guard.
        #  - Partial mismatch (some recovered keys unseeded while others
        #    succeed) → signals universe drift dropped a symbol that still
        #    has venue-side positions. Operator must reconcile or risk
        #    silent re-collision on next universe re-add of that symbol.
        if unseeded_keys and not actually_seeded:
            log.warning(
                "[SL-08 P7-I] recovered %d PositionIds from cache but NONE "
                "matched a live _states key — possible canon/venue-form "
                "mismatch; entry_sequence NOT seeded; manual investigation "
                "required to avoid post-restart PositionId collisions. "
                "Recovered keys: %s",
                len(recovered), sorted(recovered.keys()),
            )
        elif unseeded_keys:
            log.warning(
                "[SL-08 P7-I] partial seeding: %d of %d recovered PositionIds "
                "had no matching live _states key (likely universe drift). "
                "Seeded: %s. Unseeded venue keys: %s",
                len(unseeded_keys), len(recovered),
                dict(sorted(actually_seeded.items())),
                sorted(unseeded_keys),
            )
        elif actually_seeded:
            log.info(
                "[SL-08 P7-I] seeded entry_sequence from cache for %d "
                "symbols: %s",
                len(actually_seeded), dict(sorted(actually_seeded.items())),
            )

        # Phase 3c PG-2: trigger if a PG marketdata DSN resolves (live / paper
        # mode — explicit pg_marketdata_dsn OR the shared POSTGRES_DSN_FILE
        # fallback) OR a point-in-time backtest replay via db_path +
        # preload_end_ts_ns. All empty -> skip (unit tests).
        # E.4 fix (2026-07-10): use _marketdata_dsn() so preload fires from the
        # main PG DSN even when pg_marketdata_dsn is unset — mirrors S8/S5. S4
        # was left behind on this fix, so its PG preload was dead code and every
        # restart booted the strategy cold (~16.7h to re-warm 200x5m/symbol).
        if self._marketdata_dsn() or (
            self.cfg.preload_end_ts_ns and self.cfg.db_path
        ):
            self._run_cold_start_preload()

    def on_stop(self) -> None:
        super().on_stop()

    # ── Cold-start preload ────────────────────────────────────────────────

    def _required_preload_bar_specs(self) -> dict[tuple[str, str], int]:
        """SL-08 preload: BTC 1h=4800 bars (G1 SMA) + per-pair 5m=200 bars."""
        specs: dict[tuple[str, str], int] = {("BTC", "1h"): self.cfg.btc_sma_bars}
        for canon in self._states:
            specs[(canon, "5m")] = 200
        return specs

    def _preload_bar_callback(self, sym: str, tf: str, bar: dict) -> None:
        if sym == "BTC" and tf == "1h":
            self._update_btc_1h(close=float(bar["close"]),
                                high=float(bar["high"]),
                                low=float(bar["low"]))
            return
        st = self._states.get(sym)
        if st is None or tf != "5m":
            return
        self._update_pair_5m(
            sym, st,
            o=float(bar["open"]), h=float(bar["high"]),
            l=float(bar["low"]), c=float(bar["close"]),
            v=float(bar["volume"]), bar_ts_ns=int(bar.get("ts_ns", 0)),
        )

    def _marketdata_dsn(self) -> str:
        # PG marketdata DSN for cold-start preload: explicit config wins, else
        # fall back to the shared universe-discovery PG DSN (POSTGRES_DSN_FILE).
        # Mirrors S8 ElliotV5HO_5m_NT.py:882 / S5 so live/paper preload fires
        # without a separate pg_marketdata_dsn secret. E.4 fix (2026-07-10).
        dsn = str(self.cfg.pg_marketdata_dsn or "").strip()
        if dsn:
            return dsn
        try:
            from strategies.shared.universe_discovery import read_pg_dsn
        except Exception:
            return ""
        return read_pg_dsn()

    def _run_cold_start_preload(self) -> None:
        """Replay historical bars to warm indicators before live trading.

        Phase 3c PG-2: PG-primary with SQLite fallback for backtest
        point-in-time replay. Mirrors SL-11 ElliotV5HO_30m_NT.py:506-557.
        """
        from strategies.shared.indicator_health import (
            IndicatorHealthError,
            verify_all_initialized,
        )

        self._preloading = True
        try:
            specs = self._required_preload_bar_specs()
            if self.cfg.preload_end_ts_ns:
                from strategies.shared.cold_start_preload import (
                    preload_indicators_from_sqlite,
                )
                counts = preload_indicators_from_sqlite(
                    db_path=self.cfg.db_path,
                    bar_specs=specs,
                    bar_callback=self._preload_bar_callback,
                    end_ts_ns=self.cfg.preload_end_ts_ns,
                    timeout_sec=600,
                )
            else:
                from strategies.shared.pg_cold_start_preload import (
                    preload_indicators_from_pg,
                )
                counts = preload_indicators_from_pg(
                    dsn=self._marketdata_dsn(),
                    bar_specs=specs,
                    bar_callback=self._preload_bar_callback,
                    timeout_sec=600,
                )
            log.info("[SL-08] preload counts: %s", counts)
        except Exception as e:
            # Preload is a warm-up optimisation, not a correctness gate. A
            # failure here (PG unavailable, timeout, sdk import gap) must NOT
            # crash-loop the strategy and abandon open-position management.
            # Degrade to a cold boot: indicators warm from live bars and the
            # per-symbol warmup gate blocks entries until ready. E.4 (2026-07-10).
            log.error(
                "[SL-08] cold-start preload FAILED (%s); booting cold — "
                "warming from live bars instead", e
            )
        finally:
            self._preloading = False
        # Indicator health: on the LIVE dynamic universe (rc1 admits thin
        # symbols), a hard fail-fast here would crash-loop the whole strategy on
        # a single under-warmed symbol. Downgrade to a warning and rely on the
        # per-symbol runtime warmup gate (bar_count_5m < startup_bars). Mirrors
        # S5's E.4 fix; S8 has no verify gate at all. (2026-07-10)
        try:
            verify_all_initialized(self._registry)
            log.info("[SL-08] preload complete; %d indicators verified",
                     sum(1 for _ in self._registry.items()))
        except IndicatorHealthError as e:
            log.warning(
                "[SL-08] preload complete with under-warmed indicators; the "
                "per-symbol warmup gate will block them until ready: %s", e
            )

    # ── Phase 3c PG-8: PG-primary realized-PnL gate for daily-kill ────────

    def _daily_kill_equity(self) -> float:
        """current_equity = initial_equity + today_realized_pnl (PG-primary).

        Mirrors SL-11 ElliotV5HO_30m_NT.py:408-450. Falls back to
        initial_equity on PG outage or any exception so a broken
        realized-PnL read never crashes the entry path.
        """
        try:
            today_realized = get_strategy_realized_pnl_today(
                self, getattr(self, "_pg", None),
            )
        except Exception as exc:
            log.warning(
                "[SL-08] _daily_kill_equity: realized-PnL read failed "
                "(%s); falling back to initial_equity floor", exc,
            )
            today_realized = 0.0
        return float(self.cfg.initial_equity) + float(today_realized)

    # ── Phase 3c PG-6: HI-5 preflight + L3 SDK bootstrap ──────────────────

    def _fetch_bnb_burn_status(self) -> dict:
        """Zero-arg fetcher for HI-5 boot_checks preflight.

        In demo/testnet mode (STRATEGY_MODE != "live") returns the safe
        stub — Binance SAPI endpoints are unreachable with demo
        credentials anyway. Also returns the stub if cfg.dry_run /
        cfg.paper_mode is set (belt-and-braces for non-compose runs
        without STRATEGY_MODE). In live mode (STRATEGY_MODE=live and
        neither yaml-level flag set) raises NotImplementedError until
        Phase 3.1.17 wires NT-core's signed BinanceHttpClient. Pattern
        mirrors S3 (MacheteV8b_NT.py:1019-1036).

        Note: cfg.dry_run alone is unreliable here because run.py:660
        overrides strategy_config_dict["dry_run"] with the CLI --dry-run
        flag, which the compose overlays do NOT pass (only --demo).
        STRATEGY_MODE is the canonical container-side discriminator.
        """
        import os
        if os.environ.get("STRATEGY_MODE", "demo") != "live":
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        if self.cfg.dry_run or self.cfg.paper_mode:
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        raise NotImplementedError(
            "SL-08 live Binance HTTP client not wired yet — Phase 3.1.17 "
            "epic retires strategies/shared/signing.py for NT-core's "
            "BinanceHttpClient. Implement signed GET /sapi/v1/bnbBurn/status "
            "before flipping dry_run=False AND paper_mode=False."
        )

    # ── RC-004: cross-view reconciliation health ──────────────────────────
    #
    # Surfaces the captured S4 divergence (venue HUSDT 578 reconciled under
    # the venue-form/-000 ghost id while the durable ledger row id=61 carries
    # the canonical S4-RALLI-HUSDT-PERP-8-LONG) as an explicit health state in
    # the heartbeat file + a loud WARN. NO entry/exit behaviour is changed —
    # this is observability only. The pure comparison lives in
    # strategies/shared/recon_health.py (unit-proven from forensic fixtures);
    # RC-005 generalises the same helper across the fleet.

    @staticmethod
    def _pos_direction(pos) -> str:
        # R2 audit R2-1: delegate to the duck-typed classifier (is_short /
        # signed_qty) — str(pos.side) yields the enum value, not "SHORT".
        return recon_health.direction_of(pos)

    def _gather_cache_positions(self, db_rows: list) -> list[dict]:
        """Cache view: this strategy's open positions plus any NON-CANONICAL
        (ghost / -000 / -EXTERNAL) claims sitting on one of this strategy's
        *db-open* symbols.

        RC-004 R1 audit M2: the global scan is restricted to positions whose
        id does NOT carry this strategy's canonical prefix — i.e. genuine
        ghost claims — so a legitimately-owned position (this or any other
        strategy in the node) is never mis-attributed as a ghost. Combined
        with the db-symbol scoping this targets exactly the captured ``-000``
        ghost-claim pattern.
        """
        prefix = self.cfg.position_id_prefix.rstrip("-").upper()
        out: list[dict] = []
        seen: set[str] = set()
        try:
            for pos in self.cache.positions_open(strategy_id=self.id):
                seen.add(str(pos.id))
                out.append({
                    "position_id": str(pos.id),
                    "symbol": pos.instrument_id.symbol.value,
                    "direction": self._pos_direction(pos),
                    "qty": abs(float(pos.quantity)),
                })
        except Exception:  # pragma: no cover - cache always present at runtime
            return out

        db_syms = {recon_health.default_base_symbol(r[0]) for r in db_rows}
        if not db_syms:
            return out
        try:
            for pos in self.cache.positions_open():
                pid = str(pos.id)
                if pid in seen or pid.upper().startswith(prefix):
                    continue  # already counted, or a legitimately-owned pos
                base = recon_health.default_base_symbol(pos.instrument_id.symbol.value)
                if base in db_syms:
                    out.append({
                        "position_id": pid,
                        "symbol": pos.instrument_id.symbol.value,
                        "direction": self._pos_direction(pos),
                        "qty": abs(float(pos.quantity)),
                    })
        except Exception:  # pragma: no cover
            pass
        return out

    # Consecutive degraded periodic computes required before the loud WARN.
    _RECON_WARN_STREAK = 2

    def _compute_recon_state(self) -> dict:
        """Recompute + cache the cache/venue/DB reconciliation health.

        Loud-WARNs only after _RECON_WARN_STREAK consecutive degraded periodic
        computes (H2 audit fix — suppress reconciliation/open-window blips) and
        only once per degraded episode; logs a recovery INFO when it clears.
        """
        db_rows = self._fetch_pg_open_trade_rows()
        cache_positions = self._gather_cache_positions(db_rows)
        recon = recon_health.compute_recon_state(
            cache_positions,
            # carry direction (r[1]) so a cache LONG vs ledger SHORT is not
            # cancelled out (C2 audit fix).
            [{"symbol": r[0], "direction": r[1], "qty": r[3]} for r in db_rows],
            self.cfg.position_id_prefix,
        )
        self._last_recon = recon
        if recon["recon_state"] == recon_health.STATE_DEGRADED:
            self._recon_degraded_streak += 1
            if self._recon_degraded_streak >= self._RECON_WARN_STREAK and not self._recon_warned:
                log.warning(
                    "[RC-004] S4 recon DEGRADED — cache/venue/DB disagree (%d "
                    "mismatch(es)) across %d consecutive checks; container "
                    "stays healthy, manual reconciliation may be required: %s",
                    len(recon["mismatches"]), self._recon_degraded_streak,
                    recon["mismatches"],
                )
                self._recon_warned = True
        else:
            self._recon_degraded_streak = 0
            if self._recon_warned:
                log.info("[RC-004] S4 recon RECOVERED — cache/venue/DB agree again.")
                self._recon_warned = False
        return recon

    def _write_health(self, *, recompute: bool) -> None:
        """Write the structured health document (RC-005) into the heartbeat
        file. ``recompute`` recomputes the recon state (periodic NUI path); the
        bar path reuses the cached value.

        RC-005 R1 audit F2: the WHOLE body is wrapped — this is called from
        on_bar (the trading hot path, whose caller does NOT wrap it). An
        observability gather/serialise error must NEVER propagate into the bar
        handler; on any failure fall back to the minimal liveness write so the
        container healthcheck still sees a fresh ts.
        """
        try:
            recon = self._compute_recon_state() if recompute else self._last_recon
            db_writer_ok = getattr(getattr(self, "_pg", None), "connected", None)
            _heartbeat(self._health.snapshot(
                ts=_time.time(), recon=recon, db_writer_ok=db_writer_ok))
        except Exception:
            _heartbeat()  # liveness must survive any health-gather failure

    def _nui_heartbeat(self, _) -> None:
        """Periodic heartbeat callback scheduled by init_nui_and_pg.

        Reports equity / open PnL / position count / drawdown to NUI.
        Exceptions are swallowed — heartbeat crash would kill the strategy.
        """
        # Liveness file write — decoupled from bar flow so the 600s container
        # healthcheck stays green even when universe is empty and only BTC 1h
        # bars (3600s interval) reach on_bar. RC-004: also recompute + embed
        # the cross-view recon health here (this path already touches PG).
        try:
            self._write_health(recompute=True)
        except Exception:
            _heartbeat()  # liveness must never be lost to a recon error
        try:
            self._nui_client.poll(
                equity=get_strategy_equity(self),
                open_pnl=get_strategy_open_upnl_from_pg(self),
                open_positions=self._count_open_positions(),
                drawdown_pct=0.0,
            )
            # RC-005: last bridge poll succeeded (also clears any stale error).
            self._health.record_poll_ok()
        except Exception as exc:
            # RC-005: bridge poll failed → bridge_connected="down" + record the
            # critical error string for the structured health doc.
            self._health.record_poll_error(exc)

    def _run_pg6_bootstrap(self) -> None:
        """HI-5 BNB-burn preflight + L3 SDK bootstrap (Phase 3c PG-6).

        Ordering: assert_bnb_burn_disabled → init_nui_and_pg →
        register_force_exit_callback. Mirrors SL-11 _run_pg6_bootstrap.
        """
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

    # ── L1 event hooks (Phase 3c PG-5 + PG-7) ────────────────────────────
    #
    # Each hook calls super().on_order_* to chain OrderLifecycleMixin
    # structured logging BEFORE the L2 action. Mirrors SL-11 pattern at
    # ElliotV5HO_30m_NT.py:574-599.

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
            # P7-L + P7-M R1-H3: read sym via .get() (read-only) and clear
            # the retry counter for the symbol before delegating to
            # handle_exit_fill. The pop-vs-get ordering is benign either
            # way (counter clear is idempotent), but reading via .get()
            # before handle_exit_fill pops the coid keeps the invariant
            # explicit. A successful exit fill means the close path
            # worked; subsequent rejection cycles for this symbol must
            # start from retry=0.
            sym = self._pending_exit_ctx.get(coid)
            if sym is not None:
                self._pending_exit_retries.pop(sym, None)
            fill_handlers.handle_exit_fill(self, event)

    def on_order_rejected(self, event) -> None:
        # B-007: mixin logged the WARNING denial line then chained super();
        # OrderLogService now emits the (byte-identical) line, super()→Strategy.
        self._order_log.log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)
        self._dispatch_order_failure(event)

    def on_order_denied(self, event) -> None:
        # P7-L R1-fix-B2: OrderDenied (RiskEngine local reject) is a
        # distinct event from OrderRejected (venue reject) per NT-core
        # trading/strategy.pyx:1928-1942 routing. The shared handle_rejection
        # accepts Union[OrderRejected, OrderDenied] (fill_handlers.py:482),
        # but our exit-side handling needs to route the same way for both —
        # otherwise a denied reduce-only exit (e.g. risk/engine.pyx:430-435
        # "Reduce only order would increase position") leaks _pending_exit_ctx
        # and never resets the retry counter.
        #
        # B-007 / H5: pre-migration the mixin's on_order_denied emitted a WARNING
        # denial line then chained super(); S4 ALSO ran its own
        # _dispatch_order_failure cleanup (the on_order_denied/on_order_rejected
        # symmetry — distinct from S5, which had no shadow cleanup for denied).
        # Both halves preserved: OrderLogService emits the byte-identical denial
        # line, super()→Strategy, then the S4-specific dispatch runs as before.
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)
        self._dispatch_order_failure(event)

    def _dispatch_order_failure(self, event) -> None:
        """P7-L R1-fix-B2+B3: shared dispatch for OrderRejected + OrderDenied.

        Three-way routing:
          1. coid in ``self._pending_exit_ctx``        → ``_handle_exit_rejection``
             (reduce-only retry policy + _close_position fallback).
          2. coid in ``self._hard_floor_stops`` values → ``_handle_hard_floor_rejection``
             (silent-success on FLAT cache; operator alert if cache still open).
          3. otherwise                                 → shared
             ``fill_handlers.handle_rejection`` (entry-side path).
        """
        coid_value = event.client_order_id.value

        if coid_value in self._pending_exit_ctx:
            self._handle_exit_rejection(event)
            return

        # B3: hard-floor stop coids live in _hard_floor_stops[position_key]
        # (shared/hard_floor_stop.py:163), NOT in _pending_exit_ctx. A reject
        # here usually means the position closed elsewhere and the stale
        # stop is now redundant. ClientOrderId comparison via .value.
        hard_floor_stops = getattr(self, "_hard_floor_stops", {})
        floor_keys = [
            k for k, v in hard_floor_stops.items()
            if getattr(v, "value", str(v)) == coid_value
        ]
        if floor_keys:
            self._handle_hard_floor_rejection(event, floor_keys[0])
            return

        from strategies.shared import fill_handlers
        fill_handlers.handle_rejection(self, event)

    def _handle_exit_rejection(self, event) -> None:
        """P7-L exit-rejection handler with reduce-only family awareness.

        Decision tree for a rejected (or denied) exit order:

          1. If reason is reduce-only family (Binance -2022 / -2024 / -4028,
             OR a RiskEngine plain-text "Reduce only order…" deny picked
             up by the B9 classifier substring fallback):
             a. If cache shows position FLAT → silent success (venue
                already closed; race is resolved). Reset retry counter.
                No operator alert — venue resolved cleanly.
             b. Else (cache shows position still open):
                - Increment per-symbol retry counter.
                - On retry==1 → emit ``notify_rejection`` so operator
                  sees the FIRST rejection. Retry==2 suppresses the
                  alert to avoid Telegram spam during cascading storms.
                - If counter < 3 → log WARN, clean up coid; let next bar's
                  exit logic re-attempt.
                - If counter == 3 → emit ``notify_rejection`` again and
                  fall back to ``self._close_position`` (S4's own helper
                  which calls ``register_pending_exit`` so the OrderFilled
                  routes through ``handle_exit_fill`` — closes R1-fix-A1
                  orphan-coid bug). Reset counter. On exception, a
                  defensive state-cleanup block resets ``st.entry_price``
                  + ``position_id`` to prevent the phantom-open state
                  surfaced by R1-fix-A4. If ``st.entry_price`` is None at
                  this point (state cleared by another path), B8 falls
                  through to NT-core ``self.close_position(position)`` to
                  avoid leaving the position orphan-open at the venue.

          2. Non-reduce-only exit rejection → emit ``notify_rejection``
             (operator visibility on a different rejection class) +
             log WARN + clean up coid; let next bar's exit logic decide.

        Always clears the rejected coid from pending-exit context. State on
        ``self._states[sym]`` is intentionally preserved when the cache
        shows the position still open, so the next bar's exit-decision
        logic can re-attempt cleanly.

        **Invariant (P7-M R1-M1):** The retry counter is keyed by symbol,
        not by coid. S4's exit submission is single-exit-per-symbol per
        the call site at ``_close_position:907-921`` — the existing
        ``if position is not None and not position.is_closed:`` check
        plus the ``cancel_hard_floor_stop`` running first ensure that at
        most ONE exit coid for a given symbol is in flight at a time. The
        counter therefore safely aggregates rejections per logical
        position. If S4 were ever to support concurrent dual-direction
        exits (e.g. HEDGING with simultaneous LONG and SHORT closes), the
        counter scheme would need refinement to per-coid keying.
        """
        from strategies._binance_error_classifier import classify, notify_rejection

        coid = event.client_order_id.value
        reason = getattr(event, "reason", "unknown")
        sym = self._pending_exit_ctx.pop(coid, None)
        if sym is None:
            log.warning(
                f"[P7-L] exit rejection for coid={coid} but no symbol in "
                f"pending-exit context; reason={reason!r}"
            )
            return

        classified = classify(reason)
        nui_strategy_id = self.cfg.nui_strategy_id

        if classified.event_type == "REDUCE_ONLY_REJECTED":
            st = self._states.get(sym)
            position = None
            if st is not None and st.position_id is not None:
                try:
                    position = self.cache.position(st.position_id)
                except Exception:
                    position = None

            if position is None or position.is_closed:
                log.info(
                    f"[P7-L] {sym} reduce-only rejection (code={classified.code}) "
                    f"resolved by FLAT cache; position closed cleanly, "
                    f"retries reset"
                )
                self._pending_exit_retries.pop(sym, None)
                # P7-M A3 LOW: direct pop instead of clear_pending_order(coid).
                # The mixin helper pops both _pending_entry_ctx AND
                # _pending_exit_ctx; NT-core's coid uniqueness contract
                # (factories.pyx:156-176 + strategy.pyx:865-869 duplicate-
                # deny) prevents the two dicts from ever containing the
                # same key, so touching entry_ctx is benign but the direct
                # pop expresses intent cleanly. The early pop at the top
                # of this handler already cleared this entry; this is a
                # defensive idempotent.
                self._pending_exit_ctx.pop(coid, None)
                return

            retries = self._pending_exit_retries.get(sym, 0) + 1
            self._pending_exit_retries[sym] = retries

            # B4: notify operator on retry==1 (first rejection in cycle)
            # and on retry==3 (fallback boundary). Skip retry==2 to avoid
            # alert spam during cascading storms.
            if retries == 1:
                notify_rejection(event, strategy_id=nui_strategy_id)

            log.warning(
                f"[P7-L] {sym} reduce-only rejection (code={classified.code}) "
                f"retry {retries}/3 — cache shows position still open; "
                f"next bar will re-attempt close"
            )

            if retries >= 3:
                log.warning(
                    f"[P7-L] {sym} 3 consecutive reduce-only rejections — "
                    f"falling back to _close_position(reason=p7l_fallback_retry_exhausted)"
                )
                notify_rejection(event, strategy_id=nui_strategy_id)

                # R2-fix-B8: _close_position early-returns silently if
                # st.entry_price is None (line 882-883), which can happen
                # when a parallel path cleared the state (P7-E reject path,
                # sidecar reconciler, stop-fill). In that case we'd silent-
                # no-op and leave the position orphan-open at the venue.
                # Defensive branch: when state was cleared by another path
                # but cache still shows position open, use NT-core's
                # close_position directly to avoid the stuck-open scenario.
                # Accept the known-orphan live_trades row (operator-recoverable).
                #
                # P7-M R3-B-1: the `st is None` half of this disjunction is
                # defensive dead code in production. The retry-counter
                # branch is only reachable when `position is not None`
                # (line 530 returns early otherwise), and `position` was
                # only assigned when `st is not None and st.position_id is
                # not None`. So `st is None` here implies a concurrent
                # `_states.pop(sym)` between the early `_pending_exit_ctx.pop`
                # and the retry==3 check — currently impossible in S4's
                # single-threaded event loop. Kept for defensive depth.
                if st is None or st.entry_price is None:
                    log.error(
                        f"[P7-L] {sym} retry==3 BUT st.entry_price is None — "
                        f"state was cleared by another path. Falling through to "
                        f"NT-core close_position(position) to avoid orphan-open "
                        f"at venue. NOTE: resulting live_trades row may be orphan; "
                        f"manual reconciliation may be required."
                    )
                    try:
                        self.close_position(position)
                    except Exception as exc:
                        log.error(
                            f"[P7-L] {sym} NT-core close_position fallback "
                            f"raised: {exc!r}; manual operator action required"
                        )
                    self._pending_exit_retries.pop(sym, None)
                    # P7-M A3 LOW: see explanation at the FLAT silent-success
                    # branch above — direct pop, not clear_pending_order.
                    self._pending_exit_ctx.pop(coid, None)
                    return

                # B1: use S4's own _close_position helper. It calls
                # register_pending_exit BEFORE submit_order, so the
                # resulting OrderFilled lands in `coid in _pending_exit_ctx`
                # branch of on_order_filled and routes through
                # handle_exit_fill (cancel_hard_floor_stop + detach_metadata
                # + log_trade_close all run). Also unconditionally clears
                # st state at lines 922-926 — closes R1-fix-A4.
                latest_mark = (
                    self._latest_mark.get(sym)
                    or (st.entry_price if st is not None else None)
                    or 0.0
                )
                # R2-fix-B10: snapshot _pending_exit_ctx BEFORE the call so
                # that, if _close_position raises AFTER register_pending_exit
                # but BEFORE submit_order completes, we can pop the orphan
                # close_coid from _pending_exit_ctx in the except block.
                # Without this, a NUI bridge / NT-core validation error mid-
                # submit would leak the coid forever.
                exit_ctx_before = set(self._pending_exit_ctx.keys())
                try:
                    self._close_position(
                        canon=sym, st=st,
                        reason="p7l_fallback_retry_exhausted",
                        exit_price=float(latest_mark),
                    )
                except Exception as exc:
                    log.error(
                        f"[P7-L] {sym} _close_position fallback raised: "
                        f"{exc!r}; defensively clearing state to avoid "
                        f"phantom-open; manual operator action may be required"
                    )
                    # B7: defensive state cleanup if fallback raises.
                    # _close_position normally clears these at lines 922-926;
                    # if it raised before reaching that block, state would
                    # stay populated → next bar's _close_position silent-skip
                    # → phantom-open. Mirror lines 922-926 cleanup defensively.
                    if st is not None:
                        st.entry_price = None
                        st.entry_tag = ""
                        st.entry_bar_count = 0
                        st.position_id = None
                    # R2-fix-B10: pop any orphan close_coid registered by
                    # _close_position before the raise. Without this, the
                    # next bar's on_order_filled for an unrelated coid would
                    # see a polluted _pending_exit_ctx, and the orphan would
                    # never be reaped.
                    for orphan_coid in set(self._pending_exit_ctx.keys()) - exit_ctx_before:
                        self._pending_exit_ctx.pop(orphan_coid, None)
                        log.warning(
                            f"[P7-L] {sym} popped orphan close_coid "
                            f"{orphan_coid} from _pending_exit_ctx after "
                            f"fallback raise"
                        )
                self._pending_exit_retries.pop(sym, None)

            # P7-M A3 LOW: direct pop (see FLAT branch above for rationale).
            self._pending_exit_ctx.pop(coid, None)
            return

        # B4: notify operator on non-reduce-only exit rejections too —
        # different rejection class but still operator-actionable.
        notify_rejection(event, strategy_id=nui_strategy_id)
        # P7-M R1-H4: when classifier could not parse a Binance code from
        # the reason text (tier == 0), log the raw reason rather than
        # "code=0" which is operator-hostile and unactionable.
        if classified.tier == 0:
            log.warning(
                f"[P7-L] {sym} exit rejection with unparseable reason: "
                f"{reason!r}; coid cleared"
            )
        else:
            log.warning(
                f"[P7-L] {sym} exit rejection (code={classified.code}): "
                f"{classified.summary or reason!r}"
            )
        # P7-M A3 LOW: direct pop (see FLAT branch above for rationale).
        self._pending_exit_ctx.pop(coid, None)

    def _handle_hard_floor_rejection(self, event, position_key: str) -> None:
        """P7-L R1-fix-B3: handler for hard-floor stop coid rejections.

        Hard-floor stops live in ``strategy._hard_floor_stops[position_key]``
        (set by ``shared/hard_floor_stop.py:163``), NOT in
        ``_pending_exit_ctx``. A rejection on a hard-floor stop coid
        typically means:
          (a) The position closed via another path (manual close, ROI exit,
              strategy close) and the venue rejected the stale stop.
          (b) The stop is structurally broken (instrument filter, etc.).

        Behaviour:
          - Reduce-only family rejection + cache shows position FLAT (or
            absent) → silent success: pop stop entry, log INFO, no
            operator alert (lifecycle event, not a bug).
          - Reduce-only family rejection + cache shows position still open
            → log WARN + ``notify_rejection`` (stop is rejecting while
            position is real — surface to operator).
          - Non-reduce-only rejection → log WARN + ``notify_rejection`` +
            pop stop entry (structurally broken stop).
        """
        from strategies._binance_error_classifier import classify, notify_rejection

        coid = event.client_order_id.value
        reason = getattr(event, "reason", "unknown")
        classified = classify(reason)
        nui_strategy_id = self.cfg.nui_strategy_id

        # Resolve cache position from any _SymState matching position_key.
        # position_key is the venue-form symbol per shared/hard_floor_stop.py
        # registration site. P7-M R2 D-1: distinguish "cache lookup failed"
        # from "cache shows position FLAT" so the resulting log line tells
        # the operator which branch fired.
        position = None
        cache_lookup_failed = False
        for sym, st in self._states.items():
            floor_key = (
                st.instrument_id.symbol.value
                if st.instrument_id is not None
                else sym
            )
            if floor_key == position_key and st.position_id is not None:
                try:
                    position = self.cache.position(st.position_id)
                except Exception as exc:
                    position = None
                    cache_lookup_failed = True
                    log.warning(
                        f"[P7-L] hard-floor cache lookup failed for "
                        f"{position_key} pid={st.position_id}: {exc!r}; "
                        f"treating as FLAT for cleanup"
                    )
                break

        if classified.event_type == "REDUCE_ONLY_REJECTED":
            if position is None or position.is_closed:
                if cache_lookup_failed:
                    log.info(
                        f"[P7-L] hard-floor stop {position_key} (coid={coid}) "
                        f"rejected with code={classified.code}; cache lookup "
                        f"errored (treated as FLAT) — silent cleanup"
                    )
                else:
                    log.info(
                        f"[P7-L] hard-floor stop {position_key} (coid={coid}) "
                        f"rejected with code={classified.code}; cache shows "
                        f"position FLAT — silent cleanup"
                    )
                getattr(self, "_hard_floor_stops", {}).pop(position_key, None)
                return
            log.warning(
                f"[P7-L] hard-floor stop {position_key} (coid={coid}) "
                f"rejected with code={classified.code} but cache shows "
                f"position STILL OPEN — investigate; stop entry preserved "
                f"so cancel_hard_floor_stop can clean up later"
            )
            notify_rejection(event, strategy_id=nui_strategy_id)
            return

        log.warning(
            f"[P7-L] hard-floor stop {position_key} (coid={coid}) "
            f"non-reduce-only rejection (code={classified.code}): "
            f"{classified.summary or reason!r}"
        )
        notify_rejection(event, strategy_id=nui_strategy_id)
        getattr(self, "_hard_floor_stops", {}).pop(position_key, None)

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

    # ── Bar dispatch ──────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        # RC-005: record data freshness per subscribed bar-type (epoch sec).
        self._health.record_bar(bar.bar_type, bar.ts_event / 1e9)
        # RC-004: cheap path — reuse the recon state cached by the periodic
        # NUI heartbeat (no PG/cache scan on the bar hot path).
        self._write_health(recompute=False)
        self._sl_current_bar_ts_ns = bar.ts_event
        # PG-8: PG-primary realized PnL source (durable across restarts).
        _rolled = self._daily_pnl_kill_check_reset(current_equity=self._daily_kill_equity())
        # F-002: on a UTC day-rollover the baseline was re-anchored to current
        # equity — persist the new day baseline so a later intraday restart
        # reloads it (flag-gated; inert until Re-Arm).
        if _rolled and self.cfg.risk_state_persistence_enabled:
            save_peak(self.cfg.nui_strategy_id, self._today_baseline_equity)

        bt = bar.bar_type
        if self._btc_bar_type_1h is not None and bt == self._btc_bar_type_1h:
            self._on_btc_1h(bar)
            return
        raw = bt.instrument_id.symbol.value.replace("-PERP", "")
        if not raw.endswith("USDT"):
            return
        base = raw[:-4]
        canon = _FR.get(base, base)
        st = self._states.get(canon)
        if st is None:
            return
        if bt == st.bar_type_5m:
            self._on_pair_5m(canon, st, bar)

    def _on_btc_1h(self, bar: Bar) -> None:
        self._update_btc_1h(close=float(bar.close),
                            high=float(bar.high), low=float(bar.low))

    def _on_pair_5m(self, canon: str, st: _SymState, bar: Bar) -> None:
        if canon not in self._first_bar_ts:
            self._first_bar_ts[canon] = int(bar.ts_event)
        self._update_pair_5m(
            canon, st,
            o=float(bar.open), h=float(bar.high), l=float(bar.low),
            c=float(bar.close), v=float(bar.volume),
            bar_ts_ns=int(bar.ts_event),
        )

    # ── Update primitives (shared by live + preload) ──────────────────────

    def _update_btc_1h(self, *, close: float, high: float, low: float) -> None:
        self._sl_on_btc_bar(high=high, low=low)
        self._btc_sma_buf.append(close)
        if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
            self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars

    def _update_pair_5m(
        self, canon: str, st: _SymState,
        *, o: float, h: float, l: float, c: float, v: float,
        bar_ts_ns: int = 0,
    ) -> None:
        self._process_5m_bar(canon, st, o, h, l, c, v, bar_ts_ns=bar_ts_ns)

    # ── 5m signal logic ──────────────────────────────────────────────────

    def _process_5m_bar(
        self, canon: str, st: _SymState,
        o: float, h: float, l: float, c: float, v: float,
        *, bar_ts_ns: int = 0,
    ) -> None:
        inds = st.indicators
        # Update indicators. NT-core EMA/SMA/HMA take close; RSI takes close;
        # EWO takes (close, low) — prev_low-divisor variant per P7-F
        # (2026-06-07), aligning LIVE with the canonical strategy_league
        # NT-V3 backtest at research_NTC/.../RalliV1_NT.py:362 which
        # divides by the previous bar's low.
        inds["ema_buy_5m"].update_raw(c)
        inds["ema_sell_5m"].update_raw(c)
        inds["ema_50_5m"].update_raw(c)
        inds["ema_100_5m"].update_raw(c)
        inds["ema_200_5m"].update_raw(c)
        inds["hma_50_5m"].update_raw(c)
        inds["sma_9_5m"].update_raw(c)
        inds["rsi_14_5m"].update_raw(c)
        inds["rsi_4_5m"].update_raw(c)
        inds["rsi_20_5m"].update_raw(c)
        inds["ewo_5m"].update(close=c, low=l)
        st.bar_count_5m += 1
        st.quote_vol_buf.append(c * v)

        if self._preloading:
            return

        # Exit checks
        if st.entry_price is not None:
            bars_held = st.bar_count_5m - st.entry_bar_count
            # NT-core RSI returns [0,1]; SLBT thresholds are canonical [0,100].
            exit_reason = evaluate_exit(
                close=c,
                entry_price=st.entry_price,
                bars_held=bars_held,
                ema_sell=inds["ema_sell_5m"].value if inds["ema_sell_5m"].initialized else c,
                ema_100=inds["ema_100_5m"].value if inds["ema_100_5m"].initialized else c,
                hma_50=inds["hma_50_5m"].value if inds["hma_50_5m"].initialized else c,
                sma_9=inds["sma_9_5m"].value if inds["sma_9_5m"].initialized else c,
                rsi_14=inds["rsi_14_5m"].value * 100.0,
                rsi_4=inds["rsi_4_5m"].value * 100.0,
                rsi_20=inds["rsi_20_5m"].value * 100.0,
                high_offset=self.cfg.high_offset,
                high_offset_2=self.cfg.high_offset_2,
                stoploss=self.cfg.stoploss,
                custom_sl_bars=self.cfg.custom_sl_bars,
                custom_sl_profit=self.cfg.custom_sl_profit,
                custom_sl_value=self.cfg.custom_sl_value,
                roi_table=self._roi_table,
            )
            if exit_reason is not None:
                self._close_position(canon, st, reason=exit_reason, exit_price=c)
                return

        # Entry checks
        if st.entry_price is not None:
            return
        if st.bar_count_5m < self.cfg.startup_bars:
            return
        if not self._all_5m_indicators_ready(inds):
            return

        # G1 / G9 / RC1
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return
        if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar_ts_ns):
            return

        blocked, reason = self._sl_entry_blocked(canon)
        if blocked:
            log.debug("[SL-08] %s entry blocked: %s", canon, reason)
            return
        if self._daily_pnl_kill_blocks_entry(self._daily_kill_equity()):
            return
        if self._count_open_positions() >= self.cfg.max_open_trades:
            return

        if self._entries_paused():
            log.debug("[SL-08] %s entry skip — entries paused by operator", canon)
            return

        tag = evaluate_entry(
            close=c,
            ema_buy=inds["ema_buy_5m"].value,
            ema_sell=inds["ema_sell_5m"].value,
            ema_100=inds["ema_100_5m"].value,
            sma_9=inds["sma_9_5m"].value,
            ewo=inds["ewo_5m"].value,
            rsi_14=inds["rsi_14_5m"].value * 100.0,
            rsi_4=inds["rsi_4_5m"].value * 100.0,
            low_offset=self.cfg.low_offset,
            low_offset_2=self.cfg.low_offset_2,
            high_offset=self.cfg.high_offset,
            ewo_high=self.cfg.ewo_high,
            ewo_high_2=self.cfg.ewo_high_2,
            ewo_low=self.cfg.ewo_low,
            rsi_buy=self.cfg.rsi_buy,
            rsi_buy_2=self.cfg.rsi_buy_2,
        )
        if tag is not None:
            self._open_position(canon, st, entry_tag=tag, entry_price=c)

    # ── Gates (port-level, mirror SL-11 pattern) ─────────────────────────

    def _entries_paused(self) -> bool:
        nui_client = getattr(self, "_nui_client", None)
        return bool(nui_client is not None and getattr(nui_client, "is_paused", False))

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _SymState) -> bool:
        """SL-08 G9: 30-day buffer (8640 5m bars) projected to 1-day notional
        via /288. Requires >= 288 samples (1 day) before evaluating."""
        buf = st.quote_vol_buf
        if len(buf) < 288:
            return True
        projection = sum(buf) / (len(buf) / 288.0)
        return projection >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_event_ns: int) -> bool:
        first = self._first_bar_ts.get(canon)
        if first is None or ts_event_ns == 0:
            return True
        min_age_ns = self.cfg.min_history_months * 30 * 86400 * 1_000_000_000
        return ts_event_ns >= first + min_age_ns

    def _all_5m_indicators_ready(self, inds: dict) -> bool:
        return all(
            inds[k].initialized
            for k in (
                "ema_buy_5m", "ema_sell_5m", "ema_50_5m", "ema_100_5m",
                "ema_200_5m", "hma_50_5m", "sma_9_5m",
                "rsi_14_5m", "rsi_4_5m", "rsi_20_5m", "ewo_5m",
            )
        )

    def _count_open_positions(self) -> int:
        pending_entries = len(getattr(self, "_pending_entry_ctx", {}))
        try:
            return len(self.cache.positions_open(strategy_id=self.id)) + pending_entries
        except Exception:
            return sum(
                1 for st in self._states.values() if st.entry_price is not None
            )

    # ── Order routing ────────────────────────────────────────────────────

    def _open_position(
        self, canon: str, st: _SymState, *, entry_tag: str, entry_price: float,
    ) -> None:
        reservation_mode = configured_capital_reservation_mode()
        if reservation_mode != "off" and not (self.cfg.paper_mode or self.cfg.dry_run):
            if st.instrument_id is None:
                log.error("[SL-08] %s OPEN aborted: instrument_id unset", canon)
                return
            instrument = self.cache.instrument(st.instrument_id)
            if instrument is None:
                log.error("[SL-08] %s OPEN aborted: instrument missing", canon)
                return
            multiplier = (
                (Decimal("1") - Decimal(str(self.cfg.fee)))
                / Decimal(str(max(self.cfg.max_open_trades, 1)))
            )
            legacy_raw = (
                self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)
                * (1.0 - self.cfg.fee)
                / entry_price
            )
            try:
                legacy_qty = instrument.make_qty(legacy_raw)
            except Exception as exc:
                log.error("[SL-08] %s OPEN qty conversion failed: %s", canon, exc)
                return
            accounted = _prepare_accounted_entry_order(
                self,
                instrument_id=st.instrument_id,
                instrument=instrument,
                legacy_quantity=legacy_qty,
                price=entry_price,
                multiplier=multiplier,
            )
            if accounted is None:
                return
            order, params = accounted
            next_sequence = st.entry_sequence + 1
            pid = build_hedging_position_id(
                self.cfg.position_id_prefix.rstrip("-"),
                st.instrument_id.symbol.value,
                next_sequence,
                PositionSide.LONG,
            )
            coid = order.client_order_id.value
            self.register_pending_entry(coid, S4EntryMetadata(
                entry_tag=entry_tag,
                entry_price=entry_price,
                size_usdt=float(order.quantity) * entry_price,
                entry_bar_count=st.bar_count_5m,
                direction="long",
                entry_time_ns=int(self.clock.timestamp_ns()),
                canon=canon,
            ))
            st.entry_price = entry_price
            st.entry_tag = entry_tag
            st.entry_bar_count = st.bar_count_5m
            st.entry_sequence = next_sequence
            st.position_id = pid
            try:
                self.submit_order(order, position_id=pid, params=params)
            except Exception as exc:
                self._on_entry_rejected(
                    coid,
                    reason=f"synchronous submit failure: {type(exc).__name__}",
                )
                self.clear_pending_order(coid)
                log.error(
                    "[SL-08] %s OPEN submit failed synchronously: %s",
                    canon,
                    exc,
                )
            return

        st.entry_price = entry_price
        st.entry_tag = entry_tag
        st.entry_bar_count = st.bar_count_5m
        st.entry_sequence += 1
        log.info(
            "[SL-08] %s OPEN tag=%s close=%.6f bar_count=%d (paper=%s dry_run=%s)",
            canon, entry_tag, entry_price, st.bar_count_5m,
            self.cfg.paper_mode, self.cfg.dry_run,
        )
        if self.cfg.paper_mode or self.cfg.dry_run:
            return
        if st.instrument_id is None:
            log.error("[SL-08] %s OPEN aborted: instrument_id unset", canon)
            return
        instrument = self.cache.instrument(st.instrument_id)
        if instrument is None:
            log.error("[SL-08] %s OPEN aborted: instrument missing", canon)
            return
        qty_usdt = (
            self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)
            * (1.0 - self.cfg.fee)
        )
        qty_raw = qty_usdt / entry_price
        try:
            qty = instrument.make_qty(qty_raw)
        except Exception as exc:
            log.error("[SL-08] %s OPEN qty conversion failed: %s", canon, exc)
            return
        prefix = self.cfg.position_id_prefix.rstrip("-")
        symbol = st.instrument_id.symbol.value
        pid = build_hedging_position_id(prefix, symbol, st.entry_sequence,
                                        PositionSide.LONG)
        st.position_id = pid
        order = self.order_factory.market(
            instrument_id=st.instrument_id,
            order_side=OrderSide.BUY,
            quantity=qty,
            time_in_force=TimeInForce.IOC,
        )
        # Phase 3b: register pending entry BEFORE the order is submitted so
        # the L1 on_order_filled dispatch finds the context already populated.
        coid = order.client_order_id.value
        current_basis = Decimal(str(self.cfg.initial_equity))
        shadow_multiplier = (
            (Decimal("1") - Decimal(str(self.cfg.fee)))
            / Decimal(str(max(self.cfg.max_open_trades, 1)))
        )
        record_shadow_entry_intent(
            self,
            client_order_id=coid,
            instrument_id=str(st.instrument_id),
            side="BUY",
            position_side="LONG",
            desired_quantity=Decimal(str(qty)),
            price_evidence=Decimal(str(entry_price)),
            price_evidence_source="strategy_entry_price",
            current_basis=current_basis,
            current_desired_capital=current_basis * shadow_multiplier,
            shadow_multiplier=shadow_multiplier,
            leverage=None,
            margin_mode=None,
        )
        entry_meta = S4EntryMetadata(
            entry_tag=entry_tag,
            entry_price=entry_price,
            size_usdt=float(qty) * entry_price,
            entry_bar_count=st.bar_count_5m,
            direction="long",
            entry_time_ns=int(self.clock.timestamp_ns()),
            canon=canon,  # P7-E: enable _on_entry_rejected to identify state
        )
        self.register_pending_entry(coid, entry_meta)
        self.submit_order(order, position_id=pid)
        # P7-C (audit 2026-06-04 CRIT-A1): the hard-floor stop is submitted
        # by shared `fill_handlers.handle_entry_fill` on each OrderFilled
        # event (sized to cumulative `position.quantity`, cancel-and-resubmit
        # on each partial). The eager pre-fill submission that used to live
        # here was synchronously denied by RiskEngine (cache position still
        # flat) but left a polluted entry in `_hard_floor_stops[canon]`
        # while the shared handler created a second stop at venue-form
        # `position_key=symbol` — the dual-writer key mismatch was the
        # root cause of the 17%-coverage bug on multi-slice fills (see
        # `project_telegram_killswitch_incident_2026_06_04.md` §11.3).

    def _on_entry_rejected(self, coid: str, *, reason: str = "") -> None:
        """P7-E (2026-06-05): restore ``_states[canon]`` after an entry
        failure (Rejected, Denied, Canceled, or Expired — anything that
        prevents fill).

        ``_open_position`` populates ``st.entry_price`` / ``entry_tag`` /
        ``entry_bar_count`` / ``position_id`` and increments
        ``entry_sequence`` BEFORE ``submit_order`` so that the L1 fill
        dispatch finds a ready-to-use state when the OrderFilled event
        arrives. The cost of that ordering is: if submit triggers a
        failure event (Binance -4131/-2019 rejection, operator cancel,
        IOC expiry, etc.), the populated state stays in place and the
        next-bar signal evaluator sees a phantom open position — entries
        on this symbol are blocked until a manual force-exit or a
        never-arriving hard-stop fires.

        Caller surface: ``shared/fill_handlers.handle_rejection`` AND
        ``handle_cancel_or_expire`` both invoke this hook BEFORE
        ``strategy.clear_pending_order`` so we still have the pending
        meta available to identify the canon. ``reason`` carries the
        Binance failure code or event type name; the default impl
        ignores it but future strategies could discriminate (e.g.
        suppress retry on repeated MARGIN_INSUFFICIENT).

        Sequence handling: ``entry_sequence`` is left MONOTONIC (NOT
        decremented) per operator decision 2026-06-05. Rationale:
        decrementing would re-use the same position_id on the next
        attempt. NT-core dedups by client_order_id at the engine layer
        so a literal "late fill" probably doesn't reach the strategy,
        but any in-flight position_id collision risk is avoided at the
        cost of one wasted sequence number per rejection. Forensic log
        records the wasted number so operators can grep for
        high-rejection-rate symbols.
        """
        meta = self._pending_entry_ctx.get(coid)
        if meta is None:
            return  # exit-coid rejection, or already-cleaned, or unknown
        canon = getattr(meta, "canon", "")
        if not canon:
            # P7-E R1-M1 + R2-M2: legacy meta without canon field. WARN
            # ONCE per strategy lifetime — repeated rejections (e.g.
            # -4131 storm) would otherwise produce 50-200 lines/day per
            # affected symbol.
            if not getattr(self, "_p7e_legacy_meta_warned", False):
                self._p7e_legacy_meta_warned = True
                log.warning(
                    "[P7-E] coid=%s reason=%s — pending meta has no "
                    "canon field; cannot identify _states entry to "
                    "restore. If this strategy was running before P7-E "
                    "shipped, the phantom-state fix does not apply to "
                    "this attempt. Further occurrences suppressed for "
                    "this strategy's lifetime.",
                    coid, reason,
                )
            return
        st = self._states.get(canon)
        if st is None:
            return  # state was torn down — nothing to restore
        if st.entry_price is None:
            return  # already clean — idempotent re-entry into the hook
        prev_seq = st.entry_sequence
        log.info(
            "[P7-E] %s entry failed (reason=%s) coid=%s; restoring "
            "_SymState (entry_price=%.6f tag=%s pid=%s); "
            "entry_sequence %d stays monotonic (one number wasted)",
            canon, reason, coid, st.entry_price, st.entry_tag,
            st.position_id, prev_seq,
        )
        st.entry_price = None
        st.entry_tag = ""
        st.entry_bar_count = 0
        st.position_id = None
        # entry_sequence intentionally NOT decremented — see docstring.

    def _close_position(
        self, canon: str, st: _SymState, *, reason: str, exit_price: float,
    ) -> None:
        if st.entry_price is None:
            return
        pnl_pct = (exit_price - st.entry_price) / st.entry_price
        log.info(
            "[SL-08] %s CLOSE reason=%s entry=%.6f exit=%.6f pnl=%.3f%% bars=%d",
            canon, reason, st.entry_price, exit_price, pnl_pct * 100,
            st.bar_count_5m - st.entry_bar_count,
        )
        if not self.cfg.paper_mode and not self.cfg.dry_run and st.position_id is not None:
            # P7-C / R1-H1: cancel with the venue-form symbol key — the
            # same key the shared `fill_handlers.handle_entry_fill`
            # submits under. Cancelling with the legacy `canon` key
            # silently leaked the live stop on the venue (R1 audit found
            # the leaked stop could trigger against a fast re-entry on
            # the same canon with a different entry_price).
            symbol = (
                st.instrument_id.symbol.value
                if st.instrument_id is not None
                else canon
            )
            cancel_hard_floor_stop(strategy=self, position_key=symbol)
            try:
                position = self.cache.position(st.position_id)
            except Exception:
                position = None
            if position is not None and not position.is_closed:
                close_qty = position.quantity
                # Phase 3b: explicit market(reduce_only=True) to get the coid
                # for register_pending_exit. The NT-Strategy close-position
                # helper mints the close order internally, losing the handle.
                close_order = self.order_factory.market(
                    instrument_id=st.instrument_id,
                    order_side=OrderSide.SELL,
                    quantity=close_qty,
                    time_in_force=TimeInForce.IOC,
                    reduce_only=True,
                    tags=[SAFETY_ORDER_TAG],  # I-1: protective exit must never be throttle-dropped
                )
                close_coid = close_order.client_order_id.value
                self.register_pending_exit(close_coid, symbol)
                self.submit_order(close_order, position_id=st.position_id)
        # I-7 invariant: keep bar_count_5m monotonic.
        st.entry_price = None
        st.entry_tag = ""
        st.entry_bar_count = 0
        st.position_id = None

    # ── PG-13: reconciliation fallback ───────────────────────────────────

    def _fetch_pg_open_trade_rows(self) -> list[tuple[str, str, float, float]]:
        """Best-effort open rows from PG for reconciliation overlay.

        Returns tuples: (symbol, direction, entry_price, qty).
        Falls back to empty list if PG is unavailable.
        """
        pg = getattr(self, "_pg", None)
        if pg is None or not pg.connected:
            return []
        conn = getattr(pg, "_conn", None)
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
                    (self.cfg.nui_strategy_id,),
                )
                rows = cur.fetchall() or []
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return []
        try:
            # psycopg2 opens a transaction even for SELECT. This helper is a
            # read-only reconciliation overlay on the shared NUI PG connection,
            # so rollback ends the transaction without committing unrelated
            # writer state that may ever be present on that connection.
            conn.rollback()
        except Exception:
            pass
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
