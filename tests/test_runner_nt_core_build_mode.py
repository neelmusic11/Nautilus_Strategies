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
