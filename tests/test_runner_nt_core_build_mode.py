from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_module", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _base_cfg():
    return {
        "account": "futures",
        "strategy_path": "S6.Strategy:Impl",
        "config_path": "S6.Strategy:Config",
        "strategy": {
            "venue": "BINANCE",
            "symbols": ["BNBUSDT"],
        },
        "nui": {
            "strategy_id": "at_v11_ho_binance_nt",
            "db_path": "",
        },
        "nt": {
            "oms_type": "HEDGING",
            "exec_engine": {},
            "risk_engine": {},
        },
    }


def test_vendor_core_build_disables_reconciliation_defaults(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is False
    assert "position_check_interval_secs" not in values
    assert "reconciliation_lookback_mins" not in values


def test_local_core_build_keeps_reconciliation_defaults(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert values["position_check_interval_secs"] == 30.0
    assert values["reconciliation_lookback_mins"] == 120


def test_release_wheel_build_keeps_reconciliation_defaults(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert values["position_check_interval_secs"] == 30.0
    assert values["reconciliation_lookback_mins"] == 120


def test_runtime_metadata_surfaces_core_build_checkpoint(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()

    metadata = runner.build_nui_runtime_metadata(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert metadata["nt_core_build_mode"] == "vendor"
    assert metadata["operator_reduce_enabled"] is False
    assert metadata["exec_reconciliation"] is False


def test_runtime_metadata_treats_release_wheel_as_trusted(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")
    runner = _load_runner()

    metadata = runner.build_nui_runtime_metadata(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert metadata["nt_core_build_mode"] == "release-wheel"
    assert metadata["operator_reduce_enabled"] is True
    assert metadata["exec_reconciliation"] is True


def test_pg_claim_symbols_include_recent_reconciled_closed(monkeypatch):
    runner = _load_runner()

    class _Cursor:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))

        def fetchall(self):
            return [("AAVE",), ("AXL",)]

    class _Conn:
        def __init__(self):
            self.cursor_obj = _Cursor()
            self.closed = False

        def cursor(self):
            return self.cursor_obj

        def close(self):
            self.closed = True

    conn = _Conn()
    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_args: ("postgresql://example", "env"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _dsn: conn)

    symbols = runner._pg_claim_symbols_for_strategy("ns4dca_ctl_binance_nt")

    assert symbols == ["AAVE", "AXL"]
    sql, params = conn.cursor_obj.calls[0]
    sql_l = sql.lower()
    assert "status = 'reconciled_closed'" in sql_l
    assert "not like" in sql_l
    assert "external" in sql_l
    assert "coalesce(proven.reason, '') = 'fill'" in sql_l
    assert "proven.entry_tag" in sql_l
    assert "proven.opening_order_id" in sql_l
    assert "interval '24 hours'" in sql
    assert params == ("ns4dca_ctl_binance_nt",)
    assert conn.closed is True


def test_build_external_order_claims_merges_pg_reclaim_symbols(monkeypatch):
    runner = _load_runner()
    cfg = {
        "account": "spot",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "ns4dca_ctl_binance_nt",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    claims = runner._build_external_order_claims(cfg)

    assert claims == [
        "AAVEUSDT.BINANCE",
        "STRKUSDT.BINANCE",
    ]
