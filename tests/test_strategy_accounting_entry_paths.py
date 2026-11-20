from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest


def _capital_policy(pool: str = "binance_usdtm_futures", mode: str = "signal_weighted"):
    from strategies.shared.capital_policy import parse_capital_policy

    return parse_capital_policy(
        {
            "pool": pool,
            "allocation_pct": None,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {
                "mode": mode,
                "fraction": "0.25" if mode == "fixed_fraction" else None,
            },
        }
    )


class _Client:
    def __init__(self, snapshot=None, *, result=True, intent_error=None):
        self.snapshot = snapshot
        self.result = result
        self.intent_error = intent_error
        self.reads = []
        self.intents = []
        self.reservation_writes = []
        self.claim_writes = []
        self.lease_writes = []

    def read_strategy_capital_snapshot(self, *, pool):
        self.reads.append(pool)
        return self.snapshot

    def record_strategy_entry_intent(self, **kwargs):
        self.intents.append(kwargs)
        if self.intent_error is not None:
            raise self.intent_error
        return self.result

    def reserve_strategy_capital(self, **kwargs):
        self.reservation_writes.append(kwargs)

    def activate_strategy_instrument_claim(self, **kwargs):
        self.claim_writes.append(kwargs)

    def authorize_symbol_risk_configuration(self, **kwargs):
        self.lease_writes.append(kwargs)


class _Log:
    def __init__(self):
        self.messages = []

    def warning(self, message):
        self.messages.append(str(message))


def _strategy(client):
    return SimpleNamespace(
        _nui_client=client,
        cfg=SimpleNamespace(nui_strategy_id="strategy-a"),
        id="Strategy-A-001",
        log=_Log(),
    )


def _configure(
    *, accounting_mode="shadow", runtime_mode="demo", policy=None,
    reservation_mode="off",
):
    from strategies.shared.strategy_capital import configure_strategy_capital_runtime

    configure_strategy_capital_runtime(
        accounting_mode=accounting_mode,
        runtime_mode=runtime_mode,
        policy=policy or _capital_policy(),
        reservation_mode=reservation_mode,
    )


@pytest.fixture(autouse=True)
def _isolate_capital_runtime():
    _configure(accounting_mode="off", runtime_mode="dry", policy=_capital_policy())
    yield
    _configure(accounting_mode="off", runtime_mode="dry", policy=_capital_policy())


def test_decimal_shadow_basis_compares_without_changing_current_desired_capital():
    from strategies.shared.strategy_capital import compare_strategy_capital_basis

    _configure()
    client = _Client({"frozen_allocated_budget": Decimal("900.123456789")})
    result = compare_strategy_capital_basis(
        _strategy(client),
        current_basis=Decimal("500.333333333"),
        current_desired_capital=Decimal("25.01666666665"),
        shadow_multiplier=Decimal("0.05"),
    )

    assert result.current_desired_capital == Decimal("25.01666666665")
    assert result.frozen_allocated_budget == Decimal("900.123456789")
    assert result.shadow_desired_capital == Decimal("45.00617283945")
    assert result.delta == Decimal("19.98950617280")
    assert client.reads == ["binance_usdtm_futures"]
    assert all(isinstance(value, Decimal) for value in (
        result.current_basis,
        result.current_desired_capital,
        result.frozen_allocated_budget,
        result.shadow_desired_capital,
        result.delta,
    ))


def test_off_and_simulation_modes_preserve_legacy_behavior_without_accounting_reads():
    from strategies.shared.strategy_capital import compare_strategy_capital_basis

    client = _Client({"frozen_allocated_budget": Decimal("999")})
    strategy = _strategy(client)
    for accounting_mode, runtime_mode in (("off", "demo"), ("shadow", "dry")):
        _configure(accounting_mode=accounting_mode, runtime_mode=runtime_mode)
        result = compare_strategy_capital_basis(
            strategy,
            current_basis=Decimal("100"),
            current_desired_capital=Decimal("10"),
            shadow_multiplier=Decimal("0.1"),
        )
        assert result.current_desired_capital == Decimal("10")
        assert result.frozen_allocated_budget is None
    assert client.reads == []


def test_off_entry_intent_skips_malformed_inputs_and_publishes_nothing():
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure(accounting_mode="off", runtime_mode="demo")
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    strategy = _strategy(client)

    assert record_shadow_entry_intent(
        strategy,
        client_order_id="OFF-MALFORMED",
        instrument_id="ETHUSDT-PERP.BINANCE",
        side="BUY",
        position_side="LONG",
        desired_quantity=object(),
        price_evidence=Decimal("NaN"),
        price_evidence_source="unused",
        current_basis=object(),
        current_desired_capital=Decimal("Infinity"),
        shadow_multiplier=object(),
        leverage=object(),
        margin_mode=object(),
    ) is False
    assert client.reads == []
    assert client.intents == []
    assert client.reservation_writes == []
    assert client.claim_writes == []
    assert client.lease_writes == []
    assert not hasattr(strategy, "_strategy_capital_snapshot")
    assert strategy.log.messages == []


def test_shadow_intent_uses_exact_client_contract_and_never_resizes_quantity():
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure()
    client = _Client({"frozen_allocated_budget": Decimal("800")})
    strategy = _strategy(client)
    original_quantity = Decimal("1.23456789")

    recorded = record_shadow_entry_intent(
        strategy,
        client_order_id="S6-ORDER-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="BUY",
        position_side="LONG",
        desired_quantity=original_quantity,
        price_evidence=Decimal("60000.123456"),
        price_evidence_source="strategy_entry_price",
        current_basis=Decimal("500"),
        current_desired_capital=Decimal("50"),
        shadow_multiplier=Decimal("0.1"),
        leverage=Decimal("3"),
        margin_mode="ISOLATED",
    )

    assert recorded is True
    assert len(client.intents) == 1
    intent = client.intents[0]
    assert intent["request_id"] == "S6-ORDER-1"
    assert intent["desired_quantity"] == original_quantity
    assert intent["desired_notional"] == original_quantity * Decimal("60000.123456")
    assert intent["desired_capital"] == Decimal("50")
    assert intent["leverage"] == Decimal("3")
    assert intent["margin_mode"] == "ISOLATED"
    assert intent["intent_config_hash"] == _capital_policy().policy_hash
    assert "reservation" not in intent
    assert "claim" not in intent


def test_missing_futures_leverage_evidence_is_durably_recorded_as_unknown():
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure()
    client = _Client({"frozen_allocated_budget": Decimal("800")})
    strategy = _strategy(client)
    recorded = record_shadow_entry_intent(
        strategy,
        client_order_id="S3-ORDER-1",
        instrument_id="ETHUSDT-PERP.BINANCE",
        side="BUY",
        position_side="LONG",
        desired_quantity=Decimal("1"),
        price_evidence=Decimal("2500"),
        price_evidence_source="strategy_bar_close",
        current_basis=Decimal("100"),
        current_desired_capital=Decimal("10"),
        shadow_multiplier=Decimal("0.1"),
        leverage=None,
        margin_mode=None,
    )
    assert recorded is True
    assert len(client.intents) == 1
    assert client.intents[0]["leverage"] is None
    assert client.intents[0]["margin_mode"] is None


@pytest.mark.parametrize("malformed", ("900", 900.0, object()))
def test_malformed_authoritative_snapshot_is_diagnostic_and_entry_stays_nonblocking(malformed):
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure()
    client = _Client({"frozen_allocated_budget": malformed})
    strategy = _strategy(client)
    assert record_shadow_entry_intent(
        strategy,
        client_order_id="S6-MALFORMED",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="BUY",
        position_side="LONG",
        desired_quantity=Decimal("1"),
        price_evidence=Decimal("100"),
        price_evidence_source="strategy_entry_price",
        current_basis=Decimal("500"),
        current_desired_capital=Decimal("50"),
        shadow_multiplier=Decimal("0.1"),
        leverage=Decimal("3"),
        margin_mode="ISOLATED",
    ) is True
    assert len(client.intents) == 1
    assert any("snapshot" in message for message in strategy.log.messages)


def test_shadow_client_failure_is_nonblocking_and_does_not_change_inputs():
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure()
    client = _Client({"frozen_allocated_budget": Decimal("800")}, result=False)
    quantity = Decimal("2.5")
    assert record_shadow_entry_intent(
        _strategy(client),
        client_order_id="S6-ORDER-2",
        instrument_id="ETHUSDT-PERP.BINANCE",
        side="SELL",
        position_side="SHORT",
        desired_quantity=quantity,
        price_evidence=Decimal("2500"),
        price_evidence_source="strategy_entry_price",
        current_basis=Decimal("100"),
        current_desired_capital=Decimal("10"),
        shadow_multiplier=Decimal("0.1"),
        leverage=Decimal("2"),
        margin_mode="ISOLATED",
    ) is False
    assert quantity == Decimal("2.5")


@pytest.mark.parametrize(
    "malformed_field,malformed_value",
    (
        ("current_basis", Decimal("NaN")),
        ("desired_quantity", object()),
        ("price_evidence", Decimal("Infinity")),
        ("shadow_multiplier", object()),
        ("snapshot", object()),
    ),
)
def test_shadow_malformed_accounting_evidence_never_interrupts_real_s3_entry(
    monkeypatch, malformed_field, malformed_value
):
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    _configure()
    events, submitted = [], []
    snapshot_value = (
        malformed_value if malformed_field == "snapshot" else Decimal("800")
    )
    client = _Client({"frozen_allocated_budget": snapshot_value})
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S3-NONBLOCKING"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal("0.3"))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE",
            max_open_trades=10,
            initial_equity=400,
            position_id_prefix="S3-",
            nui_strategy_id="strategy-a",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument
        ),
        id="S3",
        _nui_client=client,
        log=_Log(),
        _positions={},
        _entry_sequence={},
        _sl_size_mult=lambda _: 0.6,
        order_factory=SimpleNamespace(
            market=lambda **kwargs: setattr(order, "quantity", kwargs["quantity"])
            or order
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"),
            submitted.append((args, kwargs)),
        ),
    )

    def malformed_record(*args, **kwargs):
        if malformed_field != "snapshot":
            kwargs[malformed_field] = malformed_value
        return record_shadow_entry_intent(*args, **kwargs)

    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(module, "get_strategy_equity", lambda _: 500)
    monkeypatch.setattr(module, "record_shadow_entry_intent", malformed_record)

    module.MacheteV8b_NT._open_position(
        strategy, "ETH", SimpleNamespace(close=100)
    )

    assert events == ["pending", "submit"]
    assert len(submitted) == 1
    assert submitted[0][0][0].quantity == Decimal("0.3")
    assert strategy._positions["ETH"] == 100
    assert strategy.log.messages


def _off_entry_observer(events, captured, observer_results):
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    def capture(*args, **kwargs):
        events.append("intent")
        captured.append(kwargs)
        result = record_shadow_entry_intent(*args, **kwargs)
        observer_results.append(result)
        return result

    return capture


def _assert_no_accounting_io(strategy, client):
    assert client.reads == []
    assert client.intents == []
    assert client.reservation_writes == []
    assert client.claim_writes == []
    assert client.lease_writes == []
    assert not hasattr(strategy, "_strategy_capital_snapshot")
    assert strategy.log.messages == []


def _assert_entry_parity(
    events, captured, observer_results, submitted, *, quantity, basis, capital,
    multiplier,
):
    assert events == ["intent", "pending", "submit"]
    assert len(captured) == 1
    assert observer_results == [False]
    assert len(submitted) == 1
    assert captured[0]["desired_quantity"] == Decimal(quantity)
    assert captured[0]["current_basis"] == Decimal(basis)
    assert captured[0]["current_desired_capital"] == Decimal(capital)
    assert captured[0]["shadow_multiplier"] == Decimal(multiplier)
    assert Decimal(str(submitted[0][0][0].quantity)) == Decimal(quantity)


@pytest.mark.parametrize(
    "module_name,owner_name,entry_name",
    (
        (
            "strategies.S3.S3_MacheteV8b_Binance.MacheteV8b_NT",
            "MacheteV8b_NT",
            "_open_position",
        ),
        (
            "strategies.S4.S4_RalliV1_Binance.RalliV1_NT",
            None,
            "_prepare_accounted_entry_order",
        ),
        (
            "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT",
            None,
            "_prepare_accounted_entry_order",
        ),
        (
            "strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT",
            "AdaptiveTrendV11_NTStrategy",
            "_submit_entry",
        ),
        (
            "strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT",
            "ElliotV5HO_NT",
            "_open_position",
        ),
        (
            "strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT",
            "Newstrategy4dcaCTL_NTStrategy",
            "_open_position",
        ),
    ),
)
def test_task47_entry_paths_bind_one_pre_evidence_id_to_intent_and_fallback(
    module_name,
    owner_name,
    entry_name,
):
    import importlib

    module = importlib.import_module(module_name)
    owner = module if owner_name is None else getattr(module, owner_name)
    source = inspect.getsource(getattr(owner, entry_name))
    reservation_source = source[source.index("configured_capital_reservation_mode()") :]

    assert reservation_source.count("generate_client_order_id()") == 1
    assert reservation_source.index("generate_client_order_id()") < (
        reservation_source.index("read_fixed_capital_authority(")
    )
    assert reservation_source.count("client_order_id=client_order_id") == 1
    assert "desired_quantity=Decimal(str(submitted" in reservation_source
    assert "evaluated_qty" not in reservation_source


def test_s3_real_entry_seam_uses_strategy_local_equity_not_shared_account(
    monkeypatch,
):
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module

    _configure(accounting_mode="off", runtime_mode="demo")
    events, captured, observer_results, submitted = [], [], [], []
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S3-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: value)
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(venue="BINANCE", max_open_trades=10, initial_equity=400, position_id_prefix="S3-", nui_strategy_id="strategy-a"),
        cache=SimpleNamespace(positions_open=lambda **_: [], instrument=lambda _: instrument),
        portfolio=SimpleNamespace(net_liquidation_value=lambda _: 500),
        id="S3",
        _nui_client=client,
        log=_Log(),
        _positions={},
        _entry_sequence={},
        _sl_size_mult=lambda _: 0.6,
        order_factory=SimpleNamespace(
            market=lambda **kwargs: setattr(order, "quantity", kwargs["quantity"]) or order
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (events.append("submit"), submitted.append((args, kwargs))),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(module, "get_strategy_equity", lambda _: 400)
    monkeypatch.setattr(
        module, "record_shadow_entry_intent",
        _off_entry_observer(events, captured, observer_results),
    )
    module.MacheteV8b_NT._open_position(strategy, "ETH", SimpleNamespace(close=100))
    _assert_entry_parity(
        events, captured, observer_results, submitted,
        quantity="0.24", basis="400", capital="24.00", multiplier="0.06",
    )
    _assert_no_accounting_io(strategy, client)
    assert captured[0]["leverage"] is None and captured[0]["margin_mode"] is None


def test_s3_enforce_uses_observed_risk_fixed_basis_and_exact_route(monkeypatch):
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module

    events, submitted = [], []
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S3-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE", max_open_trades=10, initial_equity=400,
            position_id_prefix="S3-", nui_strategy_id="strategy-a",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument,
        ),
        portfolio=SimpleNamespace(net_liquidation_value=lambda _: 500),
        id="S3",
        _nui_client=object(),
        log=_Log(),
        _positions={},
        _entry_sequence={},
        _sl_size_mult=lambda _: 0.6,
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    prepared = SimpleNamespace(
        mode="enforce", submitted_quantity=Decimal("0.6"),
        authorization={"eligible": True}, desired_leverage=Decimal("7"),
        desired_margin_type="ISOLATED",
    )
    route = SimpleNamespace(
        submitted_quantity=Decimal("0.6"),
        params={"accounting": {"request_id": "S3-CID"}},
    )
    captured = {}

    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(module, "configured_futures_risk_target", lambda *_: None)
    monkeypatch.setattr(
        module, "get_symbol_configs",
        lambda symbol: events.append("risk_read") or [
            SimpleNamespace(symbol=symbol, leverage=7, margin_type="ISOLATED")
        ],
    )
    monkeypatch.setattr(
        module, "read_fixed_capital_authority",
        lambda *_: events.append("authority") or authority,
    )

    def size(**kwargs):
        events.append("size")
        captured["size"] = kwargs
        return SimpleNamespace(
            desired_capital=Decimal("60.00"), quantity=Decimal("0.6"),
        )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured["prepare"] = kwargs
        return prepared

    def authorize(*args, **kwargs):
        events.append("authorize")
        captured["authorize"] = kwargs
        return route

    monkeypatch.setattr(module, "fixed_capital_quantity_to_step", size)
    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(module, "authorize_fixed_capital_route", authorize)
    monkeypatch.setattr(module, "configured_fixed_capital_owner_instance_id", lambda _: "owner-uuid")
    monkeypatch.setattr(module, "prove_fenced_symbol_config", lambda **kwargs: kwargs)

    module.MacheteV8b_NT._open_position(strategy, "ETH", SimpleNamespace(close=100))

    assert events == [
        "authority", "size", "risk_read", "prepare", "authorize", "pending", "submit",
    ]
    assert captured["size"]["fixed_basis"] == Decimal("1000")
    assert captured["size"]["multiplier"] == Decimal("0.06")
    assert captured["prepare"]["desired_quantity"] == Decimal("0.6")
    assert captured["prepare"]["authority"] is authority
    assert captured["prepare"]["leverage"] == Decimal("7")
    assert captured["prepare"]["margin_mode"] == "ISOLATED"
    assert order.created_with["client_order_id"] is order.client_order_id
    assert order.quantity == Decimal("0.6")
    assert submitted[0][1]["params"] == route.params


@pytest.mark.parametrize(
    "failure_phase",
    ("none", "before_seam", "after_seam", "intent_false", "intent_raise"),
)
def test_s3_observe_evaluates_observed_risk_once_and_submits_local_quantity(
    monkeypatch,
    failure_phase,
):
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module

    events, submitted, captured = [], [], {}
    real_prepare = module.prepare_fixed_capital_entry
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S3-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE", max_open_trades=10, initial_equity=400,
            position_id_prefix="S3-", nui_strategy_id="strategy-a",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument,
        ),
        portfolio=SimpleNamespace(net_liquidation_value=lambda _: 500),
        id="S3", _nui_client=object(), log=_Log(), _positions={},
        _entry_sequence={}, _sl_size_mult=lambda _: 0.6,
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    intent_client = None
    if failure_phase in {"before_seam", "intent_false", "intent_raise"}:
        _configure(reservation_mode="observe")
        intent_client = _Client(
            result=failure_phase != "intent_false",
            intent_error=(
                RuntimeError("intent persistence unavailable")
                if failure_phase == "intent_raise" else None
            ),
        )
        strategy._nui_client = intent_client

    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    monkeypatch.setattr(module, "configured_futures_risk_target", lambda *_: None)
    monkeypatch.setattr(
        module, "get_symbol_configs",
        lambda symbol: events.append("risk_read") or [
            SimpleNamespace(symbol=symbol, leverage=7, margin_type="ISOLATED")
        ],
    )
    def read_authority(*_):
        events.append("authority")
        if failure_phase == "before_seam":
            raise RuntimeError("authority read unavailable")
        return authority

    monkeypatch.setattr(module, "read_fixed_capital_authority", read_authority)
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("60"), quantity=Decimal("0.6"),
        ),
    )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        if intent_client is not None:
            return real_prepare(*args, **kwargs)
        if failure_phase == "after_seam":
            raise RuntimeError("post-intent evidence unavailable")
        return SimpleNamespace(mode="observe")

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: pytest.fail("observe must not authorize a route"),
    )

    module.MacheteV8b_NT._open_position(strategy, "ETH", SimpleNamespace(close=100))

    expected = ["authority"]
    if failure_phase != "before_seam":
        expected += ["size", "risk_read"]
    expected += ["prepare"]
    expected += ["pending", "submit"]
    assert events == expected
    assert captured["client_order_id"] == order.client_order_id.value
    assert captured["desired_quantity"] == Decimal("0.24")
    assert captured["desired_capital"] == Decimal("24.00")
    assert captured["desired_quantity"] * captured["price_evidence"] == (
        Decimal(str(order.quantity)) * Decimal("100")
    )
    assert captured["authority"] is (
        None if failure_phase == "before_seam" else authority
    )
    assert captured["leverage"] == (
        None if failure_phase == "before_seam" else Decimal("7")
    )
    assert captured["margin_mode"] == (
        None if failure_phase == "before_seam" else "ISOLATED"
    )
    if intent_client is not None:
        assert len(intent_client.intents) == 1
        intent = intent_client.intents[0]
        assert intent["client_order_id"] == order.client_order_id.value
        assert intent["desired_quantity"] == Decimal("0.24")
        assert intent["desired_notional"] == Decimal("24.00")
        assert intent["authority_epoch_id"] is None
    assert order.created_with["client_order_id"] is order.client_order_id
    assert order.quantity == Decimal("0.24")
    assert submitted[0][1]["params"] is None


@pytest.mark.parametrize(
    "snapshot",
    (
        None,
        {
            "pool_key": "binance_usdtm_futures",
            "epoch_id": "00000000-0000-0000-0000-000000000001",
            "epoch_state": "ACTIVE",
            "pool_eligibility": "ELIGIBLE",
            "allocation_version": 3,
            "allocation_config_hash": "allocation-hash",
            "activation_state": "ACTIVE",
            "allocation_pct": Decimal("10.000000000000000000"),
            "opening_allocation": Decimal("100.000000000000000000"),
            "approved_capital_transfers": Decimal("0E-18"),
            "frozen_allocated_budget": Decimal("100.000000000000000000"),
            "allocation_basis": "FIXED_AMOUNT",
            "capital_adjustment_version": 0,
            "capital_adjustment_hash": None,
            "realized_wallet": Decimal("107.250000000000000000"),
            "held_quantity": Decimal("7.000000000000000000"),
            "committed_quantity": Decimal("3.000000000000000000"),
            "physical_headroom": Decimal("97.250000000000000000"),
            "max_deployable": Decimal("97.250000000000000000"),
            "source_fresh_at": datetime.now(timezone.utc) - timedelta(minutes=1),
            "block_reason": None,
        },
    ),
    ids=("missing", "stale"),
)
def test_s3_real_enforce_missing_or_stale_authority_reads_once_and_denies(
    monkeypatch,
    snapshot,
):
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        bind_fixed_capital_entry_authority,
        configure_strategy_capital_runtime,
    )

    client = _Client(snapshot)
    submitted = []
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE",
            max_open_trades=10,
            initial_equity=400,
            position_id_prefix="S3-",
            nui_strategy_id="strategy-a",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [],
            instrument=lambda _: instrument,
        ),
        portfolio=SimpleNamespace(net_liquidation_value=lambda _: 500),
        id="S3",
        _nui_client=client,
        log=_Log(),
        _positions={},
        _entry_sequence={},
        _sl_size_mult=lambda _: 0.6,
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: SimpleNamespace(value="S3-DENIED"),
            market=lambda **kwargs: pytest.fail("invalid authority created an order"),
        ),
        register_pending_entry=lambda *args: pytest.fail(
            "invalid authority registered pending state"
        ),
        submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
    )

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=_capital_policy(),
        )
        bind_fixed_capital_entry_authority(
            strategy=strategy,
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={"ETHUSDT": 7},
            futures_margin_types={"ETHUSDT": "ISOLATED"},
            futures_default_margin_type=None,
        )
        monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

        module.MacheteV8b_NT._open_position(
            strategy,
            "ETH",
            SimpleNamespace(close=100),
        )

        assert client.reads == ["binance_usdtm_futures"]
        assert client.intents == []
        assert submitted == []
        assert strategy._positions == {}
        assert strategy._entry_sequence == {}
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_s3_forced_exit_submits_when_accounting_authority_is_unavailable():
    from strategies.S3.S3_MacheteV8b_Binance import MacheteV8b_NT as module
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
    )

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=_capital_policy(),
        )
        position = SimpleNamespace(quantity=Decimal("0.4"), id="S3-POS")
        order = SimpleNamespace(client_order_id=SimpleNamespace(value="S3-EXIT"))
        submitted = []
        strategy = SimpleNamespace(
            cfg=SimpleNamespace(venue="BINANCE"),
            id="S3",
            cache=SimpleNamespace(positions_open=lambda **kwargs: [position]),
            order_factory=SimpleNamespace(market=lambda **kwargs: order),
            register_pending_exit=lambda *args: None,
            submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
        )

        module.MacheteV8b_NT._close_position(
            strategy,
            "ETH",
            SimpleNamespace(close=95),
            reason="forced_exit",
        )

        assert len(submitted) == 1
        assert submitted[0][0][0] is order
        assert submitted[0][1]["position_id"] == position.id
    finally:
        _reset_strategy_capital_runtime_for_tests()


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name",
    (
        (
            "strategies.S4.S4_RalliV1_Binance.RalliV1_NT",
            "RalliV1_NTStrategy",
            "bar_count_5m",
        ),
        (
            "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT",
            "ElliotV5HO_30m_NTStrategy",
            "bar_count_30m",
        ),
    ),
)
def test_s4_s5_protective_exits_submit_when_accounting_authority_is_unavailable(
    monkeypatch,
    module_name,
    class_name,
    bar_count_name,
):
    import importlib

    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
    )

    module = importlib.import_module(module_name)
    strategy_class = getattr(module, class_name)
    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=_capital_policy(),
        )
        instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
        state_values = {
            "instrument_id": instrument_id,
            "entry_price": 100.0,
            "entry_bar_count": 2,
            "position_id": "PID",
            bar_count_name: 12,
        }
        if class_name == "RalliV1_NTStrategy":
            state_values["entry_tag"] = "tag"
        else:
            state_values["peak_price"] = 101.0
        state = SimpleNamespace(**state_values)
        position = SimpleNamespace(is_closed=False, quantity=Decimal("0.4"))
        order = SimpleNamespace(client_order_id=SimpleNamespace(value="EXIT"))
        registered = []
        submitted = []
        strategy = SimpleNamespace(
            cfg=SimpleNamespace(paper_mode=False, dry_run=False),
            cache=SimpleNamespace(position=lambda position_id: position),
            order_factory=SimpleNamespace(market=lambda **kwargs: order),
            register_pending_exit=lambda *args: registered.append(args),
            submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
        )
        monkeypatch.setattr(module, "cancel_hard_floor_stop", lambda **kwargs: None)

        strategy_class._close_position(
            strategy,
            "ETH",
            state,
            reason="protective_stop",
            exit_price=95.0,
        )

        assert registered
        assert len(submitted) == 1
        assert submitted[0][0][0] is order
        assert state.entry_price is None
        assert state.position_id is None
    finally:
        _reset_strategy_capital_runtime_for_tests()


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name,expected_quantity",
    (
        ("strategies.S4.S4_RalliV1_Binance.RalliV1_NT", "RalliV1_NTStrategy", "bar_count_5m", "0.3996"),
        ("strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT", "ElliotV5HO_30m_NTStrategy", "bar_count_30m", "0.3996"),
    ),
)
def test_s4_s5_real_entry_seams_preserve_quantity_basis_and_ordering(
    monkeypatch, module_name, class_name, bar_count_name, expected_quantity
):
    import importlib

    module = importlib.import_module(module_name)
    _configure(accounting_mode="off", runtime_mode="demo")
    events, captured, observer_results, submitted = [], [], [], []
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="CID"))
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"), __str__=lambda self: "ETHUSDT-PERP.BINANCE")
    instrument = SimpleNamespace(make_qty=lambda value: value)
    state = SimpleNamespace(
        instrument_id=instrument_id,
        entry_price=None,
        entry_tag="",
        peak_price=None,
        entry_bar_count=0,
        entry_sequence=0,
        position_id=None,
        **{bar_count_name: 12},
    )
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(paper_mode=False, dry_run=False, initial_equity=400, max_open_trades=10, fee=0.001, position_id_prefix="PX-", nui_strategy_id="strategy-a"),
        cache=SimpleNamespace(instrument=lambda _: instrument),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        id="strategy",
        _nui_client=client,
        log=_Log(),
        order_factory=SimpleNamespace(
            market=lambda **kwargs: setattr(order, "quantity", kwargs["quantity"]) or order
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (events.append("submit"), submitted.append((args, kwargs))),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(
        module, "record_shadow_entry_intent",
        _off_entry_observer(events, captured, observer_results),
    )
    getattr(getattr(module, class_name), "_open_position")(
        strategy, "ETH", state, entry_tag="tag", entry_price=100
    )
    _assert_entry_parity(
        events, captured, observer_results, submitted,
        quantity=expected_quantity, basis="400", capital="39.9600", multiplier="0.0999",
    )
    _assert_no_accounting_io(strategy, client)
    assert captured[0]["leverage"] is None and captured[0]["margin_mode"] is None


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name",
    (
        ("strategies.S4.S4_RalliV1_Binance.RalliV1_NT", "RalliV1_NTStrategy", "bar_count_5m"),
        ("strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT", "ElliotV5HO_30m_NTStrategy", "bar_count_30m"),
    ),
)
def test_s4_s5_enforce_authorizes_before_state_and_submits_exact_route(
    monkeypatch, module_name, class_name, bar_count_name,
):
    import importlib

    module = importlib.import_module(module_name)
    events, submitted, captured = [], [], {}
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="CID"))
    instrument_id = SimpleNamespace(
        symbol=SimpleNamespace(value="ETHUSDT-PERP"),
        __str__=lambda self: "ETHUSDT-PERP.BINANCE",
    )
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    state = SimpleNamespace(
        instrument_id=instrument_id, entry_price=None, entry_tag="",
        peak_price=None, entry_bar_count=0, entry_sequence=0, position_id=None,
        **{bar_count_name: 12},
    )
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False, dry_run=False, initial_equity=400,
            max_open_trades=10, fee=0.001, position_id_prefix="PX-",
        ),
        cache=SimpleNamespace(instrument=lambda _: instrument),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        id="strategy", _nui_client=object(), log=_Log(),
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs), order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    prepared = SimpleNamespace(
        mode="enforce", desired_leverage=Decimal("5"),
        desired_margin_type="ISOLATED",
    )
    route = SimpleNamespace(
        submitted_quantity=Decimal("0.999"),
        params={"accounting": {"request_id": "CID"}},
    )

    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(module, "configured_futures_risk_target", lambda *_: None)
    monkeypatch.setattr(
        module, "get_symbol_configs",
        lambda symbol: events.append("risk_read") or [
            SimpleNamespace(symbol=symbol, leverage=5, margin_type="ISOLATED")
        ],
    )
    monkeypatch.setattr(
        module, "read_fixed_capital_authority",
        lambda *_: events.append("authority") or authority,
    )
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("99.9"), quantity=Decimal("0.999"),
        ),
    )
    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        return prepared

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: events.append("authorize") or route,
    )
    monkeypatch.setattr(module, "configured_fixed_capital_owner_instance_id", lambda _: "owner")
    monkeypatch.setattr(module, "prove_fenced_symbol_config", lambda **kwargs: kwargs)
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    getattr(getattr(module, class_name), "_open_position")(
        strategy, "ETH", state, entry_tag="tag", entry_price=100,
    )

    assert events == [
        "authority", "size", "risk_read", "prepare", "authorize", "pending", "submit",
    ]
    assert state.entry_price == 100
    if class_name == "RalliV1_NTStrategy":
        assert state.entry_tag == "tag"
    assert state.entry_sequence == 1
    assert state.position_id == "PID"
    assert order.quantity == Decimal("0.999")
    assert submitted[0][1]["params"] == route.params
    assert captured["authority"] is authority


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name",
    (
        ("strategies.S4.S4_RalliV1_Binance.RalliV1_NT", "RalliV1_NTStrategy", "bar_count_5m"),
        ("strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT", "ElliotV5HO_30m_NTStrategy", "bar_count_30m"),
    ),
)
@pytest.mark.parametrize(
    "failure_phase",
    ("none", "before_seam", "after_seam", "intent_false", "intent_raise"),
)
def test_s4_s5_observe_evaluates_observed_risk_once_and_submits_legacy_quantity(
    monkeypatch, module_name, class_name, bar_count_name, failure_phase,
):
    import importlib

    module = importlib.import_module(module_name)
    events, submitted, captured = [], [], {}
    real_prepare = module.prepare_fixed_capital_entry
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="CID"))
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    state = SimpleNamespace(
        instrument_id=instrument_id, entry_price=None, entry_tag="",
        peak_price=None, entry_bar_count=0, entry_sequence=0, position_id=None,
        **{bar_count_name: 12},
    )
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False, dry_run=False, initial_equity=400,
            max_open_trades=10, fee=0.001, position_id_prefix="PX-",
        ),
        cache=SimpleNamespace(instrument=lambda _: instrument),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    intent_client = None
    if failure_phase in {"before_seam", "intent_false", "intent_raise"}:
        _configure(reservation_mode="observe")
        intent_client = _Client(
            result=failure_phase != "intent_false",
            intent_error=(
                RuntimeError("intent persistence unavailable")
                if failure_phase == "intent_raise" else None
            ),
        )
        strategy._nui_client = intent_client
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    monkeypatch.setattr(module, "configured_futures_risk_target", lambda *_: None)
    monkeypatch.setattr(
        module, "get_symbol_configs",
        lambda symbol: events.append("risk_read") or [
            SimpleNamespace(symbol=symbol, leverage=5, margin_type="ISOLATED")
        ],
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    def read_authority(*_):
        events.append("authority")
        if failure_phase == "before_seam":
            raise RuntimeError("authority read unavailable")
        return authority

    monkeypatch.setattr(module, "read_fixed_capital_authority", read_authority)
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("99.9"), quantity=Decimal("0.999"),
        ),
    )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        if intent_client is not None:
            return real_prepare(*args, **kwargs)
        if failure_phase == "after_seam":
            raise RuntimeError("post-intent evidence unavailable")
        return SimpleNamespace(mode="observe")

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: pytest.fail("observe must not authorize a route"),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    getattr(getattr(module, class_name), "_open_position")(
        strategy, "ETH", state, entry_tag="tag", entry_price=100,
    )

    expected = ["authority"]
    if failure_phase != "before_seam":
        expected += ["size", "risk_read"]
    expected += ["prepare"]
    expected += ["pending", "submit"]
    assert events == expected
    assert captured["client_order_id"] == order.client_order_id.value
    assert captured["desired_quantity"] == Decimal("0.3996")
    assert captured["desired_capital"] == Decimal("39.9600")
    assert captured["desired_quantity"] * captured["price_evidence"] == (
        Decimal(str(order.quantity)) * Decimal("100")
    )
    assert captured["authority"] is (
        None if failure_phase == "before_seam" else authority
    )
    assert captured["leverage"] == (
        None if failure_phase == "before_seam" else Decimal("5")
    )
    assert captured["margin_mode"] == (
        None if failure_phase == "before_seam" else "ISOLATED"
    )
    if intent_client is not None:
        assert len(intent_client.intents) == 1
        intent = intent_client.intents[0]
        assert intent["client_order_id"] == order.client_order_id.value
        assert intent["desired_quantity"] == Decimal("0.3996")
        assert intent["desired_notional"] == Decimal("39.9600")
        assert intent["authority_epoch_id"] is None
    assert order.created_with["client_order_id"] is order.client_order_id
    assert order.quantity == Decimal("0.3996")
    assert submitted[0][1]["params"] is None


@pytest.mark.parametrize(
    "module_name",
    (
        "strategies.S4.S4_RalliV1_Binance.RalliV1_NT",
        "strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT",
    ),
)
def test_s4_s5_order_construction_failure_is_not_retried(monkeypatch, module_name):
    import importlib

    module = importlib.import_module(module_name)
    client_order_id = SimpleNamespace(value="STABLE-CID")
    market_calls = []

    def market(**kwargs):
        market_calls.append(kwargs)
        raise RuntimeError("order factory unavailable")

    strategy = SimpleNamespace(
        cfg=SimpleNamespace(initial_equity=400),
        _nui_client=object(),
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: client_order_id,
            market=market,
        ),
    )
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))

    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    monkeypatch.setattr(module, "read_fixed_capital_authority", lambda *_: None)
    monkeypatch.setattr(
        module,
        "configured_futures_risk_target",
        lambda *_: SimpleNamespace(leverage=Decimal("3"), margin_mode="ISOLATED"),
    )
    monkeypatch.setattr(
        module,
        "prepare_fixed_capital_entry",
        lambda *args, **kwargs: SimpleNamespace(mode="observe"),
    )

    with pytest.raises(RuntimeError, match="order factory unavailable"):
        module._prepare_accounted_entry_order(
            strategy,
            instrument_id=instrument_id,
            instrument=instrument,
            legacy_quantity=Decimal("0.4"),
            price=100,
            multiplier=Decimal("0.1"),
        )

    assert len(market_calls) == 1
    assert market_calls[0]["client_order_id"] is client_order_id


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name",
    (
        ("strategies.S4.S4_RalliV1_Binance.RalliV1_NT", "RalliV1_NTStrategy", "bar_count_5m"),
        ("strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT", "ElliotV5HO_30m_NTStrategy", "bar_count_30m"),
    ),
)
def test_s4_s5_enforce_refusal_leaves_no_ghost_state(
    monkeypatch, module_name, class_name, bar_count_name,
):
    import importlib

    module = importlib.import_module(module_name)
    state = SimpleNamespace(
        instrument_id="ETHUSDT-PERP.BINANCE",
        entry_price=None, entry_tag="", peak_price=None,
        entry_bar_count=0, entry_sequence=7, position_id=None,
        **{bar_count_name: 12},
    )
    submitted = []
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False, dry_run=False, initial_equity=400,
            max_open_trades=10, fee=0.001, position_id_prefix="PX-",
        ),
        cache=SimpleNamespace(
            instrument=lambda _: SimpleNamespace(make_qty=lambda value: value),
        ),
        submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
    )
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(module, "_prepare_accounted_entry_order", lambda *args, **kwargs: None)

    getattr(getattr(module, class_name), "_open_position")(
        strategy, "ETH", state, entry_tag="tag", entry_price=100,
    )

    assert submitted == []
    assert state.entry_price is None
    assert state.entry_tag == ""
    assert state.peak_price is None
    assert state.entry_bar_count == 0
    assert state.entry_sequence == 7
    assert state.position_id is None


@pytest.mark.parametrize(
    "module_name,class_name,bar_count_name",
    (
        ("strategies.S4.S4_RalliV1_Binance.RalliV1_NT", "RalliV1_NTStrategy", "bar_count_5m"),
        ("strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT", "ElliotV5HO_30m_NTStrategy", "bar_count_30m"),
    ),
)
def test_s4_s5_enforce_synchronous_submit_failure_restores_state_and_pending(
    monkeypatch, module_name, class_name, bar_count_name,
):
    import importlib

    module = importlib.import_module(module_name)
    strategy_class = getattr(module, class_name)
    order = SimpleNamespace(
        client_order_id=SimpleNamespace(value="CID"), quantity=Decimal("1"),
    )
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
    state = SimpleNamespace(
        instrument_id=instrument_id,
        entry_price=None, entry_tag="", peak_price=None,
        entry_bar_count=0, entry_sequence=7, position_id=None,
        **{bar_count_name: 12},
    )
    pending = {}
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False, dry_run=False, initial_equity=400,
            max_open_trades=10, fee=0.001, position_id_prefix="PX-",
        ),
        cache=SimpleNamespace(
            instrument=lambda _: SimpleNamespace(make_qty=lambda value: value),
        ),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        _states={"ETH": state},
        _pending_entry_ctx=pending,
        register_pending_entry=lambda coid, meta: pending.__setitem__(coid, meta),
        clear_pending_order=lambda coid: pending.pop(coid, None),
        submit_order=lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("synchronous submit failure")
        ),
    )
    strategy._on_entry_rejected = lambda coid, **kwargs: (
        strategy_class._on_entry_rejected(strategy, coid, **kwargs)
    )
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module,
        "_prepare_accounted_entry_order",
        lambda *args, **kwargs: (order, {"accounting": {"request_id": "CID"}}),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    strategy_class._open_position(
        strategy, "ETH", state, entry_tag="tag", entry_price=100,
    )

    assert pending == {}
    assert state.entry_price is None
    assert state.entry_tag == ""
    assert state.peak_price is None
    assert state.entry_bar_count == 0
    assert state.entry_sequence == 8
    assert state.position_id is None


def test_s6_real_entry_seam_preserves_quantity_basis_and_ordering(monkeypatch):
    from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance import AdaptiveTrendV11_NT as module

    _configure(accounting_mode="off", runtime_mode="demo")
    events, captured, observer_results, submitted = [], [], [], []
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    order = SimpleNamespace(client_order_id="S6-CID")
    strategy = SimpleNamespace(
        _instrument_ids={"ETH": "ETHUSDT-PERP.BINANCE"},
        _recovery_complete=True,
        cache=SimpleNamespace(instrument=lambda _: object()),
        _cfg=SimpleNamespace(mark_price_enabled=True, margin_buffer_pct=0.05, dry_run=False, leverage_enabled=True, leverage_margin_type="ISOLATED", nui_strategy_id="strategy-a"),
        _nui_client=client,
        log=_Log(),
        _equity=400,
        _fr_ready=True,
        _leverage_for_regime=lambda: 3,
        _next_hedging_position_id=lambda *args: "PID",
        order_factory=SimpleNamespace(
            market=lambda **kwargs: setattr(order, "quantity", kwargs["quantity"]) or order
        ),
        _pending_entries={},
        _current_month="2026-10",
        _bar_buffers={"ETH": []},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (events.append("submit"), submitted.append((args, kwargs))),
        id="S6",
    )
    monkeypatch.setattr(module, "get_strategy_equity", lambda _: 650)
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(
        module, "record_shadow_entry_intent",
        _off_entry_observer(events, captured, observer_results),
    )
    module.AdaptiveTrendV11_NTStrategy._submit_entry(
        strategy, "ETH", "long", 100, 90, 0.1, ("ETH", 1, 2, 3, True),
        __import__("pandas").Timestamp("2026-10-28T00:00:00Z"),
    )
    _assert_entry_parity(
        events, captured, observer_results, submitted,
        quantity="0.6175", basis="650", capital="61.750", multiplier="0.095",
    )
    _assert_no_accounting_io(strategy, client)
    assert captured[0]["leverage"] == Decimal("3")


def test_s6_enforce_submits_fixed_quantity_and_exact_accounting_route(monkeypatch):
    from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance import AdaptiveTrendV11_NT as module

    events, submitted, captured = [], [], {}
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S6-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        _instrument_ids={"ETH": SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"), __str__=lambda self: "ETHUSDT-PERP.BINANCE")},
        _recovery_complete=True,
        cache=SimpleNamespace(instrument=lambda _: instrument),
        _cfg=SimpleNamespace(
            mark_price_enabled=True, margin_buffer_pct=0.05, dry_run=False,
            leverage_enabled=True, leverage_margin_type="ISOLATED",
        ),
        _nui_client=object(), log=_Log(), _equity=400, _fr_ready=True,
        _leverage_for_regime=lambda: 3,
        _next_hedging_position_id=lambda *args: "PID",
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]), order,
            )[-1],
        ),
        _pending_entries={}, _current_month="2026-10", _bar_buffers={"ETH": []},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
        id="S6",
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    prepared = SimpleNamespace(
        mode="enforce", desired_leverage=Decimal("3"),
        desired_margin_type="ISOLATED",
    )
    route = SimpleNamespace(
        submitted_quantity=Decimal("0.95"),
        params={"accounting": {"request_id": "S6-CID"}},
    )
    monkeypatch.setattr(module, "get_strategy_equity", lambda _: 650)
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module, "read_fixed_capital_authority",
        lambda *_: events.append("authority") or authority,
    )
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("95"), quantity=Decimal("0.95"),
        ),
    )
    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        return prepared

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: events.append("authorize") or route,
    )
    monkeypatch.setattr(module, "configured_fixed_capital_owner_instance_id", lambda _: "owner")
    monkeypatch.setattr(module, "prove_fenced_symbol_config", lambda **kwargs: kwargs)

    module.AdaptiveTrendV11_NTStrategy._submit_entry(
        strategy, "ETH", "long", 100, 90, 0.1,
        ("ETH", 1, 2, 3, True),
        __import__("pandas").Timestamp("2026-10-28T00:00:00Z"),
    )

    assert events == ["authority", "size", "prepare", "authorize", "pending", "submit"]
    assert order.quantity == Decimal("0.95")
    assert submitted[0][1]["params"] == route.params
    assert captured["authority"] is authority


@pytest.mark.parametrize(
    "failure_phase",
    ("none", "before_seam", "after_seam", "intent_false", "intent_raise"),
)
def test_s6_observe_evaluates_fixed_quantity_once_and_submits_legacy_quantity(
    monkeypatch,
    failure_phase,
):
    from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance import AdaptiveTrendV11_NT as module

    events, submitted, captured = [], [], {}
    real_prepare = module.prepare_fixed_capital_entry
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S6-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        _instrument_ids={"ETH": SimpleNamespace(
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            __str__=lambda self: "ETHUSDT-PERP.BINANCE",
        )},
        _recovery_complete=True,
        cache=SimpleNamespace(instrument=lambda _: instrument),
        _cfg=SimpleNamespace(
            mark_price_enabled=True, margin_buffer_pct=0.05, dry_run=False,
            leverage_enabled=True, leverage_margin_type="ISOLATED",
        ),
        _nui_client=object(), log=_Log(), _equity=400, _fr_ready=True,
        _leverage_for_regime=lambda: 3,
        _next_hedging_position_id=lambda *args: "PID",
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        _pending_entries={}, _current_month="2026-10", _bar_buffers={"ETH": []},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
        id="S6",
    )
    intent_client = None
    if failure_phase in {"before_seam", "intent_false", "intent_raise"}:
        _configure(reservation_mode="observe")
        intent_client = _Client(
            result=failure_phase != "intent_false",
            intent_error=(
                RuntimeError("intent persistence unavailable")
                if failure_phase == "intent_raise" else None
            ),
        )
        strategy._nui_client = intent_client
    monkeypatch.setattr(module, "get_strategy_equity", lambda _: 650)
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    def read_authority(*_):
        events.append("authority")
        if failure_phase == "before_seam":
            raise RuntimeError("authority read unavailable")
        return authority

    monkeypatch.setattr(module, "read_fixed_capital_authority", read_authority)
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("95"), quantity=Decimal("0.95"),
        ),
    )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        if intent_client is not None:
            return real_prepare(*args, **kwargs)
        if failure_phase == "after_seam":
            raise RuntimeError("post-intent evidence unavailable")
        return SimpleNamespace(mode="observe")

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: pytest.fail("observe must not authorize a route"),
    )

    module.AdaptiveTrendV11_NTStrategy._submit_entry(
        strategy, "ETH", "long", 100, 90, 0.1,
        ("ETH", 1, 2, 3, True),
        __import__("pandas").Timestamp("2026-10-28T00:00:00Z"),
    )

    expected = ["authority"]
    if failure_phase != "before_seam":
        expected += ["size"]
    expected += ["prepare"]
    expected += ["pending", "submit"]
    assert events == expected
    assert captured["client_order_id"] == order.client_order_id.value
    assert captured["desired_quantity"] == Decimal("0.6175")
    assert captured["desired_capital"] == Decimal("61.75")
    assert captured["desired_quantity"] * captured["price_evidence"] == (
        Decimal(str(order.quantity)) * Decimal("100")
    )
    assert captured["authority"] is (
        None if failure_phase == "before_seam" else authority
    )
    if intent_client is not None:
        assert len(intent_client.intents) == 1
        intent = intent_client.intents[0]
        assert intent["client_order_id"] == order.client_order_id.value
        assert intent["desired_quantity"] == Decimal("0.6175")
        assert intent["desired_notional"] == Decimal("61.7500")
        assert intent["authority_epoch_id"] is None
    assert order.created_with["client_order_id"] is order.client_order_id
    assert Decimal(str(order.quantity)) == Decimal("0.6175")
    assert submitted[0][1]["params"] is None


def test_s8_real_entry_seam_preserves_submitted_quantity_with_accounting_off(monkeypatch):
    from strategies.S8.S8_ElliotV5HO_5m_Binance import ElliotV5HO_5m_NT as module
    from strategies.shared.strategy_capital import record_shadow_entry_intent

    # Completes real-entry seam coverage for all six active runners:
    # S3, S4, S5, S6, S8, and S11.
    _configure(accounting_mode="off", runtime_mode="demo")
    events, observed_quantities, observer_results, submitted = [], [], [], []
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S8-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE",
            initial_equity=400,
            max_open_trades=10,
            fee=0.001,
            position_id_prefix="S8-",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument
        ),
        id="S8",
        _nui_client=client,
        log=_Log(),
        _positions={},
        _entry_ts={},
        _entry_sequence={},
        _confirm_regime_before_entry=lambda _: True,
        _sl_size_mult=lambda _: 0.5,
        order_factory=SimpleNamespace(
            market=lambda **kwargs: (
                events.append("order"),
                setattr(order, "quantity", kwargs["quantity"]),
                order,
            )[-1]
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"),
            submitted.append((args, kwargs)),
        ),
    )

    def observe_without_enforcement(*args, **kwargs):
        events.append("observer")
        observed_quantities.append(kwargs["desired_quantity"])
        result = record_shadow_entry_intent(*args, **kwargs)
        observer_results.append(result)
        return result

    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")
    monkeypatch.setattr(module, "record_shadow_entry_intent", observe_without_enforcement)

    module.ElliotV5HO_NT._open_position(
        strategy, "ETH", SimpleNamespace(close=100, ts_event=123)
    )

    expected_quantity = Decimal("0.1998")
    assert events == ["order", "observer", "pending", "submit"]
    assert observed_quantities == [expected_quantity]
    assert observer_results == [False]
    assert client.reads == []
    assert client.intents == []
    assert client.reservation_writes == []
    assert client.claim_writes == []
    assert client.lease_writes == []
    assert strategy.log.messages == []
    assert not hasattr(strategy, "_strategy_capital_snapshot")
    assert len(submitted) == 1
    assert submitted[0][0][0].quantity == expected_quantity


def test_s8_enforce_routes_fixed_quantity_with_policy_risk_target(monkeypatch):
    from strategies.S8.S8_ElliotV5HO_5m_Binance import ElliotV5HO_5m_NT as module

    events, submitted, captured = [], [], {}
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S8-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE", initial_equity=400, max_open_trades=10,
            fee=0.001, position_id_prefix="S8-",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument,
        ),
        id="S8", _nui_client=object(), log=_Log(),
        _positions={}, _entry_ts={}, _entry_sequence={},
        _entry_leverage_evidence=(Decimal("4"), "ISOLATED"),
        _confirm_regime_before_entry=lambda _: True,
        _sl_size_mult=lambda _: 0.5,
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]), order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    prepared = SimpleNamespace(
        mode="enforce", desired_leverage=Decimal("4"),
        desired_margin_type="ISOLATED",
    )
    route = SimpleNamespace(
        submitted_quantity=Decimal("4.995"),
        params={"accounting": {"request_id": "S8-CID"}},
    )
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module, "read_fixed_capital_authority",
        lambda *_: events.append("authority") or authority,
    )
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("499.5"), quantity=Decimal("4.995"),
        ),
    )
    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        return prepared

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: events.append("authorize") or route,
    )
    monkeypatch.setattr(module, "configured_fixed_capital_owner_instance_id", lambda _: "owner")
    monkeypatch.setattr(module, "prove_fenced_symbol_config", lambda **kwargs: kwargs)
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    module.ElliotV5HO_NT._open_position(
        strategy, "ETH", SimpleNamespace(close=100, ts_event=123),
    )

    assert events == ["authority", "size", "prepare", "authorize", "pending", "submit"]
    assert order.quantity == Decimal("4.995")
    assert submitted[0][1]["params"] == route.params
    assert captured["authority"] is authority


@pytest.mark.parametrize(
    "failure_phase",
    ("none", "before_seam", "after_seam", "intent_false", "intent_raise"),
)
def test_s8_observe_evaluates_fixed_quantity_once_and_submits_legacy_quantity(
    monkeypatch,
    failure_phase,
):
    from strategies.S8.S8_ElliotV5HO_5m_Binance import ElliotV5HO_5m_NT as module

    events, submitted, captured = [], [], {}
    real_prepare = module.prepare_fixed_capital_entry
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S8-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            venue="BINANCE", initial_equity=400, max_open_trades=10,
            fee=0.001, position_id_prefix="S8-",
        ),
        cache=SimpleNamespace(
            positions_open=lambda **_: [], instrument=lambda _: instrument,
        ),
        id="S8", _nui_client=object(), log=_Log(),
        _positions={}, _entry_ts={}, _entry_sequence={},
        _entry_leverage_evidence=(Decimal("4"), "ISOLATED"),
        _confirm_regime_before_entry=lambda _: True,
        _sl_size_mult=lambda _: 0.5,
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
    )
    intent_client = None
    if failure_phase in {"before_seam", "intent_false", "intent_raise"}:
        _configure(reservation_mode="observe")
        intent_client = _Client(
            result=failure_phase != "intent_false",
            intent_error=(
                RuntimeError("intent persistence unavailable")
                if failure_phase == "intent_raise" else None
            ),
        )
        strategy._nui_client = intent_client
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("1000"))
    def read_authority(*_):
        events.append("authority")
        if failure_phase == "before_seam":
            raise RuntimeError("authority read unavailable")
        return authority

    monkeypatch.setattr(module, "read_fixed_capital_authority", read_authority)
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("499.5"), quantity=Decimal("4.995"),
        ),
    )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        if intent_client is not None:
            return real_prepare(*args, **kwargs)
        if failure_phase == "after_seam":
            raise RuntimeError("post-intent evidence unavailable")
        return SimpleNamespace(mode="observe")

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: pytest.fail("observe must not authorize a route"),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    module.ElliotV5HO_NT._open_position(
        strategy, "ETH", SimpleNamespace(close=100, ts_event=123),
    )

    expected = ["authority"]
    if failure_phase != "before_seam":
        expected += ["size"]
    expected += ["prepare"]
    expected += ["pending", "submit"]
    assert events == expected
    assert captured["client_order_id"] == order.client_order_id.value
    assert captured["desired_quantity"] == Decimal("0.1998")
    assert captured["desired_capital"] == Decimal("19.9800")
    assert captured["desired_quantity"] * captured["price_evidence"] == (
        Decimal(str(order.quantity)) * Decimal("100")
    )
    assert captured["authority"] is (
        None if failure_phase == "before_seam" else authority
    )
    if intent_client is not None:
        assert len(intent_client.intents) == 1
        intent = intent_client.intents[0]
        assert intent["client_order_id"] == order.client_order_id.value
        assert intent["desired_quantity"] == Decimal("0.1998")
        assert intent["desired_notional"] == Decimal("19.9800")
        assert intent["authority_epoch_id"] is None
    assert order.created_with["client_order_id"] is order.client_order_id
    assert order.quantity == Decimal("0.1998")
    assert submitted[0][1]["params"] is None


def test_s11_real_entry_seam_preserves_quantity_basis_and_ordering(monkeypatch):
    from strategies.S11.S11_ns4dca_Binance import Newstrategy4dcaCTL_NT as module

    _configure(accounting_mode="off", runtime_mode="demo")
    events, captured, observer_results, submitted = [], [], [], []
    client = _Client({"frozen_allocated_budget": Decimal("999")})
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S11-CID"))
    strategy = SimpleNamespace(
        _recovery_complete=True,
        _cfg=SimpleNamespace(dry_run=False, initial_equity=400, max_open_trades=4, nui_strategy_id="strategy-a"),
        _nui_client=client,
        log=_Log(),
        _instrument_ids={"ETH": "ETHUSDT.BINANCE"},
        cache=SimpleNamespace(instrument=lambda _: object()),
        order_factory=SimpleNamespace(
            market=lambda **kwargs: setattr(order, "quantity", kwargs["quantity"]) or order
        ),
        _pending_entries={},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (events.append("submit"), submitted.append((args, kwargs))),
        id="S11",
    )
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(module, "configured_fixed_fraction", lambda: Decimal("0.25"))
    monkeypatch.setattr(
        module, "record_shadow_entry_intent",
        _off_entry_observer(events, captured, observer_results),
    )
    module.Newstrategy4dcaCTL_NTStrategy._open_position(strategy, "ETH", 25, "tag")
    _assert_entry_parity(
        events, captured, observer_results, submitted,
        quantity="4.0", basis="400", capital="100.0", multiplier="0.25",
    )
    _assert_no_accounting_io(strategy, client)


def test_s11_enforce_submits_fixed_spot_quantity_with_both_route(monkeypatch):
    from strategies.S11.S11_ns4dca_Binance import Newstrategy4dcaCTL_NT as module

    events, submitted, captured = [], [], {}
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S11-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        _recovery_complete=True,
        _cfg=SimpleNamespace(
            dry_run=False, initial_equity=400, max_open_trades=4,
        ),
        _nui_client=object(), log=_Log(),
        _instrument_ids={"ETH": "ETHUSDT.BINANCE"},
        cache=SimpleNamespace(instrument=lambda _: instrument),
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]), order,
            )[-1],
        ),
        _pending_entries={},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
        id="S11",
    )
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("800"))
    prepared = SimpleNamespace(mode="enforce")
    route = SimpleNamespace(
        submitted_quantity=Decimal("8"),
        params={"accounting": {"position_side": "BOTH"}},
    )
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(module, "configured_fixed_fraction", lambda: Decimal("0.25"))
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module, "read_fixed_capital_authority",
        lambda *_: events.append("authority") or authority,
    )
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("200"), quantity=Decimal("8"),
        ),
    )
    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        return prepared

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: events.append("authorize") or route,
    )
    monkeypatch.setattr(module, "configured_fixed_capital_owner_instance_id", lambda _: "owner")

    module.Newstrategy4dcaCTL_NTStrategy._open_position(strategy, "ETH", 25, "tag")

    assert events == ["authority", "size", "prepare", "authorize", "pending", "submit"]
    assert order.quantity == Decimal("8")
    assert submitted[0][1]["params"] == route.params
    assert captured["authority"] is authority


@pytest.mark.parametrize(
    "failure_phase",
    ("none", "before_seam", "after_seam", "intent_false", "intent_raise"),
)
def test_s11_observe_evaluates_fixed_quantity_once_and_submits_legacy_quantity(
    monkeypatch,
    failure_phase,
):
    from strategies.S11.S11_ns4dca_Binance import Newstrategy4dcaCTL_NT as module

    events, submitted, captured = [], [], {}
    real_prepare = module.prepare_fixed_capital_entry
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="S11-CID"))
    instrument = SimpleNamespace(make_qty=lambda value: Decimal(str(value)))
    strategy = SimpleNamespace(
        _recovery_complete=True,
        _cfg=SimpleNamespace(
            dry_run=False, initial_equity=400, max_open_trades=4,
        ),
        _nui_client=object(), log=_Log(),
        _instrument_ids={"ETH": "ETHUSDT.BINANCE"},
        cache=SimpleNamespace(instrument=lambda _: instrument),
        order_factory=SimpleNamespace(
            generate_client_order_id=lambda: order.client_order_id,
            market=lambda **kwargs: (
                setattr(order, "quantity", kwargs["quantity"]),
                setattr(order, "created_with", kwargs),
                order,
            )[-1],
        ),
        _pending_entries={},
        register_pending_entry=lambda *args: events.append("pending"),
        submit_order=lambda *args, **kwargs: (
            events.append("submit"), submitted.append((args, kwargs)),
        ),
        id="S11",
    )
    intent_client = None
    if failure_phase in {"before_seam", "intent_false", "intent_raise"}:
        _configure(
            policy=_capital_policy(pool="binance_spot", mode="fixed_fraction"),
            reservation_mode="observe",
        )
        intent_client = _Client(
            result=failure_phase != "intent_false",
            intent_error=(
                RuntimeError("intent persistence unavailable")
                if failure_phase == "intent_raise" else None
            ),
        )
        strategy._nui_client = intent_client
    monkeypatch.setattr(module, "quantize_qty_to_step", lambda value, *args, **kwargs: value)
    monkeypatch.setattr(module, "configured_fixed_fraction", lambda: Decimal("0.25"))
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "observe")
    authority = SimpleNamespace(frozen_allocated_budget=Decimal("800"))
    def read_authority(*_):
        events.append("authority")
        if failure_phase == "before_seam":
            raise RuntimeError("authority read unavailable")
        return authority

    monkeypatch.setattr(module, "read_fixed_capital_authority", read_authority)
    monkeypatch.setattr(
        module, "fixed_capital_quantity_to_step",
        lambda **_: events.append("size") or SimpleNamespace(
            desired_capital=Decimal("200"), quantity=Decimal("8"),
        ),
    )

    def prepare(*args, **kwargs):
        events.append("prepare")
        captured.update(kwargs)
        if intent_client is not None:
            return real_prepare(*args, **kwargs)
        if failure_phase == "after_seam":
            raise RuntimeError("post-intent evidence unavailable")
        return SimpleNamespace(mode="observe")

    monkeypatch.setattr(module, "prepare_fixed_capital_entry", prepare)
    monkeypatch.setattr(
        module, "authorize_fixed_capital_route",
        lambda *args, **kwargs: pytest.fail("observe must not authorize a route"),
    )

    module.Newstrategy4dcaCTL_NTStrategy._open_position(strategy, "ETH", 25, "tag")

    expected = ["authority"]
    if failure_phase != "before_seam":
        expected += ["size"]
    expected += ["prepare"]
    expected += ["pending", "submit"]
    assert events == expected
    assert captured["client_order_id"] == order.client_order_id.value
    assert captured["desired_quantity"] == Decimal("4.0")
    assert captured["desired_capital"] == Decimal("100")
    assert captured["desired_quantity"] * captured["price_evidence"] == (
        Decimal(str(order.quantity)) * Decimal("25")
    )
    assert captured["authority"] is (
        None if failure_phase == "before_seam" else authority
    )
    if intent_client is not None:
        assert len(intent_client.intents) == 1
        intent = intent_client.intents[0]
        assert intent["client_order_id"] == order.client_order_id.value
        assert intent["desired_quantity"] == Decimal("4.0")
        assert intent["desired_notional"] == Decimal("100.0")
        assert intent["authority_epoch_id"] is None
    assert order.created_with["client_order_id"] is order.client_order_id
    assert order.quantity == Decimal("4.0")
    assert submitted[0][1]["params"] is None


def test_futures_equity_public_api_uses_shared_snapshot_but_keeps_shadow_parity(monkeypatch):
    from strategies.shared import futures_risk

    captured = []

    def compare(strategy, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(current_basis=kwargs["current_basis"])

    monkeypatch.setattr(futures_risk, "compare_strategy_capital_basis", compare)
    strategy = SimpleNamespace(
        config=SimpleNamespace(initial_equity=Decimal("100")),
        _realized_pnl_tally=Decimal("7.25"),
        _latest_mark={},
        cache=SimpleNamespace(positions_open=lambda **_: []),
        id="Strategy-A-001",
    )
    assert futures_risk.get_strategy_equity(strategy) == 107.25
    assert captured[0]["current_basis"] == Decimal("107.25")
    assert captured[0]["current_desired_capital"] == Decimal("107.25")
    assert captured[0]["shadow_multiplier"] == Decimal("1")
