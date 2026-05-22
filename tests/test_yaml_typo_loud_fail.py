"""W1.T1 / AUD-035 acceptance test — silent-YAML-drift loud-fail.

For each live strategy Config (resolved via the same importlib path the
runtime uses), assert that a YAML payload containing an unknown key raises
`msgspec.ValidationError` at decode time with the offending key name in the
message.

Before the AUD-035 flag flip ships: `forbid_unknown_fields` defaults to
False on every Config; `msgspec.convert` silently drops unknown keys; this
test fails (RED).

After the flag flip ships on every Config class declaration: `msgspec.convert`
raises `ValidationError`; this test passes (GREEN). It then stays green as a
CI regression net for every future Config edit.

Citation: `COMPLEXITY_REDESIGN_PLAN_A_B_BPLUS_2026_05_20.md §4.1.1` W1.T1
acceptance assertion verbatim; `AUDIT_NT-V3_2026_05_20_VERIFIED.md:365-370`
AUD-035 evidence.
"""
from __future__ import annotations

import sys
from pathlib import Path

import msgspec
import pytest

# Make `strategies.shared.validate_yamls` importable without requiring the
# repo to be installed. The strategies/ tree is a namespace package.
REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from strategies.shared.validate_yamls import resolve_config_class  # noqa: E402

# (yaml_relative_path, "Module:ClassName")  — one row per live YAML.
# The S11 Futures variant is included defensively per user-approved
# W1.T1 plan even though it's not currently deployed.
LIVE_CONFIGS: list[tuple[str, str]] = [
    ("strategies/S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml",
     "VisionDonchianV1C_NT:VisionDonchianV1C_NTConfig"),
    ("strategies/S1/S1_VisionDonchian_Binance/s1_vd_v12_config.yaml",
     "VisionDonchianV1_2_NT:VisionDonchianV1_2_NTConfig"),
    ("strategies/S2/S2_ZvwapStrategy_Binance/strategy_config.yaml",
     "ZvwapStrategy_NT:ZvwapStrategyConfig"),
    ("strategies/S3/S3_MacheteV8b_Binance/strategy_config.yaml",
     "MacheteV8b_NT:MacheteV8bConfig"),
    ("strategies/S4/S4_RalliV1_Binance/strategy_config.yaml",
     "RalliV1_NT:RalliV1_NTConfig"),
    ("strategies/S5/S5_ElliotV5HO_30m_Binance/strategy_config.yaml",
     "ElliotV5HO_30m_NT:ElliotV5HO_30m_NTConfig"),
    ("strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/at_v11_ho_nt_config.yaml",
     "AdaptiveTrendV11_NT:AdaptiveTrendV11_NTConfig"),
    ("strategies/S7/S7_VisionDonchianChand_Binance/strategy_config.yaml",
     "VisionDonchianChand_NT:VisionDonchianV1_2_Chand_NTConfig"),
    ("strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml",
     "ElliotV5HO_5m_NT:ElliotV5HOConfig"),
    ("strategies/S11/S11_ns4dca_Binance/ns4dca_ctl_nt_config.yaml",
     "Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTConfig"),
    ("strategies/S11/S11_ns4dca_Binance/ns4dca_ctl_nt_futures_config.yaml",
     "Newstrategy4dcaCTL_NT_Futures:Newstrategy4dcaCTL_NTFuturesConfig"),
]

# Canary key name: random-looking, prefixed with AUD-035 so a future
# greppable trace points back at this gate.
CANARY_KEY = "aud_035_canary_unknown_key_xyzzy"


@pytest.mark.parametrize(
    "yaml_rel,config_path",
    LIVE_CONFIGS,
    ids=[cp.split(":", 1)[-1] for _, cp in LIVE_CONFIGS],
)
def test_unknown_yaml_key_raises_at_decode(yaml_rel: str, config_path: str) -> None:
    """Decoding a YAML payload with an unknown key must raise loudly."""
    cls = resolve_config_class(REPO / yaml_rel, config_path, REPO)

    # Sanity: the canary key must not collide with a real field name.
    known_fields = set(getattr(cls, "__struct_fields__", ()))
    assert CANARY_KEY not in known_fields, (
        f"canary key {CANARY_KEY!r} accidentally collides with real field on "
        f"{cls.__name__}; pick a different canary"
    )

    payload = {CANARY_KEY: True}

    with pytest.raises(msgspec.ValidationError) as exc_info:
        msgspec.convert(payload, type=cls)

    assert CANARY_KEY in str(exc_info.value), (
        f"{cls.__name__}: ValidationError raised but message does not name the "
        f"offending key {CANARY_KEY!r}: got {exc_info.value!r}"
    )
