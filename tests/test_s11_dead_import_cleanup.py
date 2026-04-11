"""
Regression coverage for S11-003: the S11 strategy should not keep dead imports
for an unused exit pipeline, but it must retain the live entry and trailing-exit
signal hooks that the strategy actually calls.
"""
from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
S11_PY = ROOT / "user_data" / "strategies" / "S11" / "S11_ns4dca_Binance" / "Newstrategy4dcaCTL_NT.py"


def _imported_names() -> set[str]:
    tree = ast.parse(S11_PY.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return names


def test_s11_source_no_longer_imports_dead_pipeline_names():
    names = _imported_names()

    for dead_name in {
        "field",
        "unix_nanos_to_dt",
        "ClientOrderId",
        "MIN_DAILY_NOTIONAL_USDT",
        "BARS_PER_HOUR",
        "Mode",
        "compute_exit_signals",
        "sig_exit_stoploss",
    }:
        assert dead_name not in names, f"{dead_name} should not remain imported in S11"


def test_s11_source_keeps_live_entry_and_trailing_exit_hooks():
    src = S11_PY.read_text()
    assert "compute_entry_signals(" in src
    assert "sig_exit_trail(" in src
