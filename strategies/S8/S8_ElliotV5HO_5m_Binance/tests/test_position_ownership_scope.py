from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STRATEGY = ROOT / "ElliotV5HO_5m_NT.py"


def _method_source(name: str) -> str:
    tree = ast.parse(STRATEGY.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            lines = STRATEGY.read_text().splitlines()
            return "\n".join(lines[node.lineno - 1: node.end_lineno])
    raise AssertionError(f"method not found: {name}")


def test_s8_entry_cache_lookup_is_strategy_scoped():
    src = _method_source("_process_5m")

    assert "positions_open(instrument_id=inst_id)" not in src
    assert "strategy_id=self.id" in src
    assert "instrument_id=inst_id" in src


def test_s8_open_position_adoption_guard_is_strategy_scoped():
    src = _method_source("_open_position")

    assert "positions_open(instrument_id=inst_id)" not in src
    assert "strategy_id=self.id" in src
    assert "instrument_id=inst_id" in src
