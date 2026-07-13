"""T-P2-07 — the DBV3 fail-closed boot gate must no longer require the dead
`order_attempts` / `fills` cluster (dropped by NT-V3 alembic 010).

This is the cross-repo half of T-P2-07 (the same class as T-P2-08's R1 audit C1,
found independently by both adversarial lenses): NT-V3 drops the dead 01/11
cluster `public.order_attempts` + `public.fills`, but `run_dbv3_startup_gates`
hard-required BOTH in `required_ops_tables`. Dropping the tables while the gate
still lists them would `SystemExit(2)` every strategy on its next boot — a
fleet-wide outage (trim-before-drop rule). This test drives the REAL gate with the
PG helpers stubbed and proves:

  A. with `order_attempts` AND `fills` absent but every other required table
     present, the gate ALLOWS start (they are genuinely no longer required); and
  B. the gate is still fail-closed — a still-required ops table (`events`) missing
     raises SystemExit(2).

Case A is the regression guard: re-adding `"order_attempts"` or `"fills"` to the
tuple flips A to a SystemExit and fails this test.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

NS_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = NS_ROOT / "strategies" / "run.py"

# Every table the gate checks EXCEPT the dropped dead cluster (order_attempts, fills).
_PRESENT_AFTER_DROP = {
    # marketdata
    "candles", "candles_5m", "funding_rates", "market_caps",
    # trading ops (post-T-P2-07 required set — order_attempts + fills removed)
    "position_snapshots", "strategy_state", "audit_log", "events",
}


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_p2_07_gate", RUNNER_PATH)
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


def test_gate_allows_start_when_cluster_absent(monkeypatch):
    runner = _load_runner()
    # Sanity: the tuple must not carry an `"order_attempts",`/`"fills",` entry.
    assert not _required_ops_has_entry("order_attempts"), (
        "required_ops_tables still lists the dropped `order_attempts` table"
    )
    assert not _required_ops_has_entry("fills"), (
        "required_ops_tables still lists the dropped `fills` table"
    )
    _install_stubs(monkeypatch, runner, _PRESENT_AFTER_DROP)
    # order_attempts + fills are NOT in _PRESENT_AFTER_DROP; the gate must still ALLOW start.
    runner.run_dbv3_startup_gates(mode="dry-run")  # must NOT raise


def test_gate_still_fail_closed_on_missing_required_table(monkeypatch):
    runner = _load_runner()
    _install_stubs(monkeypatch, runner, _PRESENT_AFTER_DROP - {"events"})
    with pytest.raises(SystemExit) as exc:
        runner.run_dbv3_startup_gates(mode="dry-run")
    assert exc.value.code == 2


def _required_ops_has_entry(name: str) -> bool:
    # Belt-and-suspenders alongside the behavioral Case A. Line-based so a `)` or
    # the table name inside a COMMENT can't defeat it: we look for an actual tuple
    # entry — a bare `"<name>",` string literal on its own source line — only within
    # the required_ops_tables (...) block.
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
            if not stripped.startswith("#") and stripped.rstrip(",").strip('"') == name:
                return True
    return False
