"""G5 / Layer 1 regression — every custom-layer psycopg2.connect() carries timeouts.

Week 1 audit G5 (Development/audits/week1_critical_path/phase3_solutions/
PHASE3_HIGH_GROUPS.md:174): bare psycopg2.connect(dsn) calls can hang
indefinitely on a stalled PG server, deadlocking strategy bar loops, manager
SSE, and telegram-relay handlers. The canonical parameterisation is:

    psycopg2.connect(dsn, connect_timeout=3, options="-c statement_timeout=10000")

Layer 1 applies this inline at every custom-layer site. This test AST-parses
each target file and asserts both kwargs are present on every psycopg2.connect
call, so a future PR that reintroduces a bare connect is blocked in CI.

Scope: custom layer only. Migration scripts under ops/migrations/ and ad-hoc
scripts under user_data/scripts/ are explicitly out-of-scope — they are one-shot
operator tools, not request-path code.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


REPO = Path("/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration")

TARGET_FILES = (
    REPO / "Deployment_Engine/run/strategy_runtime.py",
    REPO / "nautilus_ui/sdk/pg_dual_write.py",
    REPO / "nautilus_ui/sdk/pg_healer.py",
    REPO / "nautilus_ui/sdk/pg_marketdata.py",
    REPO / "nautilus_ui/manager/pg_trades.py",
    REPO / "ops/telegram-relay/pg_live_trades.py",
)

EXPECTED_CONNECT_TIMEOUT = 3
EXPECTED_STATEMENT_TIMEOUT_OPTION = "-c statement_timeout=10000"


def _iter_psycopg2_connect_calls(tree: ast.AST):
    """Yield every ast.Call node whose callable is psycopg2.connect."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "connect"
            and isinstance(func.value, ast.Name)
            and func.value.id == "psycopg2"
        ):
            yield node


def _kwarg(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


@pytest.mark.parametrize("path", TARGET_FILES, ids=lambda p: p.relative_to(REPO).as_posix())
def test_every_connect_call_has_timeouts(path: Path):
    """Every psycopg2.connect in this file must set connect_timeout and statement_timeout."""
    tree = ast.parse(path.read_text())
    calls = list(_iter_psycopg2_connect_calls(tree))
    assert calls, f"expected at least one psycopg2.connect() in {path.name}"

    for call in calls:
        loc = f"{path.name}:{call.lineno}"

        ct = _kwarg(call, "connect_timeout")
        assert ct is not None, f"{loc}: missing connect_timeout kwarg"
        assert isinstance(ct, ast.Constant) and ct.value == EXPECTED_CONNECT_TIMEOUT, (
            f"{loc}: connect_timeout={ast.unparse(ct)}, "
            f"expected {EXPECTED_CONNECT_TIMEOUT}"
        )

        opts = _kwarg(call, "options")
        assert opts is not None, f"{loc}: missing options kwarg (statement_timeout)"
        assert isinstance(opts, ast.Constant) and opts.value == EXPECTED_STATEMENT_TIMEOUT_OPTION, (
            f"{loc}: options={ast.unparse(opts)}, "
            f"expected {EXPECTED_STATEMENT_TIMEOUT_OPTION!r}"
        )


def test_target_files_exist():
    """Guard: if any target file is renamed, fail loudly rather than silently skip."""
    for p in TARGET_FILES:
        assert p.exists(), f"G5 target file missing: {p}"
