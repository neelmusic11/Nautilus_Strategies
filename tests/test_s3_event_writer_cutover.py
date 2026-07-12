"""Plan 14 S3 — behavioral cutover tests for the unified `events` writers.

The 7 NUIBridgeActor `_insert_*` telemetry writers and the
`_binance_error_classifier._publish_pg` rejection writer were repointed from
their 11 narrow source tables to the single category-discriminated `events`
table (design: NT-V3 docs/dev_plan/14b §8). These were write-only paths with
no prior test coverage; this suite drives each migrated method against a
recording cursor (no live PG) and asserts the exact `events` mapping:
category, type (discriminator), the preserved top-level columns, and the
payload shape the diagnostics readers reconstruct from.

Run in the nautilus runner image (the module imports nautilus_trader):
    docker run --rm -v $PWD:/work -w /work -e PYTHONPATH=/work \
        --entrypoint python nt-v3-nautilus-runner-test:latest \
        -m pytest tests/test_s3_event_writer_cutover.py -q
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


# ── Recording cursor / connection plumbing ───────────────────────────────────

class _RecordingCursor:
    def __init__(self, sink: list):
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._sink.append((sql, params))


class _RecordingConn:
    def __init__(self, sink: list):
        self._sink = sink

    def cursor(self):
        return _RecordingCursor(self._sink)


def _fake_bridge(sink: list):
    """Minimal fake `self` exposing only what the writers touch."""
    return SimpleNamespace(
        _pg_available=True,
        _pg_conn=_RecordingConn(sink),
        _strategy_id="S99-TEST",
        log=SimpleNamespace(
            warning=lambda *a, **k: None,
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        ),
        _reconnect_pg=lambda: None,
    )


def _last(sink):
    assert sink, "writer issued no SQL"
    sql, params = sink[-1]
    return " ".join(sql.split()), params


@pytest.fixture
def writers():
    """Bind the unbound NUIBridgeActor writer methods (no instance construction)."""
    from strategies.shared.nui_bridge_actor import NUIBridgeActor
    return NUIBridgeActor


# ── component_state → category='component_state' ──────────────────────────────

def test_component_state_maps_to_events(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_component_state(bridge, {
        "trader_id": "TRADER-1", "component_id": "OrderEmulator",
        "component_type": "ACTOR", "state": "READY",
        "ts_event": 1700000000000000000, "ts_init": 1699999999000000000,
    })
    sql, params = _last(sink)
    assert "INSERT INTO events" in sql
    assert params["state"] == "READY"  # type ← state
    pl = json.loads(params["payload"])
    assert pl["component_id"] == "OrderEmulator"
    assert pl["ts_event"] == 1700000000000000000  # bigint ns preserved for reader
    assert pl["ts_init"] == 1699999999000000000
    assert "'component_state'" in sql  # category literal


# ── instrument_status → category='instrument_status' ──────────────────────────

def test_instrument_status_maps_to_events(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_instrument_status(bridge, {
        "instrument_id": "BTCUSDT-PERP.BINANCE", "action": "HALT",
        "reason": "venue", "trading_event": "PAUSE",
        "is_trading": False, "is_quoting": True, "ts_event": 1700000000000000000,
    })
    sql, params = _last(sink)
    assert "'instrument_status'" in sql
    assert params["action"] == "HALT"  # type ← action
    assert params["instrument_id"] == "BTCUSDT-PERP.BINANCE"  # top-level column
    pl = json.loads(params["payload"])
    assert pl["is_trading"] is False and pl["is_quoting"] is True  # ::boolean reader
    assert pl["ts_event"] == 1700000000000000000


# ── signal → category='signal' (FULL envelope, gate A2) ───────────────────────

def test_signal_event_full_envelope(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_signal_event(bridge, {
        "strategy_id": "S2", "signal_type": "ENTRY", "signal_name": "zscore",
        "signal_value": "1.8", "instrument_id": "ETHUSDT-PERP.BINANCE",
        "metadata": json.dumps({"k": "v"}), "ts_event": 2_000_000_000_000_000_000,
    })
    sql, params = _last(sink)
    assert "'signal'" in sql
    assert params["strategy_id"] == "S2" and params["instrument_id"] == "ETHUSDT-PERP.BINANCE"
    env = json.loads(params["payload"])
    assert env["type"] == "SIGNAL_EVENT"  # relay discriminator
    assert env["signal_value"] == "1.8"
    assert env["metadata"] == {"k": "v"}  # parsed, NOT double-encoded
    assert env["ts"] == pytest.approx(2_000_000_000.0)  # ns → epoch seconds


# ── reconciliation → category='reconciliation' (FULL envelope, gate A2) ───────

def test_reconciliation_event_full_envelope(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_reconciliation_event(bridge, {
        "strategy_id": "S3", "instrument_id": "BTCUSDT-PERP.BINANCE",
        "event_type": "CORRECTIVE_ORDER", "side": "SELL", "quantity": 0.5,
        "reason": "drift", "before_state": json.dumps({"qty": 1}),
        "after_state": None, "ts_event": 2_000_000_000_000_000_000,
    })
    sql, params = _last(sink)
    assert "'reconciliation'" in sql
    env = json.loads(params["payload"])
    assert env["type"] == "RECONCILIATION_EVENT"
    assert env["event_type"] == "CORRECTIVE_ORDER"
    assert params["event_type"] == "CORRECTIVE_ORDER"  # type column ← event_type
    assert env["before_state"] == {"qty": 1}  # parsed
    assert env["after_state"] is None
    assert env["ts"] == pytest.approx(2_000_000_000.0)


# ── position_check → category='position_check' ────────────────────────────────

def test_position_check_event_maps_to_events(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_position_check_event(bridge, {
        "strategy_id": "S5", "instrument_id": "SOLUSDT-PERP.BINANCE",
        "cached_qty": 1.0, "venue_qty": 2.0, "discrepancy": 1.0,
        "action_taken": "ALERT_ONLY", "ts_event": 1700000000000000000,
    })
    sql, params = _last(sink)
    assert "'position_check'" in sql
    assert params["action_taken"] == "ALERT_ONLY"  # type ← action_taken
    assert params["strategy_id"] == "S5"
    pl = json.loads(params["payload"])
    assert pl["discrepancy"] == 1.0 and pl["cached_qty"] == 1.0


# ── timestamp_audit → category='timestamp_audit' ──────────────────────────────

def test_timestamp_audit_maps_to_events(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_timestamp_audit(bridge, {
        "source": "msgspec", "event_type": "PRECISION_LOSS",
        "original_ts": 1700000000123456789, "parsed_ts": 1700000000123000000,
        "description": "ns truncated",
    })
    sql, params = _last(sink)
    assert "'timestamp_audit'" in sql
    assert params["event_type"] == "PRECISION_LOSS"
    pl = json.loads(params["payload"])
    assert pl["source"] == "msgspec"
    assert pl["original_ts"] == 1700000000123456789


# ── cache_integrity → category='cache_integrity' (details parsed) ─────────────

def test_cache_integrity_details_not_double_encoded(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_cache_integrity(bridge, {
        "strategy_id": "S6", "check_type": "INTEGRITY", "result": "PASS",
        "details": json.dumps({"integrity": True, "residuals": True}),
        "ts_checked": 1700000000000000000,
    })
    sql, params = _last(sink)
    assert "'cache_integrity'" in sql
    assert params["check_type"] == "INTEGRITY" and params["strategy_id"] == "S6"
    pl = json.loads(params["payload"])
    assert pl["details"] == {"integrity": True, "residuals": True}  # nested object
    assert pl["result"] == "PASS"


# ── queue_fill_alert → category='queue_fill_alert' (T-P2-11 events cutover) ───
# The 8th telemetry writer, migrated in the same manner as the Plan-14 S3 seven:
# queue_fill_alerts (dropped by alembic 006) → events(category='queue_fill_alert').
# The parallel _pg_notify('QUEUE_ALERT', …) live-alert path is intentionally
# unchanged — only the durable table INSERT is repointed.

def test_queue_fill_alert_maps_to_events(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    writers._insert_queue_fill_alert(bridge, {
        "queue_name": "EXEC_ENGINE", "current_depth": 9600, "max_depth": 10000,
        "fill_pct": 96.0, "strategy_id": "S8",
    })
    sql, params = _last(sink)
    assert "INSERT INTO events" in sql
    assert "'queue_fill_alert'" in sql              # category literal
    assert "queue_fill_alerts" not in sql           # NOT the dropped table
    assert params["queue_name"] == "EXEC_ENGINE"    # type ← queue_name
    assert params["strategy_id"] == "S8"            # preserved top-level column
    pl = json.loads(params["payload"])
    assert pl["current_depth"] == 9600
    assert pl["max_depth"] == 10000
    assert pl["fill_pct"] == 96.0
    # payload must NOT double-store the promoted top-level columns (R2-3 fence).
    assert "queue_name" not in pl and "strategy_id" not in pl


# ── guard: every writer no-ops when PG is unavailable ────────────────────────

def test_writers_noop_without_pg(writers):
    sink: list = []
    bridge = _fake_bridge(sink)
    bridge._pg_available = False
    writers._insert_component_state(bridge, {"state": "READY"})
    writers._insert_signal_event(bridge, {"signal_type": "ENTRY"})
    writers._insert_cache_integrity(bridge, {"check_type": "X"})
    writers._insert_queue_fill_alert(bridge, {"queue_name": "EXEC_ENGINE"})
    assert sink == []  # nothing executed


# ── classifier rejection writer → category='strategy' (NOTIFY preserved) ──────

def test_error_classifier_publish_pg_maps_to_strategy_events():
    import strategies._binance_error_classifier as clf
    sink: list = []
    clf._get_pg_conn = lambda: _RecordingConn(sink)  # type: ignore[attr-defined]
    clf._publish_pg("S7", "ORDER_REJECTED", {"code": -1003})
    sql, params = _last(sink)
    assert "INSERT INTO events" in sql and "'strategy'" in sql
    # (event_type, strategy_id, payload) — ts column dropped (DEFAULT now())
    assert params[0] == "ORDER_REJECTED"
    assert params[1] == "S7"
    env = json.loads(params[2])
    assert env["event"] == "ORDER_REJECTED"  # relay discriminator preserved
    assert env["data"] == {"code": -1003}
