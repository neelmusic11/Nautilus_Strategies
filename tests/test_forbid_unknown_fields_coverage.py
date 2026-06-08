"""W1.T1 / AUD-035 + A1.T7 / LD-18 (a) coverage gate.

For every live strategy Config (10 strategy classes + 1 dormant S11 Futures
variant + 1 shared NUIBridgeConfig) plus the demo template Config = 13 total,
assert that `Config.__struct_config__.forbid_unknown_fields is True`.

This is the static structural assertion that complements
`test_yaml_typo_loud_fail.py` (which exercises the dynamic decode path).
Together they form CI gate (a) per LD-18: "forbid_unknown_fields coverage".

Citation: `COMPLEXITY_REDESIGN_PLAN_A_B_BPLUS_2026_05_20.md §4.2.4` A1.T7
acceptance assertion; `AUDIT_NT-V3_2026_05_20_VERIFIED.md:365-370` AUD-035.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from strategies.shared.validate_yamls import import_from_file  # noqa: E402

# (module_relative_path, class_name) for every Config that must carry the
# flag post-W1.T1. Strategy Configs first (11), then shared (1), then the
# demo template Config (1) = 13.
COVERAGE_TARGETS: list[tuple[str, str]] = [
    ("strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py",
     "VisionDonchianV1C_NTConfig"),
    ("strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py",
     "VisionDonchianV1_2_NTConfig"),
    ("strategies/S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py",
     "ZvwapStrategyConfig"),
    ("strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py",
     "MacheteV8bConfig"),
    ("strategies/S4/S4_RalliV1_Binance/core/config.py",
     "RalliV1_NTConfig"),
    ("strategies/S5/S5_ElliotV5HO_30m_Binance/core/config.py",
     "ElliotV5HO_30m_NTConfig"),
    ("strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py",
     "AdaptiveTrendV11_NTConfig"),
    ("strategies/S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py",
     "VisionDonchianV1_2_Chand_NTConfig"),
    ("strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py",
     "ElliotV5HOConfig"),
    ("strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py",
     "Newstrategy4dcaCTL_NTConfig"),
    ("strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py",
     "Newstrategy4dcaCTL_NTFuturesConfig"),
    ("strategies/shared/nui_bridge_actor.py",
     "NUIBridgeConfig"),
    # The demo template Config — the seed `ntv3 strategy new` copies. It must
    # ship the flag so every fresh scaffold starts compliant (closes the
    # 2026-06-08 gap: it previously shipped forbid_unknown_fields=False).
    ("strategies/demo_strategy/DemoStrategy_NT.py",
     "DemoStrategyConfig"),
]


@pytest.mark.parametrize(
    "mod_rel,class_name",
    COVERAGE_TARGETS,
    ids=[c for _, c in COVERAGE_TARGETS],
)
def test_config_class_sets_forbid_unknown_fields(mod_rel: str, class_name: str) -> None:
    """Every shipping Config must declare `forbid_unknown_fields=True`."""
    cls = import_from_file(REPO / mod_rel, class_name, REPO)

    struct_config = getattr(cls, "__struct_config__", None)
    assert struct_config is not None, (
        f"{class_name} has no __struct_config__ — is it a msgspec.Struct subclass?"
    )

    actual = getattr(struct_config, "forbid_unknown_fields", None)
    assert actual is True, (
        f"{class_name} declares forbid_unknown_fields={actual!r}; "
        f"expected True per AUD-035 / W1.T1. Add `forbid_unknown_fields=True` to "
        f"the class declaration (alongside `frozen=True`)."
    )
