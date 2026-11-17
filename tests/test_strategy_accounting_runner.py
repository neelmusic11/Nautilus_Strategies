from __future__ import annotations

import importlib.util
import inspect
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("phase3_strategy_runner", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cfg(*, allocation_pct=None):
    return {
        "account": "futures",
        "strategy_path": "S3.Strategy:Impl",
        "config_path": "S3.Strategy:Config",
        "strategy": {"initial_equity": 400.0, "max_open_trades": 10},
        "nui": {"strategy_id": "s3_machete_v8b_binance_nt", "db_path": ""},
        "capital": {
            "pool": "binance_usdtm_futures",
            "allocation_pct": allocation_pct,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {"mode": "equal_max_open_trade_fraction", "fraction": None},
        },
        "nt": {"oms_type": "HEDGING", "exec_engine": {}, "risk_engine": {}},
    }


@pytest.fixture(autouse=True)
def _immutable_settings(monkeypatch):
    from strategies.shared import capital_policy

    state = {"mode": "off", "reservation_mode": "off"}
    monkeypatch.setattr(
        capital_policy,
        "_load_nt_get_settings",
        lambda: lambda: SimpleNamespace(
            strategy_accounting_mode=state["mode"],
            capital_reservation_mode=state["reservation_mode"],
        ),
    )
    return state


def test_accounting_mode_comes_from_nt_immutable_settings(_immutable_settings):
    runner = _load_runner()
    assert runner.resolve_strategy_accounting_mode() == "off"
    _immutable_settings["mode"] = "shadow"
    assert runner.resolve_strategy_accounting_mode() == "shadow"
    _immutable_settings["mode"] = "enforce"
    with pytest.raises(ValueError, match="STRATEGY_ACCOUNTING_MODE"):
        runner.resolve_strategy_accounting_mode()


def test_reservation_mode_defaults_off_and_ignores_process_environment(
    monkeypatch,
    _immutable_settings,
):
    runner = _load_runner()
    monkeypatch.setenv("CAPITAL_RESERVATION_MODE", "enforce")
    assert runner.resolve_capital_reservation_mode() == "off"
    _immutable_settings["reservation_mode"] = "observe"
    assert runner.resolve_capital_reservation_mode() == "observe"
    _immutable_settings["reservation_mode"] = "invalid"
    with pytest.raises(ValueError, match="CAPITAL_RESERVATION_MODE"):
        runner.resolve_capital_reservation_mode()


def test_runner_passes_validated_reservation_mode_into_shared_runtime(
    _immutable_settings,
):
    runner = _load_runner()
    _immutable_settings["reservation_mode"] = "observe"

    # Keep this a source-level contract: runner startup has many unrelated
    # node dependencies, but the reservation mode must be resolved once and
    # forwarded, never discarded.
    source = inspect.getsource(runner.main)
    assert "reservation_mode = resolve_capital_reservation_mode()" in source
    assert "reservation_mode=reservation_mode" in source


def test_enforce_bootstrap_is_registered_after_build_before_node_run():
    runner = _load_runner()
    startup_source = inspect.getsource(
        runner._build_and_bootstrap_fixed_capital_runtime,
    )
    assert startup_source.index("node.build()") < startup_source.index(
        "bind_fixed_capital_entry_authority("
    ) < startup_source.rindex("bootstrap_fixed_capital_runtime(")
    main_source = inspect.getsource(runner.main)
    assert main_source.index(
        "_build_and_bootstrap_fixed_capital_runtime("
    ) < main_source.rindex("node.run()")


def test_runner_binds_exact_built_strategy_and_node_instance_before_bootstrap(
    monkeypatch,
):
    runner = _load_runner()
    strategy = object()
    calls = []
    node = SimpleNamespace(
        instance_id=SimpleNamespace(value="4f0f0d7c-676c-4dc8-900f-f75f651111d2"),
        kernel=SimpleNamespace(
            trader=SimpleNamespace(strategies=lambda: [strategy]),
        ),
    )
    cfg = _cfg()
    cfg["nt"]["futures_leverages"] = {"btcusdt": 3}
    cfg["nt"]["futures_margin_types"] = {"btcusdt": "isolated"}
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "cross")
    monkeypatch.setattr(
        runner,
        "bind_fixed_capital_entry_authority",
        lambda **kwargs: calls.append(kwargs),
    )

    runner._bind_fixed_capital_entry_authority(
        node=node,
        cfg=cfg,
        reservation_mode="enforce",
    )

    assert calls == [
        {
            "strategy": strategy,
            "owner_instance_id": "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            "futures_leverages": {"btcusdt": 3},
            "futures_margin_types": {"btcusdt": "isolated"},
            "futures_default_margin_type": "cross",
        },
    ]


@pytest.mark.parametrize("mode", ["off", "observe"])
def test_non_enforce_runner_binding_is_an_exact_noop(mode):
    runner = _load_runner()

    class ForbiddenNode:
        def __getattr__(self, name):
            raise AssertionError(f"non-enforce binding inspected node.{name}")

    assert runner._bind_fixed_capital_entry_authority(
        node=ForbiddenNode(),
        cfg={"nt": "malformed but unreachable"},
        reservation_mode=mode,
    ) is None


def test_enforce_runner_binding_never_falls_back_from_missing_node_instance(
    monkeypatch,
):
    runner = _load_runner()
    strategy = SimpleNamespace(id="strategy-fallback-must-not-be-used")
    node = SimpleNamespace(
        instance_id=SimpleNamespace(value=None),
        trader_id="trader-fallback-must-not-be-used",
        kernel=SimpleNamespace(
            trader=SimpleNamespace(strategies=lambda: [strategy]),
        ),
    )
    monkeypatch.setenv("HOSTNAME", "hostname-fallback-must-not-be-used")

    with pytest.raises(RuntimeError, match="node instance"):
        runner._bind_fixed_capital_entry_authority(
            node=node,
            cfg=_cfg(),
            reservation_mode="enforce",
        )


def test_enforce_runner_binding_requires_exactly_one_built_strategy():
    runner = _load_runner()
    node = SimpleNamespace(
        instance_id=SimpleNamespace(value="4f0f0d7c-676c-4dc8-900f-f75f651111d2"),
        kernel=SimpleNamespace(
            trader=SimpleNamespace(strategies=lambda: [object(), object()]),
        ),
    )

    with pytest.raises(RuntimeError, match="exactly one"):
        runner._bind_fixed_capital_entry_authority(
            node=node,
            cfg=_cfg(),
            reservation_mode="enforce",
        )


def test_build_binds_entry_authority_before_bootstrap_can_read_it(monkeypatch):
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
        configured_fixed_capital_owner_instance_id,
    )

    runner = _load_runner()
    strategy = object()
    events = []

    class FakeNode:
        instance_id = SimpleNamespace(
            value="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
        )

        def __init__(self):
            self._strategies = []
            self.kernel = SimpleNamespace(
                trader=SimpleNamespace(strategies=lambda: self._strategies),
            )

        def build(self):
            events.append("build")
            self._strategies.append(strategy)

    cfg = _cfg()
    policy = parse_capital_policy(cfg["capital"])
    _reset_strategy_capital_runtime_for_tests()
    configure_strategy_capital_runtime(
        accounting_mode="off",
        reservation_mode="enforce",
        runtime_mode="demo",
        policy=policy,
    )

    def bootstrap(**_kwargs):
        assert configured_fixed_capital_owner_instance_id(strategy) == (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2"
        )
        events.append("bootstrap")
        return ()

    monkeypatch.setattr(runner, "bootstrap_fixed_capital_runtime", bootstrap)
    try:
        runner._build_and_bootstrap_fixed_capital_runtime(
            node=FakeNode(),
            cfg=cfg,
            reservation_mode="enforce",
            capital_policy=policy,
            runtime_mode="demo",
            nt_strategy_id="MacheteV8b_NT-S3",
        )
    finally:
        _reset_strategy_capital_runtime_for_tests()

    assert events == ["build", "bootstrap"]


@pytest.mark.parametrize("failure", ["build", "bind"])
def test_build_or_bind_failure_prevents_bootstrap_and_run(monkeypatch, failure):
    runner = _load_runner()
    events = []
    strategy = object()

    class FakeNode:
        instance_id = SimpleNamespace(
            value="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
        )

        def __init__(self):
            self.kernel = SimpleNamespace(
                trader=SimpleNamespace(strategies=lambda: [strategy]),
            )

        def build(self):
            events.append("build")
            if failure == "build":
                raise RuntimeError("build failed")

        def run(self):
            events.append("run")

    node = FakeNode()
    def bind(**_kwargs):
        if failure == "bind":
            raise RuntimeError("bind failed")
        events.append("bind")

    monkeypatch.setattr(runner, "_bind_fixed_capital_entry_authority", bind)
    monkeypatch.setattr(
        runner,
        "bootstrap_fixed_capital_runtime",
        lambda **_kwargs: events.append("bootstrap"),
    )

    with pytest.raises(RuntimeError, match=f"{failure} failed"):
        runner._build_and_bootstrap_fixed_capital_runtime(
            node=node,
            cfg=_cfg(),
            reservation_mode="enforce",
            capital_policy=object(),
            runtime_mode="demo",
            nt_strategy_id="MacheteV8b_NT-S3",
        )
        node.run()

    assert "bootstrap" not in events
    assert "run" not in events


def test_runner_registers_every_exact_native_position_claim(monkeypatch):
    runner = _load_runner()
    calls = []
    trader = SimpleNamespace(
        register_external_order_claim=lambda strategy_id, instrument_id, position_id: calls.append(
            (str(strategy_id), str(instrument_id), str(position_id))
        ),
    )
    node = SimpleNamespace(kernel=SimpleNamespace(trader=trader))
    claims = (
        SimpleNamespace(
            strategy_id="owner",
            instrument_id="BTCUSDT-PERP.BINANCE",
            position_side="LONG",
            venue_position_id="BTCUSDT-PERP.BINANCE-LONG",
        ),
        SimpleNamespace(
            strategy_id="owner",
            instrument_id="AUDIOUSDT.BINANCE",
            position_side="BOTH",
            venue_position_id=None,
        ),
    )
    runner._register_fixed_capital_bootstrap_claims(
        node,
        claims,
        nt_strategy_id="MacheteV8b_NT-S3",
    )
    assert calls == [
        (
            "MacheteV8b_NT-S3",
            "BTCUSDT-PERP.BINANCE",
            "BTCUSDT-PERP.BINANCE-LONG",
        ),
        (
            "MacheteV8b_NT-S3",
            "AUDIOUSDT.BINANCE",
            "AUDIOUSDT.BINANCE-BOTH",
        ),
    ]


def test_runner_is_single_capital_metadata_publisher_and_labels_initial_equity(_immutable_settings):
    runner = _load_runner()
    _immutable_settings["mode"] = "shadow"
    metadata = runner.build_nui_runtime_metadata(_cfg(), False, True, False)
    assert metadata["strategy_accounting_mode"] == "shadow"
    assert metadata["capital_pool"] == "binance_usdtm_futures"
    assert metadata["capital_allocation_pct"] == ""
    assert metadata["capital_slicing_mode"] == "equal_max_open_trade_fraction"
    assert metadata["capital_policy_hash"]
    assert metadata["strategy_accounting_display_available"] is False
    assert "allocation_pct_missing" in metadata["strategy_accounting_display_blockers"]
    assert "initial_equity" not in metadata
    assert metadata["simulation_initial_equity"] == 400.0
    assert metadata["initial_equity_scope"] == "simulation_only"


def test_off_mode_preserves_legacy_metadata_and_never_changes_strategy_config(_immutable_settings):
    runner = _load_runner()
    _immutable_settings["mode"] = "off"
    cfg = _cfg()
    before = dict(cfg["strategy"])
    metadata = runner.build_nui_runtime_metadata(cfg, False, True, False)
    assert cfg["strategy"] == before
    assert metadata["strategy_accounting_mode"] == "off"
    assert metadata["initial_equity"] == 400.0
    assert metadata["capital_model"] == "initial_equity"


def test_display_stays_unavailable_until_authoritative_prerequisites_are_verified(_immutable_settings):
    runner = _load_runner()
    _immutable_settings["mode"] = "display"
    unavailable = runner.build_nui_runtime_metadata(_cfg(), False, True, False)
    available = runner.build_nui_runtime_metadata(_cfg(allocation_pct="12.5"), False, True, False)
    assert unavailable["strategy_accounting_display_available"] is False
    assert available["strategy_accounting_display_available"] is False
    assert "authoritative_prerequisites_unverified" in available[
        "strategy_accounting_display_blockers"
    ]


def test_exact_claim_conflict_is_diagnostic_only_and_wildcard_is_preserved(monkeypatch):
    runner = _load_runner()

    class Cursor:
        def __init__(self):
            self.sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            self.sql = sql

        def fetchall(self):
            return [
                ("BTCUSDT-PERP.BINANCE", "BOTH", None, "ACTIVE", "owner"),
                ("ETHUSDT-PERP.BINANCE", "LONG", "ETHUSDT-PERP.BINANCE-LONG", "ACTIVE", "owner"),
                ("ETHUSDT-PERP.BINANCE", "LONG", "ETHUSDT-PERP.BINANCE-LONG", "ACTIVE", "other"),
            ]

    class Conn:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_: ("dsn", "test"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _: Conn())
    snapshot = runner._pg_strategy_claim_snapshot_for_strategy("owner")
    assert runner._pg_explicit_claim_instrument_ids_for_strategy("owner", snapshot=snapshot) == [
        "BTCUSDT-PERP.BINANCE"
    ]
    diagnostics = runner._pg_exact_claim_diagnostics_for_strategy("owner", snapshot=snapshot)
    assert diagnostics["exact_claims"] == ["ETHUSDT-PERP.BINANCE-LONG"]
    assert diagnostics["conflicts"]
    assert diagnostics["display_blocked"] is True


def test_claim_diagnostics_never_register_or_reject_entries():
    runner = _load_runner()
    source = inspect.getsource(runner._pg_exact_claim_diagnostics_for_strategy)
    forbidden = ("register_external", "submit_order", "cancel_order", "raise RuntimeError")
    assert all(token not in source for token in forbidden)


def test_build_claims_loads_durable_evidence_once_and_never_broadens_exact(monkeypatch):
    runner = _load_runner()
    snapshot = runner._StrategyClaimSnapshot(
        (
            ("BTCUSDT-PERP.BINANCE", "BOTH", None, "ACTIVE", "owner"),
            (
                "ETHUSDT-PERP.BINANCE",
                "LONG",
                "ETHUSDT-PERP.BINANCE-LONG",
                "ACTIVE",
                "owner",
            ),
        ),
        "owner",
    )
    calls = []
    monkeypatch.setattr(
        runner,
        "_pg_strategy_claim_snapshot_for_strategy",
        lambda strategy_id: calls.append(strategy_id) or snapshot,
    )
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _: ["BTC", "ETH"])
    cfg = _cfg()
    cfg["nui"]["strategy_id"] = "owner"
    assert runner._build_external_order_claims(cfg) == ["BTCUSDT-PERP.BINANCE"]
    assert calls == ["owner"]


def test_legacy_both_conflict_still_fails_closed():
    runner = _load_runner()
    snapshot = runner._StrategyClaimSnapshot(
        (
            ("BTCUSDT-PERP.BINANCE", "BOTH", None, "ACTIVE", "owner"),
            ("BTCUSDT-PERP.BINANCE", "BOTH", None, "ACTIVE", "other"),
        ),
        "owner",
    )
    with pytest.raises(RuntimeError, match="conflicting active external_order_claims"):
        runner._pg_explicit_claim_instrument_ids_for_strategy("owner", snapshot=snapshot)


@pytest.mark.parametrize("mode, expected_initial", [("off", 123.0), ("shadow", None)])
def test_shared_constructor_passes_initial_equity_exactly_once(
    monkeypatch, _immutable_settings, mode, expected_initial
):
    from strategies.shared import nui_pg_wiring

    _immutable_settings["mode"] = mode
    captured = []

    class Client:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def register(self, **_):
            pass

        def set_config(self, _payload):
            pass

    class Writer:
        def __init__(self, **_):
            pass

        def connect(self):
            pass

    class Clock:
        def set_timer(self, **_):
            pass

    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            nui_strategy_id="owner",
            nui_display_name="Owner",
            nui_version="1",
            dry_run=False,
            initial_equity=123.0,
            venue="BINANCE",
            timeframe="5m",
            max_open_trades=10,
        ),
        cache=SimpleNamespace(accounts=lambda: []),
        id="Owner-001",
        _nui_heartbeat=lambda _: None,
        clock=Clock(),
    )
    monkeypatch.setattr(nui_pg_wiring, "NautilusUIClient", Client)
    monkeypatch.setattr(nui_pg_wiring, "PgTradeWriter", Writer)
    nui_pg_wiring.init_nui_and_pg(strategy)
    assert len(captured) == 1
    if expected_initial is None:
        assert "initial_equity" not in captured[0]
    else:
        assert captured[0]["initial_equity"] == expected_initial


def test_nonoff_shared_seed_publishes_no_capital_keys(_immutable_settings):
    from strategies.shared.nui_pg_wiring import seed_strategy_config_metadata

    _immutable_settings["mode"] = "shadow"
    payloads = []
    seed_strategy_config_metadata(
        SimpleNamespace(set_config=payloads.append),
        SimpleNamespace(
            initial_equity=123.0,
            venue="BINANCE",
            timeframe="5m",
            dry_run=False,
            max_open_trades=10,
        ),
    )
    assert len(payloads) == 1
    forbidden = {"initial_equity", "simulation_initial_equity", "initial_equity_scope"}
    assert forbidden.isdisjoint(payloads[0])


def test_sqlite_metadata_writer_deletes_stale_capital_keys_transactionally(tmp_path):
    runner = _load_runner()
    db_path = tmp_path / "metadata.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE metadata(strategy_id TEXT,key TEXT,value TEXT,updated_at REAL,PRIMARY KEY(strategy_id,key))"
        )
        conn.executemany(
            "INSERT INTO metadata VALUES ('owner', ?, 'stale', 0)",
            [("config_initial_equity",), ("config_capital_model",), ("unmanaged",)],
        )
    runner.write_nui_runtime_metadata(
        str(db_path), "owner", {"strategy_accounting_mode": "shadow"}
    )
    with sqlite3.connect(db_path) as conn:
        rows = dict(conn.execute("SELECT key,value FROM metadata WHERE strategy_id='owner'"))
    assert "config_initial_equity" not in rows
    assert "config_capital_model" not in rows
    assert rows["unmanaged"] == "stale"
    assert rows["config_strategy_accounting_mode"] == "shadow"


def test_pg_metadata_writer_deletes_stale_keys_before_upsert(monkeypatch):
    runner = _load_runner()
    calls = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            calls.append(("delete", sql, params))

        def executemany(self, sql, rows):
            calls.append(("upsert", sql, list(rows)))

    class Conn:
        def cursor(self):
            return Cursor()

        def commit(self):
            calls.append(("commit",))

        def rollback(self):
            calls.append(("rollback",))

        def close(self):
            pass

    monkeypatch.setattr(runner, "_pg_connect", lambda _: Conn())
    runner.write_nui_runtime_metadata_pg(
        "dsn", "owner", {"strategy_accounting_mode": "shadow"}
    )
    assert [call[0] for call in calls] == ["delete", "upsert", "commit"]
    assert "config_initial_equity" in calls[0][2][1]


@pytest.mark.parametrize(
    "mode, capital_override, match",
    [
        ("invalid", None, "STRATEGY_ACCOUNTING_MODE"),
        ("shadow", {"surprise": True}, "unknown capital field"),
    ],
)
def test_main_validation_gate_prevents_node_construction_and_run(
    tmp_path,
    monkeypatch,
    _immutable_settings,
    mode,
    capital_override,
    match,
):
    runner = _load_runner()
    _immutable_settings["mode"] = mode
    cfg = _cfg()
    if capital_override:
        cfg["capital"].update(capital_override)
    config_path = tmp_path / "strategy.yaml"
    config_path.write_text(yaml.safe_dump(cfg))
    reached = {"build": False, "run": False}

    class Node:
        def run(self):
            reached["run"] = True

    def build(*_args, **_kwargs):
        reached["build"] = True
        return Node()

    monkeypatch.setattr(runner, "build_trading_node", build)
    monkeypatch.setattr(
        runner.sys,
        "argv",
        ["run.py", "--config", str(config_path), "--dry-run"],
    )
    with pytest.raises(ValueError, match=match):
        runner.main()
    assert reached == {"build": False, "run": False}


def test_invalid_reservation_mode_fails_before_credentials_database_or_node(
    tmp_path,
    monkeypatch,
    _immutable_settings,
):
    runner = _load_runner()
    _immutable_settings["reservation_mode"] = ""
    config_path = tmp_path / "strategy.yaml"
    config_path.write_text(yaml.safe_dump(_cfg()))
    reached = {"secret": False, "database": False, "build": False}

    def secret(*_args, **_kwargs):
        reached["secret"] = True
        return "credential"

    def database(*_args, **_kwargs):
        reached["database"] = True

    def build(*_args, **_kwargs):
        reached["build"] = True
        raise AssertionError("node construction must not be reached")

    monkeypatch.setattr(runner, "_read_secret", secret)
    monkeypatch.setattr(runner, "run_dbv3_startup_gates", database)
    monkeypatch.setattr(runner, "build_trading_node", build)
    monkeypatch.setattr(
        runner.sys,
        "argv",
        ["run.py", "--config", str(config_path), "--demo"],
    )
    with pytest.raises(ValueError, match="CAPITAL_RESERVATION_MODE"):
        runner.main()
    assert reached == {"secret": False, "database": False, "build": False}


def test_claim_lookup_falls_back_only_for_verified_undefined_column(monkeypatch):
    runner = _load_runner()
    calls = []

    class UndefinedColumn(Exception):
        pgcode = "42703"

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, _params):
            calls.append(sql)
            if len(calls) == 1:
                raise UndefinedColumn("position_side")

        def fetchall(self):
            return [("BTCUSDT-PERP.BINANCE",)]

    class Conn:
        def cursor(self):
            return Cursor()

        def rollback(self):
            calls.append("rollback")

        def close(self):
            pass

    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_: ("dsn", "test"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _: Conn())
    snapshot = runner._pg_strategy_claim_snapshot_for_strategy("owner")
    assert snapshot.lookup_available is True
    assert snapshot.rows == (("BTCUSDT-PERP.BINANCE", "BOTH", None, "ACTIVE", "owner"),)
    assert len([sql for sql in calls if sql != "rollback"]) == 2


def test_claim_lookup_failure_is_distinct_and_never_synthesizes_live_trade_wildcard(
    monkeypatch,
):
    runner = _load_runner()
    calls = []

    class ConnectionFailure(Exception):
        pgcode = "08006"

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, _params):
            calls.append(sql)
            raise ConnectionFailure("connection lost")

    class Conn:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_: ("dsn", "test"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _: Conn())
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _: ["BTC"])
    snapshot = runner._pg_strategy_claim_snapshot_for_strategy("owner")
    assert snapshot.lookup_available is False
    assert snapshot.rows == ()
    assert len(calls) == 1
    monkeypatch.setattr(
        runner, "_pg_strategy_claim_snapshot_for_strategy", lambda _: snapshot
    )
    cfg = _cfg()
    cfg["nui"]["strategy_id"] = "owner"
    assert runner._build_external_order_claims(cfg) == []


def test_shared_and_custom_nui_paths_do_not_publish_nonoff_initial_equity_as_wallet():
    shared = (ROOT / "strategies/shared/nui_pg_wiring.py").read_text()
    s6 = (ROOT / "strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py").read_text()
    s11 = (ROOT / "strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py").read_text()
    assert "legacy_initial_equity_metadata" in shared
    assert "legacy_initial_equity_client_kwargs" in shared
    assert "legacy_initial_equity_client_kwargs" in s6
    assert "legacy_initial_equity_client_kwargs" in s11
    assert "seed_strategy_config_metadata" in s6
    assert "seed_strategy_config_metadata" in s11
