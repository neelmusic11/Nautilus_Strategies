"""T-P2-08 — the DBV3 fail-closed boot gate must no longer require the legacy
`commands` table (dropped by NT-V3 alembic 009).

This is the cross-repo half of T-P2-08 (R1 audit C1, found independently by both
adversarial lenses): NT-V3 drops `public.commands`, but `run_dbv3_startup_gates`
hard-required it in `required_ops_tables`. Dropping the table while the gate still
lists it would `SystemExit(2)` every strategy on its next boot — a fleet-wide
outage (trim-before-drop rule). This test drives the REAL gate with the PG helpers
stubbed and proves:

  A. with `commands` absent but every other required table present, the gate
     ALLOWS start (commands is genuinely no longer required); and
  B. the gate is still fail-closed — a still-required ops table (`events`) missing
     raises SystemExit(2).

Case A is the regression guard: re-adding `"commands"` to the tuple flips A to a
SystemExit and fails this test.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

NS_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = NS_ROOT / "strategies" / "run.py"

# Every table the gate checks EXCEPT the dropped legacy `commands`.
# (T-P2-07 later trimmed `order_attempts` + `fills` from the required set too — they
# are omitted here so this fixture reflects the current gate, not a stale superset.)
_PRESENT_AFTER_DROP = {
    # marketdata
    "candles", "candles_5m", "funding_rates", "market_caps",
    # trading ops (post-T-P2-07 required set)
    "position_snapshots", "strategy_state", "audit_log", "events",
}


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_p2_08_gate", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _DummyConn:
    def close(self):
        return None


def _install_stubs(monkeypatch, runner, present: set[str]):
    fresh = datetime.now(timezone.utc)
    monkeypatch.setattr(runner, "_read_dsn_from_file_env",
                        lambda env, fallback: ("postgresql://stub/db", "stub"))
    monkeypatch.setattr(runner, "_pg_connect", lambda dsn: _DummyConn())
    monkeypatch.setattr(runner, "_pg_table_exists",
                        lambda conn, table: table in present)
    # Fresh timestamps → candle-freshness gates all pass, isolating the table gate.
    monkeypatch.setattr(runner, "_pg_max_ts", lambda conn, query, params: fresh)


def test_gate_allows_start_when_commands_absent(monkeypatch):
    runner = _load_runner()
    # Sanity: the tuple must not carry a `"commands",` entry (fix landed).
    assert not _required_ops_has_commands_entry(), (
        "required_ops_tables still lists the dropped legacy `commands` table"
    )
    _install_stubs(monkeypatch, runner, _PRESENT_AFTER_DROP)
    # commands is NOT in _PRESENT_AFTER_DROP; the gate must still ALLOW start.
    runner.run_dbv3_startup_gates(mode="dry-run")  # must NOT raise


def test_gate_still_fail_closed_on_missing_required_table(monkeypatch):
    runner = _load_runner()
    _install_stubs(monkeypatch, runner, _PRESENT_AFTER_DROP - {"events"})
    with pytest.raises(SystemExit) as exc:
        runner.run_dbv3_startup_gates(mode="dry-run")
    assert exc.value.code == 2


def _required_ops_has_commands_entry() -> bool:
    # Belt-and-suspenders alongside the behavioral Case A. Line-based so a `)` or
    # the word "commands" inside a COMMENT can't defeat it: we look for an actual
    # tuple entry — a bare `"commands",` string literal on its own source line —
    # only within the required_ops_tables (...) block.
    lines = RUNNER_PATH.read_text(encoding="utf-8").splitlines()
    inside = False
    for line in lines:
        if "required_ops_tables = (" in line:
            inside = True
            continue
        if inside:
            stripped = line.strip()
            if stripped.startswith(")"):
                break
            # a real tuple entry (not a `# ...` comment line)
            if not stripped.startswith("#") and stripped.rstrip(",").strip('"') == "commands":
                return True
    return False
