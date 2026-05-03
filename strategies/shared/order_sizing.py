"""
shared/order_sizing.py — Binance-compatible order quantity quantization.

Why this module exists
----------------------
NT-core's `Instrument.make_qty()` rounds to `size_precision` (number of
decimal places), but Binance enforces a stricter `LOT_SIZE` filter on
`size_increment` (the step / tick size). For low-priced tokens like
BABYUSDT, `size_increment` is `1.0` (whole tokens) while
`size_precision` may be 8 — `make_qty(3976.14314115)` returns
`3976.14314115` and Binance rejects with `-1013 Filter failure: LOT_SIZE`.

`quantize_qty_to_step` floor-rounds to `size_increment` BEFORE
`make_qty`, then applies `min_quantity` and `min_notional` gates so the
strategy never wastes a `submit_order` round-trip on an order Binance
will refuse.

Discovered 2026-05-03 during WS-3 Option E Phase 2.1 soak — the canary
strategy (ns4dca-ctl) was retrying BABYUSDT entries every 5 minutes,
each rejected, never holding any position. This helper fixes the entry
sizing path; callers may apply it to exit / reduce sites too if they
ever encounter LOT_SIZE rejection there.

Usage
-----
    from strategies.shared.order_sizing import quantize_qty_to_step

    qty_raw = stake_usdt / price
    qty = quantize_qty_to_step(qty_raw, instrument, price=price)
    if qty is None or qty <= 0:
        return  # below min_quantity / min_notional / step => skip
    order = self.order_factory.market(
        instrument_id=instrument.id,
        order_side=OrderSide.BUY,
        quantity=qty,
        time_in_force=TimeInForce.IOC,
    )
"""
from __future__ import annotations

import math
from typing import Optional


__all__ = ["quantize_qty_to_step"]


def _to_float(value) -> Optional[float]:
    """Coerce NT-core Quantity / Decimal / Price to float, returning None
    if the value is missing or unparseable. Tolerant of API drift across
    NT-core versions where some fields are exposed as `Quantity`, others
    as `Decimal`, others as plain `float`.
    """
    if value is None:
        return None
    # NT-core's Quantity / Price expose `as_double()`; Decimal needs float()
    if hasattr(value, "as_double"):
        try:
            return float(value.as_double())
        except Exception:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def quantize_qty_to_step(
    qty_raw: float,
    instrument,
    price: Optional[float] = None,
):
    """Return an `instrument.make_qty()` Quantity that satisfies Binance's
    `LOT_SIZE` + `MIN_NOTIONAL` filters, or `None` if the input cannot be
    sized to any valid order.

    Steps:
      1. Read `instrument.size_increment` (the LOT_SIZE step).
      2. Floor `qty_raw` to the nearest multiple of step.
      3. Reject if result < `instrument.min_quantity`.
      4. If `price` is supplied AND `instrument.min_notional` is set,
         reject if `qty * price < min_notional`.
      5. Return `instrument.make_qty(qty_floored)` — at this point
         `make_qty` is just truncating to `size_precision` of an already
         step-aligned value, so it cannot violate the step constraint.

    Returning `None` rather than `0` makes "skip this entry" intent
    explicit at the call site (`if qty is None: return`); callers that
    treat 0 as "skip" still work because `qty <= 0` is False for None
    in NT-core's quantity comparisons.

    Parameters
    ----------
    qty_raw : float
        Caller's desired raw quantity (e.g. `stake_usdt / price`).
    instrument : nautilus_trader.model.instruments.Instrument
        Live instrument with `size_increment`, `min_quantity`,
        `min_notional`, `make_qty()` available.
    price : float, optional
        Reference price for the `min_notional` check. If omitted, the
        notional check is skipped (caller asserts the notional is fine).
    """
    if qty_raw is None or not math.isfinite(qty_raw) or qty_raw <= 0:
        return None

    step = _to_float(getattr(instrument, "size_increment", None))
    if step is None or step <= 0:
        # No LOT_SIZE step exposed → fall back to make_qty alone.
        return instrument.make_qty(qty_raw) if qty_raw > 0 else None

    qty_floored = math.floor(qty_raw / step) * step
    if qty_floored <= 0:
        return None

    min_qty = _to_float(getattr(instrument, "min_quantity", None))
    if min_qty is not None and min_qty > 0 and qty_floored < min_qty:
        return None

    if price is not None and price > 0:
        min_notional = _to_float(getattr(instrument, "min_notional", None))
        if min_notional is not None and min_notional > 0:
            if qty_floored * price < min_notional:
                return None

    return instrument.make_qty(qty_floored)
