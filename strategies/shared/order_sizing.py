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
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
from typing import Optional


__all__ = [
    "FixedCapitalSizing",
    "fixed_capital_quantity_to_step",
    "quantize_decimal_qty_to_step",
    "quantize_qty_to_step",
]


@dataclass(frozen=True, slots=True)
class FixedCapitalSizing:
    """Exact fixed-basis sizing evidence before an entry is authorized."""

    fixed_basis: Decimal
    multiplier: Decimal
    desired_capital: Decimal
    price: Decimal
    raw_quantity: Decimal
    quantity: object


def _require_decimal(value, field: str, *, positive: bool = False) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be Decimal")
    if not value.is_finite():
        raise ValueError(f"{field} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{field} must be a positive Decimal")
    return value


def _instrument_decimal(value, field: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        result = value
    elif hasattr(value, "as_decimal"):
        result = value.as_decimal()
        if not isinstance(result, Decimal):
            raise TypeError(f"instrument {field} must expose Decimal")
    else:
        raise TypeError(f"instrument {field} must be Decimal")
    if not result.is_finite():
        raise ValueError(f"instrument {field} must be a finite Decimal")
    return result


def quantize_decimal_qty_to_step(
    qty_raw: Decimal,
    instrument,
    price: Decimal | None = None,
):
    """Floor an authoritative Decimal quantity through Binance filters.

    This path is deliberately separate from the legacy float helper. It never
    converts through binary floating point and therefore cannot round a fixed
    capital authorization up across a LOT_SIZE boundary.
    """
    quantity = _require_decimal(qty_raw, "qty_raw", positive=True)
    normalized_price = (
        None if price is None else _require_decimal(price, "price", positive=True)
    )
    step = _instrument_decimal(getattr(instrument, "size_increment", None), "size_increment")
    if step is None:
        return instrument.make_qty(quantity)
    if step <= 0:
        raise ValueError("instrument size_increment must be positive")

    units = (quantity / step).to_integral_value(rounding=ROUND_FLOOR)
    floored = units * step
    if floored <= 0 or floored > quantity:
        return None

    minimum = _instrument_decimal(getattr(instrument, "min_quantity", None), "min_quantity")
    if minimum is not None and minimum > 0 and floored < minimum:
        return None
    if normalized_price is not None:
        minimum_notional = _instrument_decimal(
            getattr(instrument, "min_notional", None),
            "min_notional",
        )
        if (
            minimum_notional is not None
            and minimum_notional > 0
            and floored * normalized_price < minimum_notional
        ):
            return None
    return instrument.make_qty(floored)


def fixed_capital_quantity_to_step(
    *,
    fixed_basis: Decimal,
    multiplier: Decimal,
    price: Decimal,
    instrument,
) -> FixedCapitalSizing:
    """Substitute the fixed basis into an existing capital multiplier."""
    basis = _require_decimal(fixed_basis, "fixed_basis", positive=True)
    factor = _require_decimal(multiplier, "multiplier", positive=True)
    normalized_price = _require_decimal(price, "price", positive=True)
    desired_capital = basis * factor
    raw_quantity = desired_capital / normalized_price
    quantity = quantize_decimal_qty_to_step(
        raw_quantity,
        instrument,
        price=normalized_price,
    )
    return FixedCapitalSizing(
        fixed_basis=basis,
        multiplier=factor,
        desired_capital=desired_capital,
        price=normalized_price,
        raw_quantity=raw_quantity,
        quantity=quantity,
    )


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
