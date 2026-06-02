"""B.0.2.S6 — AST gate that the AT-V11 strategy file wires the B.0
safety-first boot pattern correctly.

Per `feedback_test_gates_must_be_behavioral.md`: regex/substring would
match a comment mentioning these symbols. This suite walks the AST to
confirm the 4-edit pattern is structurally in place:

  1. The b0_boot_phase symbols are imported at module level.
  2. on_start calls b0_enter_phase1(self) after init of self._pg.
  3. The entry-signal site (_process_entry) gates on b0_phase_allows
     with action "enter_new_position" BEFORE the existing return paths
     so phase-1/2 strategies don't open new positions.
  4. on_start installs the phase-promote timer + marks the phase-3
     readiness flags (indicators rebuilt + reconciliation clean).

The strategy is currently running on the demo fleet; a regression
that drops any of these would re-introduce the 30-60 s unattended-
position window B.0 was added to close.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
S6_PATH = REPO_ROOT / "strategies" / "S6" / "S6_AdaptiveTrend_V11_HO_Binance" / "AdaptiveTrendV11_NT.py"


@pytest.fixture(scope="module")
def s6_tree() -> ast.Module:
    """Parse the S6 strategy file once and reuse across tests."""
    return ast.parse(S6_PATH.read_text(encoding="utf-8"))


# ─────────────────────────────────────────────────────────────────────────────
# Edit 1 — Imports
# ─────────────────────────────────────────────────────────────────────────────

def test_imports_b0_boot_phase_symbols(s6_tree: ast.Module) -> None:
    """The 5 b0_boot_phase symbols must be imported at module level.

    Comment-only references would pass a substring grep; an AST walk
    catches actual imports only.
    """
    required = {
        "b0_enter_phase1",
        "b0_install_phase_promote_timer",
        "b0_mark_indicators_rebuilt",
        "b0_mark_reconciliation_clean",
        "b0_phase_allows",
    }
    imported: set[str] = set()
    for node in ast.walk(s6_tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and "b0_boot_phase" in node.module:
                for alias in node.names:
                    imported.add(alias.name)
    missing = required - imported
    assert not missing, (
        f"S6 must import these b0_boot_phase symbols: {sorted(missing)}. "
        f"See strategies/demo_strategy/DemoStrategy_NT.py for the canonical "
        f"import block."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 2 — on_start: b0_enter_phase1 fires after _init_pg
# ─────────────────────────────────────────────────────────────────────────────

def _get_method(tree: ast.Module, class_name: str, method_name: str) -> ast.FunctionDef:
    """Return the FunctionDef for class.method or raise."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return item
    raise AssertionError(f"Method {class_name}.{method_name} not found in S6")


def _call_lineno(method: ast.FunctionDef, call_name: str) -> int | None:
    """Return the first line number where `call_name` is called inside
    `method`, or None if absent. Matches both `call_name(...)` and
    `obj.call_name(...)`."""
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


def test_on_start_calls_b0_enter_phase1_after_init_pg(s6_tree: ast.Module) -> None:
    """b0_enter_phase1 reads self._pg (set by _init_pg). Calling it
    BEFORE _init_pg would always see _pg=None and silently degrade
    phase 1 to "no recovered positions" — a subtle correctness bug
    that wouldn't crash but would leave the strategy unaware of its
    own open positions for the full phase-1 window."""
    on_start = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "on_start")
    init_pg = _call_lineno(on_start, "_init_pg")
    b0_phase1 = _call_lineno(on_start, "b0_enter_phase1")
    assert init_pg is not None, "S6.on_start must call _init_pg (existing contract)"
    assert b0_phase1 is not None, (
        "S6.on_start must call b0_enter_phase1(self) — see "
        "docs/B0_SAFETY_FIRST_BOOT_DESIGN.md §7.2 step 1"
    )
    assert b0_phase1 > init_pg, (
        f"b0_enter_phase1 (line {b0_phase1}) must come AFTER _init_pg "
        f"(line {init_pg}) so self._pg is set when phase-1 reads it"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 3 — Entry-signal gate in _process_entry
# ─────────────────────────────────────────────────────────────────────────────

def test_process_entry_gates_on_phase_allows(s6_tree: ast.Module) -> None:
    """_process_entry must short-circuit when b0_phase_allows returns
    False for `enter_new_position`. The gate must fire BEFORE any of
    the existing entry gates so phases 1/2 produce zero overhead in
    the entry path beyond the gate check itself.

    AST check: find _process_entry, then verify that:
      - It contains a Call to b0_phase_allows
      - That Call's lineno precedes the first 'plan = self._current_plan'
        assignment (the existing gate-0 check)
    """
    method = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "_process_entry")
    phase_allows_line = _call_lineno(method, "b0_phase_allows")
    assert phase_allows_line is not None, (
        "S6._process_entry must call b0_phase_allows(self, "
        "\"enter_new_position\") — phases 1/2 disable new entries"
    )

    # Find the line of the first `plan = self._current_plan` assignment.
    plan_line = None
    for node in ast.walk(method):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name) and tgt.id == "plan":
                plan_line = node.lineno
                break
    assert plan_line is not None, (
        "S6._process_entry should still assign `plan = self._current_plan` "
        "(existing gate-0). This is a sanity check that the AST walk found "
        "the right method body."
    )
    assert phase_allows_line < plan_line, (
        f"The b0_phase_allows check (line {phase_allows_line}) must come "
        f"BEFORE the existing `plan = self._current_plan` assignment "
        f"(line {plan_line}) so phases 1/2 skip the entry path entirely."
    )


def test_process_entry_phase_allows_passes_correct_action(s6_tree: ast.Module) -> None:
    """The action string must be exactly 'enter_new_position'. A typo
    ('enter_position', 'open_position') would silently always return
    False (default-deny) — the gate would NEVER unlock even after
    phase 3 is reached. That's a covert deadlock for new entries
    forever after restart."""
    method = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "_process_entry")
    found_correct_action = False
    for node in ast.walk(method):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            if name == "b0_phase_allows":
                # 2nd positional arg should be the action string.
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    if node.args[1].value == "enter_new_position":
                        found_correct_action = True
                        break
    assert found_correct_action, (
        "b0_phase_allows in S6._process_entry must pass action="
        "\"enter_new_position\" exactly. A typo would default-deny "
        "forever (unknown action → False)."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Edit 4 — Phase-promote markers + timer install at end of on_start
# ─────────────────────────────────────────────────────────────────────────────

def test_on_start_marks_indicators_rebuilt(s6_tree: ast.Module) -> None:
    """b0_mark_indicators_rebuilt(self) is one of the three flags the
    phase-3 AND-gate consults. Without this call the strategy would
    stay in phase 2 forever and never allow new entries."""
    on_start = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "on_start")
    assert _call_lineno(on_start, "b0_mark_indicators_rebuilt") is not None, (
        "S6.on_start must call b0_mark_indicators_rebuilt(self) after "
        "the indicator preload completes — required for phase-3 promotion."
    )


def test_on_start_marks_reconciliation_clean(s6_tree: ast.Module) -> None:
    """b0_mark_reconciliation_clean(self) is the second flag for the
    phase-3 AND-gate. S6 marks eagerly because _recovery_complete
    already signals the same contract; a future PR can replace this
    with an on_event(ExecutionMassStatus) hook."""
    on_start = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "on_start")
    assert _call_lineno(on_start, "b0_mark_reconciliation_clean") is not None, (
        "S6.on_start must call b0_mark_reconciliation_clean(self) — "
        "required for phase-3 promotion."
    )


def test_on_start_installs_phase_promote_timer(s6_tree: ast.Module) -> None:
    """The phase-promote timer drives the (phase 1 → 2 → 3) state
    machine. Without it, the strategy stays in phase 1 forever and
    never allows new entries — a covert deadlock on the entry path."""
    on_start = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "on_start")
    assert _call_lineno(on_start, "b0_install_phase_promote_timer") is not None, (
        "S6.on_start must call b0_install_phase_promote_timer(self) — "
        "without it, phase 1 never advances and new entries are blocked "
        "forever after a restart."
    )


def test_on_start_timer_install_after_markers(s6_tree: ast.Module) -> None:
    """The timer install should come AFTER the two marker calls so the
    very first timer tick can immediately observe both flags set and
    promote on the same iteration once dwell elapses. (If installed
    BEFORE the markers, the first few ticks see flags=False and
    refuse promotion — still works, just slightly slower convergence.)"""
    on_start = _get_method(s6_tree, "AdaptiveTrendV11_NTStrategy", "on_start")
    marker1 = _call_lineno(on_start, "b0_mark_indicators_rebuilt")
    marker2 = _call_lineno(on_start, "b0_mark_reconciliation_clean")
    timer = _call_lineno(on_start, "b0_install_phase_promote_timer")
    assert marker1 is not None and marker2 is not None and timer is not None
    assert timer > marker1, (
        f"Timer install (line {timer}) should come AFTER "
        f"b0_mark_indicators_rebuilt (line {marker1}) so the first tick "
        f"sees the flag set."
    )
    assert timer > marker2, (
        f"Timer install (line {timer}) should come AFTER "
        f"b0_mark_reconciliation_clean (line {marker2})."
    )
