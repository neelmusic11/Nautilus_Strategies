"""Fleet gate — every strategy is covered by the standardized position-id base.

This is the anti-drift enforcement for the shared-account attribution fix
(see ``strategies/shared/prefixed_hedging_strategy.py``). It asserts that every
live strategy AND the demo template (which all future strategies are cloned
from) inherits ``PrefixedHedgingStrategy`` and does NOT subclass NT-core's
``Strategy`` directly.

Why a gate: the position-id-prefix convention was previously copy-pasted per
strategy and S3 silently drifted (bare ``submit_order(order)`` → unattributed
bare position ids → trades never written to ``live_trades``). Inheriting the
shared base makes a correct prefixed HEDGING id automatic; this gate makes
*inheriting the base* mandatory so the drift cannot recur. A new strategy that
subclasses ``Strategy`` directly fails here.

The ``S99/doomed`` class is an intentional negative fixture and is excluded.
"""
from __future__ import annotations

import pytest

from nautilus_trader.trading.strategy import Strategy

from strategies.shared.prefixed_hedging_strategy import PrefixedHedgingStrategy

# Every strategy that submits orders on Binance + the template future strategies
# are cloned from. Spot strategies (ns4dca) still inherit the base but opt out of
# hedging auto-mint via HEDGING_POSITION_IDS = False — inheritance is still
# required so the enforcement is uniform.
FLEET: dict[str, str] = {
    "S3": "strategies.S3.S3_MacheteV8b_Binance.MacheteV8b_NT:MacheteV8b_NT",
    "S4": "strategies.S4.S4_RalliV1_Binance.RalliV1_NT:RalliV1_NTStrategy",
    "S5": "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT:ElliotV5HO_30m_NTStrategy",
    "S6": "strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT:AdaptiveTrendV11_NTStrategy",
    "S8": "strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT:ElliotV5HO_NT",
    "S11": "strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTStrategy",
    "demo": "strategies.demo_strategy.DemoStrategy_NT:DemoStrategy_NT",
}

# Spot / one-way strategies that legitimately opt out of hedging auto-mint.
SPOT_OPTOUT = {"S11"}


def _import(dotted: str) -> type:
    module_path, _, class_name = dotted.partition(":")
    module = __import__(module_path, fromlist=[class_name])
    return getattr(module, class_name)


@pytest.mark.parametrize("label,dotted", list(FLEET.items()), ids=list(FLEET))
def test_strategy_inherits_prefixed_base(label: str, dotted: str) -> None:
    cls = _import(dotted)
    assert issubclass(cls, PrefixedHedgingStrategy), (
        f"{label} ({cls.__name__}) does not inherit PrefixedHedgingStrategy — "
        "it would submit unattributed bare position ids on the shared account."
    )


@pytest.mark.parametrize("label,dotted", list(FLEET.items()), ids=list(FLEET))
def test_strategy_does_not_subclass_nt_strategy_directly(
    label: str, dotted: str
) -> None:
    cls = _import(dotted)
    assert Strategy not in cls.__bases__, (
        f"{label} ({cls.__name__}) lists nautilus Strategy as a DIRECT base. "
        "Inherit PrefixedHedgingStrategy instead so position-id attribution is "
        "enforced."
    )


@pytest.mark.parametrize("label,dotted", list(FLEET.items()), ids=list(FLEET))
def test_hedging_flag_matches_account_type(label: str, dotted: str) -> None:
    cls = _import(dotted)
    expected = label not in SPOT_OPTOUT
    assert cls.HEDGING_POSITION_IDS is expected, (
        f"{label} ({cls.__name__}) HEDGING_POSITION_IDS={cls.HEDGING_POSITION_IDS} "
        f"but expected {expected} (spot strategies opt out, futures do not)."
    )
