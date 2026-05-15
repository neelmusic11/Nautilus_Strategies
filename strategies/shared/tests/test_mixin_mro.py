"""Regression guard for the canonical strategy MRO.

Enforces ``strategies/shared/MIXIN_ORDER.md`` across SLBT-port strategies.
Live strategies (S1 V1C / V1.2 / S6 ATV11 / S11 NS4DCA) are NOT covered
here — they will be retrofit under the G7 existing-strategies workstream
with paper-mode verification.

The test imports each strategy class and walks ``cls.__mro__``, filtering
out NT-core's ``Actor`` / ``Component`` / ``object`` bases that sit below
``Strategy``. It then compares the filtered ordered name list to the
expected list from ``MIXIN_ORDER.md``.

To extend: add a row to ``EXPECTED_MROS``. To make it fail intentionally
(e.g. while testing the harness), swap the order of two mixins in any
strategy's class declaration.
"""
from __future__ import annotations

import pytest


# Names from ``MIXIN_ORDER.md``. ``Strategy`` is always the tail of the
# filtered list; anything after it (Actor, Component, object) is dropped.
_TAIL = "Strategy"

# Strategy classes are imported lazily inside each test so that an import
# failure in one strategy does not mask a real MRO break in another.
EXPECTED_MROS: dict[str, tuple[str, list[str]]] = {
    # class_qualified_name: (import_path, expected_filtered_mro_names)
    "RalliV1_NTStrategy": (
        "strategies.S4.S4_RalliV1_Binance.RalliV1_NT.RalliV1_NTStrategy",
        [
            "OrderLifecycleMixin",
            "PositionMetadataMixin",
            "SLGateMixin",
            "DailyPnLKillMixin",
            "Strategy",
        ],
    ),
    "ElliotV5HO_30m_NTStrategy": (
        "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT.ElliotV5HO_30m_NTStrategy",
        [
            "OrderLifecycleMixin",
            "PositionMetadataMixin",
            "SLGateMixin",
            "DailyPnLKillMixin",
            "Strategy",
        ],
    ),
}


def _import_class(dotted_path: str) -> type:
    module_path, _, class_name = dotted_path.rpartition(".")
    module = __import__(module_path, fromlist=[class_name])
    return getattr(module, class_name)


def _filtered_mro_names(cls: type) -> list[str]:
    # __mro__[0] is the leaf class itself; we want the base order.
    names = [c.__name__ for c in cls.__mro__[1:]]
    if _TAIL not in names:
        raise AssertionError(
            f"{cls.__name__} bases {names!r} do not contain '{_TAIL}'"
        )
    return names[: names.index(_TAIL) + 1]


@pytest.mark.parametrize(
    "class_label,dotted_path,expected",
    [
        (label, dotted, expected)
        for label, (dotted, expected) in EXPECTED_MROS.items()
    ],
    ids=list(EXPECTED_MROS.keys()),
)
def test_strategy_mro_matches_canonical_order(
    class_label: str, dotted_path: str, expected: list[str]
) -> None:
    cls = _import_class(dotted_path)
    actual = _filtered_mro_names(cls)
    assert actual == expected, (
        f"{class_label} MRO drift: expected {expected!r}, got {actual!r}. "
        f"See strategies/shared/MIXIN_ORDER.md for the canonical order."
    )
