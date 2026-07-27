"""Operator pause entry-guard regressions for live strategies.

Pause commands are entry-only controls: open exits must continue, but every
new-entry path must consult the SDK pause flag before queueing or submitting a
BUY.  These tests are intentionally static so they can guard production strategy
code without booting NautilusTrader.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


STRATEGIES = {
    "S3": ROOT / "strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py",
    "S4": ROOT / "strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py",
    "S5": ROOT / "strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py",
    "S11": ROOT / "strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py",
}


def _source(path: Path) -> str:
    return path.read_text()


def _method_source(path: Path, name: str) -> str:
    source = _source(path)
    tree = ast.parse(source)
    lines = source.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"{path.name}: method {name!r} not found")


def test_s3_declares_pause_helper_and_gates_signal_queue() -> None:
    path = STRATEGIES["S3"]
    source = _source(path)
    process_src = _method_source(path, "_process_15m")
    flush_src = _method_source(path, "_flush_signal_queue")

    assert "def _entries_paused" in source
    assert "self._entries_paused()" in process_src
    assert "_signal_queue[ts_key].append" in process_src
    assert process_src.index("self._entries_paused()") < process_src.index("_signal_queue[ts_key].append")
    assert "if self._entries_paused():" in flush_src
    assert "self._signal_queue.pop" in flush_src
    assert "self._entry_filter_1h(sym)" in flush_src
    assert "self._exit_signal_1h(sym)" in flush_src
    assert "self._daily_pnl_kill_blocks_entry" in flush_src
    assert "self._sl_entry_blocked(sym)" in flush_src
    assert "_open_position" in flush_src
    assert flush_src.index("if self._entries_paused():") < flush_src.index("_open_position")
    assert flush_src.index("self._entry_filter_1h(sym)") < flush_src.index("_open_position")
    assert flush_src.index("self._exit_signal_1h(sym)") < flush_src.index("_open_position")


def test_s4_blocks_entries_when_operator_paused() -> None:
    path = STRATEGIES["S4"]
    source = _source(path)
    process_src = _method_source(path, "_process_5m_bar")

    assert "def _entries_paused" in source
    assert "if self._entries_paused():" in process_src
    assert "tag = evaluate_entry" in process_src
    assert "self._open_position" in process_src
    assert process_src.index("if self._entries_paused():") < process_src.index("tag = evaluate_entry")


def test_s5_blocks_entries_when_operator_paused() -> None:
    path = STRATEGIES["S5"]
    source = _source(path)
    process_src = _method_source(path, "_process_30m_bar")

    assert "def _entries_paused" in source
    assert "if self._entries_paused():" in process_src
    assert "tag = evaluate_entry" in process_src
    assert "self._open_position" in process_src
    assert process_src.index("if self._entries_paused():") < process_src.index("tag = evaluate_entry")


def test_s11_blocks_entries_when_operator_paused() -> None:
    path = STRATEGIES["S11"]
    source = _source(path)
    entry_src = _method_source(path, "_check_entry")

    assert "def _entries_paused" in source
    assert "if self._entries_paused():" in entry_src
    assert "self._open_position" in entry_src
    assert entry_src.index("if self._entries_paused():") < entry_src.index("self._open_position")
