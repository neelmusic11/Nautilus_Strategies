"""Phase I (I-1) — safety-order discriminator tests.

Covers the rate-limit-drop classifier branch (pure function, runnable without
NT) and documents the tag-presence contract for hard_floor + SDK closes. The
NT-dependent tag-presence tests (order_factory required) live in the NT env /
CI; here we lock the classifier semantics that the I-1a backstop depends on.
"""
from __future__ import annotations

import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(__file__)
_EC_PATH = os.path.join(_HERE, "..", "_binance_error_classifier.py")


def _load_classifier():
    spec = importlib.util.spec_from_file_location("_ec_phase_i", _EC_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_ec_phase_i"] = mod  # slots dataclass needs the module registered
    spec.loader.exec_module(mod)
    return mod


ec = _load_classifier()


@pytest.mark.parametrize(
    "reason",
    [
        "Exceeded MAX_ORDER_SUBMIT_RATE",
        "SubmitOrder for O-... DENIED: Exceeded MAX_ORDER_SUBMIT_RATE",
        "order denied: exceeded max_order_submit_rate",  # lowercase variant
    ],
)
def test_rate_limit_drop_classified_distinctly(reason):
    r = ec.classify(reason)
    assert r.event_type == "ORDER_SUBMIT_RATE_DROPPED", r
    assert r.tier == 1, r


def test_rate_drop_not_misrouted_to_reduce_only():
    # The dangerous bug this guards: routing the local rate-drop into
    # REDUCE_ONLY_REJECTED, whose "already flat -> silent success" handling
    # would abandon a real naked position.
    r = ec.classify("Exceeded MAX_ORDER_SUBMIT_RATE")
    assert r.event_type != "REDUCE_ONLY_REJECTED"


def test_reduce_only_local_deny_still_routes():
    r = ec.classify("Reduce only order would increase position S8-ELLIOT-x")
    assert r.event_type == "REDUCE_ONLY_REJECTED", r


def test_coded_errors_unaffected():
    assert ec.classify("{'code': -2019}").event_type == "MARGIN_INSUFFICIENT"
    assert ec.classify("{'code': -1003}").event_type == "RATE_LIMIT_HIT"


def test_unknown_reason_still_tier0():
    r = ec.classify("totally unrelated message")
    assert r.event_type is None and r.tier == 0


def test_safety_order_tag_contract_value():
    # LD-I-4: the NS canonical safety tag must equal the cross-process contract
    # "safety" (matches NT-V3 nui/sdk/client.SAFETY_ORDER_TAG). AST-extracted so
    # importing hard_floor_stop (NT deps) isn't required.
    import ast

    hf = os.path.join(_HERE, "..", "shared", "hard_floor_stop.py")
    tree = ast.parse(open(hf, encoding="utf-8").read(), filename=hf)
    val = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if (
                    isinstance(tgt, ast.Name)
                    and tgt.id == "SAFETY_ORDER_TAG"
                    and isinstance(node.value, ast.Constant)
                ):
                    val = node.value.value
    assert val == "safety", f"NS SAFETY_ORDER_TAG={val!r} != 'safety'"


def test_hard_floor_stop_branches_stamp_hard_floor_and_safety_tags():
    import ast

    hf = os.path.join(_HERE, "..", "shared", "hard_floor_stop.py")
    tree = ast.parse(open(hf, encoding="utf-8").read(), filename=hf)
    tagged_factories = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"stop_limit", "stop_market"}:
            continue
        for kw in node.keywords:
            if kw.arg != "tags" or not isinstance(kw.value, ast.List):
                continue
            values = []
            for elt in kw.value.elts:
                if isinstance(elt, ast.Constant):
                    values.append(elt.value)
                elif isinstance(elt, ast.Name):
                    values.append(elt.id)
            if values == ["hard_floor", "SAFETY_ORDER_TAG"]:
                tagged_factories.add(node.func.attr)

    assert tagged_factories == {"stop_limit", "stop_market"}
