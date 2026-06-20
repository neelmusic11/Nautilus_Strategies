"""Regression guard for the canonical strategy MRO.

Enforces ``strategies/shared/MIXIN_ORDER.md`` across all strategies —
SLBT ports (S4, S5) and live G7 retrofits (S1 V1C / V1.2 / S6 ATV11 /
S11 NS4DCA). G7 strategies are now covered after the G7-1 retrofit
(2026-05-17) added OrderLifecycleMixin to each.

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
    # B-007 (S4, 6th + final deletion): S4 migrated off the 4-mixin chain to
    # composed services. LIKE S5 (and UNLIKE S6/S1V1C/S11/S1V12), S4 ACTIVELY
    # used SLGateMixin + DailyPnLKillMixin, so the migration holds all four
    # composed services (OrderLogService + PositionMetadataService +
    # SLGateService + DailyPnLKillService in strategies/shared/services/). Its
    # base order is now just `Strategy`. Behavior preservation is proven by the
    # LD-22 parity gate NT-V3 tests/migration/test_s4_ralli_parity.py.
    "RalliV1_NTStrategy": (
        "strategies.S4.S4_RalliV1_Binance.RalliV1_NT.RalliV1_NTStrategy",
        [
            # BP-003: full SL-gate set (keeps _today_baseline_equity + CUSTOM
            # on_order_denied local — forwarder omits denied so no double-log).
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
            "RiskGateForwarder",
            "Strategy",
        ],
    ),
    # B-007 (S5, 4th deletion): S5 migrated off the 4-mixin chain to composed
    # services. UNLIKE S6/S1V1C/S11, S5 ACTIVELY used SLGateMixin +
    # DailyPnLKillMixin, so the migration BUILT SLGateService +
    # DailyPnLKillService (in strategies/shared/services/); S5 holds all four.
    # BP-003 (service-binding forwarders): the per-strategy delegating shims are
    # now inherited from the shared forwarder mixins. S5 uses all three —
    # PositionMetadataForwarder + OrderEventLogForwarder + RiskGateForwarder (it
    # actively uses the SL-gate + daily-kill surface). These are bindings that
    # forward to the composed services, NOT the deprecated behaviour mixins.
    # Behavior preservation is proven by the LD-22 parity gate NT-V3
    # tests/migration/test_s5_elliot_parity.py (still green post-forwarders).
    "ElliotV5HO_30m_NTStrategy": (
        "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT.ElliotV5HO_30m_NTStrategy",
        [
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
            "RiskGateForwarder",
            "Strategy",
        ],
    ),
    # ── SLBT ports (2026-05-17) ───────────────────────────────────────────
    "ZvwapStrategy_NT": (
        "strategies.S2.S2_ZvwapStrategy_Binance.ZvwapStrategy_NT.ZvwapStrategy_NT",
        [
            "OrderLifecycleMixin",
            "PositionMetadataMixin",
            "SLGateMixin",
            "DailyPnLKillMixin",
            "Strategy",
        ],
    ),
    # B-007 (S3, 5th deletion): S3 migrated off the 4-mixin chain to composed
    # services. LIKE S5/S4 (and UNLIKE S6/S1V1C/S11/S1V12), S3 ACTIVELY used
    # SLGateMixin (_sl_gates_init / _sl_on_btc_bar / _sl_observe_close /
    # _sl_entry_blocked / _sl_size_mult) + DailyPnLKillMixin, so the migration
    # holds all four composed services (OrderLogService + PositionMetadataService
    # + SLGateService + DailyPnLKillService in strategies/shared/services/). Its
    # base order is now just `Strategy`. Behavior preservation is proven by the
    # LD-22 parity gate NT-V3 tests/migration/test_s3_machete_parity.py.
    "MacheteV8b_NT": (
        "strategies.S3.S3_MacheteV8b_Binance.MacheteV8b_NT.MacheteV8b_NT",
        [
            # BP-003: full SL-gate set (keeps _sl_observe_close + thin denied local).
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
            "RiskGateForwarder",
            "Strategy",
        ],
    ),
    "VisionDonchianV1_2_Chand_NTStrategy": (
        "strategies.S7.S7_VisionDonchianChand_Binance.VisionDonchianChand_NT.VisionDonchianV1_2_Chand_NTStrategy",
        [
            "OrderLifecycleMixin",
            "PositionMetadataMixin",
            "SLGateMixin",
            "DailyPnLKillMixin",
            "Strategy",
        ],
    ),
    # B-007 (S8, 8th deletion): S8 / ElliotV5HO_NT (the 5m ElliotV5HO) migrated
    # off the 4-mixin chain to composed services. LIKE S5/S3 (and UNLIKE
    # S6/S1V1C/S11/S1V12), S8 ACTIVELY used SLGateMixin + DailyPnLKillMixin
    # (_sl_gates_init / _sl_on_btc_bar / _sl_observe_close / _sl_entry_blocked /
    # _sl_size_mult + the daily-PnL baseline/check/block), so it holds all four
    # composed services + thin shims. Its base order is now just `Strategy`.
    # Behavior preservation is proven by the LD-22 parity gate NT-V3
    # tests/migration/test_s8_elliot_5m_parity.py.
    "ElliotV5HO_NT": (
        "strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT.ElliotV5HO_NT",
        [
            # BP-003: full SL-gate set (keeps _sl_observe_close + thin denied local).
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
            "RiskGateForwarder",
            "Strategy",
        ],
    ),
    # B-007 (M6, 2nd deletion): S1V1C migrated off the 4-mixin chain to composed
    # services (OrderLogService + PositionMetadataService). Its base order is now
    # just `Strategy` (no deprecated mixins). Behavior preservation is proven by
    # the LD-22 parity gate NT-V3 tests/migration/test_s1_vd_parity.py.
    "VisionDonchianV1C_NTStrategy": (
        "strategies.S1.S1_VisionDonchian_Binance.VisionDonchianV1C_NT.VisionDonchianV1C_NTStrategy",
        [
            "Strategy",
        ],
    ),
    # B-007 (5th deletion): S1V12 migrated off the 4-mixin chain to composed
    # services (OrderLogService + PositionMetadataService). SLGateMixin +
    # DailyPnLKillMixin were DORMANT in S1V12 (zero call sites; all gates false)
    # and are dropped entirely. Its base order is now just `Strategy` (no
    # deprecated mixins). Behavior preservation is proven by the LD-22 parity
    # gate NT-V3 tests/migration/test_s1_vd_v12_parity.py.
    "VisionDonchianV1_2_NTStrategy": (
        "strategies.S1.S1_VisionDonchian_Binance.VisionDonchianV1_2_NT.VisionDonchianV1_2_NTStrategy",
        [
            "Strategy",
        ],
    ),
    # B-006 (M5 first deletion): S6 migrated off the 4-mixin chain to composed
    # services (OrderLogService + PositionMetadataService). Its base order is now
    # just `Strategy` (no deprecated mixins). Behavior preservation is proven by
    # the LD-22 parity gate NT-V3 tests/migration/test_s6_at_v11_parity.py.
    "AdaptiveTrendV11_NTStrategy": (
        "strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT.AdaptiveTrendV11_NTStrategy",
        [
            # BP-003: 2-service (NO RiskGateForwarder — S6 never built the
            # SL-gate/daily-kill services). Keeps its CUSTOM on_order_denied
            # (fully shadows: no log, no super) + filled/rejected/canceled/expired.
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
            "Strategy",
        ],
    ),
    # B-007 (M6, 3rd deletion): S11 migrated off the 4-mixin chain to composed
    # services (OrderLogService + PositionMetadataService). SLGateMixin +
    # DailyPnLKillMixin were DORMANT in S11 (zero call sites; all gates false)
    # and are dropped entirely. BP-003 (service-binding forwarders): the
    # delegating shims are now inherited from the shared forwarder mixins. S11
    # uses only PositionMetadataForwarder + OrderEventLogForwarder (NO
    # RiskGateForwarder — it never constructs the SL-gate / daily-kill services).
    # It keeps its own 4 thin terminal handlers (filled/canceled/expired/rejected)
    # locally, which the forwarder intentionally omits. Behavior preservation is
    # proven by the LD-22 parity gate NT-V3 tests/migration/test_s11_ns4dca_parity.py
    # (still green post-forwarders).
    "Newstrategy4dcaCTL_NTStrategy": (
        "strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT.Newstrategy4dcaCTL_NTStrategy",
        [
            "PositionMetadataForwarder",
            "OrderEventLogForwarder",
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
