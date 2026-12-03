from __future__ import annotations

import builtins
import importlib.util
import inspect
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "strategies" / "run.py"


@pytest.fixture(autouse=True)
def _immutable_strategy_accounting_settings(monkeypatch):
    from strategies.shared import capital_policy

    monkeypatch.setattr(
        capital_policy,
        "_load_nt_get_settings",
        lambda: lambda: SimpleNamespace(strategy_accounting_mode="off"),
    )


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_module", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _mark_durable_claim_lookup_available(monkeypatch, runner):
    monkeypatch.setattr(
        runner,
        "_pg_strategy_claim_snapshot_for_strategy",
        lambda strategy_id: runner._StrategyClaimSnapshot((), strategy_id, True),
    )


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


def _binance_futures_exec_client_config():
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
    from nautilus_trader.adapters.binance.config import BinanceExecClientConfig

    return BinanceExecClientConfig(
        api_key="test-key",
        api_secret="test-secret",
        account_type=BinanceAccountType.USDT_FUTURES,
    )


def _readiness_decision(runner, **overrides):
    values = {
        "nui_strategy_id": "at_v11_ho_binance_nt",
        "dry_run": False,
        "account": "futures",
        "exec_clients": {"BINANCE": _binance_futures_exec_client_config()},
        "strategy_config": {
            "use_uuid_client_order_ids": False,
            "use_hyphens_in_client_order_ids": True,
        },
        "core_v1_available": True,
    }
    values.update(overrides)
    return runner._resolve_position_readiness_decision(**values)


def test_position_readiness_decision_enables_only_approved_binance_futures_route():
    runner = _load_runner()

    decision = _readiness_decision(runner)

    assert decision.enabled is True
    assert decision.client_id == "BINANCE"
    assert decision.contract_version == 1
    assert decision.disabled_reason is None


def test_position_readiness_decision_tracks_imported_core_v1_capability():
    runner = _load_runner()

    decision = runner._resolve_position_readiness_decision(
        nui_strategy_id="at_v11_ho_binance_nt",
        dry_run=False,
        account="futures",
        exec_clients={"BINANCE": _binance_futures_exec_client_config()},
        strategy_config={},
    )

    assert decision.enabled is runner._position_readiness_v1_available()


@pytest.mark.parametrize(
    "missing_name",
    [
        "PositionReadinessHealth",
        "PositionReadinessOutcome",
        "PositionReportProvenance",
    ],
)
def test_position_readiness_v1_capability_requires_complete_bridge_contract(
    monkeypatch,
    missing_name,
):
    runner = _load_runner()
    real_import = builtins.__import__

    def import_without_one_readiness_symbol(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "nautilus_trader.execution.reports" and missing_name in fromlist:
            raise ImportError(f"missing {missing_name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_one_readiness_symbol)

    assert runner._position_readiness_v1_available() is False


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"nui_strategy_id": ""}, "no_nui_actor"),
        ({"dry_run": True, "exec_clients": {}}, "dry_run"),
        ({"core_v1_available": False}, "core_v1_unavailable"),
        ({"exec_clients": {}}, "ambiguous_execution_clients"),
        (
            {"exec_clients": {"BINANCE_SPOT": object(), "BINANCE_FUTURES": object()}},
            "ambiguous_execution_clients",
        ),
        ({"account": "spot"}, "unsupported_adapter_capability"),
        ({"account": "dual"}, "unsupported_adapter_capability"),
        ({"account": "futures", "exec_clients": {"BYBIT": object()}}, "unsupported_adapter_capability"),
        (
            {"strategy_config": {"use_uuid_client_order_ids": True}},
            "unsupported_order_id_format",
        ),
        (
            {"strategy_config": {"use_hyphens_in_client_order_ids": False}},
            "unsupported_order_id_format",
        ),
    ],
)
def test_position_readiness_decision_disables_unsupported_routes_without_blocking(overrides, reason):
    runner = _load_runner()

    decision = _readiness_decision(runner, **overrides)

    assert decision.enabled is False
    assert decision.client_id is None
    assert decision.contract_version is None
    assert decision.disabled_reason == reason


def test_s1_custom_id_strategy_cannot_be_enabled_by_format_flags_alone():
    runner = _load_runner()

    decision = _readiness_decision(
        runner,
        nui_strategy_id="s1_vd_binance_nt",
        strategy_config={
            "use_uuid_client_order_ids": False,
            "use_hyphens_in_client_order_ids": True,
        },
    )

    assert decision.enabled is False
    assert decision.disabled_reason == "unsupported_strategy_capability"


def test_runner_wires_structured_position_readiness_decision_into_bridge_config():
    runner = _load_runner()
    source = inspect.getsource(runner.build_trading_node)

    assert '"position_readiness_client_id"' in source
    assert "_resolve_position_readiness_decision(" in source
    assert "position_readiness_decision.client_id or \"\"" in source


def test_executor_dsn_file_resolves_only_for_enabled_readiness_and_nui(tmp_path, monkeypatch):
    runner = _load_runner()
    secret = tmp_path / "executor-dsn"
    secret.write_text("must never be read", encoding="utf-8")
    monkeypatch.setenv("IDENTITY_REPAIR_EXECUTOR_DSN_FILE", str(secret))

    assert runner._resolve_identity_repair_executor_dsn_file(
        position_readiness_decision=_readiness_decision(runner),
        nui_strategy_id="at_v11_ho_binance_nt",
    ) == str(secret)


@pytest.mark.parametrize("candidate", ["", "relative/path", "missing", "directory"])
def test_executor_dsn_file_invalid_source_disables_nonblockingly(tmp_path, monkeypatch, candidate):
    runner = _load_runner()
    if candidate == "directory":
        path = tmp_path / candidate
        path.mkdir()
        candidate = str(path)
    elif candidate == "missing":
        candidate = str(tmp_path / candidate)
    monkeypatch.setenv("IDENTITY_REPAIR_EXECUTOR_DSN_FILE", candidate)

    assert runner._resolve_identity_repair_executor_dsn_file(
        position_readiness_decision=_readiness_decision(runner),
        nui_strategy_id="at_v11_ho_binance_nt",
    ) == ""


def test_executor_dsn_file_rejects_symlink(tmp_path, monkeypatch):
    runner = _load_runner()
    target = tmp_path / "target"
    target.write_text("secret", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.setenv("IDENTITY_REPAIR_EXECUTOR_DSN_FILE", str(link))

    assert runner._resolve_identity_repair_executor_dsn_file(
        position_readiness_decision=_readiness_decision(runner),
        nui_strategy_id="at_v11_ho_binance_nt",
    ) == ""


def test_executor_dsn_file_does_not_inspect_source_when_readiness_disabled_or_nui_absent(tmp_path, monkeypatch):
    runner = _load_runner()
    secret = tmp_path / "executor-dsn"
    secret.write_text("secret", encoding="utf-8")
    monkeypatch.setenv("IDENTITY_REPAIR_EXECUTOR_DSN_FILE", str(secret))
    original_is_file = Path.is_file
    inspected = []

    def tracking_is_file(path):
        inspected.append(str(path))
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", tracking_is_file)
    disabled = _readiness_decision(runner, core_v1_available=False)
    assert runner._resolve_identity_repair_executor_dsn_file(
        position_readiness_decision=disabled,
        nui_strategy_id="at_v11_ho_binance_nt",
    ) == ""
    assert runner._resolve_identity_repair_executor_dsn_file(
        position_readiness_decision=_readiness_decision(runner),
        nui_strategy_id="",
    ) == ""
    assert inspected == []


def test_runner_wires_only_dsn_file_path_into_bridge_config():
    runner = _load_runner()
    source = inspect.getsource(runner.build_trading_node)
    assert "identity_repair_executor_dsn_file" in source
    assert "IDENTITY_REPAIR_EXECUTOR_DSN_FILE" not in source
    assert "read_text" not in source


def test_runner_wires_same_effective_order_tag_into_bridge_config():
    runner = _load_runner()
    source = inspect.getsource(runner.build_trading_node)

    assert '"order_id_tag": strategy_config_dict["order_id_tag"]' in source


def test_runner_wires_same_declared_oms_mode_into_bridge_config():
    runner = _load_runner()
    source = inspect.getsource(runner.build_trading_node)

    assert '"oms_type": nt_contract["strategy_oms_type"] or ""' in source


def test_post_build_identity_validation_uses_actual_core_registries():
    runner = _load_runner()
    validate = getattr(runner, "_validate_built_node_identity", None)
    assert validate is not None

    node = type("Node", (), {})()
    node.kernel = type("Kernel", (), {})()
    node.kernel.trader = type(
        "Trader",
        (),
        {"strategy_ids": lambda self: ["Strategy-QA7"]},
    )()
    node.kernel.exec_engine = type(
        "ExecEngine",
        (),
        {"registered_clients": ["BINANCE"]},
    )()

    validate(
        node,
        expected_nt_strategy_id="Strategy-QA7",
        position_readiness_decision=_readiness_decision(runner),
    )


def test_post_build_identity_validation_does_not_block_disabled_multi_client_node():
    runner = _load_runner()
    node = type("Node", (), {})()
    node.kernel = type("Kernel", (), {})()
    node.kernel.trader = type(
        "Trader",
        (),
        {"strategy_ids": lambda self: ["Strategy-QA7"]},
    )()
    node.kernel.exec_engine = type(
        "ExecEngine",
        (),
        {"registered_clients": ["BINANCE_SPOT", "BINANCE_FUTURES"]},
    )()
    decision = _readiness_decision(
        runner,
        account="dual",
        exec_clients={"BINANCE_SPOT": object(), "BINANCE_FUTURES": object()},
    )

    runner._validate_built_node_identity(
        node,
        expected_nt_strategy_id="Strategy-QA7",
        position_readiness_decision=decision,
    )


@pytest.mark.parametrize(
    ("strategy_ids", "client_ids", "match"),
    [
        ([], ["BINANCE"], "exactly one runtime strategy"),
        (["Strategy-QA7", "Other-S1"], ["BINANCE"], "exactly one runtime strategy"),
        (["Other-S1"], ["BINANCE"], "runtime StrategyId mismatch"),
        (["Strategy-QA7"], [], "exactly one execution client"),
        (["Strategy-QA7"], ["BINANCE", "OTHER"], "exactly one execution client"),
        (["Strategy-QA7"], ["OTHER"], "execution ClientId mismatch"),
    ],
)
def test_post_build_identity_validation_fails_closed(strategy_ids, client_ids, match):
    runner = _load_runner()
    validate = getattr(runner, "_validate_built_node_identity", None)
    assert validate is not None

    node = type("Node", (), {})()
    node.kernel = type("Kernel", (), {})()
    node.kernel.trader = type(
        "Trader",
        (),
        {"strategy_ids": lambda self: strategy_ids},
    )()
    node.kernel.exec_engine = type(
        "ExecEngine",
        (),
        {"registered_clients": client_ids},
    )()

    with pytest.raises(RuntimeError, match=match):
        validate(
            node,
            expected_nt_strategy_id="Strategy-QA7",
            position_readiness_decision=_readiness_decision(runner),
        )


def _cfg_with_risk_engine(risk_engine: dict):
    cfg = _base_cfg()
    cfg["nt"]["risk_engine"] = dict(risk_engine)
    return cfg


def _full_risk_engine_contract():
    return {
        "bypass": False,
        "max_order_submit_rate": "30/00:00:01",
        "max_order_modify_rate": "30/00:00:01",
        "max_notional_per_order": {"BNBUSDT-PERP.BINANCE": 600},
        "max_order_submit_safety_rate": "50/00:00:01",
        "throttle_exempt_reduce_only": False,
        "safety_backlog_warning_threshold": 50,
        "safety_backlog_critical_threshold": 100,
        "safety_backlog_max_threshold": 250,
        "safety_backlog_block_non_safety_at_max": True,
    }


@pytest.mark.parametrize(
    "missing_key",
    [
        "max_order_submit_safety_rate",
        "throttle_exempt_reduce_only",
        "safety_backlog_warning_threshold",
        "safety_backlog_critical_threshold",
        "safety_backlog_max_threshold",
        "safety_backlog_block_non_safety_at_max",
    ],
)
def test_live_mode_requires_explicit_safety_lane_and_backlog_risk_keys(missing_key):
    runner = _load_runner()
    risk_engine = _full_risk_engine_contract()
    risk_engine.pop(missing_key)

    with pytest.raises(ValueError, match=missing_key):
        runner.build_nt_platform_contract(
            _cfg_with_risk_engine(risk_engine),
            dry_run=False,
            demo=False,
            testnet=False,
        )


@pytest.mark.parametrize("mode_kwargs", [{"demo": True, "testnet": False}, {"demo": False, "testnet": True}])
def test_demo_or_testnet_mode_allows_intentional_safety_lane_defaults(mode_kwargs):
    runner = _load_runner()
    risk_engine = _full_risk_engine_contract()
    risk_engine.pop("max_order_submit_safety_rate")
    risk_engine.pop("throttle_exempt_reduce_only")
    risk_engine.pop("safety_backlog_warning_threshold")
    risk_engine.pop("safety_backlog_critical_threshold")
    risk_engine.pop("safety_backlog_max_threshold")
    risk_engine.pop("safety_backlog_block_non_safety_at_max")

    contract = runner.build_nt_platform_contract(
        _cfg_with_risk_engine(risk_engine),
        dry_run=False,
        **mode_kwargs,
    )

    assert "max_order_submit_safety_rate" not in contract["risk_engine"]
    assert "throttle_exempt_reduce_only" not in contract["risk_engine"]
    assert "safety_backlog_warning_threshold" not in contract["risk_engine"]
    assert "safety_backlog_critical_threshold" not in contract["risk_engine"]
    assert "safety_backlog_max_threshold" not in contract["risk_engine"]
    assert "safety_backlog_block_non_safety_at_max" not in contract["risk_engine"]


def test_vendor_core_build_disables_reconciliation_defaults(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is False
    assert "position_check_interval_secs" not in values
    assert "reconciliation_lookback_mins" not in values


def test_local_core_build_keeps_reconciliation_defaults(monkeypatch):
    """Local build with empty universe and no PG claims: reconciliation
    is on, lookback is unset for maximum venue history, but the continuous
    position-check is disabled by the universal fallback (no managed
    instruments to scope to)."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert "reconciliation_lookback_mins" not in values
    # Universal fallback: empty include-list → continuous loop off.
    assert values["position_check_interval_secs"] is None


def test_release_wheel_build_keeps_reconciliation_defaults(monkeypatch):
    """Release-wheel build follows the same universal fallback as local."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert "reconciliation_lookback_mins" not in values
    assert values["position_check_interval_secs"] is None


def test_finite_reconciliation_lookback_requires_explicit_env_override(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    monkeypatch.setenv("NTV3_RECONCILIATION_LOOKBACK_MINS", "120")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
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


def test_strategy_config_dict_derives_readable_order_id_tag_for_s8(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["nui"]["strategy_id"] = "s8_elliotv5ho_5m_binance_nt"

    values = runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)

    assert values["order_id_tag"] == "S8"
    assert "strategy_id" not in values


def test_strategy_config_dict_preserves_valid_explicit_order_id_tag(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["strategy"]["order_id_tag"] = "QA7"

    values = runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)

    assert values["order_id_tag"] == "QA7"


def test_strategy_config_dict_preserves_custom_client_order_id_format(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["strategy"]["use_uuid_client_order_ids"] = True
    cfg["strategy"]["use_hyphens_in_client_order_ids"] = False

    values = runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)

    assert values["use_uuid_client_order_ids"] is True
    assert values["use_hyphens_in_client_order_ids"] is False


def test_strategy_config_dict_rejects_binance_unsafe_order_id_tag(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["strategy"]["order_id_tag"] = "s8-prod-too-long"

    with pytest.raises(ValueError, match="Invalid NT order_id_tag"):
        runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)


def test_native_stop_does_not_enable_manage_stop_by_default(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    monkeypatch.delenv("NTV3_ENABLE_NATIVE_STOP_ON_SHUTDOWN", raising=False)
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["nt"]["capabilities"] = ["native_stop"]

    values = runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)

    assert "manage_stop" not in values


def test_native_stop_manage_stop_requires_operator_opt_in(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    monkeypatch.setenv("NTV3_ENABLE_NATIVE_STOP_ON_SHUTDOWN", "1")
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["nt"]["capabilities"] = ["native_stop"]

    values = runner._build_strategy_config_dict(cfg, dry_run=False, demo=True, testnet=False)

    assert values["manage_stop"] is True


def test_logging_config_values_support_full_nt_logging_contract(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    values = runner._build_logging_config_values({
        "logging": {
            "log_level": "info",
            "log_level_file": "debug",
            "log_file_format": "json",
            "log_directory": "/app/logs/nautilus",
            "log_file_name": "s8-core",
            "log_file_max_size": 104857600,
            "log_file_max_backup_count": 10,
            "clear_log_file": False,
            "log_colors": False,
            "log_components_only": False,
            "print_config": True,
            "use_tracing": True,
            "use_pyo3": True,
            "log_component_levels": {
                "RiskEngine": "debug",
                "DataEngine": "warn",
            },
        },
    })

    assert values == {
        "log_level": "INFO",
        "log_level_file": "DEBUG",
        "log_file_format": "json",
        "log_directory": "/app/logs/nautilus",
        "log_file_name": "s8-core",
        "log_file_max_size": 104857600,
        "log_file_max_backup_count": 10,
        "clear_log_file": False,
        "log_colors": False,
        "log_components_only": False,
        "print_config": True,
        "use_tracing": True,
        "use_pyo3": True,
        "log_component_levels": {
            "RiskEngine": "DEBUG",
            "DataEngine": "WARNING",
        },
    }


def test_logging_config_values_preserve_legacy_nt_log_keys(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    values = runner._build_logging_config_values({
        "log_level": "warning",
        "log_component_levels": {
            "RiskEngine": "info",
        },
    })

    assert values == {
        "log_level": "WARNING",
        "log_component_levels": {
            "RiskEngine": "INFO",
        },
    }


def test_logging_config_values_reject_bypass_logging_in_runner(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    with pytest.raises(ValueError, match="bypass_logging"):
        runner._build_logging_config_values({
            "logging": {
                "bypass_logging": True,
            },
        })


def test_logging_config_values_reject_components_only_without_filters(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    with pytest.raises(ValueError, match="log_components_only"):
        runner._build_logging_config_values({
            "logging": {
                "log_components_only": True,
            },
        })


def test_logging_config_values_reject_unknown_logging_keys(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    with pytest.raises(ValueError, match="unsupported keys"):
        runner._build_logging_config_values({
            "logging": {
                "log_level": "INFO",
                "made_up": True,
            },
        })


class _MockCursor:
    """Cursor that records execute() calls and returns a configured fetchall."""

    def __init__(self, rows=None):
        self.calls = []
        self.executemany_calls = []
        self._rows = list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def executemany(self, sql, params):
        self.executemany_calls.append((sql, list(params)))

    def fetchall(self):
        return self._rows


class _MockConn:
    def __init__(self, cursor):
        self.cursor_obj = cursor
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _wire_pg(monkeypatch, runner, rows):
    cursor = _MockCursor(rows)
    conn = _MockConn(cursor)
    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_args: ("postgresql://example", "env"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _dsn: conn)
    return cursor, conn


def test_runtime_metadata_publish_prefers_pg_over_legacy_sqlite(monkeypatch):
    """Finding 6 regression lock: live PG-backed deployments must publish
    runtime config metadata into the PG metadata table and must not try to
    open the legacy container-local SQLite NUI path.
    """
    runner = _load_runner()
    cursor, conn = _wire_pg(monkeypatch, runner, [])

    def fail_sqlite(*_args, **_kwargs):
        raise AssertionError("legacy SQLite metadata writer should not be used when PG DSN exists")

    monkeypatch.setattr(runner, "write_nui_runtime_metadata", fail_sqlite)

    published = runner.publish_nui_runtime_metadata(
        _base_cfg(),
        dry_run=False,
        demo=True,
        testnet=False,
    )

    assert published is True
    assert len(cursor.executemany_calls) == 1
    sql, rows = cursor.executemany_calls[0]
    assert "insert into metadata" in sql.lower()
    assert "on conflict(strategy_id, key)" in sql.lower()
    assert ("at_v11_ho_binance_nt", "config_account", "futures") in {
        row[:3] for row in rows
    }
    assert conn.commits == 1
    assert conn.rollbacks == 0
    assert conn.closed is True


def test_runtime_metadata_publish_uses_sqlite_only_without_pg_dsn(monkeypatch):
    runner = _load_runner()
    cfg = _base_cfg()
    cfg["nui"]["db_path"] = "/tmp/legacy-nui.sqlite"
    calls = []

    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_args: ("", "missing"))
    monkeypatch.setattr(
        runner,
        "write_nui_runtime_metadata",
        lambda db_path, strategy_id, metadata: calls.append((db_path, strategy_id, metadata)),
    )

    published = runner.publish_nui_runtime_metadata(
        cfg,
        dry_run=False,
        demo=True,
        testnet=False,
    )

    assert published is True
    assert calls
    assert calls[0][0] == "/tmp/legacy-nui.sqlite"
    assert calls[0][1] == "at_v11_ho_binance_nt"


def test_pg_claim_symbols_query_structure(monkeypatch):
    """SQL still pulls from live_trades, filters EXTERNAL suffixes, and
    keeps the 24h reconciled_closed lookback with audit-trail proof.
    """
    runner = _load_runner()
    cursor, conn = _wire_pg(monkeypatch, runner, [("AAVE",), ("AXL",)])

    symbols = runner._pg_claim_symbols_for_strategy("ns4dca_ctl_binance_nt")

    assert symbols == ["AAVE", "AXL"]
    sql, params = cursor.calls[0]
    sql_l = sql.lower()

    # Required filters: managed (non-EXTERNAL) + non-empty nt_position_id
    assert "from live_trades" in sql_l
    assert "strategy_id = %s" in sql_l
    assert "not like '%%-external'" in sql_l
    assert "coalesce(nt_position_id, '') <> ''" in sql_l
    assert "not exists" in sql_l
    assert "newer_owner.strategy_id <> live_trades.strategy_id" in sql_l
    assert "newer_owner.status = 'open'" in sql_l

    # Open-row branch: format-only proof (no audit-trail EXISTS for status='open')
    assert "(status = 'open' and qty is not null and qty > 0)" in sql_l

    # Reconciled-closed branch: 24h lookback + EXISTS audit-trail proof
    assert "status = 'reconciled_closed'" in sql_l
    assert "interval '24 hours'" in sql
    assert "coalesce(proven.reason, '') = 'fill'" in sql_l
    assert "proven.entry_tag" in sql_l
    assert "proven.opening_order_id" in sql_l

    assert params == ("ns4dca_ctl_binance_nt",)
    assert conn.closed is True


def test_pg_claim_symbols_open_managed_row_does_not_require_audit_trail(monkeypatch):
    """Regression: a currently-open row with managed-format nt_position_id
    must be claimed even when no audit-trail proof exists in history.

    Bug surfaced 2026-05-04 — BABY/LA positions had managed-format
    nt_position_id (`…-Newstrategy4dcaCTL_NTStrategy-000`) but the
    bridge actor's _project_cache_to_pg had overwritten the original
    entry-fill row's reason/entry_tag/opening_order_id to empty via
    repeated `WS-2 Stage 3b cache projection` UPSERTs. The pre-fix
    EXISTS subquery rejected them, NT-core re-tagged the venue
    PositionStatusReports as EXTERNAL, and the strategy went orphaned.
    """
    runner = _load_runner()

    # Two open rows simulating BABY (managed format, no audit history)
    # AAVE in this fixture has the same lack of audit fields too.
    cursor, _conn = _wire_pg(
        monkeypatch, runner, [("AAVE",), ("BABY",), ("LA",)]
    )

    symbols = runner._pg_claim_symbols_for_strategy("ns4dca_ctl_binance_nt")

    # All three are returned — the SQL no longer requires audit-trail
    # proof for currently-open managed positions.
    assert set(symbols) == {"AAVE", "BABY", "LA"}

    sql_l = cursor.calls[0][0].lower()

    # Critical: the open-row branch does NOT have an EXISTS proof
    # subquery wrapped around it. Find the open clause and assert no
    # EXISTS appears before the OR for the closed branch.
    open_clause_start = sql_l.find("(status = 'open'")
    closed_clause_start = sql_l.find("status = 'reconciled_closed'")
    assert open_clause_start != -1
    assert closed_clause_start != -1
    assert open_clause_start < closed_clause_start
    open_window = sql_l[open_clause_start:closed_clause_start]
    assert "exists" not in open_window, (
        "open-row branch should not require an EXISTS audit-trail check; "
        "found EXISTS inside the open clause: " + open_window
    )


def test_build_external_order_claims_merges_pg_reclaim_symbols(monkeypatch):
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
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


def test_build_external_order_claims_merges_explicit_pg_claims(monkeypatch):
    runner = _load_runner()
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: [])
    monkeypatch.setattr(
        runner,
        "_pg_explicit_claim_instrument_ids_for_strategy",
        lambda _sid, **_: ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"],
    )

    claims = runner._build_external_order_claims(cfg)

    assert claims == ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"]


def test_build_external_order_claims_does_not_claim_yaml_universe_without_ownership(monkeypatch):
    """2x2 audit: static universe membership is not ownership.

    AT may trade AAVE/NEAR, but those symbols being in its universe must
    not let AT claim S3's tagged live orders on the shared account.
    """
    runner = _load_runner()
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": ["AAVE", "NEAR"],
        },
        "nui": {
            "strategy_id": "at_v11_ho_binance_nt",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: [])
    monkeypatch.setattr(
        runner, "_pg_explicit_claim_instrument_ids_for_strategy", lambda _sid, **_: []
    )

    claims = runner._build_external_order_claims(cfg)

    assert claims == []


def test_explicit_pg_claim_conflict_is_diagnostic_without_dropping_wildcard(monkeypatch):
    runner = _load_runner()

    class _ConflictCursor:
        def __init__(self):
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            self.calls += 1

        def fetchall(self):
            return [
                (
                    "BTCUSDT-PERP.BINANCE",
                    "BOTH",
                    None,
                    "ACTIVE",
                    "s8_elliotv5ho_5m_binance_nt",
                ),
                (
                    "BTCUSDT-PERP.BINANCE",
                    "LONG",
                    "BTCUSDT-PERP.BINANCE-LONG",
                    "ACTIVE",
                    "other_strategy",
                ),
            ]

    class _ConflictConn:
        closed = False

        def cursor(self):
            return _ConflictCursor()

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        runner,
        "_read_dsn_from_file_env",
        lambda *_args, **_kwargs: ("postgresql://example", "test"),
    )
    monkeypatch.setattr(runner, "_pg_connect", lambda _dsn: _ConflictConn())

    snapshot = runner._pg_strategy_claim_snapshot_for_strategy(
        "s8_elliotv5ho_5m_binance_nt"
    )
    assert runner._pg_explicit_claim_instrument_ids_for_strategy(
        "s8_elliotv5ho_5m_binance_nt", snapshot=snapshot
    ) == ["BTCUSDT-PERP.BINANCE"]
    assert runner._pg_exact_claim_diagnostics_for_strategy(
        "s8_elliotv5ho_5m_binance_nt", snapshot=snapshot
    )["display_blocked"] is True


# ── NT-V3 #44 regression coverage ────────────────────────────────────────────
#
# Bug: PG live_trades carries mixed-shape symbols. Historical rows written
# before NS PR #17 (2026-06-02) used venue-form ("LABUSDT-PERP"); newer rows
# use bare logical form ("LAB"). The `reconciled_closed` LAB + US rows for
# S4 ralli-v1 were in venue-form, and the prior fallback
# `to_futures_ticker(sym)` did not strip the suffix before re-applying. The
# f-string `f"{base}{suffix}.{venue}"` then produced
# `LABUSDT-PERPUSDT-PERP.BINANCE` malformed IDs that fail Binance instrument
# lookup. The fix normalizes via `_to_venue_base` (strips suffix +
# re-applies futures prefix mapping) before the suffix append.
#
# These tests lock the bug-class against regression and document the
# expected behaviour under the two production input shapes.


def test_build_external_order_claims_handles_pg_returning_already_suffixed_symbols(monkeypatch):
    """NT-V3 #44 regression lock. When `_pg_claim_symbols_for_strategy`
    returns already-suffixed venue-form symbols (legacy rows pre-PR
    #17), `_build_external_order_claims` MUST NOT append the suffix
    again. Doubled suffix is the bug signature; any output containing
    `USDT-PERPUSDT-PERP` is a regression."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "s4_ralli_v1_binance_nt",
        },
    }
    # Mirrors the actual 2026-06-03 S4 incident: a mix of bare-logical
    # (APR/PORTAL/TA/UB/ENA) and already-suffixed venue-form (LAB/US)
    # symbols returned by the PG query.
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: [
            "APR", "ENA", "PORTAL", "TA", "UB",          # bare logical
            "LABUSDT-PERP", "USUSDT-PERP",                # legacy venue-form
        ],
    )

    claims = runner._build_external_order_claims(cfg)

    # Every claim must be in canonical single-suffix form.
    expected = sorted([
        "APRUSDT-PERP.BINANCE",
        "ENAUSDT-PERP.BINANCE",
        "LABUSDT-PERP.BINANCE",
        "PORTALUSDT-PERP.BINANCE",
        "TAUSDT-PERP.BINANCE",
        "UBUSDT-PERP.BINANCE",
        "USUSDT-PERP.BINANCE",
    ])
    assert claims == expected, (
        f"PG-returned mixed-shape symbols must produce single-suffix "
        f"claims; got {claims!r}, expected {expected!r}"
    )
    # Belt + suspenders: the bug signature must NOT appear anywhere in
    # the output regardless of input symbol shape.
    for claim in claims:
        assert "USDT-PERPUSDT-PERP" not in claim, (
            f"NT-V3 #44 bug signature reintroduced in {claim!r} — "
            f"double-suffix output means the normalization helper was "
            f"removed or bypassed."
        )


def test_build_reconciliation_ids_handles_yaml_universe_with_already_suffixed_symbols():
    """Reconciliation scoping may use YAML universe, but ownership claims may not."""
    pytest.importorskip("nautilus_trader.model.identifiers")
    runner = _load_runner()
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": ["LAB", "LABUSDT-PERP", "BTC"],
        },
        "nui": {
            "strategy_id": "",  # no PG source
        },
    }

    ids = runner._build_reconciliation_instrument_ids(cfg)
    claims = runner._build_external_order_claims(cfg)

    # Both "LAB" and "LABUSDT-PERP" must collapse to a single canonical
    # claim; BTC stays as-is. Dedupe via the set in the implementation
    # makes this a single-element output for LAB.
    assert [str(iid) for iid in ids] == sorted([
        "BTCUSDT-PERP.BINANCE",
        "LABUSDT-PERP.BINANCE",
    ])
    assert claims == []


def test_build_external_order_claims_preserves_1000_prefix_for_pepe(monkeypatch):
    """`PEPE` (logical) must map to `1000PEPE` (futures base) via
    `to_futures_ticker` regardless of input shape. Bare `PEPE` →
    `1000PEPEUSDT-PERP.BINANCE`; already-suffixed `1000PEPEUSDT-PERP`
    → SAME `1000PEPEUSDT-PERP.BINANCE` (NOT
    `1000PEPEUSDT-PERPUSDT-PERP.BINANCE`)."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "test_strategy",
        },
    }
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: ["PEPE", "1000PEPEUSDT-PERP"],   # both shapes
    )

    claims = runner._build_external_order_claims(cfg)

    # Both shapes collapse to the canonical 1000-prefixed venue form.
    assert claims == ["1000PEPEUSDT-PERP.BINANCE"], (
        f"PEPE+1000PEPEUSDT-PERP must collapse to a single "
        f"1000PEPEUSDT-PERP.BINANCE; got {claims!r}"
    )


def test_build_external_order_claims_symbol_map_override_still_works(monkeypatch):
    """Regression lock — an operator-explicit `symbol_map` override
    must continue to take precedence over the fallback normalization
    pipeline. If a strategy declares `symbol_map: {LAB: LABSPECIAL}`,
    the output base must be `LABSPECIAL`, not the normalized form."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {"LAB": "LABSPECIAL"},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "stress_test_strategy",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["LAB"])

    claims = runner._build_external_order_claims(cfg)

    assert claims == ["LABSPECIALUSDT-PERP.BINANCE"], (
        f"symbol_map override must take precedence over the "
        f"normalization fallback; got {claims!r}"
    )


def test_to_venue_base_unit_invariants():
    """Unit lock for the `_to_venue_base` helper. Idempotent on already-
    bare logical symbols; suffix-stripping on venue-form; 1000-prefix
    re-application after normalization. Extended in R1 audit F-6/F-7
    follow-up to cover the USD-strip and 1M*/1000000* round-trip
    cases."""
    runner = _load_runner()

    # Bare logical: passthrough.
    assert runner._to_venue_base("LAB") == "LAB"
    assert runner._to_venue_base("BTC") == "BTC"
    # Venue-form: strip suffix.
    assert runner._to_venue_base("LABUSDT-PERP") == "LAB"
    assert runner._to_venue_base("USUSDT-PERP") == "US"
    # 1000-prefix logical: forward map.
    assert runner._to_venue_base("PEPE") == "1000PEPE"
    # 1000-prefix venue-form: strip-then-map.
    assert runner._to_venue_base("1000PEPEUSDT-PERP") == "1000PEPE"
    # Already-base venue-form: strip-then-map (reverse-map normalization
    # in `normalize_logical_symbol` collapses 1000PEPE → PEPE, then
    # `to_futures_ticker(PEPE) → 1000PEPE`).
    assert runner._to_venue_base("1000PEPE") == "1000PEPE"
    # Idempotent: re-applying the helper to its own output is a no-op.
    assert runner._to_venue_base(runner._to_venue_base("LABUSDT-PERP")) == "LAB"

    # R2 audit R2-1 + R2-7 — the F-6 ``USD`` strip was withdrawn
    # (Binance USDM Futures does not carry ``USD``-margined tickers in
    # production; the strip would silently collide stablecoin literals
    # like ``TUSD → T``). The helper now PRESERVES any non-canonical
    # input as-is; ``_resolve_base`` upstream filters the well-known
    # non-instrument literals (``""`` / ``"USD"``) into a skip with a
    # WARN log.
    assert runner._to_venue_base("BTCUSD") == "BTCUSD"   # preserved, not stripped
    assert runner._to_venue_base("TUSD") == "TUSD"       # stablecoin preserved
    assert runner._to_venue_base("BUSD") == "BUSD"
    # ``"USD"`` itself is a 3-char base preserved by `normalize_logical_symbol`.
    # `_resolve_base` filters it out at the caller — `_to_venue_base`
    # passes it through unchanged.
    assert runner._to_venue_base("USD") == "USD"
    assert runner._to_venue_base("") == ""               # empty → skip-signal
    # The well-known stablecoin-suffix literals normalize to empty so
    # `_resolve_base` upstream skips them before they become phantom
    # claims (NT-V3 #44 F-1 follow-up).
    assert runner._to_venue_base("USDT") == ""
    assert runner._to_venue_base("USDT-PERP") == ""

    # R1 audit F-7 — 1M*/1000000* round-trip. Without the
    # `_FUTURES_SYMBOL_MAP` entries the new normalize-then-re-prefix
    # pipeline would produce non-existent Binance tickers
    # (BABYDOGEUSDT-PERP instead of 1MBABYDOGEUSDT-PERP).
    assert runner._to_venue_base("BABYDOGE") == "1MBABYDOGE"
    assert runner._to_venue_base("1MBABYDOGE") == "1MBABYDOGE"
    assert runner._to_venue_base("1MBABYDOGEUSDT-PERP") == "1MBABYDOGE"
    assert runner._to_venue_base("MOG") == "1000000MOG"
    assert runner._to_venue_base("1000000MOG") == "1000000MOG"
    assert runner._to_venue_base("1000000MOGUSDT-PERP") == "1000000MOG"


# R1 audit F-1 — empty-input guard
def test_build_external_order_claims_skips_empty_normalize_with_warn(
    monkeypatch, caplog,
):
    """An input that normalizes to empty (stray ``""``, ``"USDT"``, or
    a ``"USDT-PERP"`` literal) MUST be SKIPPED with a WARN log instead
    of producing a phantom ``"USDT-PERP.BINANCE"`` claim that
    `InstrumentId.from_str` cannot parse.

    Without this guard the downstream
    `_build_reconciliation_instrument_ids` would feed an unparseable
    string into NT-core's `InstrumentId.from_str(...)` and either
    raise or silently seed reconciliation with a non-existent ticker.
    The guard skips with operator-readable WARN guidance so the
    triage path is clear."""
    import logging as _logging
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            # R2 audit R2-5 — include ``LABUSDT-PERP`` (venue-form) so the
            # test is mutation-sensitive for the suffix-strip branch in
            # ``_to_venue_base``. Without this, a reverted helper that
            # passes-through would still satisfy the empty-skip
            # invariant for the empty literals and silently pass the
            # test (the venue-form ``LABUSDT-PERP`` is the regression
            # shape the bug-class lock cares about).
            "universe": [
                "LAB", "LABUSDT-PERP",
                "", "  ", "USDT", "USDT-PERP", "USD",
            ],
        },
        "nui": {
            "strategy_id": "stress_test_strategy",
        },
    }
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: ["BTC", "LAB", "LABUSDT-PERP", "", "USDT-PERP", "USD"],
    )

    # The runner module's logger uses the module name. caplog captures
    # at the root by default; pin to the runner module logger.
    runner_logger_name = runner.log.name
    caplog.set_level(_logging.WARNING, logger=runner_logger_name)

    claims = runner._build_external_order_claims(cfg)

    # No phantom claim with no base (R2-2 — also no USD phantom).
    for claim in claims:
        assert not claim.startswith("USDT-PERP."), (
            f"phantom claim with empty base detected: {claim!r}; the "
            f"F-1 skip guard must drop entries that normalize to empty"
        )
        assert not claim.startswith("USDUSDT-PERP."), (
            f"USD literal phantom claim detected: {claim!r}; the R2-2 "
            f"skip guard must reject `USD` as a non-instrument literal"
        )
        assert ".BINANCE" in claim
    # Only the well-formed ownership claims remain. YAML universe symbols
    # no longer enter external_order_claims; PG live_trades still does.
    lab_claims = [c for c in claims if "LAB" in c]
    assert lab_claims == ["LABUSDT-PERP.BINANCE"], (
        f"PG LAB+LABUSDT-PERP must collapse to exactly one canonical "
        f"claim; got {lab_claims!r}"
    )
    assert "BTCUSDT-PERP.BINANCE" in claims
    # WARN messages were emitted for the empty-normalize cases from the
    # ownership source. YAML universe is not ownership and must not emit
    # external-claim warnings here.
    warn_messages = [
        r.getMessage() for r in caplog.records
        if r.name == runner_logger_name and r.levelno >= _logging.WARNING
    ]
    assert any("PG live_trades" in m for m in warn_messages), (
        f"PG live_trades WARN must fire on empty-normalize; got "
        f"{warn_messages!r}"
    )


# R1 audit F-2 — spot-path regression coverage
def test_build_external_order_claims_spot_path_handles_already_suffixed_symbols(
    monkeypatch,
):
    """The spot path uses suffix=``USDT``; the same double-suffix bug
    class applies if PG returns ``AAVEUSDT`` (the spot venue form).
    The new ``_to_venue_base`` pipeline handles this by stripping the
    ``USDT`` suffix in ``normalize_logical_symbol``. This test locks
    the spot variant — without it, only the futures path is exercised
    by the new tests."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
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
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: ["AAVE", "AAVEUSDT", "STRKUSDT"],
    )

    claims = runner._build_external_order_claims(cfg)

    # Mixed-shape PG returns must collapse to single-suffix canonical
    # form; no USDTUSDT doubling on spot.
    assert claims == [
        "AAVEUSDT.BINANCE",
        "STRKUSDT.BINANCE",
    ], (
        f"spot path mixed-shape PG returns must produce single-suffix "
        f"claims; got {claims!r}"
    )
    for claim in claims:
        assert "USDTUSDT" not in claim, (
            f"spot-path double-suffix detected in {claim!r} — the F-2 "
            f"fix is broken or the underlying normalization regressed"
        )


# R2 audit R2-3 — raw-key override still fires (two-step lookup preserves
# the pre-R1 semantics where ``symbol_map: {PEPE: PEPESPECIAL}`` overrides
# even though ``_to_venue_base("PEPE") = "1000PEPE"`` is the canonical form).
def test_build_external_order_claims_symbol_map_raw_key_override_still_fires(
    monkeypatch,
):
    """R2 audit R2-3 lock — every fleet config today declares
    ``symbol_map`` keys in the bare-logical form (PEPE/BONK/SHIB).
    After R1 F-3 canonicalized the lookup key, those overrides became
    coincidentally inert (the fallback ``_to_venue_base("PEPE") =
    "1000PEPE"`` happens to equal the operator's YAML value). If the
    operator ever wrote ``symbol_map: {PEPE: PEPESPECIAL}`` expecting
    an actual override, R1 F-3 would silently emit ``1000PEPE`` instead.

    R2-3 two-step lookup: try the raw ``sym`` key first, then the
    canonical form. This test locks the raw-key path: with the
    operator override ``{PEPE: PEPESPECIAL}`` and a bare YAML input
    ``"PEPE"``, the claim MUST be ``"PEPESPECIALUSDT-PERP.BINANCE"``,
    not ``"1000PEPEUSDT-PERP.BINANCE"``."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {"PEPE": "PEPESPECIAL"},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "stress_test_strategy",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["PEPE"])

    claims = runner._build_external_order_claims(cfg)

    assert claims == ["PEPESPECIALUSDT-PERP.BINANCE"], (
        f"raw-key symbol_map override must fire on bare-logical input "
        f"even after canonicalization; got {claims!r}. R2-3 two-step "
        f"lookup must preserve the pre-F-3 override semantics."
    )


# R1 audit F-3 — symbol_map override applies uniformly to venue-form inputs
def test_build_external_order_claims_symbol_map_override_applies_to_venue_form_input(
    monkeypatch,
):
    """Before R1 F-3, an operator-declared override ``{LAB: LABSPECIAL}``
    was silently bypassed when PG returned the venue-form ``LABUSDT-PERP``
    (lookup miss on the venue-form key). After the F-3 fix, the lookup
    key is the canonical bare-logical form, so the override applies to
    BOTH YAML universe inputs (``"LAB"``) AND venue-form PG inputs
    (``"LABUSDT-PERP"``).

    Note: this changes a documented but pre-existing edge in the
    lookup semantics. ALL current ``symbol_map`` blocks across the
    fleet use bare-logical keys (PEPE/BONK/SHIB), so the change is
    behaviour-preserving for every real operator config."""
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {"LAB": "LABSPECIAL"},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "stress_test_strategy",
        },
    }
    # PG returns the venue-form symbol — the override key is
    # bare-logical "LAB" so the lookup must hit after canonicalization.
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: ["LABUSDT-PERP"],
    )

    claims = runner._build_external_order_claims(cfg)

    assert claims == ["LABSPECIALUSDT-PERP.BINANCE"], (
        f"symbol_map override must apply uniformly to venue-form PG "
        f"inputs after R1 F-3; got {claims!r}"
    )


def test_build_external_order_claims_no_double_suffix_under_any_input(monkeypatch):
    """Property-style lock — for EVERY claim emitted by
    `_build_external_order_claims`, the venue suffix MUST appear
    exactly once AND the ``.BINANCE`` venue MUST appear exactly once.
    Locks the bug-class invariant directly without enumerating
    specific symbol cases.

    R1 audit F-4 follow-up: tightened from ``count("USDT-PERP") == 1``
    alone to ALSO assert ``count(".BINANCE") == 1`` AND a strict regex
    ``^[A-Z0-9]+USDT-PERP\\.BINANCE$``. Without the regex, malformed
    shapes like ``LABUSDT-PERP-PERP.BINANCE`` could still slip through
    the count-only check."""
    import re as _re
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    cfg = {
        "account": "futures",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            # Stress-test mix: bare, venue-form, 1000-prefix variants,
            # plus the 1M*/1000000* round-trip shapes (F-7).
            "universe": [
                "LAB", "LABUSDT-PERP",
                "BTC", "BTCUSDT-PERP",
                "PEPE", "1000PEPEUSDT-PERP",
                "BABYDOGE", "1MBABYDOGEUSDT-PERP",
                "MOG", "1000000MOGUSDT-PERP",
            ],
        },
        "nui": {
            "strategy_id": "stress_test_strategy",
        },
    }
    monkeypatch.setattr(
        runner, "_pg_claim_symbols_for_strategy",
        lambda _sid: ["DOGE", "DOGEUSDT-PERP", "ENA"],
    )

    claims = runner._build_external_order_claims(cfg)

    canonical_re = _re.compile(r"^[A-Z0-9]+USDT-PERP\.BINANCE$")
    for claim in claims:
        # Exactly one venue suffix.
        assert claim.count("USDT-PERP") == 1, (
            f"claim {claim!r} contains the venue suffix "
            f"{claim.count('USDT-PERP')} times; canonical form is "
            f"exactly one. This is the NT-V3 #44 bug class."
        )
        # Exactly one ``.BINANCE`` venue suffix (R1 audit F-4).
        assert claim.count(".BINANCE") == 1, (
            f"claim {claim!r} contains the ``.BINANCE`` venue suffix "
            f"{claim.count('.BINANCE')} times; canonical form is "
            f"exactly one."
        )
        # Strict canonical shape: alphanumeric base + USDT-PERP +
        # .BINANCE. Catches every malformed-shape regression that the
        # count-only checks above might miss.
        assert canonical_re.match(claim), (
            f"claim {claim!r} does not match the canonical regex "
            f"`^[A-Z0-9]+USDT-PERP\\.BINANCE$`; this catches every "
            f"malformed-shape regression of the NT-V3 #44 bug class."
        )
        # And every claim must end with the canonical ``.BINANCE`` venue.
        assert claim.endswith(".BINANCE"), (
            f"claim {claim!r} must end with `.BINANCE`"
        )


def _spot_cfg(universe=None, claims=None):
    """Helper for the reconciliation_instrument_ids tests."""
    return {
        "account": "spot",
        "symbol_map": {},
        "strategy_path": "S11.Strategy:Impl",
        "config_path": "S11.Strategy:Config",
        "strategy": {
            "venue": "BINANCE",
            "universe": list(universe or []),
        },
        "nui": {
            "strategy_id": "ns4dca_ctl_binance_nt",
            "db_path": "",
        },
        "nt": {
            "oms_type": "NETTING",
            "exec_engine": {},
            "risk_engine": {},
        },
    }


def test_reconciliation_instrument_ids_combines_universe_and_claims(monkeypatch):
    """Universe symbols and PG-claim symbols scope reconciliation, not ownership."""
    pytest.importorskip("nautilus_trader.model.identifiers")
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["BNB"]), dry_run=False, demo=True, testnet=False,
    )

    assert "reconciliation_instrument_ids" in values
    ids = [str(iid) for iid in values["reconciliation_instrument_ids"]]
    assert ids == ["AAVEUSDT.BINANCE", "BNBUSDT.BINANCE", "STRKUSDT.BINANCE"]

    claims = runner._build_external_order_claims(_spot_cfg(universe=["BNB"]))
    assert claims == ["AAVEUSDT.BINANCE", "STRKUSDT.BINANCE"]


def test_reconciliation_instrument_ids_dedupes_overlap(monkeypatch):
    """A symbol present in both universe and claims appears once."""
    pytest.importorskip("nautilus_trader.model.identifiers")
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    _mark_durable_claim_lookup_available(monkeypatch, runner)
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["AAVE"]), dry_run=False, demo=True, testnet=False,
    )

    ids = [str(iid) for iid in values["reconciliation_instrument_ids"]]
    assert ids == ["AAVEUSDT.BINANCE", "STRKUSDT.BINANCE"]


def test_reconciliation_instrument_ids_omitted_when_empty(monkeypatch):
    """Empty universe + no claims: the include-list is omitted AND the
    continuous position-check loop is disabled (universal fallback so
    dynamic-universe strategies with no current positions don't expose
    cross-strategy holdings to NT-core's Path B)."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: [])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=[]), dry_run=False, demo=True, testnet=False,
    )

    assert "reconciliation_instrument_ids" not in values
    assert values["position_check_interval_secs"] is None


def test_empty_reconciliation_scope_warns_position_check_disabled(monkeypatch, caplog):
    """Dynamic-universe strategies with no claims disable continuous position checks;
    startup logs must say that plainly so operators do not assume recon coverage."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: [])

    with caplog.at_level(logging.WARNING, logger="nautilus_runner"):
        values = runner.build_exec_engine_config_values(
            _spot_cfg(universe=[]), dry_run=False, demo=True, testnet=False,
        )

    assert values["position_check_interval_secs"] is None
    assert "continuous position-check disabled" in caplog.text
    assert "no reconciliation_instrument_ids" in caplog.text


def test_reconciliation_instrument_ids_skipped_in_vendor_build(monkeypatch):
    """Vendor build path returns early before the include-list is set —
    reconciliation is disabled entirely so the field is moot."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["BNB"]), dry_run=False, demo=True, testnet=False,
    )

    assert values["reconciliation"] is False
    assert "reconciliation_instrument_ids" not in values
