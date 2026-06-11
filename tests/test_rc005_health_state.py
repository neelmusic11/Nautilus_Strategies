"""RC-005 / CR-002 — structured strategy health contract.

Unit-proves the health-state schema (the stable data contract every consumer
reads) and that the enriched document remains backward-compatible with the
RC-004 Docker healthcheck reader (gates on the top-level float ``ts`` only —
none of the richer fields flip the container unhealthy). The runtime
agreement proof (Docker + manager + logs report the same status) lands at
Re-Arm per LD-RD-1.
"""
from __future__ import annotations

import importlib
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _mod():
    return importlib.import_module("strategies.shared.health_state")


def _full(**over):
    m = _mod()
    base = dict(
        ts=1781035161.3937,
        nt_node_started=True,
        last_bar_ts_by_tf={"BTCUSDT-PERP-1-HOUR-LAST-EXTERNAL": 1781035000.0},
        bridge_connected=True,
        command_poll_ok=True,
        db_writer_ok=True,
        recon={"recon_state": "ok", "mismatches": []},
        last_critical_error=None,
    )
    base.update(over)
    return m.build_health_state(**base)


def test_schema_is_the_exact_contract():
    # The field set is the contract — a silent add/drop must fail this gate.
    m = _mod()
    state = _full()
    assert set(state.keys()) == set(m.HEALTH_FIELDS)
    assert state["schema"] == m.HEALTH_SCHEMA_VERSION


def test_tri_state_mapping_is_explicit():
    m = _mod()
    assert m.tri(True) == "ok"
    assert m.tri(False) == "down"
    assert m.tri(None) == "unknown"  # not-yet-checked, never a false "down"


def test_connectivity_rendered_as_tri_state():
    s = _full(bridge_connected=False, command_poll_ok=None, db_writer_ok=True)
    assert s["bridge_connected"] == "down"
    assert s["command_poll"] == "unknown"
    assert s["db_writer"] == "ok"


def test_ts_is_top_level_float_and_process_alive_true():
    s = _full()
    assert isinstance(s["ts"], float)
    assert s["process_alive"] is True


def test_recon_fields_surfaced_top_level():
    recon = {"recon_state": "degraded",
             "mismatches": [{"kind": "ghost_claim", "symbol": "H"}]}
    s = _full(recon=recon)
    assert s["recon_state"] == "degraded"
    assert s["mismatches"] == recon["mismatches"]


def test_missing_recon_defaults_unknown_not_ok():
    s = _full(recon=None)
    assert s["recon_state"] == "unknown"
    assert s["mismatches"] == []


def test_last_bar_ts_floats_and_drops_none():
    s = _full(last_bar_ts_by_tf={"5m": 1781035000.0, "1h": None})
    assert s["last_bar_ts"] == {"5m": 1781035000.0}  # None dropped
    assert all(isinstance(v, float) for v in s["last_bar_ts"].values())


def test_last_critical_error_passthrough():
    assert _full(last_critical_error=None)["last_critical_error"] is None
    s = _full(last_critical_error="nui_poll: ConnectionError: refused")
    assert "ConnectionError" in s["last_critical_error"]


# --- backward-compat with the RC-004 Docker healthcheck reader -------------

def _overlay_reader_ok(body: str, max_age_s: int = 600) -> bool:
    """The hardened RC-004 reader (gates on ts liveness only)."""
    t = body.strip()
    if not t:
        return False
    ts = (json.loads(t).get("ts") if t[:1] == "{" else float(t))
    if ts is None:
        return False
    ts = float(ts)
    now = time.time()
    return math.isfinite(ts) and ts <= now + 5 and (now - ts) < max_age_s


def test_structured_doc_passes_reader_even_when_degraded_and_bridge_down():
    # The full doc with a degraded recon AND a down bridge must STILL read as
    # healthy on liveness (operator decision: only ts gates the container).
    s = _full(
        ts=time.time(),
        bridge_connected=False,
        recon={"recon_state": "degraded", "mismatches": [{"kind": "db_orphan"}]},
        last_critical_error="nui_poll: ConnectionError: refused",
    )
    body = json.dumps(s, separators=(",", ":"))
    assert _overlay_reader_ok(body) is True


def test_structured_doc_fails_reader_when_stale():
    s = _full(ts=time.time() - 10_000)
    assert _overlay_reader_ok(json.dumps(s, separators=(",", ":"))) is False


# --- HealthTracker behavioural tests (R1 audit F5 — exercise the wiring) ----

def test_tracker_clears_stale_error_on_recovery():
    # R1 audit F1: a transient bridge blip must NOT leave a red error forever.
    m = _mod()
    t = m.HealthTracker()
    t.record_poll_error(ConnectionError("refused"))
    assert t.last_critical_error and "ConnectionError" in t.last_critical_error
    assert t.bridge_poll_ok is False
    t.record_poll_ok()  # recovery
    assert t.last_critical_error is None
    assert t.bridge_poll_ok is True
    snap = t.snapshot(ts=time.time(), recon={"recon_state": "ok"}, db_writer_ok=True)
    assert snap["last_critical_error"] is None
    assert snap["bridge_connected"] == "ok"


def test_tracker_startup_is_unknown_not_false_down():
    # R1 audit F4: before the first poll, connectivity is "unknown", not "down".
    m = _mod()
    snap = m.HealthTracker().snapshot(ts=time.time(), recon=None, db_writer_ok=None)
    assert snap["bridge_connected"] == "unknown"
    assert snap["command_poll"] == "unknown"
    assert snap["db_writer"] == "unknown"
    assert snap["nt_node_started"] is False
    assert snap["recon_state"] == "unknown"


def test_tracker_records_lifecycle_and_bars():
    m = _mod()
    t = m.HealthTracker()
    t.mark_started()
    t.record_bar("BTCUSDT-PERP-1-HOUR-LAST-EXTERNAL", 1781035000.0)
    t.record_bar("HUSDT-PERP-5-MINUTE-LAST-EXTERNAL", None)  # bad ts ignored
    snap = t.snapshot(ts=time.time(), recon={"recon_state": "ok"}, db_writer_ok=True)
    assert snap["nt_node_started"] is True
    assert snap["last_bar_ts"]["BTCUSDT-PERP-1-HOUR-LAST-EXTERNAL"] == 1781035000.0
    assert "HUSDT-PERP-5-MINUTE-LAST-EXTERNAL" not in snap["last_bar_ts"]


def test_tracker_snapshot_does_not_raise_on_odd_inputs():
    # snapshot must be robust — the strategy's _write_health wraps it too, but
    # the tracker itself should not blow up on None recon / odd db flag.
    m = _mod()
    t = m.HealthTracker()
    for db in (True, False, None):
        snap = t.snapshot(ts=time.time(), recon=None, db_writer_ok=db)
        assert set(snap.keys()) == set(m.HEALTH_FIELDS)
