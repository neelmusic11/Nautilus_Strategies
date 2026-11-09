from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]

ACTIVE_CONFIGS = {
    "S3": ("strategies/S3/S3_MacheteV8b_Binance/strategy_config.yaml", "equal_max_open_trade_fraction"),
    "S4": ("strategies/S4/S4_RalliV1_Binance/strategy_config.yaml", "equal_max_open_trade_fraction"),
    "S5": ("strategies/S5/S5_ElliotV5HO_30m_Binance/strategy_config.yaml", "equal_max_open_trade_fraction"),
    "S6": ("strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/at_v11_ho_nt_config.yaml", "signal_weighted"),
    "S8": ("strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml", "equal_max_open_trade_fraction"),
    "S11": ("strategies/S11/S11_ns4dca_Binance/ns4dca_ctl_nt_config.yaml", "fixed_fraction"),
}


def _policy(**overrides):
    raw = {
        "pool": "binance_usdtm_futures",
        "allocation_pct": None,
        "compounding": "realized_only",
        "compounding_enabled": False,
        "safety_buffer_pct": "0.00",
        "sizing_basis": "realized_wallet",
        "slicing": {"mode": "equal_max_open_trade_fraction", "fraction": None},
    }
    raw.update(overrides)
    return raw


def test_shared_policy_is_frozen_strict_and_decimal_only():
    from strategies.shared.capital_policy import CapitalPolicy, parse_capital_policy

    policy = parse_capital_policy(_policy())
    assert isinstance(policy, CapitalPolicy)
    assert policy.allocation_pct is None
    assert policy.safety_buffer_pct == Decimal("0.00")
    assert isinstance(policy.safety_buffer_pct, Decimal)
    with pytest.raises((AttributeError, TypeError)):
        policy.pool = "other"
    with pytest.raises(ValueError, match="unknown capital field"):
        parse_capital_policy(_policy(surprise=True))
    with pytest.raises(TypeError, match="string or Decimal"):
        parse_capital_policy(_policy(safety_buffer_pct=0.1))


@pytest.mark.parametrize(
    "raw, match",
    [
        ({}, "missing capital field"),
        (_policy(compounding="unrealized"), "compounding"),
        (_policy(compounding_enabled=True), "compounding_enabled"),
        (_policy(allocation_pct="-0.01"), "allocation_pct"),
        (_policy(allocation_pct="100.01"), "allocation_pct"),
        (_policy(safety_buffer_pct="-1"), "safety_buffer_pct"),
        (_policy(sizing_basis="initial_equity"), "sizing_basis"),
        (_policy(slicing={"mode": "fixed_fraction", "fraction": None}), "fraction"),
        (_policy(slicing={"mode": "signal_weighted", "fraction": "0.2"}), "fraction"),
        (_policy(slicing={"mode": "unknown", "fraction": None}), "slicing mode"),
        (_policy(slicing={"mode": "equal_max_open_trade_fraction", "fraction": None, "x": 1}), "unknown slicing field"),
    ],
)
def test_policy_rejects_invalid_shapes(raw, match):
    from strategies.shared.capital_policy import parse_capital_policy

    with pytest.raises((TypeError, ValueError), match=match):
        parse_capital_policy(raw)


@pytest.mark.parametrize("strategy", ACTIVE_CONFIGS)
def test_all_six_active_yamls_have_nullable_phase3_policy(strategy):
    from strategies.shared.capital_policy import parse_capital_policy

    relpath, expected_mode = ACTIVE_CONFIGS[strategy]
    raw = yaml.safe_load((ROOT / relpath).read_text())
    policy = parse_capital_policy(raw["capital"])
    assert policy.allocation_pct is None
    assert policy.compounding_enabled is False
    assert policy.slicing.mode == expected_mode
    assert policy.pool == ("binance_spot" if strategy == "S11" else "binance_usdtm_futures")


def test_s11_fixed_fraction_is_the_once_derived_legacy_ratio():
    from strategies.S11.S11_ns4dca_Binance.core.config import STAKE_AMOUNT
    from strategies.shared.capital_policy import parse_capital_policy

    raw = yaml.safe_load(
        (ROOT / ACTIVE_CONFIGS["S11"][0]).read_text()
    )
    policy = parse_capital_policy(raw["capital"])
    legacy_budget = Decimal(str(raw["strategy"]["initial_equity"]))
    expected = Decimal(str(STAKE_AMOUNT)) / legacy_budget
    assert policy.slicing.fraction == expected
    assert policy.slicing.fraction == Decimal("0.25")


def test_canonical_superset_carries_the_one_shared_capital_shape():
    raw = yaml.safe_load((ROOT / "strategies/CANONICAL_CONFIG_SUPERSET.yaml").read_text())
    assert raw["capital"] == _policy()


def test_pool_totals_allow_house_remainder_but_never_exceed_one_hundred():
    from strategies.shared.capital_policy import (
        parse_capital_policy,
        validate_pool_allocation_totals,
    )

    policies = {
        "a": parse_capital_policy(_policy(allocation_pct="60")),
        "b": parse_capital_policy(_policy(allocation_pct="30")),
        "missing": parse_capital_policy(_policy()),
    }
    assert validate_pool_allocation_totals(policies) == {
        "binance_usdtm_futures": Decimal("90")
    }
    with pytest.raises(ValueError, match="missing"):
        validate_pool_allocation_totals(policies, require_complete=True)
    policies["b"] = parse_capital_policy(_policy(allocation_pct="41"))
    with pytest.raises(ValueError, match="exceeds 100"):
        validate_pool_allocation_totals(policies)


@pytest.mark.parametrize("mode", ["off", "observe", "enforce"])
def test_capital_reservation_mode_uses_mounted_immutable_nt_settings(
    monkeypatch,
    mode,
):
    from strategies.shared import capital_policy

    monkeypatch.setattr(
        capital_policy,
        "_load_nt_get_settings",
        lambda: lambda: SimpleNamespace(capital_reservation_mode=mode),
    )
    assert capital_policy.resolve_capital_reservation_mode() == mode


@pytest.mark.parametrize("mode", ["", "shadow", "active", "invalid"])
def test_capital_reservation_mode_rejects_invalid_mounted_setting(
    monkeypatch,
    mode,
):
    from strategies.shared import capital_policy

    monkeypatch.setattr(
        capital_policy,
        "_load_nt_get_settings",
        lambda: lambda: SimpleNamespace(capital_reservation_mode=mode),
    )
    with pytest.raises(ValueError, match="CAPITAL_RESERVATION_MODE"):
        capital_policy.resolve_capital_reservation_mode()
