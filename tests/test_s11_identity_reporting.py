from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
S11 = ROOT / "strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py"


def _method(name: str) -> ast.FunctionDef:
    tree = ast.parse(S11.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"missing method {name}")


def test_s11_upnl_writer_forwards_complete_runtime_identity_route() -> None:
    method = _method("_harden_pg_open_row_completeness")
    appends = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "updates"
        and node.func.attr == "append"
    ]
    assert len(appends) == 1
    payload = appends[0].args[0]
    assert isinstance(payload, ast.Dict)
    keys = {
        key.value
        for key in payload.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }
    assert {
        "nt_position_id",
        "current_price",
        "upnl_usdt",
        "account_id",
        "declared_position_mode",
        "position_mode_source",
        "instrument_id",
        "nt_strategy_id",
        "opening_order_id",
    } <= keys


def test_s11_completeness_writer_forwards_complete_runtime_identity_route() -> None:
    method = _method("_harden_pg_open_row_completeness")
    appends = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "rows"
        and node.func.attr == "append"
    ]
    assert len(appends) == 1
    payload = appends[0].args[0]
    assert isinstance(payload, ast.Dict)
    keys = {
        key.value
        for key in payload.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }
    assert {
        "nt_position_id",
        "entry_price",
        "qty",
        "upnl_usdt",
        "account_id",
        "declared_position_mode",
        "position_mode_source",
        "instrument_id",
        "nt_strategy_id",
        "opening_order_id",
    } <= keys
