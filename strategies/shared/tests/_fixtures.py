"""strategies/shared/tests/_fixtures.py — OrderEvent + Position stubs for L2 TDD.

Phase 1.1 deliverable for the SLBT Gate-3 Remediation workstream
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md sec 7 + sec A.1 finding ME-15).

Provides minimum-friction factories that construct **real** NT-core events
(OrderFilled / OrderRejected / OrderCanceled / OrderExpired / OrderDenied)
using the verified constructor signatures at:

  - nautilus_trader/model/events/order.pyx:4570-4592  (OrderFilled, 21 args)
  - nautilus_trader/model/events/order.pyx:1983-2009  (OrderRejected)
  - nautilus_trader/model/events/order.pyx:2285-2308  (OrderCanceled)
  - nautilus_trader/model/events/order.pyx:2557-2580  (OrderExpired)
  - nautilus_trader/model/events/order.pyx:663-682    (OrderDenied)

Real constructors are used (not Mock) so the events satisfy NT's runtime
invariants (positive last_qty, valid order_side, etc.) and behave
identically to events emitted by the exec-engine.

PositionIds are minted via strategies.shared.position_id.build_hedging_position_id
to match the Binance HEDGING-mode adapter contract (suffix LONG / SHORT;
see strategies/shared/position_id.py and Binance adapter
nautilus_trader/adapters/binance/common/enums.py:666-671).

The leading-underscore module name signals "test infrastructure, not a
pytest-collected module" — pytest will not auto-discover this file as a
test module, but tests can import it via:

    from strategies.shared.tests._fixtures import make_order_filled, ...
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import count
from typing import Optional

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import (
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
)
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    Symbol,
    TradeId,
    TraderId,
    Venue,
    VenueOrderId,
)
from nautilus_trader.model.objects import Currency, Money, Price, Quantity

from strategies.shared.position_id import build_hedging_position_id


# -----------------------------------------------------------------------------
# Defaults — sensible for HEDGING futures on BINANCE / USDT settlement
# -----------------------------------------------------------------------------

DEFAULT_TRADER_ID = TraderId("TESTER-000")
DEFAULT_ACCOUNT_ID = AccountId("BINANCE-001")
DEFAULT_STRATEGY_ID = StrategyId("S4-RalliV1-001")
DEFAULT_INSTRUMENT_ID = InstrumentId(Symbol("BTCUSDT"), Venue("BINANCE"))
DEFAULT_VENUE_ORDER_ID = VenueOrderId("V-1")
USDT = Currency.from_internal_map("USDT")

# Monotonic counters — repeated factory calls within one test get unique
# client_order_ids and trade_ids so dedup logic in L2 fill_handlers can
# distinguish them.
_client_order_counter = count(1)
_trade_counter = count(1)


def _next_client_order_id(prefix: str = "TEST") -> ClientOrderId:
    return ClientOrderId(f"O-{prefix}-{next(_client_order_counter):08d}")


def _next_trade_id(prefix: str = "TEST") -> TradeId:
    return TradeId(f"T-{prefix}-{next(_trade_counter):08d}")


def _default_position_id(
    side: OrderSide,
    *,
    prefix: str = "S4",
    symbol: str = "BTCUSDT",
    sequence: int = 1,
) -> PositionId:
    """Mint a HEDGING-suffixed PositionId from an OrderSide.

    BUY -> LONG-suffix; SELL -> SHORT-suffix. Anything else raises.
    """
    if side == OrderSide.BUY:
        pos_side = PositionSide.LONG
    elif side == OrderSide.SELL:
        pos_side = PositionSide.SHORT
    else:
        raise ValueError(
            f"OrderFilled fixture default position_id requires "
            f"OrderSide.BUY or SELL; got {side!r}."
        )
    return build_hedging_position_id(prefix, symbol, sequence, pos_side)


# -----------------------------------------------------------------------------
# Event factories
# -----------------------------------------------------------------------------

def make_order_filled(
    *,
    last_qty: float = 0.001,
    last_px: float = 50_000.00,
    qty_precision: int = 3,
    px_precision: int = 2,
    order_side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.MARKET,
    liquidity_side: LiquiditySide = LiquiditySide.TAKER,
    commission_usdt: float = 0.025,
    trader_id: TraderId = DEFAULT_TRADER_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    account_id: AccountId = DEFAULT_ACCOUNT_ID,
    venue_order_id: VenueOrderId = DEFAULT_VENUE_ORDER_ID,
    client_order_id: Optional[ClientOrderId] = None,
    trade_id: Optional[TradeId] = None,
    position_id: Optional[PositionId] = None,
    currency: Currency = USDT,
    ts_event: int = 0,
    ts_init: int = 0,
    reconciliation: bool = False,
    info: Optional[dict] = None,
) -> OrderFilled:
    """Construct a real NT-core OrderFilled with HEDGING-futures defaults.

    By default, BUY auto-mints a LONG-suffixed position_id (and SELL,
    SHORT-suffixed) per the Binance adapter contract. Pass an explicit
    ``position_id=`` to override.

    OrderFilled.__init__ enforces ``Condition.positive_int(last_qty._mem.raw)``
    at order.pyx:4594 — passing ``last_qty=0.0`` raises ``ValueError``.
    """
    return OrderFilled(
        trader_id=trader_id,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        client_order_id=client_order_id or _next_client_order_id(),
        venue_order_id=venue_order_id,
        account_id=account_id,
        trade_id=trade_id or _next_trade_id(),
        position_id=position_id or _default_position_id(order_side),
        order_side=order_side,
        order_type=order_type,
        last_qty=Quantity(last_qty, precision=qty_precision),
        last_px=Price(last_px, precision=px_precision),
        currency=currency,
        commission=Money(commission_usdt, currency),
        liquidity_side=liquidity_side,
        event_id=UUID4(),
        ts_event=ts_event,
        ts_init=ts_init,
        reconciliation=reconciliation,
        info=info,
    )


def make_order_rejected(
    *,
    reason: str = "INSUFFICIENT_BALANCE",
    trader_id: TraderId = DEFAULT_TRADER_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    account_id: AccountId = DEFAULT_ACCOUNT_ID,
    client_order_id: Optional[ClientOrderId] = None,
    ts_event: int = 0,
    ts_init: int = 0,
    reconciliation: bool = False,
    due_post_only: bool = False,
) -> OrderRejected:
    """Real NT-core OrderRejected (order.pyx:1983-2009)."""
    return OrderRejected(
        trader_id=trader_id,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        client_order_id=client_order_id or _next_client_order_id(),
        account_id=account_id,
        reason=reason,
        event_id=UUID4(),
        ts_event=ts_event,
        ts_init=ts_init,
        reconciliation=reconciliation,
        due_post_only=due_post_only,
    )


def make_order_canceled(
    *,
    trader_id: TraderId = DEFAULT_TRADER_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    account_id: Optional[AccountId] = DEFAULT_ACCOUNT_ID,
    venue_order_id: Optional[VenueOrderId] = DEFAULT_VENUE_ORDER_ID,
    client_order_id: Optional[ClientOrderId] = None,
    ts_event: int = 0,
    ts_init: int = 0,
    reconciliation: bool = False,
) -> OrderCanceled:
    """Real NT-core OrderCanceled (order.pyx:2285-2308). venue_order_id and
    account_id may be None per the constructor signature."""
    return OrderCanceled(
        trader_id=trader_id,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        client_order_id=client_order_id or _next_client_order_id(),
        venue_order_id=venue_order_id,
        account_id=account_id,
        event_id=UUID4(),
        ts_event=ts_event,
        ts_init=ts_init,
        reconciliation=reconciliation,
    )


def make_order_expired(
    *,
    trader_id: TraderId = DEFAULT_TRADER_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    account_id: Optional[AccountId] = DEFAULT_ACCOUNT_ID,
    venue_order_id: Optional[VenueOrderId] = DEFAULT_VENUE_ORDER_ID,
    client_order_id: Optional[ClientOrderId] = None,
    ts_event: int = 0,
    ts_init: int = 0,
    reconciliation: bool = False,
) -> OrderExpired:
    """Real NT-core OrderExpired (order.pyx:2557-2580). Same shape as
    OrderCanceled."""
    return OrderExpired(
        trader_id=trader_id,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        client_order_id=client_order_id or _next_client_order_id(),
        venue_order_id=venue_order_id,
        account_id=account_id,
        event_id=UUID4(),
        ts_event=ts_event,
        ts_init=ts_init,
        reconciliation=reconciliation,
    )


def make_order_denied(
    *,
    reason: str = "PRE_SUBMIT_REJECTED",
    trader_id: TraderId = DEFAULT_TRADER_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    client_order_id: Optional[ClientOrderId] = None,
    ts_init: int = 0,
) -> OrderDenied:
    """Real NT-core OrderDenied (order.pyx:663-682).

    Note: OrderDenied has NO account_id and NO ts_event field — only
    ts_init. It represents pre-submit denial by the strategy or risk
    engine before the order ever reaches the venue.
    """
    return OrderDenied(
        trader_id=trader_id,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        client_order_id=client_order_id or _next_client_order_id(),
        reason=reason,
        event_id=UUID4(),
        ts_init=ts_init,
    )


# -----------------------------------------------------------------------------
# Position stub
# -----------------------------------------------------------------------------

@dataclass
class StubPosition:
    """Lightweight stand-in for nautilus_trader.model.position.Position.

    Use when tests need direct control over post-fill ``quantity`` and
    ``realized_pnl`` (e.g. testing the partial-vs-full exit branch in
    fill_handlers._resolve_close_pnl per
    docs/SLBT_GATE3_REMEDIATION_2026-05-15.md sec 4.3).

    Carries the attributes L2 fill_handlers reads:
    ``quantity``      — Quantity (.as_double()-able)
    ``realized_pnl``  — Money or None (.as_double()-able when not None)
    ``side``          — PositionSide (LONG | SHORT; FLAT rejected at construction)
    ``avg_px_open``   — float (raw double; matches Position.avg_px_open at
                        position.pyx:95-96)
    ``ts_opened``     — int nanoseconds (matches Position.ts_opened at
                        position.pyx:91; S11 reads this for entry_time_ns
                        fallback in log_trade_close at
                        Newstrategy4dcaCTL_NT.py:1369)
    ``id``, ``strategy_id``, ``instrument_id``,
    ``opening_order_id``, ``closing_order_id``, ``ts_closed``.

    For end-to-end tests that exercise the real NT Cache, build a real
    Position via the exec-engine pathway instead of using this stub.
    """
    id: PositionId
    strategy_id: StrategyId
    instrument_id: InstrumentId
    side: PositionSide
    quantity: Quantity
    avg_px_open: float
    realized_pnl: Optional[Money] = None
    opening_order_id: Optional[ClientOrderId] = None
    closing_order_id: Optional[ClientOrderId] = None
    ts_opened: int = 0
    ts_closed: int = 0


def make_position_stub(
    *,
    side: PositionSide = PositionSide.LONG,
    post_fill_qty: float = 0.001,
    qty_precision: int = 3,
    avg_px_open: float = 50_000.00,
    realized_pnl_usdt: Optional[float] = None,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    position_id: Optional[PositionId] = None,
    opening_order_id: Optional[ClientOrderId] = None,
    closing_order_id: Optional[ClientOrderId] = None,
    ts_opened: int = 0,
    ts_closed: int = 0,
) -> StubPosition:
    """Build a Position-shaped stub for L2 fill_handlers tests.

    Branch hints for sec 4.3 hybrid PnL testing:
      * ``post_fill_qty > 0`` -> PARTIAL exit: NT-core realized_pnl stays 0,
        L2 falls back to arithmetic shadow ``(exit-entry)*qty*direction``.
      * ``post_fill_qty == 0`` with ``realized_pnl_usdt`` set -> FULL exit:
        L2 reads ``position.realized_pnl.as_double()`` as primary.
      * ``realized_pnl_usdt=None`` -> field stays None (pre-FLAT-close state).

    PositionSide.FLAT is rejected because HEDGING PositionId requires a
    LONG or SHORT suffix per build_hedging_position_id contract.

    NT-core Quantity rounding caveat: ``Quantity(value, precision=N)``
    silently rounds to N decimal places (e.g. ``Quantity(0.0005, precision=3)``
    becomes ``0.001``). Pass ``qty_precision`` wide enough to preserve the
    ``post_fill_qty`` you intend to test against — typically
    ``qty_precision >= -floor(log10(post_fill_qty)) + 1``.
    """
    if side not in (PositionSide.LONG, PositionSide.SHORT):
        raise ValueError(
            f"StubPosition supports PositionSide.LONG or SHORT only; "
            f"got {side!r}."
        )
    pid = position_id or build_hedging_position_id("S4", "BTCUSDT", 1, side)
    pnl = (
        Money(realized_pnl_usdt, USDT)
        if realized_pnl_usdt is not None
        else None
    )
    return StubPosition(
        id=pid,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        side=side,
        quantity=Quantity(post_fill_qty, precision=qty_precision),
        avg_px_open=avg_px_open,
        realized_pnl=pnl,
        opening_order_id=opening_order_id,
        closing_order_id=closing_order_id,
        ts_opened=ts_opened,
        ts_closed=ts_closed,
    )


# -----------------------------------------------------------------------------
# Cache stub + paired close-fill helper
# -----------------------------------------------------------------------------

@dataclass
class StubOrder:
    """Lightweight stand-in for nautilus_trader.model.orders.Order.

    Exposes the read interface the L2 entry-finalize path uses:
    ``quantity`` / ``filled_qty`` / ``leaves_qty`` / ``avg_px`` / ``status`` /
    ``client_order_id`` / ``side`` / ``instrument_id`` / ``position_id``.
    The latter three mirror NT-core's ``Order`` attributes at
    base.pyx:194-197 / base.pxd:78-84.

    State mutation is via ``apply_slice`` (mirrors NT-core's
    ``Order._filled`` at base.pyx:1173 — also sets ``position_id`` on
    first fill per base.pyx:1181) and the terminal-state helpers
    ``apply_cancel`` / ``apply_reject`` / ``apply_expire``.

    Multi-slice tests advance the StubOrder via ``apply_slice`` BEFORE
    invoking the handler on the corresponding OrderFilled event, matching
    NT-core's mutate-cache-then-publish-event ordering at
    engine.pyx:1310-1324.
    """
    quantity: Quantity
    client_order_id: ClientOrderId
    filled_qty: Quantity
    leaves_qty: Quantity
    avg_px: float = 0.0
    status: OrderStatus = OrderStatus.ACCEPTED
    side: OrderSide = OrderSide.BUY
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID
    position_id: Optional[PositionId] = None

    def apply_slice(
        self,
        last_qty: float,
        last_px: float,
        *,
        qty_precision: int,
        position_id: Optional[PositionId] = None,
    ) -> None:
        """Advance state as NT-core would after one partial-fill execution.

        Volume-weighted ``avg_px`` matches base.pyx:1222 ``_calculate_avg_px``;
        status flips to ``FILLED`` only when ``leaves_qty`` reaches zero.

        ``position_id`` is set on the first fill (per base.pyx:1181). Pass
        an explicit ``position_id=`` to override what gets stamped on first
        fill; if absent, the StubOrder's existing ``position_id`` (if any)
        is preserved.
        """
        prev_filled = self.filled_qty.as_double()
        prev_avg_x_qty = prev_filled * self.avg_px
        new_filled = prev_filled + last_qty
        new_leaves = max(self.quantity.as_double() - new_filled, 0.0)
        self.filled_qty = Quantity(new_filled, precision=qty_precision)
        self.leaves_qty = Quantity(new_leaves, precision=qty_precision)
        self.avg_px = (prev_avg_x_qty + last_qty * last_px) / new_filled
        self.status = (
            OrderStatus.FILLED if new_leaves <= 0 else OrderStatus.PARTIALLY_FILLED
        )
        if prev_filled == 0.0:
            # First fill: NT-core stamps position_id here (base.pyx:1181).
            if position_id is not None:
                self.position_id = position_id

    def apply_cancel(self) -> None:
        self.status = OrderStatus.CANCELED

    def apply_reject(self) -> None:
        self.status = OrderStatus.REJECTED

    def apply_expire(self) -> None:
        self.status = OrderStatus.EXPIRED


@dataclass
class StubCache:
    """Lightweight stand-in for nautilus_trader.cache.Cache.

    Exposes only the slice of NT Cache that L2 reads:
      ``position(position_id)`` -> StubPosition | None
      ``positions_closed(strategy_id=...)`` -> list[StubPosition]
      ``positions_open(strategy_id=...)`` -> list[StubPosition]
      ``order(client_order_id)`` -> StubOrder | None   (P7-K: final-slice gate)

    Use when L2 helpers (fill_handlers / daily_kill) need to control what
    the cache returns without instantiating the full NT-core Cache.

    `closed_positions` and `open_positions` are populated explicitly via
    make_cache_stub kwargs; `position(pid)` looks up across both sets.
    """
    _positions: dict
    _closed: list = None
    _open: list = None
    _orders: dict = None

    def __post_init__(self):
        if self._closed is None:
            self._closed = []
        if self._open is None:
            self._open = []
        if self._orders is None:
            self._orders = {}

    def position(self, position_id: PositionId) -> Optional[StubPosition]:
        return self._positions.get(position_id)

    def positions_closed(self, strategy_id: Optional[StrategyId] = None) -> list:
        """Mirrors Cache.positions_closed(strategy_id=...) at cache.pyx:5397.
        When strategy_id is provided, filters; otherwise returns all closed."""
        if strategy_id is None:
            return list(self._closed)
        return [p for p in self._closed if p.strategy_id == strategy_id]

    def positions_open(self, strategy_id: Optional[StrategyId] = None) -> list:
        """Mirrors Cache.positions_open(strategy_id=...) at cache.pyx:5362."""
        if strategy_id is None:
            return list(self._open)
        return [p for p in self._open if p.strategy_id == strategy_id]

    def order(self, client_order_id) -> Optional[StubOrder]:
        """Mirrors Cache.order(client_order_id) at cache.pyx (keyed by coid string)."""
        key = client_order_id.value if hasattr(client_order_id, "value") else str(client_order_id)
        return self._orders.get(key)


def make_cache_stub(
    *positions: StubPosition,
    closed: Optional[list] = None,
    open_: Optional[list] = None,
    orders: Optional[list] = None,
) -> StubCache:
    """Build a StubCache.

    Positional args populate the ``position(pid)`` lookup (typical for
    fill_handlers tests where a single in-flight position is paired with
    a fill event).

    ``closed=[...]`` populates ``positions_closed(strategy_id=...)``
    (typical for daily_kill cache-fallback tests).

    ``open_=[...]`` populates ``positions_open(strategy_id=...)``.

    ``orders=[StubOrder, ...]`` populates ``order(client_order_id)`` lookup
    (typical for the P7-K entry-finalize tests where the handler reads
    ``order.status`` and ``order.filled_qty`` off the cache).
    """
    pos_lookup = {p.id: p for p in positions}
    # Also include closed/open positions in the lookup so position(pid) works
    # uniformly regardless of which list a position lives in.
    for p in (closed or []):
        pos_lookup.setdefault(p.id, p)
    for p in (open_ or []):
        pos_lookup.setdefault(p.id, p)
    order_lookup = {o.client_order_id.value: o for o in (orders or [])}
    return StubCache(
        _positions=pos_lookup,
        _closed=list(closed or []),
        _open=list(open_ or []),
        _orders=order_lookup,
    )


def make_slice_sequence(
    *,
    slice_qtys: list,
    slice_prices: Optional[list] = None,
    order_side: OrderSide = OrderSide.BUY,
    qty_precision: int = 3,
    px_precision: int = 2,
    client_order_id: Optional[ClientOrderId] = None,
    position_id: Optional[PositionId] = None,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    reconciliation: bool = False,
):
    """Mint ONE shared ClientOrderId + a StubOrder + N OrderFilled events.

    The N events share the same ``client_order_id`` (mirroring NT-core's
    Binance futures dispatch at adapters/binance/futures/schemas/user.py:553
    where each TRADE event for an order carries the same ``c`` field) but
    receive distinct auto-minted ``trade_id`` per slice (Binance's ``t``).

    Each event's ``last_qty`` is the per-slice qty — NOT cumulative — to
    match the contract documented at order.pyx:4541-4544 ("the fill quantity
    for this execution").

    The returned StubOrder starts at ``OrderStatus.ACCEPTED`` with
    ``filled_qty=0``. Tests advance the StubOrder via ``order.apply_slice(...)``
    BEFORE invoking the handler on each event, to mirror NT-core's
    mutate-then-publish ordering (engine.pyx:1310-1324).

    Typical usage::

        order, events = make_slice_sequence(
            slice_qtys=[67.0, 67.0, 263.0],
            slice_prices=[0.420, 0.431, 0.436],
            qty_precision=0, px_precision=3,
        )
        cache = make_cache_stub(orders=[order])
        strategy = make_strategy_stub(cache=cache)
        meta = StubEntryMetadata(direction="long", entry_price=0.42)
        strategy.register_pending_entry(events[0].client_order_id.value, meta)

        for evt, fill_qty, fill_px in zip(events, [67.0, 67.0, 263.0],
                                          [0.420, 0.431, 0.436]):
            order.apply_slice(fill_qty, fill_px, qty_precision=0)
            handle_entry_fill(strategy, evt)

        # After last iteration: order.status == FILLED; handler ran finalize work
        # ONCE (on the final slice) with cumulative qty 397.

    Returns
    -------
    (StubOrder, list[OrderFilled])
        Order pre-populated for cache attachment; events in slice order.
    """
    if not slice_qtys:
        raise ValueError("make_slice_sequence requires at least one slice")
    if slice_prices is None:
        slice_prices = [50_000.00] * len(slice_qtys)
    if len(slice_prices) != len(slice_qtys):
        raise ValueError(
            f"slice_prices length ({len(slice_prices)}) must match "
            f"slice_qtys length ({len(slice_qtys)})"
        )

    coid = client_order_id or _next_client_order_id(prefix="SLICE")
    pid = position_id or _default_position_id(order_side)
    total_qty = sum(slice_qtys)

    order = StubOrder(
        quantity=Quantity(total_qty, precision=qty_precision),
        client_order_id=coid,
        filled_qty=Quantity(0.0, precision=qty_precision),
        leaves_qty=Quantity(total_qty, precision=qty_precision),
        avg_px=0.0,
        status=OrderStatus.ACCEPTED,
        side=order_side,
        instrument_id=instrument_id,
        position_id=None,  # set by apply_slice on first fill (mirrors base.pyx:1181)
    )

    events = []
    for slice_qty, slice_px in zip(slice_qtys, slice_prices):
        events.append(make_order_filled(
            order_side=order_side,
            last_qty=slice_qty,
            last_px=slice_px,
            qty_precision=qty_precision,
            px_precision=px_precision,
            client_order_id=coid,
            position_id=pid,
            instrument_id=instrument_id,
            strategy_id=strategy_id,
            reconciliation=reconciliation,
        ))
    return order, events


def make_single_fill_with_filled_order(
    *,
    last_qty: float = 0.001,
    last_px: float = 50_000.00,
    qty_precision: int = 3,
    px_precision: int = 2,
    order_side: OrderSide = OrderSide.BUY,
    client_order_id: Optional[ClientOrderId] = None,
    position_id: Optional[PositionId] = None,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    reconciliation: bool = False,
):
    """Convenience wrapper for the common P7-K test setup: ONE fill paired
    with a StubOrder already at ``OrderStatus.FILLED`` (single-slice happy
    path). The handler's status gate
    (``order.status == OrderStatus.FILLED``) passes immediately so the
    test exercises the full dispatcher + finalize_entry flow.

    For multi-slice scenarios use :func:`make_slice_sequence` directly and
    call ``order.apply_slice`` between events.

    Returns
    -------
    (OrderFilled, StubOrder)
        Both share the same ``client_order_id`` and ``position_id``;
        the StubOrder is pre-advanced to ``FILLED`` with ``filled_qty ==
        last_qty`` and ``avg_px == last_px``.
    """
    order, events = make_slice_sequence(
        slice_qtys=[last_qty],
        slice_prices=[last_px],
        order_side=order_side,
        qty_precision=qty_precision,
        px_precision=px_precision,
        client_order_id=client_order_id,
        position_id=position_id,
        instrument_id=instrument_id,
        strategy_id=strategy_id,
        reconciliation=reconciliation,
    )
    order.apply_slice(
        last_qty,
        last_px,
        qty_precision=qty_precision,
        position_id=events[0].position_id,
    )
    return events[0], order


def make_close_fill_with_position(
    *,
    side: PositionSide = PositionSide.LONG,
    entry_price: float = 50_000.00,
    exit_price: float = 51_000.00,
    pre_fill_qty: float = 0.001,
    post_fill_qty: float = 0.0,
    qty_precision: int = 3,
    px_precision: int = 2,
    realized_pnl_usdt: Optional[float] = None,
    ts_opened: int = 0,
    ts_event: int = 0,
    strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    instrument_id: InstrumentId = DEFAULT_INSTRUMENT_ID,
    position_id: Optional[PositionId] = None,
):
    """Build a paired ``(close-fill OrderFilled, post-fill StubPosition)``
    where both share the same ``position_id``, ready to be fed to L2
    ``fill_handlers._resolve_close_pnl`` tests (§4.3 hybrid PnL).

    The OrderFilled represents the closing fill leg; its ``order_side`` is
    the opposite of ``side`` (LONG closed by SELL; SHORT closed by BUY).
    Its ``last_qty`` is the closing-leg size = ``pre_fill_qty - post_fill_qty``.

    The StubPosition represents the cache state **after** the closing fill
    is applied — so ``post_fill_qty`` is what ``cache.position(pid).quantity``
    will report.

    Returns ``(OrderFilled, StubPosition)``.

    Constraint: ``pre_fill_qty > post_fill_qty >= 0`` (closing fill must
    reduce qty, never increase it). Violation raises ``ValueError``.

    Branch hints (mirror make_position_stub):
      * ``post_fill_qty > 0`` -> partial exit; ``realized_pnl_usdt`` stays None.
      * ``post_fill_qty == 0`` -> full exit; pass ``realized_pnl_usdt`` to
        simulate NT-core's FLAT-close PnL stamping.
    """
    if side not in (PositionSide.LONG, PositionSide.SHORT):
        raise ValueError(
            f"make_close_fill_with_position requires LONG or SHORT; got {side!r}."
        )
    if pre_fill_qty <= 0 or post_fill_qty < 0 or pre_fill_qty <= post_fill_qty:
        raise ValueError(
            f"Closing fill must reduce qty: pre_fill_qty ({pre_fill_qty}) > "
            f"post_fill_qty ({post_fill_qty}) >= 0."
        )
    last_qty = pre_fill_qty - post_fill_qty
    pid = position_id or build_hedging_position_id("S4", "BTCUSDT", 1, side)
    close_side = OrderSide.SELL if side == PositionSide.LONG else OrderSide.BUY

    fill = make_order_filled(
        order_side=close_side,
        last_qty=last_qty,
        last_px=exit_price,
        qty_precision=qty_precision,
        px_precision=px_precision,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        position_id=pid,
        ts_event=ts_event,
        ts_init=ts_event,
    )
    position = make_position_stub(
        side=side,
        post_fill_qty=post_fill_qty,
        qty_precision=qty_precision,
        avg_px_open=entry_price,
        realized_pnl_usdt=realized_pnl_usdt,
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        position_id=pid,
        ts_opened=ts_opened,
    )
    return fill, position


# -----------------------------------------------------------------------------
# Strategy stub (Phase 1.2 dependency — supports L2 fill_handlers tests)
# -----------------------------------------------------------------------------

class _PgRecorder:
    """Stand-in for sdk.pg_trade_writer.PgTradeWriter.

    Captures ``log_trade_open`` and ``log_trade_close`` call kwargs into
    public lists so tests can assert on call args without standing up a
    real PostgreSQL connection. Returns ``next_pg_id`` from
    ``log_trade_open`` to mirror the real writer's ``Optional[int]``
    return contract (pg_trade_writer.py:160).
    """

    def __init__(self, *, next_pg_id: Optional[int] = 1, connected: bool = True):
        self.log_trade_open_calls: list = []
        self.log_trade_close_calls: list = []
        self.next_pg_id = next_pg_id
        self._connected = connected

    @property
    def connected(self) -> bool:
        return self._connected

    def log_trade_open(self, **kwargs) -> Optional[int]:
        self.log_trade_open_calls.append(kwargs)
        return self.next_pg_id

    def log_trade_close(self, **kwargs) -> None:
        self.log_trade_close_calls.append(kwargs)


@dataclass
class _StrategyStubCfg:
    """Stub-side cfg namespace. Override fields per test."""
    hard_floor_pct: float = 0.0
    dry_run: bool = False
    nui_strategy_id: str = "test_strategy"
    nui_display_name: str = "Test Strategy"
    nui_version: str = "1.0.0"
    strategy_version: str = "1.0.0"
    pg_nt_position_id_enabled: bool = True


class StrategyStub:
    """Test stand-in for an NT Strategy + PositionMetadataMixin + SDK-bootstrapped
    state. Exposes the ``strategy.*`` attribute surface that L2 fill_handlers
    reads (see SLBT remediation §4.5 SDK bootstrap contract).

    Mirrors:
      - ``cache.position(pid)``      via embedded StubCache
      - ``log``                      real Python ``logging.Logger`` (so
                                     ``log.warning(...)`` works in L2 code)
      - ``cfg.*``                    via _StrategyStubCfg dataclass
      - ``_pg``                      _PgRecorder (or None)
      - ``_nui_client``              opaque (None or test-provided)
      - ``id``                       StrategyId
      - PositionMetadataMixin methods (register_pending_*, pop_pending_*,
        attach_metadata, detach_metadata, get_metadata, clear_pending_order)
        — direct port of strategies/shared/position_metadata_mixin.py
        contract; tests can interact identically to a real strategy.

    Methods that the hard_floor_stop / order_factory / submit_order paths
    need (e.g. ``order_factory.stop_market``, ``cache.instrument``) are NOT
    implemented — tests must monkeypatch ``submit_hard_floor_stop`` /
    ``cancel_hard_floor_stop`` at the fill_handlers import site.
    """

    def __init__(
        self,
        *,
        cache: Optional[StubCache] = None,
        cfg: Optional[_StrategyStubCfg] = None,
        pg: Optional[_PgRecorder] = None,
        nui_client=None,
        log=None,
        strategy_id: StrategyId = DEFAULT_STRATEGY_ID,
    ):
        import logging as _logging
        self.cache = cache if cache is not None else make_cache_stub()
        self.cfg = cfg if cfg is not None else _StrategyStubCfg()
        # Mirror NT-core's ``Strategy.__init__`` (trading/strategy.pyx:163)
        # which always sets ``self.config = config``. Shared P7-K helpers
        # read from ``self.config``; we keep the ``self.cfg`` alias for
        # backward-compat with older test code that mutated ``strategy.cfg``.
        self.config = self.cfg
        self._pg = pg if pg is not None else _PgRecorder()
        self._nui_client = nui_client
        self.log = log if log is not None else _logging.getLogger("strategy_stub")
        self.id = strategy_id
        # PositionMetadataMixin state
        self._position_metadata: dict = {}
        self._pending_entry_ctx: dict = {}
        self._pending_exit_ctx: dict = {}

    # ── PositionMetadataMixin surface (mirrors position_metadata_mixin.py) ──

    def register_pending_entry(self, coid_value: str, metadata) -> None:
        self._pending_entry_ctx[coid_value] = metadata

    def register_pending_exit(self, coid_value: str, symbol: str) -> None:
        self._pending_exit_ctx[coid_value] = symbol

    def pop_pending_entry_context(self, coid_value: str):
        return self._pending_entry_ctx.pop(coid_value, None)

    def pop_pending_exit_context(self, coid_value: str) -> Optional[str]:
        return self._pending_exit_ctx.pop(coid_value, None)

    def clear_pending_order(self, coid_value: str) -> None:
        self._pending_entry_ctx.pop(coid_value, None)
        self._pending_exit_ctx.pop(coid_value, None)

    def attach_metadata(self, pid_value: str, metadata) -> None:
        self._position_metadata[pid_value] = metadata

    def detach_metadata(self, pid_value: str):
        return self._position_metadata.pop(pid_value, None)

    def get_metadata(self, pid_value: str):
        return self._position_metadata.get(pid_value)


def make_strategy_stub(**kwargs) -> StrategyStub:
    """Convenience factory: ``make_strategy_stub(cache=..., cfg=..., pg=...)``."""
    return StrategyStub(**kwargs)


# -----------------------------------------------------------------------------
# Default L2 EntryMetadata for fill_handlers tests
# -----------------------------------------------------------------------------

@dataclass
class StubEntryMetadata:
    """Minimal EntryMetadata exposing the §4.3-required interface
    (``direction``, ``entry_price``, ``entry_time_ns``) plus the
    ``record_open``-required optional fields with sensible defaults.

    Strategies extend this with their own per-strategy fields; L2 reads
    via ``getattr(meta, name, default)`` so unknown fields fall back to
    defaults.
    """
    direction: str = "long"
    entry_price: float = 50_000.00
    entry_time_ns: int = 0
    entry_tag: str = ""
    theta: float = 0.0
    alpha: float = 0.0
    L: float = 0.0
    is_sharpe: float = 0.0
    weight: float = 0.0
    month_key: str = ""
