from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
S6 = ROOT / "strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py"


def _method(name: str) -> ast.FunctionDef:
    tree = ast.parse(S6.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"missing method {name}")


def test_s6_nui_report_open_forwards_complete_identity_tuple() -> None:
    method = _method("_nui_report_open")
    calls = [
        node for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "report_open_trade"
    ]
    assert len(calls) == 1
    keywords = {keyword.arg for keyword in calls[0].keywords}
    assert {
        "nt_position_id",
        "opening_order_id",
        "account_id",
        "declared_position_mode",
        "position_mode_source",
        "instrument_id",
        "nt_strategy_id",
    } <= keywords


def test_s6_restart_recovery_does_not_reinsert_an_existing_open_trade() -> None:
    method = _method("_recover_open_positions_from_cache")
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_nui_report_open"
        for node in ast.walk(method)
    )


def test_s6_dry_run_uses_only_the_quantity_aware_record_open_writer() -> None:
    method = _method("_submit_entry")
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_nui_report_open"
        for node in ast.walk(method)
    )
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "record_open"
        for node in ast.walk(method)
    )


def test_s6_nui_client_receives_exact_runtime_identity_context() -> None:
    method = _method("_init_nui")
    calls = [
        node for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "NautilusUIClient"
    ]
    assert len(calls) == 1
    keywords = {keyword.arg for keyword in calls[0].keywords}
    assert {
        "account_type",
        "runtime_account_id",
        "runtime_declared_position_mode",
        "runtime_position_mode_source",
        "runtime_nt_strategy_id",
    } <= keywords
