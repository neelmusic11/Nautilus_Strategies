"""T-P1-04 — Nautilus_Strategies must have NO dsn.py mirror.

The DSN resolver has ONE canonical copy. Strategy containers import it via the
bind-mounted sdk package (`from sdk.dsn import ...` -> /app/sdk/dsn.py at
runtime; confirmed live 2026-07-04 —
NT-V3 docs/sys_docs/_forensics/2026-07-04/t-p1-04-dsn-mirror/u1_runtime_confirm.txt).

A repo-local `dsn.py` in NS (the historically-documented but never-existing
`strategies/shared/dsn.py` mirror) would be an un-CI'd credential-drift surface
and could shadow the bind-mounted canonical copy on the container PYTHONPATH.
This gate asserts no such mirror is ever introduced. The coupled NT-V3 change
rewrites scripts/sync_dsn_resolver.sh to document the no-mirror-by-design
contract (Discovery UNKNOWN U1 closed).
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Directories that never ship to a strategy container's import path.
_EXCLUDED_PARTS = {".git", "__pycache__", "archived", ".venv", "node_modules"}

# The specific mirror path the stale sync_dsn_resolver.sh comment described.
_DOCUMENTED_MIRROR = REPO_ROOT / "strategies" / "shared" / "dsn.py"


def _dsn_py_files() -> list[Path]:
    return [
        p for p in REPO_ROOT.rglob("dsn.py")
        if not any(part in _EXCLUDED_PARTS for part in p.parts)
    ]


def test_documented_mirror_path_does_not_exist() -> None:
    """The exact strategies/shared/dsn.py the old comment referenced must
    never exist — a copy there shadows /app/sdk and drifts uncaught."""
    assert not _DOCUMENTED_MIRROR.exists(), (
        f"{_DOCUMENTED_MIRROR.relative_to(REPO_ROOT)} exists — NS must have NO "
        f"dsn.py mirror. Delete it; strategies resolve the DSN via the "
        f"bind-mounted canonical sdk.dsn (/app/sdk/dsn.py). See "
        f"NT-V3 scripts/sync_dsn_resolver.sh (T-P1-04)."
    )


def test_no_dsn_py_anywhere_in_repo() -> None:
    """No dsn.py anywhere under the NS tree — the canonical resolver lives in
    NT-V3 and is bind-mounted, never copied into this repo."""
    found = _dsn_py_files()
    assert not found, (
        "unexpected dsn.py file(s) in Nautilus_Strategies (must be zero — the "
        "resolver is bind-mounted from NT-V3 as sdk.dsn): "
        + ", ".join(str(p.relative_to(REPO_ROOT)) for p in found)
    )
