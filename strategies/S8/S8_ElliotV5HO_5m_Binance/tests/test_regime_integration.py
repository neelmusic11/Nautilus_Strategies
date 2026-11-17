from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from strategies.S8.S8_ElliotV5HO_5m_Binance import ElliotV5HO_5m_NT as s8
from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_tracker import (
    RegimeSnapshot,
    S8RegimeTracker,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_leverage import (
    S8LeverageController,
)
from strategies.shared.futures_risk import LeverageApplyResult, SymbolRiskConfig


UTC = timezone.utc
NOW = datetime(2026, 10, 23, 12, 5, tzinfo=UTC)
HEALTHY = RegimeSnapshot(
    state="A",
    target_leverage=3,
    source_open_ts=datetime(2026, 10, 23, 6, 0, tzinfo=UTC),
    calculated_at=NOW,
    data_status="healthy",
    detail="healthy",
)
MISSING = RegimeSnapshot(
    state="D",
    target_leverage=1,
    source_open_ts=None,
    calculated_at=NOW,
    data_status="missing",
    detail="database unavailable",
)
METADATA_KEYS = {
    "regime_state",
    "regime_source_open_ts",
    "regime_calculated_at",
    "regime_target_leverage",
    "regime_data_status",
    "regime_last_confirmed_at",
    "regime_unconfirmed_symbols",
    "regime_last_error",
}


class FakeNui:
    def __init__(self, events: list[object] | None = None) -> None:
        self.events = events if events is not None else []
        self.metadata: dict[str, object] = {}

    def set_metadata(self, key: str, value: object) -> None:
        self.events.append(("metadata", key, value))
        self.metadata[key] = value

    def poll(self, **kwargs: object) -> None:
        self.events.append(("poll", kwargs))


class StringifyingNui(FakeNui):
    """Mirror the production NUI SDK, which persists ``str(value)``."""

    def set_metadata(self, key: str, value: object) -> None:
        persisted = str(value)
        self.events.append(("metadata", key, persisted))
        self.metadata[key] = persisted


class FakeTracker:
    def __init__(self, snapshot: RegimeSnapshot = HEALTHY) -> None:
        self.snapshot = None
        self.next_snapshot = snapshot
        self.refresh_calls = 0
        self.current = True

    def refresh(self) -> RegimeSnapshot:
        self.refresh_calls += 1
        self.snapshot = self.next_snapshot
        return self.snapshot

    def is_current_for_expected_interval(self) -> bool:
        return self.current


class FakeController:
    def __init__(self, *, confirmed: bool = True, events=None) -> None:
        self.confirmed = confirmed
        self.events = events if events is not None else []
        self.targets: list[int] = []
        self.target = HEALTHY.target_leverage
        self.enqueued: list[tuple[str, ...]] = []
        self.closed = False

    def harvest_background(self):
        self.events.append("harvest")
        return ()

    def set_target(self, leverage: int) -> int:
        self.events.append(("target", leverage))
        self.targets.append(leverage)
        self.target = leverage
        return len(self.targets)

    def enqueue_open_symbols(self, symbols):
        normalized = tuple(symbols)
        self.events.append(("enqueue", normalized))
        self.enqueued.append(normalized)
        return bool(normalized)

    def confirm_before_entry(self, symbol: str):
        self.events.append(("confirm", symbol))
        return SimpleNamespace(
            confirmed=self.confirmed,
            error=None if self.confirmed else "no",
            item=SimpleNamespace(leverage=self.target, margin_type="ISOLATED"),
        )

    def metadata(self, snapshot, owned_symbols):
        self.events.append(("project", tuple(owned_symbols)))
        return {
            "regime_state": snapshot.state,
            "regime_source_open_ts": "2026-10-23T06:00:00Z",
            "regime_calculated_at": "2026-10-23T12:05:00Z",
            "regime_target_leverage": snapshot.target_leverage,
            "regime_data_status": snapshot.data_status,
            "regime_last_confirmed_at": None,
            "regime_unconfirmed_symbols": "[]",
            "regime_last_error": None,
        }

    def close(self) -> None:
        self.events.append("close")
        self.closed = True


class FakeCache:
    def __init__(self, positions=(), instrument=None, events=None) -> None:
        self.positions = list(positions)
        self.instrument_value = instrument
        self.events = events if events is not None else []
        self.calls: list[dict[str, object]] = []

    def positions_open(self, **kwargs):
        self.calls.append(kwargs)
        if "instrument_id" in kwargs:
            return []
        self.events.append("scan")
        return list(self.positions)

    def instrument(self, instrument_id):
        self.events.append("instrument")
        return self.instrument_value


class FakePgCursor:
    def __init__(self, rows=(), error: Exception | None = None) -> None:
        self.rows = list(rows)
        self.error = error
        self.executed: list[tuple[str, tuple[str, ...]]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql: str, params: tuple[str, ...]) -> None:
        self.executed.append((sql, params))
        if self.error is not None:
            raise self.error

    def fetchall(self):
        return list(self.rows)


class FakePgConnection:
    def __init__(self, rows=(), error: Exception | None = None) -> None:
        self.closed = 0
        self.cursor_value = FakePgCursor(rows, error)

    def cursor(self):
        return self.cursor_value


class InlineExecutor:
    def submit(self, fn, /, *args, **kwargs):
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            future.set_exception(exc)
        return future


class SequencedRiskClient:
    def __init__(self) -> None:
        self.configs: dict[str, SymbolRiskConfig] = {}
        self.confirmations = iter((True, False, False))

    def get_symbol_configs(self, symbols, *, deadline_monotonic=None):
        return [
            self.configs.get(symbol, SymbolRiskConfig(symbol, 1, "CROSSED"))
            for symbol in symbols
        ]

    def ensure_symbol_config(
        self,
        symbol,
        leverage,
        margin_type,
        *,
        deadline_monotonic=None,
        should_continue=lambda: True,
    ):
        confirmed = next(self.confirmations)
        observed = SymbolRiskConfig(symbol, leverage, margin_type)
        if confirmed:
            self.configs[symbol] = observed
        return LeverageApplyResult(
            symbol=symbol,
            requested_leverage=leverage,
            requested_margin_type=margin_type,
            observed=observed,
            confirmed=confirmed,
            changed=True,
            error=None if confirmed else "heartbeat drift correction failed",
        )


class StrategyHarness(s8.ElliotV5HO_NT):
    @property
    def cache(self):
        return self._fake_cache

    @property
    def order_factory(self):
        return self._fake_order_factory


def _position(symbol: str):
    return SimpleNamespace(
        instrument_id=SimpleNamespace(
            symbol=SimpleNamespace(value=symbol),
        )
    )


def _bare_strategy(*, enabled: bool = True, grace: int = 900):
    config = s8.ElliotV5HOConfig(
        regime_leverage_enabled=enabled,
        regime_leverage_stale_grace_s=grace,
        pg_marketdata_dsn="postgresql://unused",
        initial_equity=10_000.0,
        max_open_trades=10,
        fee=0.0005,
        position_id_prefix="S8-ELLIOT-",
    )
    strategy = StrategyHarness(config)
    strategy._fake_cache = FakeCache()
    strategy._fake_order_factory = None
    strategy._regime_tracker = None
    strategy._regime_controller = None
    strategy._regime_snapshot = None
    strategy._regime_setup_error = None
    strategy._regime_owned_symbols = ()
    strategy._nui_client = FakeNui()
    strategy._positions = {}
    strategy._entry_ts = {}
    strategy._entry_sequence = {}
    return strategy


def test_config_defaults_disabled_but_deployed_yaml_opts_in() -> None:
    fields = s8.ElliotV5HOConfig.__struct_fields__
    defaults = dict(zip(fields, s8.ElliotV5HOConfig.__struct_defaults__, strict=False))
    assert defaults["regime_leverage_enabled"] is False
    assert defaults["regime_leverage_stale_grace_s"] == 900

    config_path = Path(s8.__file__).with_name("strategy_config.yaml")
    deployed = yaml.safe_load(config_path.read_text())
    assert deployed["strategy"]["regime_leverage_enabled"] is True
    assert deployed["strategy"]["regime_leverage_stale_grace_s"] == 900
    assert deployed["strategy"]["reg_v11_enabled"] is False


def test_disabled_setup_has_zero_regime_side_effects(monkeypatch) -> None:
    strategy = _bare_strategy(enabled=False)
    monkeypatch.setattr(
        s8,
        "get_futures_risk_client",
        lambda: pytest.fail("disabled mode acquired futures client"),
    )
    monkeypatch.setattr(
        s8,
        "S8RegimeTracker",
        lambda *args, **kwargs: pytest.fail("disabled mode created tracker"),
    )
    monkeypatch.setattr(
        s8,
        "S8LeverageController",
        lambda *args, **kwargs: pytest.fail("disabled mode created worker"),
    )

    strategy._setup_regime_leverage()
    strategy._regime_heartbeat()

    assert strategy._regime_tracker is None
    assert strategy._regime_controller is None
    assert strategy._nui_client.metadata == {}
    assert strategy._confirm_regime_before_entry("ETHUSDT-PERP") is True
    assert strategy.cache.calls == []


@pytest.mark.parametrize(
    "margin_type", [None, "", "CROSS", "CROSSED", "isolated", " ISOLATED "]
)
def test_enabled_setup_requires_exact_isolated_margin(monkeypatch, margin_type) -> None:
    strategy = _bare_strategy()
    if margin_type is None:
        monkeypatch.delenv("FUTURES_DEFAULT_MARGIN_TYPE", raising=False)
    else:
        monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", margin_type)
    monkeypatch.setattr(
        s8,
        "get_futures_risk_client",
        lambda: pytest.fail("invalid margin precondition acquired client"),
    )

    strategy._setup_regime_leverage()

    assert strategy._regime_snapshot.state == "D"
    assert strategy._regime_snapshot.target_leverage == 1
    assert strategy._regime_controller is None
    assert strategy._regime_setup_error
    assert set(strategy._nui_client.metadata) == METADATA_KEYS


@pytest.mark.parametrize("grace", [59, 3601])
def test_invalid_grace_is_hard_precondition_before_client_and_sizing(
    monkeypatch, grace
) -> None:
    client_calls: list[object] = []
    controller_calls: list[object] = []
    strategy = _bare_strategy(grace=grace)
    strategy._fake_cache = FakeCache(
        instrument=SimpleNamespace(
            make_qty=lambda value: pytest.fail("quantity calculated")
        )
    )
    strategy._fake_order_factory = SimpleNamespace(
        market=lambda **kwargs: pytest.fail("order created")
    )
    strategy._sl_size_mult = lambda canon: 1.0
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(
        s8,
        "get_futures_risk_client",
        lambda: client_calls.append(object()) or object(),
    )
    monkeypatch.setattr(
        s8,
        "S8LeverageController",
        lambda client: controller_calls.append(client) or FakeController(),
    )

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert client_calls == []
    assert controller_calls == []
    assert strategy._regime_controller is None
    assert strategy._regime_snapshot.state == "D"
    assert strategy._regime_snapshot.target_leverage == 1
    assert "between 60 and 3600" in strategy._regime_setup_error


def test_metadata_nullable_fields_persist_as_json_null_not_python_none() -> None:
    strategy = _bare_strategy()
    strategy._nui_client = StringifyingNui()
    strategy._regime_snapshot = MISSING
    strategy._regime_controller = SimpleNamespace(
        metadata=lambda snapshot, symbols: {
            "regime_state": "D",
            "regime_source_open_ts": None,
            "regime_calculated_at": "2026-10-23T12:05:00Z",
            "regime_target_leverage": 1,
            "regime_data_status": "missing",
            "regime_last_confirmed_at": None,
            "regime_unconfirmed_symbols": "[]",
            "regime_last_error": None,
        }
    )

    strategy._publish_regime_metadata()

    assert set(strategy._nui_client.metadata) == METADATA_KEYS
    for key in {
        "regime_source_open_ts",
        "regime_last_confirmed_at",
        "regime_last_error",
    }:
        assert strategy._nui_client.metadata[key] == "null"
        assert strategy._nui_client.metadata[key] != "None"


def test_enabled_setup_refreshes_sets_target_scans_and_enqueues(monkeypatch) -> None:
    events: list[object] = []
    tracker = FakeTracker()
    controller = FakeController(events=events)
    strategy = _bare_strategy()
    strategy._nui_client = FakeNui(events)
    strategy._fake_cache = FakeCache(
        [
            _position("ETHUSDT-PERP"),
            _position("BTCUSDT-PERP"),
            _position("ETHUSDT-PERP"),
        ],
        events=events,
    )
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(s8, "get_futures_risk_client", lambda: object())
    monkeypatch.setattr(s8, "S8RegimeTracker", lambda *args, **kwargs: tracker)
    monkeypatch.setattr(s8, "S8LeverageController", lambda client: controller)

    strategy._setup_regime_leverage()

    assert tracker.refresh_calls == 1
    assert controller.targets == [3]
    assert controller.enqueued == [("BTCUSDT", "ETHUSDT")]
    assert strategy.cache.calls == [{"strategy_id": strategy.id}]
    assert set(strategy._nui_client.metadata) == METADATA_KEYS


def test_owned_regime_scan_unions_cache_with_strategy_scoped_pg_rows() -> None:
    strategy = _bare_strategy()
    strategy._fake_cache = FakeCache([_position("ANIMEUSDT-PERP")])
    connection = FakePgConnection(rows=[("PEPE",), ("RLC",), ("ANIME",)])
    strategy._pg = SimpleNamespace(_conn=connection)

    symbols = strategy._scan_owned_regime_symbols()

    assert symbols == ("1000PEPEUSDT", "ANIMEUSDT", "RLCUSDT")
    assert connection.cursor_value.executed
    sql, params = connection.cursor_value.executed[0]
    assert "status = 'open'" in sql
    assert "strategy_id = %s" in sql
    assert params == ("s8_elliotv5ho_5m_binance_nt",)


def test_owned_regime_scan_preserves_prior_scope_when_pg_read_fails() -> None:
    strategy = _bare_strategy()
    strategy._fake_cache = FakeCache([_position("ANIMEUSDT-PERP")])
    strategy._regime_owned_symbols = ("RLCUSDT",)
    strategy._pg = SimpleNamespace(
        _conn=FakePgConnection(error=RuntimeError("database unavailable"))
    )

    assert strategy._scan_owned_regime_symbols() == ("ANIMEUSDT", "RLCUSDT")


def test_missing_configured_client_fails_safe_without_tracker_or_worker(
    monkeypatch,
) -> None:
    strategy = _bare_strategy()
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")

    def missing_client():
        raise RuntimeError("not configured")

    monkeypatch.setattr(s8, "get_futures_risk_client", missing_client)

    strategy._setup_regime_leverage()

    assert strategy._regime_snapshot.state == "D"
    assert strategy._regime_snapshot.target_leverage == 1
    assert strategy._regime_tracker is None
    assert strategy._regime_controller is None
    assert "client" in strategy._regime_setup_error.lower()


def test_heartbeat_runs_regime_steps_in_required_order_before_poll(monkeypatch) -> None:
    events: list[object] = []
    strategy = _bare_strategy()
    tracker = FakeTracker()
    controller = FakeController(events=events)
    strategy._regime_tracker = tracker
    strategy._regime_controller = controller
    strategy._regime_snapshot = MISSING
    strategy._fake_cache = FakeCache([_position("ETHUSDT-PERP")], events=events)
    strategy._nui_client = FakeNui(events)
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")

    original_refresh = tracker.refresh

    def refresh():
        events.append("refresh")
        return original_refresh()

    tracker.refresh = refresh
    monkeypatch.setattr(s8, "_heartbeat", lambda: None)
    monkeypatch.setattr(s8, "get_strategy_equity", lambda strategy: 100.0)
    monkeypatch.setattr(s8, "get_strategy_open_upnl_from_pg", lambda strategy: 0.0)
    strategy._count_open_positions = lambda: 1

    strategy._nui_heartbeat(None)

    labels = [event[0] if isinstance(event, tuple) else event for event in events]
    assert labels.index("harvest") < labels.index("refresh")
    assert labels.index("refresh") < labels.index("target")
    assert labels.index("target") < labels.index("scan")
    assert labels.index("scan") < labels.index("enqueue")
    assert labels.index("enqueue") < labels.index("metadata")
    assert labels.index("metadata") < labels.index("poll")


def test_heartbeat_reenqueue_keeps_harvested_confirmation_until_completed_failure(
    monkeypatch,
) -> None:
    client = SequencedRiskClient()
    controller = S8LeverageController(
        client,
        clock=lambda: NOW,
        executor=InlineExecutor(),
    )
    tracker = FakeTracker(HEALTHY)
    strategy = _bare_strategy()
    strategy._regime_tracker = tracker
    strategy._regime_controller = controller
    strategy._regime_snapshot = MISSING
    strategy._regime_owned_symbols = ("ETHUSDT",)
    strategy._fake_cache = FakeCache([_position("ETHUSDT-PERP")])
    strategy._nui_client = StringifyingNui()
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    try:
        controller.set_target(3)
        assert controller.enqueue_open_symbols(["ETHUSDT"])
        controller.metadata(MISSING, ["ETHUSDT"])
        client.configs["ETHUSDT"] = SymbolRiskConfig("ETHUSDT", 2, "ISOLATED")

        strategy._regime_heartbeat()

        assert strategy._nui_client.metadata["regime_unconfirmed_symbols"] == "[]"
        assert strategy._nui_client.metadata["regime_last_error"] == "null"

        strategy._regime_heartbeat()

        assert (
            strategy._nui_client.metadata["regime_unconfirmed_symbols"] == '["ETHUSDT"]'
        )
        assert (
            strategy._nui_client.metadata["regime_last_error"]
            == "heartbeat drift correction failed"
        )
    finally:
        controller.close()


def test_loader_exception_secrets_do_not_reach_snapshot_metadata_or_nui() -> None:
    markers = (
        "loader-password-sentinel",
        "explicit-password-sentinel",
        "signature-sentinel",
        "api-key-sentinel",
    )
    detail = (
        "postgresql://regime:loader-password-sentinel@db.internal/regime "
        "password=explicit-password-sentinel "
        "signature=signature-sentinel api_key=api-key-sentinel"
    )

    def broken_loader(dsn, cutoff):
        raise RuntimeError(detail)

    tracker = S8RegimeTracker("postgresql://unused", loader=broken_loader)
    snapshot = tracker.refresh(NOW)
    controller = S8LeverageController(
        object(),
        clock=lambda: NOW,
        executor=InlineExecutor(),
    )
    strategy = _bare_strategy()
    strategy._regime_snapshot = snapshot
    strategy._regime_controller = controller
    strategy._nui_client = FakeNui()
    try:
        metadata = controller.metadata(snapshot, [])
        strategy._publish_regime_metadata()
        projected = tuple(str(value) for value in metadata.values())
        persisted = tuple(
            str(value) for value in strategy._nui_client.metadata.values()
        )

        snapshot_is_safe = not any(marker in snapshot.detail for marker in markers)
        metadata_is_safe = not any(
            marker in value for marker in markers for value in projected
        )
        nui_is_safe = not any(
            marker in value for marker in markers for value in persisted
        )
        assert snapshot_is_safe
        assert metadata_is_safe
        assert nui_is_safe
    finally:
        controller.close()


def test_pre_entry_failure_blocks_before_quantity_and_order(monkeypatch) -> None:
    events: list[object] = []
    strategy = _bare_strategy()
    tracker = FakeTracker()
    tracker.current = False
    controller = FakeController(confirmed=False, events=events)
    strategy._regime_tracker = tracker
    strategy._regime_controller = controller
    strategy._regime_snapshot = MISSING
    instrument = SimpleNamespace(
        make_qty=lambda value: pytest.fail("quantity calculated")
    )
    strategy._fake_cache = FakeCache(instrument=instrument, events=events)
    strategy._fake_order_factory = SimpleNamespace(
        market=lambda **kwargs: pytest.fail("order created")
    )
    strategy.register_pending_entry = lambda *args: pytest.fail("entry registered")
    strategy.submit_order = lambda *args, **kwargs: pytest.fail("order submitted")
    strategy._sl_size_mult = lambda canon: 1.0
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(s8, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(
        s8,
        "record_shadow_entry_intent",
        lambda *args, **kwargs: pytest.fail("accounting intent recorded"),
    )

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert tracker.refresh_calls == 1
    assert controller.targets == [3]
    assert ("confirm", "ETHUSDT") in events


@pytest.mark.parametrize("guard", ["adopted", "missing_instrument"])
def test_pre_entry_confirmation_runs_after_existing_entry_guards(
    monkeypatch, guard
) -> None:
    strategy = _bare_strategy()
    controller = FakeController()
    strategy._regime_tracker = FakeTracker()
    strategy._regime_controller = controller
    strategy._regime_snapshot = HEALTHY
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")

    if guard == "adopted":
        strategy._fake_cache = SimpleNamespace(
            positions_open=lambda **kwargs: [SimpleNamespace(ts_opened=1)],
            instrument=lambda instrument_id: pytest.fail("instrument lookup ran"),
        )
        strategy._adopted_entry_ts = lambda instrument_id, fallback: 1
    else:
        strategy._fake_cache = SimpleNamespace(
            positions_open=lambda **kwargs: [],
            instrument=lambda instrument_id: None,
        )

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert not any(
        isinstance(event, tuple) and event[0] == "confirm"
        for event in controller.events
    )


def test_pre_entry_success_preserves_exact_unlevered_quantity(monkeypatch) -> None:
    events: list[object] = []
    made_qty: list[float] = []
    submitted: list[object] = []
    intents: list[dict[str, object]] = []
    strategy = _bare_strategy()
    tracker = FakeTracker()
    controller = FakeController(events=events)
    strategy._regime_tracker = tracker
    strategy._regime_controller = controller
    strategy._regime_snapshot = HEALTHY

    instrument = SimpleNamespace(make_qty=lambda value: made_qty.append(value) or value)
    strategy._fake_cache = FakeCache(instrument=instrument, events=events)
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="COID"))
    strategy._fake_order_factory = SimpleNamespace(
        market=lambda **kwargs: (
            events.append("order"),
            setattr(order, "quantity", kwargs["quantity"]),
            order,
        )[-1]
    )
    strategy.register_pending_entry = lambda *args: events.append("register")
    strategy.submit_order = lambda *args, **kwargs: (
        events.append("submit"),
        submitted.append((args, kwargs)),
    )
    strategy._sl_size_mult = lambda canon: 0.5
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(s8, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(
        s8,
        "record_shadow_entry_intent",
        lambda *args, **kwargs: events.append("intent") or intents.append(kwargs) or True,
    )

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    expected = (10_000.0 / 10) * (1 - 0.0005) / 100.0 * 0.5
    assert made_qty == [expected]
    assert events.index("instrument") < events.index(("confirm", "ETHUSDT"))
    assert events.index(("confirm", "ETHUSDT")) < events.index("intent")
    assert events.index("intent") < events.index("register") < events.index("submit")
    assert intents == [
        {
            "client_order_id": "COID",
            "instrument_id": "ETHUSDT-PERP.BINANCE",
            "side": "BUY",
            "position_side": "LONG",
            "desired_quantity": Decimal(str(expected)),
            "price_evidence": Decimal("100.0"),
            "price_evidence_source": "strategy_bar_close",
            "current_basis": Decimal("10000.0"),
            "current_desired_capital": Decimal("499.750000"),
            "shadow_multiplier": Decimal("0.049975"),
            "leverage": Decimal("3"),
            "margin_mode": "ISOLATED",
        }
    ]
    assert len(submitted) == 1
    assert submitted[0][0][0].quantity == expected


def test_real_enforce_reservation_refusal_reads_one_authority_and_submits_nothing(
    monkeypatch,
) -> None:
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        bind_fixed_capital_entry_authority,
        configure_strategy_capital_runtime,
    )

    policy = parse_capital_policy(
        {
            "pool": "binance_usdtm_futures",
            "allocation_pct": None,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {
                "mode": "equal_max_open_trade_fraction",
                "fraction": None,
            },
        }
    )
    snapshot = {
        "pool_key": "binance_usdtm_futures",
        "epoch_id": "00000000-0000-0000-0000-000000000001",
        "epoch_state": "ACTIVE",
        "pool_eligibility": "ELIGIBLE",
        "allocation_version": 3,
        "allocation_config_hash": "allocation-hash",
        "activation_state": "ACTIVE",
        "allocation_pct": Decimal("10"),
        "opening_allocation": Decimal("100"),
        "approved_capital_transfers": Decimal("0"),
        "frozen_allocated_budget": Decimal("100"),
        "allocation_basis": "FIXED_AMOUNT",
        "capital_adjustment_version": 0,
        "capital_adjustment_hash": "adjustment-hash",
        "realized_wallet": Decimal("107.25"),
        "held_quantity": Decimal("7"),
        "committed_quantity": Decimal("3"),
        "physical_headroom": Decimal("97.25"),
        "max_deployable": Decimal("97.25"),
        "source_fresh_at": datetime.now(timezone.utc) - timedelta(seconds=5),
        "block_reason": None,
    }

    class RefusalNui(FakeNui):
        def read_strategy_capital_snapshot(self, *, pool):
            self.events.append(("snapshot", pool))
            return snapshot

        def record_strategy_entry_intent(self, **kwargs):
            self.events.append(("intent", kwargs))
            return True

        def prepare_strategy_capital_reservation(self, **kwargs):
            self.events.append(("prepare", kwargs))
            return None

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        strategy = _bare_strategy()
        strategy._regime_tracker = FakeTracker()
        strategy._regime_controller = FakeController()
        strategy._regime_snapshot = HEALTHY
        client = RefusalNui()
        strategy._nui_client = client
        strategy._fake_cache = FakeCache(
            instrument=SimpleNamespace(
                make_qty=lambda value: Decimal(str(value)),
            )
        )
        strategy._fake_order_factory = SimpleNamespace(
            generate_client_order_id=lambda: SimpleNamespace(value="S8-REFUSED"),
            market=lambda **kwargs: pytest.fail("refused reservation created an order"),
        )
        strategy.register_pending_entry = lambda *args: pytest.fail(
            "refused reservation registered pending state"
        )
        strategy.submit_order = lambda *args, **kwargs: pytest.fail(
            "refused reservation submitted an order"
        )
        strategy._sl_size_mult = lambda canon: 0.5
        bind_fixed_capital_entry_authority(
            strategy=strategy,
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={"ETHUSDT": 3},
            futures_margin_types={"ETHUSDT": "ISOLATED"},
            futures_default_margin_type=None,
        )
        monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
        monkeypatch.setattr(s8, "build_hedging_position_id", lambda *args: "PID")

        strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

        capital_events = [
            event[0]
            for event in client.events
            if isinstance(event, tuple)
            and event[0] in {"snapshot", "intent", "prepare"}
        ]
        assert capital_events == ["snapshot", "intent", "prepare"]
        assert strategy._positions == {}
        assert strategy._entry_sequence == {}
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_database_regime_failure_confirms_fail_safe_one_x_before_entry(
    monkeypatch,
) -> None:
    made_qty: list[float] = []
    submitted: list[object] = []
    strategy = _bare_strategy()
    tracker = FakeTracker(MISSING)
    tracker.current = False
    controller = FakeController(confirmed=True)
    strategy._regime_tracker = tracker
    strategy._regime_controller = controller
    strategy._regime_snapshot = MISSING
    strategy._fake_cache = FakeCache(
        instrument=SimpleNamespace(
            make_qty=lambda value: made_qty.append(value) or value
        )
    )
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="COID"))
    strategy._fake_order_factory = SimpleNamespace(market=lambda **kwargs: order)
    strategy.register_pending_entry = lambda *args: None
    strategy.submit_order = lambda *args, **kwargs: submitted.append((args, kwargs))
    strategy._sl_size_mult = lambda canon: 0.5
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(s8, "build_hedging_position_id", lambda *args: "PID")

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert tracker.refresh_calls == 1
    assert controller.targets == [1]
    assert ("confirm", "ETHUSDT") in controller.events
    assert set(strategy._nui_client.metadata) == METADATA_KEYS
    expected = (10_000.0 / 10) * (1 - 0.0005) / 100.0 * 0.5
    assert made_qty == [expected]
    assert len(submitted) == 1


def test_missing_tracker_with_controller_confirms_fail_safe_one_x_and_enters(
    monkeypatch,
) -> None:
    made_qty: list[float] = []
    submitted: list[object] = []
    strategy = _bare_strategy()
    controller = FakeController(confirmed=True)
    strategy._regime_tracker = None
    strategy._regime_controller = controller
    strategy._regime_snapshot = None
    strategy._marketdata_dsn = lambda: ""
    strategy._fake_cache = FakeCache(
        instrument=SimpleNamespace(
            make_qty=lambda value: made_qty.append(value) or value
        )
    )
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="COID"))
    strategy._fake_order_factory = SimpleNamespace(market=lambda **kwargs: order)
    strategy.register_pending_entry = lambda *args: None
    strategy.submit_order = lambda *args, **kwargs: submitted.append((args, kwargs))
    strategy._sl_size_mult = lambda canon: 0.5
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")
    monkeypatch.setattr(s8, "build_hedging_position_id", lambda *args: "PID")

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert strategy._regime_tracker is None
    assert (
        strategy._regime_snapshot.state,
        strategy._regime_snapshot.target_leverage,
        strategy._regime_snapshot.data_status,
    ) == ("D", 1, "missing")
    assert controller.targets == [1]
    assert ("confirm", "ETHUSDT") in controller.events
    assert set(strategy._nui_client.metadata) == METADATA_KEYS
    expected = (10_000.0 / 10) * (1 - 0.0005) / 100.0 * 0.5
    assert made_qty == [expected]
    assert len(submitted) == 1


def test_missing_tracker_and_controller_still_blocks_before_sizing(
    monkeypatch,
) -> None:
    strategy = _bare_strategy()
    strategy._regime_tracker = None
    strategy._regime_controller = None
    strategy._regime_snapshot = None
    strategy._fake_cache = FakeCache(
        instrument=SimpleNamespace(
            make_qty=lambda value: pytest.fail("quantity calculated")
        )
    )
    strategy._fake_order_factory = SimpleNamespace(
        market=lambda **kwargs: pytest.fail("order created")
    )
    strategy._sl_size_mult = lambda canon: 1.0
    monkeypatch.setenv("FUTURES_DEFAULT_MARGIN_TYPE", "ISOLATED")

    def missing_client():
        raise RuntimeError("not configured")

    monkeypatch.setattr(s8, "get_futures_risk_client", missing_client)

    strategy._open_position("ETH", SimpleNamespace(close=100.0, ts_event=123))

    assert strategy._regime_tracker is None
    assert strategy._regime_controller is None
    assert strategy._regime_snapshot.state == "D"
    assert strategy._regime_snapshot.target_leverage == 1


def test_exit_remains_callable_when_regime_and_accounting_are_unavailable() -> None:
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
    )

    policy = parse_capital_policy(
        {
            "pool": "binance_usdtm_futures",
            "allocation_pct": None,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {
                "mode": "equal_max_open_trade_fraction",
                "fraction": None,
            },
        }
    )

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        strategy = _bare_strategy()
        position = SimpleNamespace(quantity=2, id="POS")
        strategy._fake_cache = SimpleNamespace(positions_open=lambda **kwargs: [position])
        order = SimpleNamespace(client_order_id=SimpleNamespace(value="EXIT"))
        strategy._fake_order_factory = SimpleNamespace(market=lambda **kwargs: order)
        registered: list[object] = []
        submitted: list[object] = []
        strategy.register_pending_exit = lambda *args: registered.append(args)
        strategy.submit_order = lambda *args, **kwargs: submitted.append((args, kwargs))
        strategy._positions["ETH"] = 100.0
        strategy._peak = {"ETH": 101.0}
        strategy._entry_ts["ETH"] = 1
        strategy._regime_setup_error = "missing credentials"

        strategy._close_position("ETH", SimpleNamespace(), reason="test")

        assert registered
        assert submitted
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_on_stop_closes_controller_before_signal_queue(monkeypatch) -> None:
    events: list[str] = []
    strategy = _bare_strategy()
    strategy._regime_controller = FakeController(events=events)

    class Queue(dict):
        def clear(self):
            events.append("clear")
            super().clear()

    strategy._signal_queue = Queue({1: [object()]})

    strategy.on_stop()

    assert events == ["close", "clear"]
