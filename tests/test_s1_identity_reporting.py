from __future__ import annotations

import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
S1_VARIANTS = (
    ROOT / "strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py",
    ROOT / "strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py",
)


def _method(path: Path, name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"missing method {name} in {path}")


@pytest.mark.parametrize("path", S1_VARIANTS, ids=lambda path: path.stem)
def test_s1_live_position_open_journals_complete_event_identity(path: Path) -> None:
    method = _method(path, "on_position_opened")
    calls = [
        node for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "record_open"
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
