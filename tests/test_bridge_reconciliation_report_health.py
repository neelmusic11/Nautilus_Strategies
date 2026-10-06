from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "strategies" / "shared" / "nui_bridge_actor.py"


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("nui_bridge_actor_report_health_tests", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeCursor:
    def __init__(self):
        self.params = None

    def execute(self, sql, params):
        self.params = params


class _FakeAction:
    def to_log_row(self, cycle_id):
        return {
            "strategy_id": "s3",
            "cycle_id": cycle_id,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "action_type": "CACHE_MISSING",
            "severity": "WARN",
            "binance_state": {},
            "pg_state": {},
            "nt_state": {"position_id": "P-1"},
            "expected_update": {},
            "resolved": False,
            "reason": "test",
        }


def test_reconciliation_log_rows_include_latest_native_report_health():
    module = _load_bridge_module()
    report_health = {"order": {"status": "FAILED"}, "fill": {"status": "OK"}}
    bridge = SimpleNamespace(_native_report_health=report_health)
    cursor = _FakeCursor()

    module.NUIBridgeActor._insert_reconciliation_log(bridge, cursor, "cycle-1", _FakeAction())

    nt_state = json.loads(cursor.params["nt_state"])
    assert nt_state["position_id"] == "P-1"
    assert nt_state["report_health"] == report_health
