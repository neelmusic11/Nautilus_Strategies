"""F12.5 regression — S7 _redis_pub attribute must be initialized.

Week 1 audit F12.5 (Nautilus_Trader_V2 main repo:
Development/audits/week1_critical_path/FINAL_SYNTHESIS.md): S7's
on_order_rejected / on_order_denied handlers called
`notify_rejection(event, self._redis_pub)` but the attribute was never
assigned — the strategy used `self._events` internally. First rejection
after go-live would raise AttributeError inside NT's event dispatch,
masking the real Binance error code.

Fix: rename `self._events` → `self._redis_pub` across S7's Copy_ file so
the attribute is both initialized and referenced consistently, and
matches the project-wide convention used by the template and the
_binance_error_classifier.notify_rejection helper.

This test is a pure AST scan — no NT / Redis / Binance imports — so it
runs in any environment and catches any future drift.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
S7_COPY = ROOT / "strategies" / "S7" / "S7_FundingCarryP1" / "Copy_FundingCarryP1.py"


def _strategy_class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"class {name!r} not found")


def _self_assignments(cls: ast.ClassDef) -> set[str]:
    assigned: set[str] = set()
    for sub in ast.walk(cls):
        if isinstance(sub, ast.Assign):
            for tgt in sub.targets:
                if (
                    isinstance(tgt, ast.Attribute)
                    and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == "self"
                ):
                    assigned.add(tgt.attr)
        elif isinstance(sub, ast.AnnAssign):
            tgt = sub.target
            if (
                isinstance(tgt, ast.Attribute)
                and isinstance(tgt.value, ast.Name)
                and tgt.value.id == "self"
            ):
                assigned.add(tgt.attr)
    return assigned


def _self_loads(cls: ast.ClassDef, attr: str) -> int:
    count = 0
    for sub in ast.walk(cls):
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Name)
            and sub.value.id == "self"
            and sub.attr == attr
            and isinstance(sub.ctx, ast.Load)
        ):
            count += 1
    return count


@pytest.fixture(scope="module")
def s7_tree() -> ast.Module:
    return ast.parse(S7_COPY.read_text())


@pytest.fixture(scope="module")
def s7_class(s7_tree: ast.Module) -> ast.ClassDef:
    return _strategy_class(s7_tree, "FundingRateArb_Cnc_P1")


def test_s7_copy_defines_redis_pub_attribute(s7_class: ast.ClassDef) -> None:
    assigned = _self_assignments(s7_class)
    assert "_redis_pub" in assigned, (
        "S7 Copy_FundingCarryP1.FundingRateArb_Cnc_P1 must assign "
        "self._redis_pub in __init__ (F12.5). Missing initializer will "
        "cause AttributeError in on_order_rejected/denied."
    )


def test_s7_copy_does_not_reference_orphan_events_attribute(
    s7_class: ast.ClassDef,
) -> None:
    assert _self_loads(s7_class, "_events") == 0, (
        "S7 Copy_FundingCarryP1 must not reference self._events — the "
        "project convention is self._redis_pub (matches template/ and "
        "_binance_error_classifier.notify_rejection)."
    )


def test_s7_copy_redis_pub_used_in_both_rejection_handlers(
    s7_class: ast.ClassDef,
) -> None:
    # At minimum: on_order_rejected + on_order_denied each call
    # notify_rejection(event, self._redis_pub). Keep the load count low-
    # bound at 2 to catch regressions that delete either handler.
    loads = _self_loads(s7_class, "_redis_pub")
    assert loads >= 2, (
        f"Expected >=2 self._redis_pub load references in S7 strategy "
        f"class (rejection + denial handlers); found {loads}."
    )
