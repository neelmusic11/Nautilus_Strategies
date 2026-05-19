"""
AL-P1-ORD-001: Hard Floor Stop — Exchange-Level Catastrophic Protection

Submits a StopMarketOrder to the exchange at a fixed percentage below (long)
or above (short) the entry price.  This stop survives strategy process crashes
because it lives on the exchange order book, not in Python memory.

Usage in a strategy's on_order_filled handler:

    from strategies.shared.hard_floor_stop import (
        submit_hard_floor_stop,
        cancel_hard_floor_stop,
    )

    # On entry fill:
    submit_hard_floor_stop(
        strategy=self,
        instrument_id=event.instrument_id,
        direction="long",
        entry_price=float(event.last_px),
        quantity=float(event.last_qty),
        position_id=event.position_id,   # required for HEDGING
        position_key=sym,                 # dict key for tracking
        floor_pct=0.20,                   # 20% catastrophic floor
        reduce_only=True,                 # futures only
    )

    # On exit fill:
    cancel_hard_floor_stop(strategy=self, position_key=sym)
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from nautilus_trader.model.enums import OrderSide, TriggerType, TimeInForce

if TYPE_CHECKING:
    from nautilus_trader.model.identifiers import InstrumentId, PositionId
    from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)


def compute_floor_price(
    entry_price: float,
    direction: str,
    floor_pct: float,
) -> float:
    """Return the trigger price for a catastrophic hard floor stop.

    Long:  entry_price * (1 - floor_pct)   — stop triggers BELOW entry
    Short: entry_price * (1 + floor_pct)   — stop triggers ABOVE entry
    """
    if floor_pct <= 0.0 or floor_pct > 1.0:
        raise ValueError(
            f"floor_pct must be between 0 (exclusive) and 1 (inclusive), got {floor_pct}"
        )
    if direction == "long":
        return entry_price * (1.0 - floor_pct)
    elif direction == "short":
        return entry_price * (1.0 + floor_pct)
    else:
        raise ValueError(f"direction must be 'long' or 'short', got {direction!r}")


def submit_hard_floor_stop(
    strategy: Strategy,
    instrument_id: InstrumentId,
    direction: str,
    entry_price: float,
    quantity: float,
    position_id: PositionId | None = None,
    position_key: str = "",
    floor_pct: float = 0.20,
    reduce_only: bool = True,
    trigger_type: TriggerType = TriggerType.LAST_PRICE,
    account_type: str = "futures",
    spot_slippage_pct: float = 0.005,
) -> None:
    """Submit a catastrophic hard floor stop on the exchange.

    Dispatches by ``account_type``:
      * ``futures`` (default): StopMarketOrder with reduce_only honored.
      * ``spot``: StopLimitOrder (Binance SPOT does not support STOP_MARKET).
        Limit price = trigger * (1 - spot_slippage_pct) for long-side SELL
        and trigger * (1 + spot_slippage_pct) for short-side BUY. The
        ``reduce_only`` parameter is silently ignored on SPOT (not supported
        by the venue).

    The stop is tracked in ``strategy._hard_floor_stops[position_key]`` so it
    can be canceled when the position closes normally.  If a stop already exists
    for this position_key, the call is a no-op (prevents duplicates).
    """
    # Ensure tracking dict exists
    if not hasattr(strategy, "_hard_floor_stops"):
        strategy._hard_floor_stops = {}

    # Derive position_key from instrument if not provided
    if not position_key:
        position_key = str(instrument_id)

    # Skip if already tracked
    if position_key in strategy._hard_floor_stops:
        strategy.log.info(
            f"[HARD_FLOOR] skip — stop already tracked for {position_key}"
        )
        return

    instrument = strategy.cache.instrument(instrument_id)
    if instrument is None:
        strategy.log.error(
            f"[HARD_FLOOR] instrument not found: {instrument_id}"
        )
        return

    # Compute floor trigger price
    floor_price = compute_floor_price(entry_price, direction, floor_pct)
    trigger_price = instrument.make_price(floor_price)

    # Closing side
    order_side = OrderSide.SELL if direction == "long" else OrderSide.BUY

    # Round quantity to instrument precision
    qty = instrument.make_qty(quantity)

    account_type_lc = (account_type or "futures").strip().lower()

    if account_type_lc == "spot":
        # Binance SPOT rejects STOP_MARKET (N-23). Use STOP_LIMIT with a
        # protective limit price set on the unfavourable side of the trigger
        # to maximise fill probability in a fast-moving market.
        if direction == "long":
            limit_raw = floor_price * (1.0 - spot_slippage_pct)
        else:
            limit_raw = floor_price * (1.0 + spot_slippage_pct)
        limit_price = instrument.make_price(limit_raw)

        stop = strategy.order_factory.stop_limit(
            instrument_id=instrument_id,
            order_side=order_side,
            quantity=qty,
            price=limit_price,
            trigger_price=trigger_price,
            trigger_type=trigger_type,
            time_in_force=TimeInForce.GTC,
            # reduce_only omitted — Binance SPOT does not support it
            tags=["hard_floor"],
        )
    else:
        stop = strategy.order_factory.stop_market(
            instrument_id=instrument_id,
            order_side=order_side,
            quantity=qty,
            trigger_price=trigger_price,
            trigger_type=trigger_type,
            time_in_force=TimeInForce.GTC,
            reduce_only=reduce_only,
            tags=["hard_floor"],
        )

    # Track the stop
    strategy._hard_floor_stops[position_key] = stop.client_order_id

    # Submit — include position_id for HEDGING OMS
    if position_id is not None:
        strategy.submit_order(stop, position_id=position_id)
    else:
        strategy.submit_order(stop)

    if account_type_lc == "spot":
        strategy.log.info(
            f"[HARD_FLOOR] submitted SPOT {order_side.name} stop_limit for "
            f"{position_key} trigger={trigger_price} limit={limit_price} "
            f"floor_pct={floor_pct:.0%} coid={stop.client_order_id}"
        )
    else:
        strategy.log.info(
            f"[HARD_FLOOR] submitted {order_side.name} stop for {position_key} "
            f"trigger={trigger_price} floor_pct={floor_pct:.0%} "
            f"coid={stop.client_order_id}"
        )


def cancel_hard_floor_stop(
    strategy: Strategy,
    position_key: str,
) -> None:
    """Cancel the hard floor stop for a position that closed normally.

    If the stop already filled (catastrophic scenario) or was already
    canceled, this is a safe no-op — it just cleans up the tracking dict.
    """
    if not hasattr(strategy, "_hard_floor_stops"):
        return

    coid = strategy._hard_floor_stops.pop(position_key, None)
    if coid is None:
        return

    # Find the open order by client_order_id
    open_orders = strategy.cache.orders_open(strategy_id=strategy.id)
    for order in open_orders:
        if order.client_order_id == coid and order.is_open:
            strategy.cancel_order(order)
            strategy.log.info(
                f"[HARD_FLOOR] canceled stop for {position_key} coid={coid}"
            )
            return

    # Stop not found in open orders — already filled or canceled
    strategy.log.info(
        f"[HARD_FLOOR] stop for {position_key} already gone (filled/canceled)"
    )
