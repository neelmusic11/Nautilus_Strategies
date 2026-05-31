"""S4 + S5 dynamic-universe discovery wiring (2026-05-31 user request).

The five other futures strategies (S2/S3/S7/S8) + S11 already discover
their tradable universe at runtime via
``strategies.shared.universe_discovery``. S4 and S5 were ported later
and shipped with the same config knobs (``rc1_enabled``,
``min_history_months``) but NEVER WIRED THE DISCOVERY CALL in
``on_start`` — they just iterated ``self.cfg.universe`` and produced
an empty subscription list when the YAML had ``universe: []``.

This suite gates that wiring with AST checks (per
``feedback_test_gates_must_be_behavioral.md`` — substring-greps on
strategy code are too easy to satisfy with comments). Each test
verifies a specific control-flow property of the discovery block.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
S4_STRATEGY = REPO_ROOT / "strategies" / "S4" / "S4_RalliV1_Binance" / "RalliV1_NT.py"
S5_STRATEGY = REPO_ROOT / "strategies" / "S5" / "S5_ElliotV5HO_30m_Binance" / "ElliotV5HO_30m_NT.py"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def _find_on_start(tree: ast.Module) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """Locate the strategy's on_start method (the NT-core lifecycle hook
    where universe discovery must run)."""
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "on_start"
        ):
            return node
    raise AssertionError("on_start method not found")


# ─────────────────────────────────────────────────────────────────────────────
# Gate 1: on_start imports the discovery helpers
# ─────────────────────────────────────────────────────────────────────────────

def _has_discovery_import(method: ast.AST) -> bool:
    """True iff the method body contains an import of
    discover_symbols_from_pg from strategies.shared.universe_discovery."""
    for node in ast.walk(method):
        if isinstance(node, ast.ImportFrom):
            if (
                node.module == "strategies.shared.universe_discovery"
                and any(alias.name == "discover_symbols_from_pg" for alias in node.names)
            ):
                return True
    return False


@pytest.mark.parametrize("path,label", [
    (S4_STRATEGY, "S4"),
    (S5_STRATEGY, "S5"),
])
def test_on_start_imports_discovery_helpers(path: Path, label: str):
    tree = _parse(path)
    method = _find_on_start(tree)
    assert _has_discovery_import(method), (
        f"{label} on_start must import discover_symbols_from_pg from "
        f"strategies.shared.universe_discovery so empty-universe configs "
        f"trigger PG-backed discovery instead of NT-core's load_all=True."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gate 2: discovery is gated by `if self.cfg.universe: ... else: <discover>`
# (the strategy must NOT call discover unconditionally — explicit configs
# still bypass to keep operator overrides honored)
# ─────────────────────────────────────────────────────────────────────────────

def _find_universe_if_test(method: ast.AST) -> ast.If | None:
    """Find the `if self.cfg.universe:` branch in on_start."""
    for node in ast.walk(method):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        # match self.cfg.universe or self._cfg.universe
        if (
            isinstance(test, ast.Attribute)
            and test.attr == "universe"
            and isinstance(test.value, ast.Attribute)
            and test.value.attr in ("cfg", "_cfg")
        ):
            return node
    return None


@pytest.mark.parametrize("path,label", [
    (S4_STRATEGY, "S4"),
    (S5_STRATEGY, "S5"),
])
def test_on_start_branches_on_cfg_universe(path: Path, label: str):
    """`on_start` must contain an `if self.cfg.universe:` test so the
    operator's explicit list takes precedence over PG discovery."""
    tree = _parse(path)
    method = _find_on_start(tree)
    branch = _find_universe_if_test(method)
    assert branch is not None, (
        f"{label} on_start has no `if self.cfg.universe:` branch — "
        f"operator-provided explicit universes will be ignored, and the "
        f"strategy will always run PG discovery (or never if missing)."
    )
    # The else branch must exist and contain the discovery import (the
    # branch we just verified in gate 1).
    assert branch.orelse, (
        f"{label} `if self.cfg.universe:` block has no else branch — "
        f"empty-universe configs would yield zero subscriptions."
    )
    else_block = ast.Module(body=branch.orelse, type_ignores=[])
    assert _has_discovery_import(else_block), (
        f"{label} else-branch of `if self.cfg.universe:` does not import "
        f"discover_symbols_from_pg. The discovery import must be inside the "
        f"empty-universe fallback path, not the explicit-universe path."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gate 3: discovery raises RuntimeError on zero symbols
# (otherwise an empty discovery silently produces a strategy that subscribes
# to nothing — same symptom as the pre-fix bug we're closing)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path,label", [
    (S4_STRATEGY, "S4"),
    (S5_STRATEGY, "S5"),
])
def test_discovery_raises_on_empty_result(path: Path, label: str):
    tree = _parse(path)
    method = _find_on_start(tree)
    branch = _find_universe_if_test(method)
    assert branch is not None
    else_block = ast.Module(body=branch.orelse, type_ignores=[])
    raises = [
        node for node in ast.walk(else_block)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == "RuntimeError"
    ]
    assert raises, (
        f"{label} discovery branch must raise RuntimeError when "
        f"discover_symbols_from_pg returns zero symbols. Otherwise a "
        f"broken PG connection silently produces a no-op strategy."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gate 4: discovery passes account_type="futures" (matches the data client)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path,label", [
    (S4_STRATEGY, "S4"),
    (S5_STRATEGY, "S5"),
])
def test_discovery_uses_futures_account_type(path: Path, label: str):
    """Both strategies are futures — discovery must request the
    futures universe, not the spot one (the PG query differs)."""
    tree = _parse(path)
    method = _find_on_start(tree)
    futures_kw_found = False
    for node in ast.walk(method):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "discover_symbols_from_pg"
        ):
            continue
        for kw in node.keywords:
            if (
                kw.arg == "account_type"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == "futures"
            ):
                futures_kw_found = True
    assert futures_kw_found, (
        f"{label} discover_symbols_from_pg call must pass "
        f"account_type=\"futures\". The spot variant queries a different "
        f"PG table and would return wrong symbols."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gate 5: discovery respects rc1_enabled config flag
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path,label", [
    (S4_STRATEGY, "S4"),
    (S5_STRATEGY, "S5"),
])
def test_discovery_respects_rc1_enabled(path: Path, label: str):
    """The RC1 history filter must be conditional on cfg.rc1_enabled so
    operators can turn it off when instrument_listing_dates is stale."""
    tree = _parse(path)
    method = _find_on_start(tree)
    rc1_gate_found = False
    for node in ast.walk(method):
        if not isinstance(node, ast.If):
            continue
        # Look for `if self.cfg.rc1_enabled and ...`
        test = node.test
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            for v in test.values:
                if (
                    isinstance(v, ast.Attribute)
                    and v.attr == "rc1_enabled"
                ):
                    rc1_gate_found = True
        elif (
            isinstance(test, ast.Attribute)
            and test.attr == "rc1_enabled"
        ):
            rc1_gate_found = True
    assert rc1_gate_found, (
        f"{label} on_start must gate the filter_by_rc1 call on "
        f"`self.cfg.rc1_enabled` (cfg already exposes this knob; the wiring "
        f"must consult it)."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gate 6: YAML keeps `universe: []` so the discovery branch fires by default
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("yaml_path,label", [
    (REPO_ROOT / "strategies" / "S4" / "S4_RalliV1_Binance" / "strategy_config.yaml", "S4"),
    (REPO_ROOT / "strategies" / "S5" / "S5_ElliotV5HO_30m_Binance" / "strategy_config.yaml", "S5"),
])
def test_yaml_universe_empty_to_trigger_discovery(yaml_path: Path, label: str):
    """`universe: []` is now the canonical pattern — discovery resolves
    at on_start. Operators with an explicit override still work (the
    config-universe branch in gate 2). This test catches a regression
    where someone re-baked a static list, defeating the dynamic
    discovery."""
    import yaml as _yaml
    with open(yaml_path) as f:
        cfg = _yaml.safe_load(f)
    strategy_block = cfg.get("config") or {}
    universe_field = strategy_block.get("universe")
    assert universe_field == [], (
        f"{label} strategy_config.yaml `universe:` must be empty list "
        f"`[]` to use dynamic PG discovery. Got: {universe_field!r}. "
        f"To override per-deployment, edit the operator-local overlay "
        f"in NT-V3/strategies.d/, not the canonical template."
    )
