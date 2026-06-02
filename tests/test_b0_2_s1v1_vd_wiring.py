"""B.0.2.S1V1 — AST gate that VisionDonchianV1C wires the B.0
safety-first boot pattern correctly.

Per `feedback_test_gates_must_be_behavioral.md`: regex/substring would
match a comment mentioning these symbols. This suite walks the AST.

S1V1's per-strategy variation vs S6
====================================
S6 has a dedicated `_process_entry` method, so its entry-signal gate
sits at the top of that method. S1V1 has the signal logic inlined in
`on_bar` (no `_process_entry`) and TWO entry paths that converge at
`_enter_position`: the immediate Step-7 path and the G7-queued path
in `_flush_signal_queue`. Gating at `_enter_position` covers both in
one place — single source of truth, matches the existing
`_recovery_complete` guard pattern at the same site.

The 4-edit pattern is otherwise identical to S6's: imports +
b0_enter_phase1 in on_start after _init_pg + entry gate + markers
and timer install at end of on_start.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
S1V1_PATH = REPO_ROOT / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "VisionDonchianV1C_NT.py"
STRATEGY_CLASS = "VisionDonchianV1C_NTStrategy"


@pytest.fixture(scope="module")
def s1v1_tree() -> ast.Module:
    return ast.parse(S1V1_PATH.read_text(encoding="utf-8"))


def _get_method(tree: ast.Module, class_name: str, method_name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return item
    raise AssertionError(f"Method {class_name}.{method_name} not found in S1V1")


def _call_lineno(method: ast.FunctionDef, call_name: str) -> int | None:
    for node in ast.walk(method):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            if name == call_name:
                return node.lineno
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Edit 1 — Imports
# ─────────────────────────────────────────────────────────────────────────────

def test_imports_b0_boot_phase_symbols(s1v1_tree: ast.Module) -> None:
    required = {
        "b0_enter_phase1",
        "b0_install_phase_promote_timer",
        "b0_mark_indicators_rebuilt",
        "b0_mark_reconciliation_clean",
        "b0_phase_allows",
    }
    imported: set[str] = set()
    for node in ast.walk(s1v1_tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and "b0_boot_phase" in node.module:
                for alias in node.names:
                    imported.add(alias.name)
    missing = required - imported
    assert not missing, (
        f"S1V1 must import these b0_boot_phase symbols: {sorted(missing)}. "
        f"See strategies/demo_strategy/DemoStrategy_NT.py for the canonical "
        f"import block."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 2 — on_start: b0_enter_phase1 fires after _init_pg
# ─────────────────────────────────────────────────────────────────────────────

def test_on_start_calls_b0_enter_phase1_after_init_pg(s1v1_tree: ast.Module) -> None:
    """b0_enter_phase1 reads self._pg (set by _init_pg). Calling it
    BEFORE _init_pg would always see _pg=None and silently degrade
    phase 1 to "no recovered positions" — subtle correctness bug
    that wouldn't crash but would leave the strategy unaware of its
    own open positions for the full phase-1 window."""
    on_start = _get_method(s1v1_tree, STRATEGY_CLASS, "on_start")
    init_pg = _call_lineno(on_start, "_init_pg")
    b0_phase1 = _call_lineno(on_start, "b0_enter_phase1")
    assert init_pg is not None, "S1V1.on_start must call _init_pg (existing contract)"
    assert b0_phase1 is not None, (
        "S1V1.on_start must call b0_enter_phase1(self) — see "
        "docs/B0_SAFETY_FIRST_BOOT_DESIGN.md §7.2 step 1"
    )
    assert b0_phase1 > init_pg, (
        f"b0_enter_phase1 (line {b0_phase1}) must come AFTER _init_pg "
        f"(line {init_pg}) so self._pg is set when phase-1 reads it"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 3 — Entry-signal gate in _enter_position
# ─────────────────────────────────────────────────────────────────────────────

def test_enter_position_gates_on_phase_allows(s1v1_tree: ast.Module) -> None:
    """`_enter_position` is the single chokepoint both entry paths in
    S1V1 converge on (immediate Step-7 in on_bar + G7-queued in
    _flush_signal_queue). The B.0 gate must short-circuit there so
    NEITHER path can open a new position during phase 1/2.
    """
    method = _get_method(s1v1_tree, STRATEGY_CLASS, "_enter_position")
    phase_allows_line = _call_lineno(method, "b0_phase_allows")
    assert phase_allows_line is not None, (
        "S1V1._enter_position must call b0_phase_allows(self, "
        "\"enter_new_position\") — phases 1/2 disable new entries"
    )


def test_enter_position_gate_after_recovery_complete_check(s1v1_tree: ast.Module) -> None:
    """The B.0 gate sits next to S1V1's existing _recovery_complete
    guard (both refuse entries; both early-return). Placing the B.0
    gate AFTER the _recovery_complete check keeps the existing
    early-return semantics (recovery-not-complete takes precedence)
    and matches the documented gate ordering."""
    method = _get_method(s1v1_tree, STRATEGY_CLASS, "_enter_position")
    # Find the line where `_recovery_complete` is read in an If test:
    recovery_line = None
    for node in ast.walk(method):
        if isinstance(node, ast.If):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Attribute) and sub.attr == "_recovery_complete":
                    recovery_line = node.lineno
                    break
            if recovery_line is not None:
                break
    phase_allows_line = _call_lineno(method, "b0_phase_allows")
    assert recovery_line is not None, (
        "S1V1._enter_position should still check _recovery_complete "
        "(existing F08 guard). This is a sanity check that the AST walk "
        "found the right method body."
    )
    assert phase_allows_line > recovery_line, (
        f"b0_phase_allows gate (line {phase_allows_line}) must come AFTER "
        f"the _recovery_complete check (line {recovery_line}) so the existing "
        f"F08 guard fires first when both would block."
    )


def test_enter_position_phase_allows_passes_correct_action(s1v1_tree: ast.Module) -> None:
    """A typo in the action string ('enter_position', 'open_position') would
    default-deny forever — the gate would NEVER unlock even after phase 3.
    This catches the typo at static-analysis time."""
    method = _get_method(s1v1_tree, STRATEGY_CLASS, "_enter_position")
    found_correct_action = False
    for node in ast.walk(method):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            if name == "b0_phase_allows":
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    if node.args[1].value == "enter_new_position":
                        found_correct_action = True
                        break
    assert found_correct_action, (
        "b0_phase_allows in S1V1._enter_position must pass action="
        "\"enter_new_position\" exactly. A typo would default-deny "
        "forever (unknown action → False)."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 4 — Phase-promote markers + timer install at end of on_start
# ─────────────────────────────────────────────────────────────────────────────

def test_on_start_marks_indicators_rebuilt(s1v1_tree: ast.Module) -> None:
    on_start = _get_method(s1v1_tree, STRATEGY_CLASS, "on_start")
    assert _call_lineno(on_start, "b0_mark_indicators_rebuilt") is not None, (
        "S1V1.on_start must call b0_mark_indicators_rebuilt(self) after "
        "the indicator preload completes — required for phase-3 promotion."
    )


def test_on_start_marks_reconciliation_clean(s1v1_tree: ast.Module) -> None:
    on_start = _get_method(s1v1_tree, STRATEGY_CLASS, "on_start")
    assert _call_lineno(on_start, "b0_mark_reconciliation_clean") is not None, (
        "S1V1.on_start must call b0_mark_reconciliation_clean(self) — "
        "required for phase-3 promotion."
    )


def test_on_start_installs_phase_promote_timer(s1v1_tree: ast.Module) -> None:
    """Without the timer, the strategy stays in phase 1 forever and
    new entries are blocked permanently after restart — covert deadlock."""
    on_start = _get_method(s1v1_tree, STRATEGY_CLASS, "on_start")
    assert _call_lineno(on_start, "b0_install_phase_promote_timer") is not None, (
        "S1V1.on_start must call b0_install_phase_promote_timer(self) — "
        "without it, phase 1 never advances and entries are blocked forever."
    )


def test_on_start_timer_install_after_markers(s1v1_tree: ast.Module) -> None:
    """Timer install after both marker calls so the first tick can
    observe both flags True and promote on the same iteration once
    dwell elapses."""
    on_start = _get_method(s1v1_tree, STRATEGY_CLASS, "on_start")
    marker1 = _call_lineno(on_start, "b0_mark_indicators_rebuilt")
    marker2 = _call_lineno(on_start, "b0_mark_reconciliation_clean")
    timer = _call_lineno(on_start, "b0_install_phase_promote_timer")
    assert all(x is not None for x in (marker1, marker2, timer))
    assert timer > marker1
    assert timer > marker2
