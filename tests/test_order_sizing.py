"""Regression coverage for `strategies/shared/order_sizing.quantize_qty_to_step`.

Surfaced 2026-05-03 by WS-3 Option E Phase 2.1 soak: ns4dca-ctl was
retrying BABYUSDT entries every 5 minutes, all rejected with Binance
-1013 LOT_SIZE because NT-core's `Instrument.make_qty()` only rounds to
`size_precision` (decimal places) — not `size_increment` (step size).

Invariants this suite locks in:
  - ALWAYS rounds DOWN to the nearest size_increment. NEVER rounds up.
  - Returns None (skip-this-entry) when stake doesn't fit a single lot.
  - Honors min_quantity and min_notional gates BEFORE submission.
  - Tolerant of NT-core API drift: works whether attributes are
    plain floats, NT Quantity objects, or Decimals.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared import order_sizing  # noqa: E402
from strategies.shared.order_sizing import quantize_qty_to_step  # noqa: E402


# ── Test fixtures: minimal instrument stubs that mirror NT-core's API ──────


class _Q:
    """Stand-in for NT-core's Quantity (has `as_double()`)."""

    def __init__(self, v: float) -> None:
        self._v = float(v)

    def as_double(self) -> float:
        return self._v

    def __le__(self, other) -> bool:
        return self._v <= other

    def __lt__(self, other) -> bool:
        return self._v < other

    def __gt__(self, other) -> bool:
        return self._v > other

    def __float__(self) -> float:
        return self._v

    def __repr__(self) -> str:
        return f"_Q({self._v})"


class _Instrument:
    """Stub instrument: floors qty to its size_precision in `make_qty`,
    matching how NT-core's `Quantity(value, precision)` behaves.
    """

    def __init__(
        self,
        size_increment: float,
        size_precision: int,
        min_quantity: float = 0.0,
        min_notional: float | None = None,
    ) -> None:
        self.size_increment = _Q(size_increment)
        self.size_precision = size_precision
        self.min_quantity = _Q(min_quantity) if min_quantity else None
        self.min_notional = _Q(min_notional) if min_notional else None

    def make_qty(self, raw: float) -> _Q:
        # NT-core's Quantity(raw, precision) keeps `precision` decimal
        # places — it does NOT enforce step. Mirror that here so the
        # tests fail if quantize_qty_to_step ever delegates rounding to
        # make_qty alone.
        if self.size_precision <= 0:
            return _Q(int(raw))
        scale = 10 ** self.size_precision
        return _Q(int(raw * scale) / scale)


# ── BABYUSDT — the actual production failure case ──────────────────────────


def test_babyusdt_3976_floors_to_3976_not_3976_14() -> None:
    # Production rejection: strategy submitted 3_976.14314115 BABY,
    # Binance rejected with LOT_SIZE because step=1.0 (whole tokens).
    inst = _Instrument(
        size_increment=1.0,
        size_precision=8,    # NT-core says 8 decimals are valid (wrong)
        min_quantity=1.0,
        min_notional=5.0,
    )
    qty = quantize_qty_to_step(3976.14314115, inst, price=0.02515)
    assert qty is not None
    assert float(qty) == 3976.0, f"expected exact 3976.0, got {float(qty)}"


def test_babyusdt_4118_floors_to_4118() -> None:
    inst = _Instrument(size_increment=1.0, size_precision=8, min_quantity=1.0)
    qty = quantize_qty_to_step(4118.61614498, inst, price=0.02428)
    assert float(qty) == 4118.0


# ── "ALWAYS round DOWN, NEVER up" invariant ────────────────────────────────


@pytest.mark.parametrize(
    "qty_raw,step,expected",
    [
        (3976.14, 1.0, 3976.0),     # decimal trailing → DOWN to 3976
        (3976.99, 1.0, 3976.0),     # 0.99 trailing → DOWN to 3976 (NOT 3977)
        (10.5, 0.1, 10.5),          # already aligned
        (10.567, 0.1, 10.5),        # 0.067 trailing → DOWN to 10.5 (NOT 10.6)
        (1.000001, 0.001, 1.000),   # trailing micro → DOWN to 1.000
        (99.999999, 1.0, 99.0),     # nearly-100 → DOWN to 99 (NOT 100)
    ],
)
def test_always_rounds_down_never_up(qty_raw, step, expected) -> None:
    inst = _Instrument(size_increment=step, size_precision=8)
    qty = quantize_qty_to_step(qty_raw, inst)
    assert qty is not None
    assert float(qty) == pytest.approx(expected), (
        f"step={step}: input {qty_raw} should floor to {expected}, "
        f"got {float(qty)} — NEVER round up past requested capital"
    )


def test_never_exceeds_input_quantity() -> None:
    # Property test: result × 1 ≤ input. Critical so the strategy never
    # spends more capital than it intended.
    inst = _Instrument(size_increment=1.0, size_precision=8)
    for raw in [1.5, 99.99, 1234.567, 1e6 + 0.001, 7.0, 7.0001]:
        qty = quantize_qty_to_step(raw, inst)
        if qty is None:
            assert raw < 1.0  # the only legitimate skip case for step=1
            continue
        assert float(qty) <= raw, (
            f"floor invariant violated: input={raw} returned={float(qty)} "
            f"(would over-spend capital)"
        )


# ── Skip cases — return None (caller short-circuits, no submit) ─────────────


def test_returns_none_when_floored_qty_below_min_quantity() -> None:
    # Stake too small for a single lot: $100 / $200 = 0.5 BABY,
    # floor to step=1 → 0, below min_quantity → skip.
    inst = _Instrument(size_increment=1.0, size_precision=8, min_quantity=1.0)
    assert quantize_qty_to_step(0.5, inst) is None


def test_returns_none_when_notional_below_min_notional() -> None:
    inst = _Instrument(
        size_increment=1.0, size_precision=8,
        min_quantity=1.0, min_notional=10.0,
    )
    # qty=2 × price=$3 = $6 notional, below $10 min → skip.
    assert quantize_qty_to_step(2.5, inst, price=3.0) is None


def test_returns_none_for_zero_or_negative_input() -> None:
    inst = _Instrument(size_increment=1.0, size_precision=8)
    assert quantize_qty_to_step(0.0, inst) is None
    assert quantize_qty_to_step(-5.0, inst) is None


def test_returns_none_for_nan_or_inf() -> None:
    inst = _Instrument(size_increment=1.0, size_precision=8)
    assert quantize_qty_to_step(float("nan"), inst) is None
    assert quantize_qty_to_step(float("inf"), inst) is None


# ── Notional check skipped when no price supplied ──────────────────────────


def test_notional_check_skipped_without_price() -> None:
    inst = _Instrument(
        size_increment=1.0, size_precision=8,
        min_quantity=1.0, min_notional=10.0,
    )
    # Same qty as the min_notional-fail test, but no price → skip notional check.
    assert float(quantize_qty_to_step(2.5, inst)) == 2.0


# ── Tolerant of missing instrument attributes ──────────────────────────────


def test_falls_back_to_make_qty_when_no_size_increment() -> None:
    # Some NT-core instrument types may not expose size_increment.
    class _SparseInstrument:
        size_precision = 2

        def make_qty(self, raw):
            return _Q(int(raw * 100) / 100)

    qty = quantize_qty_to_step(1234.567, _SparseInstrument())
    assert qty is not None
    assert float(qty) == 1234.56


def test_no_min_quantity_attribute_does_not_block() -> None:
    class _NoMinQ:
        size_increment = _Q(1.0)
        size_precision = 0

        def make_qty(self, raw):
            return _Q(int(raw))

    qty = quantize_qty_to_step(7.5, _NoMinQ())
    assert float(qty) == 7.0


def test_no_min_notional_attribute_does_not_block() -> None:
    inst = _Instrument(size_increment=1.0, size_precision=8, min_quantity=1.0)
    # min_notional is None → notional gate skipped, only LOT_SIZE applies.
    assert float(quantize_qty_to_step(5.7, inst, price=0.0001)) == 5.0


@pytest.mark.parametrize(
    (
        "case",
        "qty_raw",
        "instrument",
        "price",
        "expected_quantity",
        "expected_outcomes",
    ),
    [
        (
            "precision_step",
            0.5,
            _Instrument(size_increment=1.0, size_precision=8),
            10.0,
            None,
            ("BLOCK", "NOT_APPLICABLE", "NOT_APPLICABLE"),
        ),
        (
            "minimum_quantity",
            1.0,
            _Instrument(
                size_increment=1.0,
                size_precision=8,
                min_quantity=2.0,
            ),
            10.0,
            None,
            ("PASS", "BLOCK", "NOT_APPLICABLE"),
        ),
        (
            "minimum_notional",
            2.5,
            _Instrument(
                size_increment=1.0,
                size_precision=8,
                min_quantity=1.0,
                min_notional=10.0,
            ),
            3.0,
            None,
            ("PASS", "PASS", "BLOCK"),
        ),
        (
            "accepted",
            2.5,
            _Instrument(
                size_increment=1.0,
                size_precision=8,
                min_quantity=1.0,
                min_notional=5.0,
            ),
            3.0,
            2.0,
            ("PASS", "PASS", "PASS"),
        ),
        (
            "optional_filters_absent",
            2.5,
            _Instrument(size_increment=1.0, size_precision=8),
            3.0,
            2.0,
            ("PASS", "NOT_APPLICABLE", "NOT_APPLICABLE"),
        ),
    ],
)
def test_optional_audit_reports_truthful_existing_filter_branches(
    case: str,
    qty_raw: float,
    instrument: _Instrument,
    price: float,
    expected_quantity: float | None,
    expected_outcomes: tuple[str, str, str],
) -> None:
    audit_type = getattr(order_sizing, "QuantitySizingAudit", None)
    assert audit_type is not None, f"{case}: passive sizing audit is missing"
    audit = audit_type()

    quantity = quantize_qty_to_step(
        qty_raw,
        instrument,
        price=price,
        audit=audit,
    )

    assert (audit.precision, audit.minimum_quantity, audit.minimum_notional) == (
        expected_outcomes
    )
    assert audit.size_increment == float(instrument.size_increment)
    if instrument.min_quantity is None:
        assert audit.minimum_quantity_value is None
    else:
        assert audit.minimum_quantity_value == float(instrument.min_quantity)
    if expected_outcomes[2] == "NOT_APPLICABLE":
        assert audit.minimum_notional_value is None
    else:
        assert audit.minimum_notional_value == float(instrument.min_notional)
    if expected_quantity is None:
        assert quantity is None
    else:
        assert quantity is not None
        assert float(quantity) == expected_quantity


def test_omitting_audit_preserves_the_original_return_channel() -> None:
    instrument = _Instrument(
        size_increment=1.0,
        size_precision=8,
        min_quantity=1.0,
        min_notional=5.0,
    )

    quantity = quantize_qty_to_step(2.5, instrument, price=3.0)

    assert quantity is not None
    assert float(quantity) == 2.0


def test_audit_uses_each_existing_instrument_filter_read_exactly_once() -> None:
    audit_type = getattr(order_sizing, "QuantitySizingAudit", None)
    assert audit_type is not None

    class _CountingInstrument:
        size_precision = 8

        def __init__(self) -> None:
            self.reads = {
                "size_increment": 0,
                "min_quantity": 0,
                "min_notional": 0,
                "make_qty": 0,
            }

        @property
        def size_increment(self):
            self.reads["size_increment"] += 1
            return _Q(1.0)

        @property
        def min_quantity(self):
            self.reads["min_quantity"] += 1
            return _Q(1.0)

        @property
        def min_notional(self):
            self.reads["min_notional"] += 1
            return _Q(5.0)

        def make_qty(self, raw: float) -> _Q:
            self.reads["make_qty"] += 1
            return _Q(raw)

    instrument = _CountingInstrument()
    audit = audit_type()

    quantity = quantize_qty_to_step(
        2.5,
        instrument,
        price=3.0,
        audit=audit,
    )

    assert quantity is not None
    assert float(quantity) == 2.0
    assert instrument.reads == {
        "size_increment": 1,
        "min_quantity": 1,
        "min_notional": 1,
        "make_qty": 1,
    }


def test_reused_audit_is_reset_before_each_sizing_evaluation() -> None:
    audit_type = getattr(order_sizing, "QuantitySizingAudit", None)
    assert audit_type is not None
    audit = audit_type()

    accepted = quantize_qty_to_step(
        2.5,
        _Instrument(
            size_increment=1.0,
            size_precision=8,
            min_quantity=1.0,
            min_notional=5.0,
        ),
        price=3.0,
        audit=audit,
    )

    assert accepted is not None
    assert (audit.precision, audit.minimum_quantity, audit.minimum_notional) == (
        "PASS",
        "PASS",
        "PASS",
    )
    assert audit.minimum_quantity_value == 1.0
    assert audit.minimum_notional_value == 5.0

    blocked = quantize_qty_to_step(
        0.5,
        _Instrument(size_increment=1.0, size_precision=8),
        price=10.0,
        audit=audit,
    )

    assert blocked is None
    assert (audit.precision, audit.minimum_quantity, audit.minimum_notional) == (
        "BLOCK",
        "NOT_APPLICABLE",
        "NOT_APPLICABLE",
    )
    assert audit.size_increment == 1.0
    assert audit.minimum_quantity_value is None
    assert audit.minimum_notional_value is None
