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
from typing import TYPE_CHECKING, Any, Iterable

from nautilus_trader.model.enums import OrderSide, TriggerType, TimeInForce

if TYPE_CHECKING:
    from nautilus_trader.model.identifiers import InstrumentId, PositionId
    from nautilus_trader.trading.strategy import Strategy

# Phase I (I-1, LD-I-4, 2026-06-23): every protective/exit safety order carries
# this tag so the RiskEngine never-drop safety lane (I-1b) and the retry backstop
# (I-1a) can identify it WITHOUT relying on reduce_only (which Binance SPOT omits,
# see the spot branch below). The STRING VALUE is a cross-process contract — it
# MUST match the NT-V3 SDK close tagging (nui/sdk/client.py) and NT-core
# risk/engine.pyx's safety-lane check. Do not change it in isolation.
SAFETY_ORDER_TAG = "safety"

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
            tags=["hard_floor", SAFETY_ORDER_TAG],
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
            tags=["hard_floor", SAFETY_ORDER_TAG],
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


# ── Phase 15 3G-D: orphan-proof protective-order cancel for force_exit ────────
#
# The per-symbol ``cancel_hard_floor_stop`` above is correct for a NORMAL exit
# (the on_order_filled handler knows the exact ``position_key`` it submitted the
# stop under). It is the WRONG tool for an operator force_exit, and trusting it
# there is the 3G-D live fault:
#
#   * Key-namespace mismatch — the hard-floor stop is keyed by
#     ``event.instrument_id.symbol.value`` (e.g. ``"LAUSDT-PERP"``), but the
#     operator force_exit payload carries the bare ``live_trades`` symbol (e.g.
#     ``"LA"``). ``_hard_floor_stops.pop("LA")`` misses the ``"LAUSDT-PERP"``
#     entry → the stop is left live on the book (the LA orphan found in 3g).
#   * Not restart-safe — ``_hard_floor_stops`` is in-memory, so after a process
#     restart the dict is EMPTY while the stops still live on the exchange; a
#     dict-keyed cancel then orphans EVERY floor.
#   * Floor-only — it never touches a reduce-only TP/SL the strategy may hold.
#
# The helpers below cancel by enumerating the authoritative NT cache instead of
# the in-memory dict, so they are key-proof, restart-safe, and complete.


def cancel_protective_orders_for_positions(
    strategy: Strategy, target_position_ids: Iterable[str] | None
) -> int:
    """Cancel the WORKING protective orders belonging to ``target_position_ids``
    (a list of ``nt_position_id`` strings — the exact positions a force_exit is
    closing).

    A working order is *protective* when it carries the ``hard_floor`` tag OR is
    ``reduce_only`` (the catastrophic floor plus any reduce-only TP/SL/trailing
    exit). Operator close orders are NEVER cancelled: any order tagged
    ``cmd:<id>`` (this force_exit's own tagged close, or another operator close
    in flight) is skipped.

    Scope is **per position**, resolved through the NT cache's authoritative
    order→position index (``cache.position_id(client_order_id)``, populated at
    submit time when the order was submitted with a ``position_id``). This is
    deliberate, not instrument-scoped:

      * HEDGING (S6) holds multiple positions on the SAME instrument; an
        instrument-scoped cancel would strip a sibling position's stop. Matching
        by position_id cancels only the target's stop (3G-D R1 C1).
      * SPOT (S11): resolving the cancel scope through a Position *object* is
        fragile (the vendor adapter may not model a spot Position the same way,
        and the SDK's own close path treats spot positions as cache-absent —
        ``nui/sdk/client.py``). The order→position INDEX, by contrast, is set at
        submit for spot too, so matching against it is robust regardless of
        whether a Position object is present (3G-D R1 C2).

    A protective order whose cache position_id is unknown (submitted without a
    position_id) is NOT cancelled by a targeted force_exit — we will not strip a
    stop we cannot prove belongs to the target (re-opening the HEDGING hole).
    It is logged so an unstamped-stop strategy surfaces instead of silently
    misbehaving.

    Used by the force_exit handlers AFTER a close is submitted, so a flatten can
    never leave a stop orphaned on the book. Best-effort: a single failing order
    is logged and skipped; the loop never raises. Returns the number of cancel
    requests submitted, and drops any matching ``_hard_floor_stops`` bookkeeping.
    """
    targets = {str(p) for p in (target_position_ids or [])}
    if not targets:
        return 0
    try:
        open_orders = list(strategy.cache.orders_open(strategy_id=strategy.id))
    except Exception as exc:  # noqa: BLE001 — must not break the NT loop
        strategy.log.error(f"[FORCE_EXIT] orders_open lookup failed: {exc}")
        return 0

    cancelled_coids: set = set()
    for order in open_orders:
        try:
            if not order.is_open:
                continue
            tags = list(getattr(order, "tags", None) or [])
            # Never cancel an operator close (this force_exit's own tagged close,
            # or another in-flight operator close).
            if any(str(t).startswith("cmd:") for t in tags):
                continue
            is_protective = ("hard_floor" in tags) or bool(
                getattr(order, "is_reduce_only", False)
            )
            if not is_protective:
                continue
            opid = strategy.cache.position_id(order.client_order_id)
            if opid is None:
                strategy.log.warning(
                    f"[FORCE_EXIT] protective order {order.client_order_id} on "
                    f"{order.instrument_id} has no cache position_id — NOT "
                    "cancelling (cannot prove it belongs to the target position)"
                )
                continue
            if str(opid) not in targets:
                continue
            strategy.cancel_order(order)
            cancelled_coids.add(order.client_order_id)
            strategy.log.info(
                f"[FORCE_EXIT] canceled protective order {order.client_order_id} "
                f"for position {opid} on {order.instrument_id} "
                f"type={getattr(order, 'order_type', '?')} "
                f"reduce_only={getattr(order, 'is_reduce_only', '?')} tags={tags}"
            )
        except Exception as exc:  # noqa: BLE001
            strategy.log.error(
                "[FORCE_EXIT] cancel failed for "
                f"{getattr(order, 'client_order_id', '?')}: {exc}"
            )

    # Drop stale _hard_floor_stops bookkeeping for any coid we just cancelled.
    floors = getattr(strategy, "_hard_floor_stops", None)
    if isinstance(floors, dict) and floors and cancelled_coids:
        for key in [k for k, v in list(floors.items()) if v in cancelled_coids]:
            floors.pop(key, None)
    return len(cancelled_coids)


def resolve_force_exit_target_position_ids(
    strategy: Strategy, payload: dict, nui_client: Any
) -> list:
    """Return the exact ``nt_position_id`` string(s) a force_exit will close, for
    the protective-order cancel scope. Handles a single close AND ``'all'``
    (symbol-filtered) uniformly via ``resolve_force_exit_targets`` — which reads
    PG ``live_trades`` (cache-independent, so it works for spot AND futures).

    MUST be called BEFORE the close is submitted: the close flattens the
    position(s), after which the PG rows / cache state no longer reflect the
    targets. Read-only.

    Returns ``[]`` when nothing resolves (already flat / unknown ref / DB error);
    the caller then cancels nothing, and the no-consumer reaper backstop covers
    any genuinely stuck command.
    """
    try:
        return [str(p) for p in nui_client.resolve_force_exit_targets(payload)]
    except Exception as exc:  # noqa: BLE001
        strategy.log.warning(
            f"[FORCE_EXIT] cancel-scope target resolve failed ({exc}) — "
            "protective-order cancel skipped; the reaper backstop still applies"
        )
        return []
