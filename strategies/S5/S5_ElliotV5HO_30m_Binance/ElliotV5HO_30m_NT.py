"""ElliotV5HO_30m_NT — NautilusTrader port of SL-11 for slot S5.

Base (B-007, 4th fleet deletion): just ``Strategy``. The former 4-mixin chain
(OrderLifecycle / PositionMetadata / SLGate / DailyPnLKill) is held by
COMPOSITION via the four faithful 1:1 services in strategies/shared/services/;
thin shims under the mixin method/attr names keep S5's call sites + the shared
fill_handlers/entry_finalize callers byte-identical.

Bar streams:
  - BTC 1h           -> macro trend EMAs (Entry 2) + SLGate observe
  - per-pair 1h      -> informative pair trend EMAs (Entry 2)
  - per-pair 5m      -> push to Agg5to30; on 30m completion run signals

Decision flow (per completed 30m bar for a pair):
  1. Update 30m indicators (EMA buy/sell/50/200, RSI, ATR, EWO).
  2. Update ATR%/quote-vol rolling buffers.
  3. If a position is open: peak tracking + evaluate_exit -> close on hit.
  4. If no position: SLGate entry-block check; if open trades < cap and
     daily-kill not blocking, evaluate_entry -> open on hit.
"""
import json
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

from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.seq_recovery import (
    hedging_position_id_parser,
    recover_max_position_id_seq,
)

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

# B-007 (S5, 4th fleet deletion): S5 no longer inherits the 4 shared mixins.
# All four CARRIED BEHAVIOR in S5 (unlike S6/S1V1C/S11 where SLGate + DailyKill
# were dormant) — S5 actively calls the SLGate entry-block / BTC-bar observe and
# the daily-PnL-kill baseline/check/block. They are now held by COMPOSITION via
# the faithful 1:1 services below. The strategy keeps thin shims under the exact
# mixin method/attr names (``_init_order_lifecycle`` / ``_init_metadata_mixin``
# / the metadata surface / ``_sl_*`` / ``_daily_pnl_kill_*``) so S5's own call
# sites AND the fleet-wide shared modules (fill_handlers.py / entry_finalize.py)
# keep working unchanged. Behavior is byte-identical to the pre-migration
# 4-mixin class (proven by the LD-22 parity gate against
# ``_elliotv5ho_30m_v1_frozen.py``). The four mixin modules remain in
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

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
    S5EntryMetadata,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import (
    evaluate_entry,
    evaluate_exit,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
    register_btc_with_registry,
    register_pair_with_registry,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
    dynamic_offset,
    health_ok,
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


# Container healthcheck heartbeat — strategies.d/s5-elliot-v5ho-30m.yml reads
# this file to confirm liveness. Touched on startup and every on_bar.
_HEALTH_FILE = _Path("/tmp/elliotv5ho_30m_health")


def _heartbeat() -> None:
    try:
        _HEALTH_FILE.write_text(str(_time.time()))
    except OSError:
        pass   # tmpfs not mounted (e.g., unit test); don't crash on_bar.


# Symbol mapping for 1000* prefixed pairs (FM == "futures mapping",
# FR == reverse). Identical to SLBT source.
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
    "RATS": "1000RATS", "CAT": "1000CAT",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


@dataclass
class _SymState:
    """Per-canonical-symbol live state. Created lazily on first bar."""
    indicators: dict = field(default_factory=dict)
    agg: Agg5to30 = field(default_factory=Agg5to30)
    atr_pct_buf: deque = field(default_factory=lambda: deque(maxlen=50))
    atr_prev_close: Optional[float] = None
    quote_vol_buf: deque = field(default_factory=lambda: deque(maxlen=48))
    bar_count_30m: int = 0
    instrument_id: Optional[InstrumentId] = None
    bar_type_5m: Optional[BarType] = None
    bar_type_1h: Optional[BarType] = None
    # Position tracking (in addition to NT cache + PositionMetadataMixin)
    entry_price: Optional[float] = None
    peak_price: Optional[float] = None
    entry_bar_count: int = 0
    position_id: Optional[PositionId] = None     # G3.T5 hedge slot tracking
    entry_sequence: int = 0                       # increments per entry for unique pid


_AGG_STATE_KEY = "S5_AGG5TO30"


def _save_aggregators_state(states: dict[str, _SymState]) -> dict[str, bytes]:
    """HI-9: serialize per-symbol Agg5to30 + bar_count_30m for on_save.

    Returns {} when no states are tracked yet (clean cold-start).
    """
    if not states:
        return {}
    payload = {
        sym: {
            "agg": st.agg.to_dict(),
            "bar_count_30m": st.bar_count_30m,
        }
        for sym, st in states.items()
    }
    return {_AGG_STATE_KEY: json.dumps(payload).encode("utf-8")}


def _load_aggregators_state(
    state: dict[str, bytes], destination: dict[str, _SymState]
) -> int:
    """HI-9: restore aggregator state from on_load. Returns count restored.

    Symbols in the saved payload but absent from ``destination`` (e.g. the
    universe shrunk between restarts) are silently dropped.
    """
    raw = state.get(_AGG_STATE_KEY)
    if raw is None:
        return 0
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        log.warning("[S5] failed to decode aggregator state: %s", exc)
        return 0
    restored = 0
    for sym, entry in payload.items():
        st = destination.get(sym)
        if st is None:
            continue  # symbol not tracked in this container; drop silently
        try:
            st.agg.from_dict(entry.get("agg", {}))
            st.bar_count_30m = int(entry.get("bar_count_30m", 0))
            restored += 1
        except (TypeError, ValueError) as exc:
            log.warning("[S5] skipped aggregator restore for %s: %s", sym, exc)
    return restored


class ElliotV5HO_30m_NTStrategy(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    Strategy,
):
    """SL-11 ElliotV5HO 30m strategy (long-only, futures HEDGING).

    B-007 (S5, 4th fleet deletion): this class no longer inherits
    OrderLifecycleMixin / PositionMetadataMixin / SLGateMixin / DailyPnLKillMixin.
    Order-event logging is held by ``self._order_log`` (OrderLogService),
    position metadata by ``self._pos_meta`` (PositionMetadataService), the SL
    gate stack by ``self._sl_gate`` (SLGateService), and the daily-PnL kill by
    ``self._daily_kill`` (DailyPnLKillService).

    BP-003 (service-binding forwarders): the delegating-shim surface that used to
    be re-typed inline in every composed-service strategy is now provided by the
    shared forwarder mixins (``strategies/shared/services/forwarders.py``):
    ``PositionMetadataForwarder`` (the 24-member metadata surface),
    ``OrderEventLogForwarder`` (the 12 uniformly-thin order-event log handlers),
    and ``RiskGateForwarder`` (the SL-gate + daily-PnL-kill surface — S5 actively
    uses both). These are bindings, NOT behaviour mixins: they forward to the
    composed services above, which the strategy still constructs itself (the
    ``S5EntryMetadata`` class is strategy-specific). S5 keeps its OWN hand-written
    ``on_order_filled`` / ``_rejected`` / ``_canceled`` / ``_expired`` (extra
    logic) — the forwarder deliberately does NOT provide those, so the hand-
    handled ``super()`` chain logs each exactly once. Behavior is byte-identical
    to the pre-migration 4-mixin class (proven by the LD-22 parity gate against
    ``_elliotv5ho_30m_v1_frozen.py``).
    """

    _STATE_SCHEMA_VERSION: int = 1

    # B-007 (S5) migration marker. Recognized by nui/sdk/strategy_checks.py
    # check #3 (check_canonical_mro), NT-V3 tests/test_mixin_mro_canonical.py,
    # and NS strategies/shared/tests/test_mixin_mro.py: a composed-service
    # strategy is asserted to hold these services and to NOT inherit the
    # deprecated 4-mixin chain, in place of matching the canonical 4-mixin MRO
    # tail. UNLIKE S6/S1V1C/S11, S5 actively used SLGate + DailyKill, so all
    # FOUR services are listed.
    _NTV3_COMPOSED_SERVICES: tuple[str, ...] = (
        "OrderLogService",
        "PositionMetadataService",
        "SLGateService",
        "DailyPnLKillService",
    )

    # ── BP-003: the position-metadata (24-member), order-event-log (11 thin
    # handlers — 9 info + cancel_rejected + modify_rejected) and SL-gate +
    # daily-PnL-kill delegating surfaces are now provided by the shared forwarder
    # mixins inherited above (strategies/shared/services/forwarders.py):
    # PositionMetadataForwarder, OrderEventLogForwarder, RiskGateForwarder. They
    # forward to the composed services this class still constructs in
    # __init__/on_start. S5's OWN on_order_filled/_rejected/_canceled/_expired
    # (extra logic) stay below; the forwarder intentionally omits those 4 (+
    # on_order_denied) so they log exactly once.

    def on_order_denied(self, event) -> None:
        # Pre-migration S5 did NOT override on_order_denied, so the mixin's
        # WARNING denial line fired then chained super()→Strategy (no shadow
        # cleanup for denied — that asymmetry vs on_order_rejected is intentional
        # and kept). The forwarder does NOT provide denied (S4/S6 customize it),
        # so S5 keeps this thin shim locally.
        self._order_log.log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)

    def on_order_cancel_rejected(self, event) -> None:
        # Explicit shim for lifecycle_preflight; shared forwarder owns logging.
        super().on_order_cancel_rejected(event)

    def __init__(self, config: ElliotV5HO_30m_NTConfig) -> None:
        super().__init__(config)
        self.cfg = config

        # B-007: the four composed services. PositionMetadataService +
        # SLGateService + DailyPnLKillService are constructed here (__init__),
        # where _init_metadata_mixin / _sl_gates_init's owner used to be
        # initialised. OrderLogService is constructed in on_start (after self.id
        # is valid), but seeded here too (fleet LOW-1 fix) so an order event
        # before on_start degrades gracefully instead of AttributeError.
        self._pos_meta = PositionMetadataService(self, S5EntryMetadata)
        self._sl_gate = SLGateService(strategy=self, cfg=config)
        self._daily_kill = DailyPnLKillService(threshold=config.daily_kill_threshold)
        self._order_log = OrderLogService(strategy_id="")

        self._registry = IndicatorRegistry()
        self._states: dict[str, _SymState] = {}        # canon -> state
        self._btc_inds: dict = {}
        self._btc_bar_type_1h: Optional[BarType] = None
        self._preloading: bool = False    # suppresses entries/exits during cold-start replay
        # Boot-health signals for ops/NUI introspection. Initialised here so they
        # ALWAYS exist — including the no-DSN / preload-skipped path where
        # _run_cold_start_preload never runs — so any future reader can't hit
        # AttributeError. The preload method refreshes them on each boot.
        self._boot_preload_failed: bool = False
        self._boot_underwarmed_count: int = 0
        # Strategy-local mark cache for get_strategy_equity unrealized-PnL
        # path (G3.T1, fixes I-1). The realized accumulator was removed in
        # PG-8 — durability-critical realized PnL now comes from the PG
        # primary helper via _daily_kill_equity; futures_risk.get_strategy_
        # equity gracefully degrades to ``initial + unrealized_open`` via
        # the 0.0 getattr fallback at futures_risk.py:394.
        self._latest_mark: dict = {}
        # G3.T4: G1 (BTC regime) + G9 (notional) + RC1 (history age) state.
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._first_bar_ts: dict[str, int] = {}    # canon -> first observed ts_ns

        # ROI table sorted descending by bar threshold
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

        # daily_kill_threshold pulled from config via mixin attribute slot
        self.daily_kill_threshold = config.daily_kill_threshold

        log.info(
            "[SL-11] init: %d symbols, startup=%d bars(30m), stop=%.1f%%, "
            "ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d daily_kill=%.1f%%",
            len(config.universe), config.startup_bars,
            config.stoploss * 100, config.ewo_high, config.ewo_low,
            config.rsi_buy, config.daily_kill_threshold * 100,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────────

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
        # PositionMetadataMixin._init_metadata_mixin used to do — so on_save /
        # on_load have their store available. No re-init needed here.
        # SLGate per-strategy state (funding rates, BTC SMA buffer, etc.).
        self._sl_gates_init()
        # Seed the daily-kill baseline with the configured initial equity. The
        # service handles auto-rollover at 00:00 UTC thereafter.
        self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)

        # Phase 3a PG-6 (SLBT plan §5.1 / STRATEGY_DEVELOPMENT_GUIDE §7.1+§9.1):
        # HI-5 BNB-burn preflight + L3 SDK bootstrap (PgTradeWriter +
        # NautilusUIClient + force_exit callback + heartbeat timer).
        # Extracted into a helper for testability (matches the
        # _run_cold_start_preload pattern below).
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
            log.info("[S5] Config universe: %d symbols after blacklist", len(syms))
        else:
            from strategies.shared.universe_discovery import (
                discover_symbols_from_pg,
                filter_by_rc1,
                read_pg_dsn,
            )
            _raw = discover_symbols_from_pg(account_type="futures")
            if not _raw:
                raise RuntimeError(
                    "[S5] Universe discovery returned 0 symbols — aborting on_start"
                )
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(
                    read_pg_dsn(), sorted(_raw), self.cfg.min_history_months,
                    account_type="futures",
                ))
            syms = sorted(s for s in _raw if s not in _BL)
            log.info(
                "[S5] Dynamic universe: %d symbols after RC1+blacklist (rc1_enabled=%s)",
                len(syms), self.cfg.rc1_enabled,
            )

        # BTC 1h subscription (macro Entry-2 filter + SLGate observation)
        bar_spec_1h = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)
        btc_iid = InstrumentId.from_str(f"BTCUSDT-PERP.{venue}")
        self._btc_bar_type_1h = BarType(btc_iid, bar_spec_1h)
        self.subscribe_bars(self._btc_bar_type_1h)
        self._btc_inds = register_btc_with_registry(self._registry, self.cfg)

        # Per-pair subscriptions: 5m signal + 1h informative
        bar_spec_5m = BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST)
        for canon in syms:
            raw = _FM.get(canon, canon)
            iid = InstrumentId.from_str(f"{raw}USDT-PERP.{venue}")
            st = _SymState()
            st.instrument_id = iid
            st.bar_type_5m = BarType(iid, bar_spec_5m)
            st.bar_type_1h = BarType(iid, bar_spec_1h)
            st.indicators = register_pair_with_registry(self._registry, canon, self.cfg)
            self._states[canon] = st
            self.subscribe_bars(st.bar_type_5m)
            self.subscribe_bars(st.bar_type_1h)

        log.info(
            "[SL-11] on_start: %d pairs subscribed (5m signal + 1h informative); "
            "BTC 1h bar subscribed; %d indicators registered",
            len(self._states), sum(1 for _ in self._registry.items()),
        )

        # P7-I (2026-06-07): seed entry_sequence per symbol from NT-core
        # cache to survive container restart. After restart, in-memory
        # ``_SymState.entry_sequence`` resets to 0; if existing positions
        # occupy seq 0, 1, 2, ..., the next ``build_hedging_position_id``
        # call would mint a colliding PositionId.
        #
        # PositionIds are minted with the venue-form symbol (e.g.
        # ``BTCUSDT-PERP`` per line 948 via ``st.instrument_id.symbol.value``),
        # so the parser extracts a venue-form key. But ``_states`` is keyed
        # by ``canon`` (e.g. ``BTC`` per line 302 ``_states[canon] = st``).
        # Without translating venue → canon, the ``_states.get(sym)`` lookup
        # always returns None and the seeding is a silent no-op — the exact
        # R1-C1 failure shape caught in S4's integration tests.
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
            # ``1000PEPE`` → ``PEPE``). For S5 futures the venue form is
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
                "[SL-11 P7-I] recovered %d PositionIds from cache but NONE "
                "matched a live _states key — possible canon/venue-form "
                "mismatch; entry_sequence NOT seeded; manual investigation "
                "required to avoid post-restart PositionId collisions. "
                "Recovered keys: %s",
                len(recovered), sorted(recovered.keys()),
            )
        elif unseeded_keys:
            log.warning(
                "[SL-11 P7-I] partial seeding: %d of %d recovered PositionIds "
                "had no matching live _states key (likely universe drift). "
                "Seeded: %s. Unseeded venue keys: %s",
                len(unseeded_keys), len(recovered),
                dict(sorted(actually_seeded.items())),
                sorted(unseeded_keys),
            )
        elif actually_seeded:
            log.info(
                "[SL-11 P7-I] seeded entry_sequence from cache for %d "
                "symbols: %s",
                len(actually_seeded), dict(sorted(actually_seeded.items())),
            )

        # Cold-start preload — replay historical candles to warm indicators.
        # Phase 3a PG-2: trigger if a PG marketdata DSN resolves (live / paper
        # mode — explicit pg_marketdata_dsn OR the shared POSTGRES_DSN_FILE
        # fallback) OR a point-in-time backtest replay is requested via
        # db_path + preload_end_ts_ns. All empty -> skip (e.g., unit tests).
        # E.4 fix (2026-07-10): use _marketdata_dsn() so preload fires from the
        # main PG DSN even when pg_marketdata_dsn is unset — mirrors S8's guard
        # (ElliotV5HO_5m_NT.py:424). Without this the 400x30m warmup never
        # completes from live bars alone (~8.3 days, resets every restart).
        if self._marketdata_dsn() or (
            self.cfg.preload_end_ts_ns and self.cfg.db_path
        ):
            self._run_cold_start_preload()

    def on_stop(self) -> None:
        super().on_stop()

    # ── Phase 3a PG-6: HI-5 preflight + L3 SDK bootstrap ──────────────────

    def _fetch_bnb_burn_status(self) -> dict:
        """Zero-arg fetcher invoked by HI-5 boot_checks preflight.

        SLBT plan §5.1 PG-6 (SL-11 inherits via §5.2). Contract:
        STRATEGY_DEVELOPMENT_GUIDE.md §7.1 — returns the JSON shape from
        GET /sapi/v1/bnbBurn/status.

        In dry_run or paper_mode (the SLBT-port testing default), no
        Binance HTTP traffic flows so a real signed request would have
        no operational meaning — returning the safe-default stub still
        exercises the preflight wiring end-to-end and catches any
        regression in argument plumbing. In live mode (paper_mode=False
        AND dry_run=False) this raises NotImplementedError: SL-11 has
        no signed Binance HTTP client wired yet (Phase 3.1.17 epic
        retires strategies/shared/signing.py for NT-core's
        BinanceHttpClient). Forcing the operator to wire HTTP before
        flipping the live flags is the architecturally correct guard —
        a fabricated stub against a real account would silently defeat
        the HI-5 commission-currency invariant.
        """
        # N-A03: demo containers receive `--demo` (not `--dry-run`) and
        # run.py:660 overrides strategy_config_dict["dry_run"] from the
        # CLI flag — so cfg.dry_run is False in demo runs regardless of
        # the yaml default. STRATEGY_MODE env (set by compose overlay) is
        # the canonical discriminator; mirror the S3 MacheteV8b_NT.py:1026
        # pattern. The cfg.dry_run/paper_mode check below remains as a
        # belt-and-braces fallback for non-compose direct invocations.
        import os
        if os.environ.get("STRATEGY_MODE", "demo") != "live":
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        if self.cfg.dry_run or self.cfg.paper_mode:
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        raise NotImplementedError(
            "SL-11 live Binance HTTP client not wired yet — Phase 3.1.17 "
            "epic retires strategies/shared/signing.py for NT-core's "
            "BinanceHttpClient. Implement signed GET /sapi/v1/bnbBurn/status "
            "before flipping dry_run=False AND paper_mode=False."
        )

    def _nui_heartbeat(self, _) -> None:
        """Periodic heartbeat callback. Declared on the class (required
        by ``init_nui_and_pg``'s wiring-time validation at
        ``nui_pg_wiring.py:210``) and invoked via the NT clock timer
        scheduled by that helper as ``set_timer(name="nui_heartbeat",
        interval=cfg.heartbeat_interval_secs or 180s, callback=...)``.

        Reports current equity / open PnL / position count / drawdown to
        NUI so the dashboard's ``strategies.last_heartbeat`` row stays
        fresh.

        Delegates position count to ``self._count_open_positions()``
        which has cache-primary + shadow-state fallback per G3.T2 — keeps
        the heartbeat robust to NT cache misses and testable without
        an engine. Equity goes through ``get_strategy_equity`` which has
        its own degradation contract (futures_risk.py:379-405).

        Exceptions are swallowed because the timer runs on the strategy
        event loop; a raised heartbeat would crash the strategy. Per
        STRATEGY_DEVELOPMENT_GUIDE.md §9.4 canonical shape.
        """
        # Liveness file write — decoupled from bar flow so the 1500s container
        # healthcheck stays green even when universe is empty and only BTC 1h
        # bars (3600s interval) reach on_bar.
        _heartbeat()
        try:
            self._nui_client.poll(
                equity=get_strategy_equity(self),
                open_pnl=get_strategy_open_upnl_from_pg(self),
                open_positions=self._count_open_positions(),
                drawdown_pct=0.0,
            )
        except Exception:
            pass  # heartbeat must never crash the strategy

    def _run_pg6_bootstrap(self) -> None:
        """HI-5 BNB-burn preflight + L3 SDK bootstrap (Phase 3a PG-6).

        Ordering invariant (matches STRATEGY_DEVELOPMENT_GUIDE.md §9):
          1. ``assert_bnb_burn_disabled(...)`` — preflight. Fails fast on
             BNB-burn enrollment unless ``cfg.allow_bnb_discount`` opts in.
          2. ``init_nui_and_pg(self)`` — creates ``self._pg``,
             ``self._nui_client``; calls ``register(actor=self)``;
             validates ``_nui_heartbeat`` exists; schedules the timer. It
             registers NO force_exit callback (Phase 15 M-CL3: force_exit
             no longer runs on the SDK-daemon callback path — the daemon
             excludes it from its claim query at client.py:1327).
          3. ``register_force_exit_callback(self)`` (no kwargs) — installs
             the shared command-lifecycle subscriber
             (``install_command_lifecycle``) on the in-process msgbus topic
             ``commands.exec.{sid}`` the bridge publishes operator force_exit
             onto. Its handler submits the ``cmd:<id>``-tagged close then
             cancels the target position's protective working orders
             (hard-floor stop + any reduce-only TP/SL) via the NT cache
             (Phase 15 3G-D); the CommandProjection completes the command
             from REAL position-flat events. REQUIRED (not redundant) —
             without it this strategy never receives a Force-Exit click. The
             ``on_pre_close`` kwarg remains available for future overrides.

        Extracted into a method (mirrors ``_run_cold_start_preload``) so
        the new boot+SDK wiring can be tested in isolation from on_start's
        engine-bound super() + mixin init + subscribe_bars block.

        Raises
        ------
        BootCheckError
            BNB-burn enrolled and ``cfg.allow_bnb_discount`` is False.
            Propagates up so the strategy container fails to start
            (CrashLoopBackoff is the operator's signal).
        RuntimeError
            ``sdk.*`` modules missing (container missing /app/sdk bind
            mount) — fail-fast at boot rather than 180s later when the
            heartbeat timer first fires.
        """
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

    # ── Phase 3a PG-8: PG-primary realized-PnL gate for daily-kill ────────

    def _daily_kill_equity(self) -> float:
        """Compute the equity input to ``_daily_pnl_kill_*`` per
        STRATEGY_DEVELOPMENT_GUIDE.md §6 canonical pattern:

            current_equity = cfg.initial_equity + today_realized_pnl

        ``today_realized_pnl`` comes from the PG-primary
        ``get_strategy_realized_pnl_today`` helper (Phase 1.3, ``e9625ae``)
        which queries ``live_trades.pnl_usdt`` summed since 00:00 UTC.
        On PG outage or pg=None, the helper auto-falls-back to the NT
        cache (``cache.positions_closed`` filtered by ts_closed).

        Why NOT ``get_strategy_equity(self)``: that path includes
        unrealized PnL of open positions (volatile mark-to-market). The
        daily-kill threshold guards against REALIZED losses — open
        positions might recover, and flat'ing the book on paper drawdown
        would defeat the strategy's exit logic.

        Why NOT the previous strategy-local ``_realized_pnl_tally``: that
        accumulator was volatile across container restarts. A container
        OOM at 11:00 UTC would silently reset today's loss count and
        re-arm the strategy with a fresh kill budget.

        ``self._pg`` is set by ``init_nui_and_pg`` (PG-6). If on_start
        hasn't run yet (unit tests, backtests without SDK), ``getattr``
        returns None; the helper falls back to cache. If BOTH PG and
        cache are unavailable (e.g., __new__-bypass test stubs where
        ``self.cache`` is None) we degrade to the floor (initial_equity)
        — matching get_strategy_equity's "never raise to the caller"
        contract at futures_risk.py:379-405. A broken realized-PnL read
        must not crash the entry path; conservative sizing is safer.
        """
        try:
            today_realized = get_strategy_realized_pnl_today(
                self, getattr(self, "_pg", None),
            )
        except Exception as exc:
            log.warning(
                "[SL-11] _daily_kill_equity: realized-PnL read failed "
                "(%s); falling back to initial_equity floor", exc,
            )
            today_realized = 0.0
        return float(self.cfg.initial_equity) + float(today_realized)

    # ── State persistence (HI-9 + PositionMetadataMixin) ──────────────────

    def on_save(self) -> dict[str, bytes]:
        """Serialize per-symbol Agg5to30 + position metadata for restart.

        Container restart mid-30m bar would otherwise lose 5-25 minutes of
        accumulated 5m bars. Combined with PositionMetadataMixin metadata
        persistence so position-tracking dicts also survive.
        """
        state: dict[str, bytes] = {}
        state.update(self._save_metadata_state())
        state.update(_save_aggregators_state(self._states))
        return state

    def on_load(self, state: dict[str, bytes]) -> None:
        meta_count = self._load_metadata_state(state)
        agg_count = _load_aggregators_state(state, self._states)
        log.info(
            "[S5] on_load restored %d position metadata entries + %d aggregator states",
            meta_count, agg_count,
        )

    # ── Cold-start preload (C0.4 + C0.3 health gate) ──────────────────────

    def _required_preload_bar_specs(self) -> dict[tuple[str, str], int]:
        """Per-port plan §C1: 5m=2400, 1h=250 per pair; 1h=4800 for BTC."""
        specs: dict[tuple[str, str], int] = {("BTC", "1h"): self.cfg.btc_sma_bars}
        for canon in self._states:
            specs[(canon, "1h")] = 250
            specs[(canon, "5m")] = 2400
        return specs

    def _preload_bar_callback(self, sym: str, tf: str, bar: dict) -> None:
        """Per-bar replay during cold-start. Dispatches by (sym, tf) the same
        way on_bar does, but uses primitives from bar dict and runs with
        _preloading=True so _process_30m_bar skips entry/exit logic."""
        if sym == "BTC" and tf == "1h":
            self._update_btc_1h(close=float(bar["close"]),
                                high=float(bar["high"]),
                                low=float(bar["low"]))
            return
        st = self._states.get(sym)
        if st is None:
            return
        if tf == "1h":
            self._update_pair_1h(st, close=float(bar["close"]))
        elif tf == "5m":
            self._update_pair_5m(
                sym, st,
                o=float(bar["open"]), h=float(bar["high"]),
                l=float(bar["low"]), c=float(bar["close"]),
                v=float(bar["volume"]),
            )

    def _marketdata_dsn(self) -> str:
        # PG marketdata DSN for cold-start preload: explicit config wins, else
        # fall back to the shared universe-discovery PG DSN (POSTGRES_DSN_FILE).
        # Mirrors S8 ElliotV5HO_5m_NT.py:882 so live/paper preload fires without
        # a separate pg_marketdata_dsn secret. E.4 fix (2026-07-10).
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

        Phase 3a PG-2 (SLBT_GATE3_REMEDIATION_2026-05-15.md §5.2): PG-
        primary with SQLite fallback for backtest point-in-time replay.

        Branch:
          * ``cfg.preload_end_ts_ns > 0`` (backtest with point-in-time
            cutoff) -> SQLite variant. ``sdk.pg_marketdata.load_candles_
            warmup`` does not yet accept ``end_ts_ns``; the PG helper
            (``preload_indicators_from_pg``) raises ``ValueError`` per
            its contract at ``pg_cold_start_preload.py:146-148``. The
            SQLite variant supports point-in-time and remains the right
            tool for that path.
          * default (live / paper mode) -> PG variant. Uses
            ``cfg.pg_marketdata_dsn`` (POSTGRES_DSN_FILE secret in the
            compose overlay).
        """
        from strategies.shared.indicator_health import (
            IndicatorHealthError,
            verify_all_initialized,
        )

        # Refresh boot-health signals for this preload attempt (they are also
        # initialised in __init__ so they exist on the preload-skipped path).
        # Ops log-alerting rules key off the "[ALERT][SL-11]" markers below.
        self._boot_preload_failed = False
        self._boot_underwarmed_count = 0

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
            log.info("[SL-11] preload counts: %s", counts)
        except Exception as e:
            # Preload is a warm-up optimisation, not a correctness gate. A
            # failure here (PG unavailable, timeout on the heavy 2-timeframe
            # ×~535-symbol replay, sdk import gap) must NOT crash-loop the
            # strategy and abandon open-position management. Degrade to a cold
            # boot: indicators warm from live bars and the per-symbol warmup
            # gate blocks entries until ready. E.4 fix (2026-07-10).
            self._boot_preload_failed = True
            log.error(
                "[ALERT][SL-11] cold-start preload FAILED (%s); booting cold — "
                "warming from live bars instead", e
            )
        finally:
            self._preloading = False

        # Indicator health: on the LIVE dynamic universe (rc1_enabled=false),
        # newly-listed / thin symbols can lack the ~200×1h/30m history an
        # EMA(200)/EWO needs. A hard fail-fast here (the original C0.3 gate)
        # would crash-loop the WHOLE strategy — abandoning open-position
        # management — on a single thin symbol. Downgrade to a warning and rely
        # on the per-symbol runtime warmup gate (bar_count_30m < startup_bars),
        # which blocks under-warmed symbols from trading. This matches S8, the
        # proven sibling, which has no verify gate at all. E.4 fix (2026-07-10).
        try:
            verify_all_initialized(self._registry)
            log.info("[SL-11] preload complete; %d indicators verified initialised",
                     sum(1 for _ in self._registry.items()))
        except IndicatorHealthError as e:
            # Count the under-warmed indicators so ops can alert when the boot
            # leaves an unexpectedly large share of the universe cold (e.g. a PG
            # depth regression) rather than the usual thin-symbol tail.
            self._boot_underwarmed_count = sum(
                1 for _, _, entry in self._registry.items()
                if not getattr(entry.indicator, "initialized", False)
            )
            log.warning(
                "[ALERT][SL-11] preload complete with %d under-warmed indicators; "
                "the per-symbol warmup gate will block them until ready: %s",
                self._boot_underwarmed_count, e,
            )

    # ── L1 event hook stubs (Phase 3a PG-5 + PG-7) ────────────────────────
    #
    # SLBT plan §5.1 PG-5: override the 4 order-lifecycle hooks to
    # delegate to the L2 shared helpers in strategies.shared.fill_handlers.
    # Each calls super().on_order_* to chain OrderLifecycleMixin's
    # structured logging BEFORE the L2 action, so even fills that miss
    # the pending-state dispatch still surface in the audit log.
    #
    # Pending-state registration at submit sites is a separate concern
    # (followup commit). When pending state is missing (orphan fill,
    # cross-strategy reconciliation pickup, manual venue order), the L2
    # helpers gracefully no-op with a warning per fill_handlers.py:225-230,
    # so this dispatch wiring is safe to ship before _open_position /
    # _close_position migrate to register_pending_entry / _exit.

    def on_order_filled(self, event) -> None:
        """Dispatch to L2 handle_entry_fill or handle_exit_fill based on
        the pending dict the order was registered in."""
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
        # else: orphan fill — already logged, no L2 action needed.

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

    # ── Bar dispatch ──────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        _heartbeat()
        # SLGate funding/G2 lookups anchor on this bar's timestamp.
        self._sl_current_bar_ts_ns = bar.ts_event
        # PG-8: daily-baseline reset uses the PG-primary realized PnL
        # source (durable across restarts) — same equity definition as the
        # entry-block threshold check so the drawdown computation is
        # internally consistent across midnight.
        self._daily_pnl_kill_check_reset(
            current_equity=self._daily_kill_equity(),
        )

        bt = bar.bar_type
        # BTC 1h?
        if self._btc_bar_type_1h is not None and bt == self._btc_bar_type_1h:
            self._on_btc_1h(bar)
            return
        # Per-pair lookup
        raw = bt.instrument_id.symbol.value.replace("-PERP", "")
        if not raw.endswith("USDT"):
            return
        base = raw[:-4]
        canon = _FR.get(base, base)
        st = self._states.get(canon)
        if st is None:
            return
        if bt == st.bar_type_1h:
            self._on_pair_1h(canon, st, bar)
        elif bt == st.bar_type_5m:
            self._on_pair_5m(canon, st, bar)

    # ── Bar handlers ──────────────────────────────────────────────────────

    def _on_btc_1h(self, bar: Bar) -> None:
        self._update_btc_1h(close=float(bar.close),
                            high=float(bar.high), low=float(bar.low))

    def _on_pair_1h(self, canon: str, st: _SymState, bar: Bar) -> None:
        self._update_pair_1h(st, close=float(bar.close))

    def _on_pair_5m(self, canon: str, st: _SymState, bar: Bar) -> None:
        # G3.T4: track first observed bar ts per canon for RC1 history gate.
        if canon not in self._first_bar_ts:
            self._first_bar_ts[canon] = int(bar.ts_event)
        self._update_pair_5m(
            canon, st,
            o=float(bar.open), h=float(bar.high), l=float(bar.low),
            c=float(bar.close), v=float(bar.volume),
            bar_ts_ns=int(bar.ts_event),
        )

    # ── Primitive update helpers (shared by live + preload) ───────────────

    def _update_btc_1h(self, *, close: float, high: float, low: float) -> None:
        self._btc_inds["ema_50_1h_btc"].update_raw(close)
        self._btc_inds["ema_200_1h_btc"].update_raw(close)
        self._sl_on_btc_bar(high=high, low=low)
        # G1 regime rolling SMA of BTC 1h closes (SLBT:371-377).
        self._btc_sma_buf.append(close)
        if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
            self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars

    def _update_pair_1h(self, st: _SymState, *, close: float) -> None:
        st.indicators["ema_50_1h"].update_raw(close)
        st.indicators["ema_200_1h"].update_raw(close)

    def _update_pair_5m(
        self, canon: str, st: _SymState,
        *, o: float, h: float, l: float, c: float, v: float,
        bar_ts_ns: int = 0,
    ) -> None:
        complete = st.agg.push(o=o, h=h, l=l, c=c, v=v)
        if not complete:
            return
        bar_o, bar_h, bar_l, bar_c, bar_v = (
            st.agg.open, st.agg.high, st.agg.low, st.agg.close, st.agg.volume,
        )
        st.agg.reset()
        self._process_30m_bar(canon, st, bar_o, bar_h, bar_l, bar_c, bar_v,
                              bar_ts_ns=bar_ts_ns)

    # ── 30m signal logic ──────────────────────────────────────────────────

    def _process_30m_bar(
        self, canon: str, st: _SymState,
        o: float, h: float, l: float, c: float, v: float,
        *, bar_ts_ns: int = 0,
    ) -> None:
        # Step 1: update indicators.
        inds = st.indicators
        inds["ema_buy_30m"].update_raw(c)
        inds["ema_sell_30m"].update_raw(c)
        inds["ema_50_30m"].update_raw(c)
        inds["ema_200_30m"].update_raw(c)
        inds["rsi_30m"].update_raw(c)
        inds["atr_30m"].update_raw(h, l, c)
        inds["ewo_30m"].update(close=c, low=l)   # low arg ignored (close-divisor)
        st.bar_count_30m += 1

        # Step 2: update rolling ATR% + quote-volume buffers. SLBT uses
        # CURRENT close as the ATR% denominator (ElliotV5HO_30m_NT.py:649);
        # `atr_prev_close` is the strategy's tracker for the NEXT bar's TR
        # calculation, not this bar's ATR%.
        atr = inds["atr_30m"]
        if atr.initialized and c > 0:
            st.atr_pct_buf.append(atr.value / c)
        st.atr_prev_close = c
        st.quote_vol_buf.append(c * v)

        # During cold-start preload, only update indicator/buffer state.
        if self._preloading:
            return

        # Step 3: position management (exits + peak tracking).
        if st.entry_price is not None:
            st.peak_price = max(st.peak_price or c, c)
            bars_held = st.bar_count_30m - st.entry_bar_count
            exit_reason = evaluate_exit(
                close=c,
                ema_sell=inds["ema_sell_30m"].value if inds["ema_sell_30m"].initialized else c,
                high_offset=self.cfg.high_offset,
                entry_price=st.entry_price,
                peak_price=st.peak_price,
                bars_held=bars_held,
                stoploss=self.cfg.stoploss,
                custom_sl_bars=self.cfg.custom_sl_bars,
                custom_sl_profit=self.cfg.custom_sl_profit,
                custom_sl_value=self.cfg.custom_sl_value,
                trailing_offset=self.cfg.trailing_offset,
                trailing_positive=self.cfg.trailing_positive,
                roi_table=self._roi_table,
                time_exit_bars=self.cfg.time_exit_bars,
                time_exit_profit=self.cfg.time_exit_profit,
            )
            if exit_reason is not None:
                self._close_position(canon, st, reason=exit_reason, exit_price=c)
                return

        # Step 4: entry checks (skip if position open or indicators not warm).
        if st.entry_price is not None:
            return
        # G3.T3: startup_bars gate (SLBT ElliotV5HO_30m_NT.py:434). Redundant
        # with _all_30m_indicators_ready when DB preload is active, but
        # required for live mode without preload.
        if st.bar_count_30m < self.cfg.startup_bars:
            return
        if not self._all_30m_indicators_ready(inds):
            return
        if len(self._states[canon].quote_vol_buf) < 10:
            return

        # G3.T4: G1 / G9 / RC1 port-level gates (SLBT lines 505-507).
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return
        if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar_ts_ns):
            return

        # SLGate entry-block + daily-kill (PG-primary realized PnL per PG-8)
        blocked, reason = self._sl_entry_blocked(canon)
        if blocked:
            log.debug("[SL-11] %s entry blocked: %s", canon, reason)
            return
        if self._daily_pnl_kill_blocks_entry(self._daily_kill_equity()):
            return

        # Open-trades cap
        if self._count_open_positions() >= self.cfg.max_open_trades:
            return

        if self._entries_paused():
            log.debug("[SL-11] %s entry skip — entries paused by operator", canon)
            return

        # Build the snapshot.
        dyn = dynamic_offset(
            atr_val=atr.value if atr.initialized else 0.0,
            atr_prev_close=st.atr_prev_close,
            atr_pct_buf=st.atr_pct_buf,
            low_offset=self.cfg.low_offset,
            vol_k=self.cfg.vol_k,
        )
        qv_mean = sum(st.quote_vol_buf) / len(st.quote_vol_buf)
        atr_pct = atr.value / c if atr.initialized and c > 0 else None
        candle_range = (h - l) / c if c > 0 else None
        hok = health_ok(
            qv_mean_24h=qv_mean, atr_pct=atr_pct, candle_range=candle_range,
            min_quote_vol_24h=self.cfg.min_quote_vol_24h,
            max_atr_pct=self.cfg.max_atr_pct,
            max_candle_range_pct=self.cfg.max_candle_range_pct,
        )

        ema50_1h = inds["ema_50_1h"].value if inds["ema_50_1h"].initialized else 0.0
        ema200_1h = inds["ema_200_1h"].value if inds["ema_200_1h"].initialized else 0.0
        btc50 = self._btc_inds["ema_50_1h_btc"].value if self._btc_inds["ema_50_1h_btc"].initialized else 0.0
        btc200 = self._btc_inds["ema_200_1h_btc"].value if self._btc_inds["ema_200_1h_btc"].initialized else 0.0

        # Entry-2's macro trend filter (ema50_1h>ema200_1h, btc50>btc200) is only
        # meaningful once ALL four 1h EMAs are initialised. While the slower
        # 200-EMA is still warming it reads as 0.0 above, making `>0.0`
        # spuriously True and bypassing the trend confirmation — so gate Entry 2
        # on genuine 1h readiness (Entry 1 does not use these). Pre-Gate-3
        # hardening (2026-07-10).
        macro_1h_ready = (
            inds["ema_50_1h"].initialized
            and inds["ema_200_1h"].initialized
            and self._btc_inds["ema_50_1h_btc"].initialized
            and self._btc_inds["ema_200_1h_btc"].initialized
        )

        # NT-core RSI returns [0, 1] range (not canonical [0, 100]). SLBT's
        # rsi_buy threshold (60) is canonical-scale; rescale at the read site
        # so evaluate_entry can compare against canonical thresholds.
        rsi_canonical = inds["rsi_30m"].value * 100.0

        tag = evaluate_entry(
            close=c,
            ema_buy=inds["ema_buy_30m"].value,
            dyn_offset_val=dyn,
            ewo=inds["ewo_30m"].value,
            rsi=rsi_canonical,
            health_ok_flag=hok,
            ema50_1h=ema50_1h, ema200_1h=ema200_1h,
            btc_ema50_1h=btc50, btc_ema200_1h=btc200,
            ewo_high=self.cfg.ewo_high,
            ewo_low=self.cfg.ewo_low,
            rsi_buy=self.cfg.rsi_buy,
            macro_1h_ready=macro_1h_ready,
        )
        if tag is not None:
            self._open_position(canon, st, entry_tag=tag, entry_price=c)

    # ── Readiness ─────────────────────────────────────────────────────────

    # ── G1 / G9 / RC1 gates (port-level, mirror SLBT lines 696-710) ──────

    def _entries_paused(self) -> bool:
        nui_client = getattr(self, "_nui_client", None)
        return bool(nui_client is not None and getattr(nui_client, "is_paused", False))

    def _g1_ok(self) -> bool:
        """BTC bullish regime: last 1h BTC close > rolling SMA(btc_sma_bars).
        Defaults to True (don't block) until the SMA buffer fills."""
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _SymState) -> bool:
        """Pair has enough notional volume. Scales sub-48-sample buckets
        up to a 48-bar (24h) projection before comparing against
        cfg.min_daily_notional_usdt. Matches SLBT:701-704 — using
        quote_vol_buf which is identical to SLBT's vol_not (c*v, maxlen=48)."""
        buf = st.quote_vol_buf
        if len(buf) < 48:
            return True
        projection = sum(buf) / (len(buf) / 48.0)
        return projection >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_event_ns: int) -> bool:
        """Pair has enough listing history. Returns True once
        cfg.min_history_months has elapsed since the first observed bar."""
        first = self._first_bar_ts.get(canon)
        if first is None or ts_event_ns == 0:
            return True
        min_age_ns = self.cfg.min_history_months * 30 * 86400 * 1_000_000_000
        return ts_event_ns >= first + min_age_ns

    def _all_30m_indicators_ready(self, inds: dict) -> bool:
        return all(
            inds[k].initialized
            for k in (
                "ema_buy_30m", "ema_sell_30m", "ema_50_30m", "ema_200_30m",
                "rsi_30m", "atr_30m", "ewo_30m",
            )
        )

    # ── Order routing (paper-mode aware) ──────────────────────────────────

    def _count_open_positions(self) -> int:
        """Count filled cache positions plus entries awaiting a terminal event."""
        pending_entries = len(getattr(self, "_pending_entry_ctx", {}))
        try:
            return len(self.cache.positions_open(strategy_id=self.id)) + pending_entries
        except Exception:
            return sum(
                1 for st in self._states.values() if st.entry_price is not None
            )

    def _open_position(
        self, canon: str, st: _SymState, *, entry_tag: str, entry_price: float,
    ) -> None:
        """Open a long position. Always updates shadow state for telemetry.
        In paper_mode or dry_run, returns without routing real orders. In
        live mode, mints a HEDGING PositionId and submits a market BUY."""
        reservation_mode = configured_capital_reservation_mode()
        if reservation_mode != "off" and not (self.cfg.paper_mode or self.cfg.dry_run):
            if st.instrument_id is None:
                log.error("[SL-11] %s OPEN aborted: instrument_id unset", canon)
                return
            instrument = self.cache.instrument(st.instrument_id)
            if instrument is None:
                log.error("[SL-11] %s OPEN aborted: instrument missing from cache", canon)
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
                log.error("[SL-11] %s OPEN qty conversion failed: %s", canon, exc)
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
            self.register_pending_entry(coid, S5EntryMetadata(
                entry_tag=entry_tag,
                peak_price=entry_price,
                size_usdt=float(order.quantity) * entry_price,
                entry_bar_count=st.bar_count_30m,
                direction="long",
                entry_price=entry_price,
                entry_time_ns=int(self.clock.timestamp_ns()),
                canon=canon,
            ))
            st.entry_price = entry_price
            st.peak_price = entry_price
            st.entry_bar_count = st.bar_count_30m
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
                    "[SL-11] %s OPEN submit failed synchronously: %s",
                    canon,
                    exc,
                )
            return

        st.entry_price = entry_price
        st.peak_price = entry_price
        st.entry_bar_count = st.bar_count_30m
        st.entry_sequence += 1
        log.info(
            "[SL-11] %s OPEN tag=%s close=%.6f bar_count=%d (paper=%s dry_run=%s)",
            canon, entry_tag, entry_price, st.bar_count_30m,
            self.cfg.paper_mode, self.cfg.dry_run,
        )
        if self.cfg.paper_mode or self.cfg.dry_run:
            return
        # G3.T5 real-order path. SL-11 is long-only HEDGING.
        if st.instrument_id is None:
            log.error("[SL-11] %s OPEN aborted: instrument_id unset", canon)
            return
        instrument = self.cache.instrument(st.instrument_id)
        if instrument is None:
            log.error("[SL-11] %s OPEN aborted: instrument missing from cache", canon)
            return
        qty_usdt = (
            self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)
            * (1.0 - self.cfg.fee)
        )
        qty_raw = qty_usdt / entry_price
        try:
            qty = instrument.make_qty(qty_raw)
        except Exception as exc:
            log.error("[SL-11] %s OPEN qty conversion failed: %s", canon, exc)
            return
        # PositionId: "S5-E5HO30-<symbol>-<seq>-LONG" via shared helper.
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
        # Phase 3b: register pending entry context BEFORE the order is
        # submitted so the L1 dispatch wired in Phase 3a PG-5 (14da0a5)
        # lands in L2 handle_entry_fill with metadata available. Direct
        # meta build (not via a helper) so the field set is auditable at
        # the call site. SL-11 is long-only futures so direction="long"
        # is fixed.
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
        entry_meta = S5EntryMetadata(
            entry_tag=entry_tag,
            peak_price=entry_price,
            size_usdt=float(qty) * entry_price,
            entry_bar_count=st.bar_count_30m,
            direction="long",
            entry_price=entry_price,
            entry_time_ns=int(self.clock.timestamp_ns()),
            canon=canon,  # P7-E: enable _on_entry_rejected to identify state
        )
        self.register_pending_entry(coid, entry_meta)
        self.submit_order(order, position_id=pid)
        # P7-C (audit 2026-06-04 CRIT-A1 / R1-C1): the hard-floor stop is
        # submitted by shared `fill_handlers.handle_entry_fill` on each
        # OrderFilled event (sized to cumulative `position.quantity`,
        # cancel-and-resubmit on each partial). The eager pre-fill
        # submission that used to live here was synchronously denied by
        # RiskEngine (cache position still flat) but left a polluted
        # entry in `_hard_floor_stops[position_key=canon]` while the
        # shared handler created a second stop at venue-form
        # `position_key=symbol` — the dual-writer key mismatch is the
        # root cause of the 17%-coverage bug on multi-slice fills. The
        # `_close_position` cancel below is the unified-key
        # counterpart (also moved to `position_key=symbol`).

    def _on_entry_rejected(self, coid: str, *, reason: str = "") -> None:
        """P7-E (2026-06-05): restore ``_states[canon]`` after an entry
        failure (Rejected, Denied, Canceled, or Expired). See S4
        RalliV1_NT._on_entry_rejected for the full rationale — S5 has the
        same pre-submit-state pattern (entry_price / peak_price /
        entry_bar_count / position_id / entry_sequence all assigned in
        `_open_position` before submit_order).

        Caller surface: invoked by both ``handle_rejection`` AND
        ``handle_cancel_or_expire`` in shared/fill_handlers (R1-H1
        2026-06-05). ``reason`` carries the failure code or event type
        name.

        Sequence handling: ``entry_sequence`` stays MONOTONIC. Wastes
        one sequence number per failure but eliminates any pid collision
        risk.
        """
        meta = self._pending_entry_ctx.get(coid)
        if meta is None:
            return  # exit-coid rejection, or already-cleaned, or unknown
        canon = getattr(meta, "canon", "")
        if not canon:
            # P7-E R1-M1 + R2-M2: legacy meta without canon field.
            # WARN ONCE per strategy lifetime to bound log volume.
            if not getattr(self, "_p7e_legacy_meta_warned", False):
                self._p7e_legacy_meta_warned = True
                log.warning(
                    "[P7-E] coid=%s reason=%s — pending meta has no "
                    "canon field; cannot identify _states entry to "
                    "restore. Further occurrences suppressed for this "
                    "strategy's lifetime.",
                    coid, reason,
                )
            return
        st = self._states.get(canon)
        if st is None:
            return  # state was torn down — nothing to restore
        if st.entry_price is None:
            return  # already clean — idempotent re-entry into the hook
        prev_seq = st.entry_sequence
        # peak_price is float at hook-fire time (set to entry_price in
        # _open_position, only updated to a fresh max each bar). %.6f
        # for consistency with entry_price on the same line.
        peak_str = f"{st.peak_price:.6f}" if st.peak_price is not None else "None"
        log.info(
            "[P7-E] %s entry failed (reason=%s) coid=%s; restoring "
            "_SymState (entry_price=%.6f peak_price=%s pid=%s); "
            "entry_sequence %d stays monotonic (one number wasted)",
            canon, reason, coid, st.entry_price, peak_str,
            st.position_id, prev_seq,
        )
        st.entry_price = None
        st.peak_price = None
        st.entry_bar_count = 0
        st.position_id = None
        # entry_sequence intentionally NOT decremented — see docstring.

    def _close_position(
        self, canon: str, st: _SymState, *, reason: str, exit_price: float,
    ) -> None:
        if st.entry_price is None:
            return
        pnl_pct = (exit_price - st.entry_price) / st.entry_price
        # PG-8: the strategy-local realised PnL accumulator was retired —
        # durability-critical realized PnL (used by the daily-kill
        # threshold) now flows from the PG primary helper via
        # _daily_kill_equity. The PG bridge writes live_trades.pnl_usdt at
        # close; get_strategy_realized_pnl_today queries that source.
        log.info(
            "[SL-11] %s CLOSE reason=%s entry=%.6f exit=%.6f pnl=%.3f%% bars=%d",
            canon, reason, st.entry_price, exit_price, pnl_pct * 100,
            st.bar_count_30m - st.entry_bar_count,
        )
        # G3.T5/T6 real-order path: cancel hard-floor stop then submit an
        # explicit reduce_only market close so the client_order_id is
        # available for Phase 3b register_pending_exit (matches live S11
        # NS4DCA pattern at Newstrategy4dcaCTL_NT_Futures.py:1218-1233).
        # Paper / dry_run paths only touch shadow state. NT-core's
        # high-level NT-Strategy close-position helper mints the close
        # order internally and gives no coid handle, breaking the L2
        # dispatch contract — do NOT use it after Phase 3b.
        if not self.cfg.paper_mode and not self.cfg.dry_run and st.position_id is not None:
            # P7-C / R1-H1: cancel with the venue-form symbol key — the
            # same key the shared `fill_handlers.handle_entry_fill`
            # submits under. Cancelling with the legacy `canon` key
            # silently leaks the live stop on the venue (R1 audit found
            # the leaked stop could trigger against a fast re-entry on
            # the same canon with a different entry_price).
            symbol = (
                st.instrument_id.symbol.value
                if st.instrument_id is not None
                else canon  # paper/dry-run guard; canon is the legacy fallback
            )
            cancel_hard_floor_stop(strategy=self, position_key=symbol)
            try:
                position = self.cache.position(st.position_id)
            except Exception:
                position = None
            if position is not None and not position.is_closed:
                if st.instrument_id is None:
                    log.error("[SL-11] %s CLOSE aborted: instrument_id unset", canon)
                else:
                    close_qty = position.quantity
                    close_order = self.order_factory.market(
                        instrument_id=st.instrument_id,
                        order_side=OrderSide.SELL,  # SL-11 long-only → SELL to close
                        quantity=close_qty,
                        time_in_force=TimeInForce.IOC,
                        reduce_only=True,            # perp: never accidentally open a short
                        tags=[SAFETY_ORDER_TAG],    # I-1: protective exit must never be throttle-dropped
                    )
                    close_coid = close_order.client_order_id.value
                    symbol = st.instrument_id.symbol.value
                    self.register_pending_exit(close_coid, symbol)
                    self.submit_order(close_order, position_id=st.position_id)
        # I-7 invariant: clearing entry_price/peak_price/entry_bar_count is
        # sufficient because the next _open_position will re-set
        # entry_bar_count = bar_count_30m at that moment, so bars_held is
        # always (current bar_count_30m - entry_bar_count_at_open).
        # Do NOT also reset bar_count_30m — it's the monotonic 30m clock.
        st.entry_price = None
        st.peak_price = None
        st.entry_bar_count = 0
        st.position_id = None
