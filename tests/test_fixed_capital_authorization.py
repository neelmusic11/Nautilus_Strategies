from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest


def _policy(pool: str = "binance_usdtm_futures"):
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
                "mode": "equal_max_open_trade_fraction",
                "fraction": None,
            },
        }
    )


def _snapshot(now: datetime | None = None, **overrides):
    now = now or datetime.now(timezone.utc)
    result = {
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
        "source_fresh_at": now - timedelta(seconds=5),
        "block_reason": None,
    }
    result.update(overrides)
    return result


def _authorization(**overrides):
    result = {
        "eligible": True,
        "block_reason": None,
        "approved_order_quantity": Decimal("0.001234567890123456"),
        "approved_reservation_requirement": Decimal("8.100000000000000000"),
        "reservation_asset": "USDT",
        "native_side": "BUY",
        "capital_policy_hash": _policy().policy_hash,
        "epoch_id": "00000000-0000-0000-0000-000000000001",
        "reservation_id": "00000000-0000-0000-0000-000000000010",
        "claim_id": "00000000-0000-0000-0000-000000000011",
        "state": "HELD",
    }
    result.update(overrides)
    return result


class _Client:
    def __init__(self, snapshot, preparation=None, *, intent_result=True):
        self.snapshot = snapshot
        self.preparation = preparation
        self.intent_result = intent_result
        self.events: list[tuple[str, object]] = []

    def read_strategy_capital_snapshot(self, *, pool):
        self.events.append(("snapshot", pool))
        return self.snapshot

    def record_strategy_entry_intent(self, **kwargs):
        self.events.append(("intent", kwargs))
        return self.intent_result

    def prepare_strategy_capital_reservation(self, **kwargs):
        self.events.append(("prepare", kwargs))
        return self.preparation

    def authorize_symbol_risk_configuration(self, **kwargs):
        self.events.append(("lease", kwargs))
        return {
            "reservation_id": kwargs["reservation_id"],
            "lease_id": "00000000-0000-0000-0000-000000000012",
            "fencing_generation": 7,
            "state": "HELD",
            "replayed": False,
        }

    def complete_symbol_risk_configuration(self, **kwargs):
        self.events.append(("complete", kwargs))
        return {
            "reservation_id": "00000000-0000-0000-0000-000000000010",
            "lease_id": kwargs["lease_id"],
            "fencing_generation": kwargs["lease_generation"],
            "state": "RELEASED",
            "confirmed_at": kwargs["signed_readback_at"],
            "replayed": False,
        }

    def activate_strategy_instrument_claim(self, reservation_id, client_order_id):
        self.events.append(
            (
                "activate",
                {"reservation_id": reservation_id, "client_order_id": client_order_id},
            )
        )
        return {
            "reservation_id": reservation_id,
            "claim_id": "00000000-0000-0000-0000-000000000011",
            "state": "SUBMITTING",
            "claim_state": "ACTIVE",
            "replayed": False,
        }


class _SequencedClient(_Client):
    def __init__(self, snapshots, preparation=None, *, intent_result=True):
        super().__init__(None, preparation, intent_result=intent_result)
        self.snapshots = list(snapshots)

    def read_strategy_capital_snapshot(self, *, pool):
        self.events.append(("snapshot", pool))
        if not self.snapshots:
            raise AssertionError("unexpected authority reread")
        return self.snapshots.pop(0)


class _Log:
    def __init__(self):
        self.messages: list[str] = []

    def warning(self, message):
        self.messages.append(str(message))

    def info(self, message):
        self.messages.append(str(message))


def _strategy(client):
    return SimpleNamespace(
        _nui_client=client,
        cfg=SimpleNamespace(nui_strategy_id="strategy-a"),
        id="Strategy-A-001",
        log=_Log(),
    )


def _configure(*, reservation_mode: str, pool: str = "binance_usdtm_futures"):
    from strategies.shared.strategy_capital import configure_strategy_capital_runtime

    return configure_strategy_capital_runtime(
        accounting_mode="off",
        reservation_mode=reservation_mode,
        runtime_mode="demo",
        policy=_policy(pool),
    )


def _prepare(
    strategy,
    *,
    quantity=Decimal("0.001234567890123456"),
    instrument_id="BTCUSDT-PERP.BINANCE",
    position_side="LONG",
    authority=...,
):
    from strategies.shared.strategy_capital import prepare_fixed_capital_entry

    kwargs = {}
    if authority is not ...:
        kwargs["authority"] = authority
    return prepare_fixed_capital_entry(
        strategy,
        client_order_id="S6-CID-1",
        instrument_id=instrument_id,
        side="BUY",
        position_side=position_side,
        desired_quantity=quantity,
        desired_capital=Decimal("25.000000000000000000"),
        price_evidence=Decimal("20250.000000000000000000"),
        price_evidence_source="strategy_entry_price",
        leverage=Decimal("3.000000000000000000"),
        margin_mode="ISOLATED",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _reset_runtime():
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
    )

    _reset_strategy_capital_runtime_for_tests()
    yield
    _reset_strategy_capital_runtime_for_tests()


def test_runtime_carries_immutable_reservation_mode():
    runtime = _configure(reservation_mode="observe")
    assert runtime.reservation_mode == "observe"
    with pytest.raises(ValueError, match="reservation_mode"):
        _configure(reservation_mode="shadow")


def test_enforce_entry_authority_binds_exact_uuid_and_normalized_targets():
    from strategies.shared.strategy_capital import (
        bind_fixed_capital_entry_authority,
        configured_fixed_capital_owner_instance_id,
        configured_futures_risk_target,
    )

    _configure(reservation_mode="enforce")
    strategy = _strategy(_Client(_snapshot()))
    bind_fixed_capital_entry_authority(
        strategy=strategy,
        owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
        futures_leverages={" btcusdt ": Decimal("3.000000000000000000")},
        futures_margin_types={"BTCUSDT": "isolated"},
        futures_default_margin_type="cross",
    )

    assert configured_fixed_capital_owner_instance_id(strategy) == (
        "4f0f0d7c-676c-4dc8-900f-f75f651111d2"
    )
    target = configured_futures_risk_target(strategy, "btcusdt")
    assert target is not None
    assert target.leverage == Decimal("3.000000000000000000")
    assert isinstance(target.leverage, Decimal)
    assert target.margin_mode == "ISOLATED"
    defaulted = configured_futures_risk_target(strategy, "ETHUSDT")
    assert defaulted is not None
    assert defaulted.leverage is None
    assert defaulted.margin_mode == "CROSSED"


def test_missing_explicit_runner_target_stays_unknown_for_observed_fallback():
    from strategies.shared.strategy_capital import (
        bind_fixed_capital_entry_authority,
        configured_futures_risk_target,
    )

    _configure(reservation_mode="enforce")
    strategy = _strategy(_Client(_snapshot()))
    bind_fixed_capital_entry_authority(
        strategy=strategy,
        owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
        futures_leverages={"BTCUSDT": 3},
        futures_margin_types={},
        futures_default_margin_type=None,
    )

    assert configured_futures_risk_target(strategy, "ETHUSDT") is None


@pytest.mark.parametrize("mode", ["off", "observe"])
def test_non_enforce_entry_authority_binding_preserves_default_off_behavior(mode):
    from strategies.shared.strategy_capital import (
        bind_fixed_capital_entry_authority,
        configured_fixed_capital_owner_instance_id,
        configured_futures_risk_target,
    )

    _configure(reservation_mode=mode)
    strategy = _strategy(_Client(_snapshot()))
    assert bind_fixed_capital_entry_authority(
        strategy=strategy,
        owner_instance_id="not-a-uuid",
        futures_leverages={"BTCUSDT": True},
        futures_margin_types={"BTCUSDT": "invalid"},
        futures_default_margin_type="invalid",
    ) is None
    assert configured_fixed_capital_owner_instance_id(strategy) is None
    assert configured_futures_risk_target(strategy, "BTCUSDT") is None


@pytest.mark.parametrize(
    ("owner_instance_id", "leverages", "margins", "default_margin", "error"),
    [
        (None, {}, {}, None, "owner instance"),
        ("not-a-uuid", {}, {}, None, "owner instance"),
        (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            {"BTCUSDT": True},
            {},
            None,
            "leverage",
        ),
        (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            {"BTCUSDT": Decimal("3.5")},
            {},
            None,
            "leverage",
        ),
        (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            {"BTCUSDT": 126},
            {},
            None,
            "leverage",
        ),
        (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            {},
            {"BTCUSDT": "portfolio"},
            None,
            "margin",
        ),
        (
            "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            {},
            {},
            "portfolio",
            "margin",
        ),
    ],
)
def test_enforce_entry_authority_rejects_malformed_identity_and_targets(
    owner_instance_id,
    leverages,
    margins,
    default_margin,
    error,
):
    from strategies.shared.strategy_capital import bind_fixed_capital_entry_authority

    _configure(reservation_mode="enforce")
    with pytest.raises((TypeError, ValueError), match=error):
        bind_fixed_capital_entry_authority(
            strategy=_strategy(_Client(_snapshot())),
            owner_instance_id=owner_instance_id,
            futures_leverages=leverages,
            futures_margin_types=margins,
            futures_default_margin_type=default_margin,
        )


def test_entry_authority_rejects_rebinding_and_cross_strategy_access():
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        bind_fixed_capital_entry_authority,
        configured_fixed_capital_owner_instance_id,
    )

    _configure(reservation_mode="enforce")
    strategy = _strategy(_Client(_snapshot()))
    kwargs = {
        "strategy": strategy,
        "owner_instance_id": "4f0f0d7c-676c-4dc8-900f-f75f651111d2",
        "futures_leverages": {},
        "futures_margin_types": {},
        "futures_default_margin_type": None,
    }
    bind_fixed_capital_entry_authority(**kwargs)
    with pytest.raises(RuntimeError, match="already bound"):
        bind_fixed_capital_entry_authority(**kwargs)
    with pytest.raises(FixedCapitalAuthorizationDenied, match="strategy"):
        configured_fixed_capital_owner_instance_id(
            _strategy(_Client(_snapshot())),
        )


def test_bound_entry_authority_cannot_be_cleared_or_transferred_by_reconfigure():
    from strategies.shared.strategy_capital import (
        bind_fixed_capital_entry_authority,
        configure_strategy_capital_runtime,
        configured_fixed_capital_owner_instance_id,
    )

    _configure(reservation_mode="enforce")
    strategy = _strategy(_Client(_snapshot()))
    owner = "4f0f0d7c-676c-4dc8-900f-f75f651111d2"
    bind_fixed_capital_entry_authority(
        strategy=strategy,
        owner_instance_id=owner,
        futures_leverages={},
        futures_margin_types={},
        futures_default_margin_type=None,
    )

    for reservation_mode in ("off", "enforce"):
        with pytest.raises(RuntimeError, match="already bound"):
            configure_strategy_capital_runtime(
                accounting_mode="off",
                reservation_mode=reservation_mode,
                runtime_mode="live",
                policy=None if reservation_mode == "off" else _policy(),
            )
        assert configured_fixed_capital_owner_instance_id(strategy) == owner


@pytest.mark.parametrize("bad_key", [None, 7, True, object()])
def test_runner_target_mapping_rejects_non_string_symbol_keys(bad_key):
    from strategies.shared.strategy_capital import bind_fixed_capital_entry_authority

    _configure(reservation_mode="enforce")
    with pytest.raises(TypeError, match="symbol"):
        bind_fixed_capital_entry_authority(
            strategy=_strategy(_Client(_snapshot())),
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={bad_key: 3},
            futures_margin_types={},
            futures_default_margin_type=None,
        )


def test_runner_target_mapping_rejects_normalization_collisions():
    from strategies.shared.strategy_capital import bind_fixed_capital_entry_authority

    _configure(reservation_mode="enforce")
    with pytest.raises(ValueError, match="duplicate symbol"):
        bind_fixed_capital_entry_authority(
            strategy=_strategy(_Client(_snapshot())),
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={"BTCUSDT": 3, " btcusdt ": 4},
            futures_margin_types={},
            futures_default_margin_type=None,
        )


def test_off_returns_before_conversion_snapshot_or_intent():
    _configure(reservation_mode="off")
    client = _Client(_snapshot())
    marker = object()

    result = _prepare(_strategy(client), quantity=marker)

    assert result.mode == "off"
    assert result.submitted_quantity is marker
    assert client.events == []


def test_exact_snapshot_stays_decimal_and_exposes_physical_authority():
    from strategies.shared.strategy_capital import read_fixed_capital_authority

    now = datetime.now(timezone.utc)
    _configure(reservation_mode="observe")
    client = _Client(_snapshot(now))

    authority = read_fixed_capital_authority(_strategy(client), now=now)

    assert authority is not None
    assert authority.frozen_allocated_budget == Decimal("100.000000000000000000")
    assert authority.realized_wallet == Decimal("107.250000000000000000")
    assert authority.held_quantity == Decimal("7.000000000000000000")
    assert authority.committed_quantity == Decimal("3.000000000000000000")
    assert authority.physical_headroom == Decimal("97.250000000000000000")
    assert authority.max_deployable == Decimal("97.250000000000000000")
    assert all(
        isinstance(value, Decimal)
        for value in (
            authority.frozen_allocated_budget,
            authority.realized_wallet,
            authority.held_quantity,
            authority.committed_quantity,
            authority.physical_headroom,
            authority.max_deployable,
        )
    )


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        _snapshot(realized_wallet=107.25),
        _snapshot(source_fresh_at=datetime.now(timezone.utc) - timedelta(seconds=31)),
        _snapshot(source_fresh_at=None),
        _snapshot(block_reason="pool stale"),
    ],
)
def test_missing_stale_or_malformed_authority_is_diagnostic_in_observe(snapshot):
    _configure(reservation_mode="observe")
    client = _Client(snapshot)
    original = Decimal("0.001234567890123456")

    result = _prepare(_strategy(client), quantity=original)

    assert result.mode == "observe"
    assert result.submitted_quantity == original
    assert result.authority is None
    assert [name for name, _ in client.events] == ["snapshot", "intent"]
    intent = client.events[1][1]
    assert intent == {
        "request_id": "S6-CID-1",
        "pool": "binance_usdtm_futures",
        "client_order_id": "S6-CID-1",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "side": "BUY",
        "position_side": "LONG",
        "desired_capital": Decimal("25.000000000000000000"),
        "desired_quantity": original,
        "desired_notional": original * Decimal("20250.000000000000000000"),
        "leverage": Decimal("3.000000000000000000"),
        "margin_mode": "ISOLATED",
        "intent_config_hash": _policy().policy_hash,
        "price_evidence": Decimal("20250.000000000000000000"),
        "price_evidence_source": "strategy_entry_price",
        "price_evidence_at": None,
        "trader_id": "Strategy-A-001",
        "order_type": "MARKET",
        "authority_epoch_id": None,
        "authority_allocation_version": None,
        "authority_allocation_config_hash": None,
        "authority_capital_adjustment_version": None,
        "authority_capital_adjustment_hash": None,
        "authority_frozen_allocated_budget": None,
    }


def test_observe_authority_free_intent_replay_is_byte_identical_and_keeps_order_id():
    _configure(reservation_mode="observe")
    client = _Client(None)
    strategy = _strategy(client)

    first = _prepare(strategy, authority=None)
    second = _prepare(strategy, authority=None)

    assert first.submitted_quantity == second.submitted_quantity
    assert [name for name, _ in client.events] == ["intent", "intent"]
    first_intent = client.events[0][1]
    second_intent = client.events[1][1]
    assert first_intent == second_intent
    assert first_intent["request_id"] == "S6-CID-1"
    assert first_intent["client_order_id"] == "S6-CID-1"


def test_observe_intent_write_failure_is_diagnostic_and_never_reserves():
    _configure(reservation_mode="observe")
    client = _Client(None, intent_result=False)
    strategy = _strategy(client)
    original = Decimal("0.001234567890123456")

    result = _prepare(strategy, quantity=original, authority=None)

    assert result.mode == "observe"
    assert result.submitted_quantity == original
    assert [name for name, _ in client.events] == ["intent"]
    assert any("intent" in message.lower() for message in strategy.log.messages)


def test_missing_authority_blocks_enforce_before_intent_or_reservation():
    from strategies.shared.strategy_capital import FixedCapitalAuthorizationDenied

    _configure(reservation_mode="enforce")
    client = _Client(None)
    with pytest.raises(FixedCapitalAuthorizationDenied, match="authority"):
        _prepare(_strategy(client))
    assert [name for name, _ in client.events] == ["snapshot"]


def test_observe_malformed_strategy_evidence_preserves_original_and_does_no_io():
    _configure(reservation_mode="observe")
    client = _Client(_snapshot())
    marker = object()

    result = _prepare(_strategy(client), quantity=marker)

    assert result.mode == "observe"
    assert result.submitted_quantity is marker
    assert client.events == []


def test_observe_records_intent_then_evaluates_once_and_preserves_quantity():
    _configure(reservation_mode="observe")
    observation = {"eligible": True, "native_side": "BUY"}
    sdk_result = SimpleNamespace(
        mode="observe",
        submitted_quantity=Decimal("0.001234567890123456"),
        observation=observation,
        authorization=None,
        reservation_id=None,
        claim_id=None,
        native_side="BUY",
    )
    client = _Client(_snapshot(), sdk_result)

    result = _prepare(_strategy(client))

    assert [name for name, _ in client.events] == ["snapshot", "intent", "prepare"]
    assert result.mode == "observe"
    assert result.submitted_quantity == Decimal("0.001234567890123456")
    assert result.observation is observation
    assert result.authorization is None
    intent = client.events[1][1]
    assert intent["desired_capital"] == Decimal("25.000000000000000000")
    assert intent["desired_quantity"] == Decimal("0.001234567890123456")
    expected_authority = {
        "authority_epoch_id": "00000000-0000-0000-0000-000000000001",
        "authority_allocation_version": 3,
        "authority_allocation_config_hash": "allocation-hash",
        "authority_capital_adjustment_version": 0,
        "authority_capital_adjustment_hash": None,
        "authority_frozen_allocated_budget": Decimal("100.000000000000000000"),
    }
    assert {key: intent[key] for key in expected_authority} == expected_authority
    prepared = client.events[2][1]
    assert {key: prepared[key] for key in expected_authority} == expected_authority


def test_enforce_requires_intent_then_returns_only_exact_sdk_quantity():
    _configure(reservation_mode="enforce")
    authorization = _authorization()
    sdk_result = SimpleNamespace(
        mode="enforce",
        submitted_quantity=Decimal("0.001234567890123456"),
        observation=None,
        authorization=authorization,
        approved_reservation_requirement=Decimal("8.100000000000000000"),
        reservation_id=authorization["reservation_id"],
        claim_id=authorization["claim_id"],
        native_side="BUY",
    )
    client = _Client(_snapshot(), sdk_result)

    result = _prepare(_strategy(client))

    assert [name for name, _ in client.events] == ["snapshot", "intent", "prepare"]
    assert result.mode == "enforce"
    assert result.submitted_quantity == Decimal("0.001234567890123456")
    assert result.authorization is authorization
    assert result.reservation_id == authorization["reservation_id"]
    assert result.claim_id == authorization["claim_id"]


def test_explicit_authority_is_reused_without_a_second_snapshot_read():
    from strategies.shared.strategy_capital import read_fixed_capital_authority

    _configure(reservation_mode="enforce")
    authorization = _authorization()
    sdk_result = SimpleNamespace(
        mode="enforce",
        submitted_quantity=Decimal("0.001234567890123456"),
        authorization=authorization,
        approved_reservation_requirement=Decimal("8.100000000000000000"),
        reservation_id=authorization["reservation_id"],
        claim_id=authorization["claim_id"],
        native_side="BUY",
    )
    client = _SequencedClient(
        [_snapshot(), _snapshot(frozen_allocated_budget=Decimal("999"))],
        sdk_result,
    )
    strategy = _strategy(client)
    authority = read_fixed_capital_authority(strategy)

    result = _prepare(strategy, authority=authority)

    assert result.authority is authority
    assert [name for name, _ in client.events] == ["snapshot", "intent", "prepare"]
    assert len(client.snapshots) == 1


@pytest.mark.parametrize(
    "first_snapshot",
    (
        None,
        _snapshot(source_fresh_at=datetime.now(timezone.utc) - timedelta(seconds=31)),
    ),
)
def test_explicit_unavailable_authority_never_falls_through_to_a_later_valid_read(
    first_snapshot,
):
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        read_fixed_capital_authority,
    )

    _configure(reservation_mode="enforce")
    client = _SequencedClient([first_snapshot, _snapshot()])
    strategy = _strategy(client)
    authority = read_fixed_capital_authority(strategy)
    assert authority is None

    with pytest.raises(FixedCapitalAuthorizationDenied, match="authority"):
        _prepare(strategy, authority=authority)

    assert [name for name, _ in client.events] == ["snapshot"]
    assert len(client.snapshots) == 1


def test_explicit_authority_rejects_changed_epoch_authorization_without_reread():
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        read_fixed_capital_authority,
    )

    _configure(reservation_mode="enforce")
    changed_epoch = "00000000-0000-0000-0000-000000000099"
    authorization = _authorization(epoch_id=changed_epoch)
    sdk_result = SimpleNamespace(
        mode="enforce",
        submitted_quantity=Decimal("0.001234567890123456"),
        authorization=authorization,
        approved_reservation_requirement=Decimal("8.100000000000000000"),
        reservation_id=authorization["reservation_id"],
        claim_id=authorization["claim_id"],
        native_side="BUY",
    )
    client = _SequencedClient(
        [_snapshot(), _snapshot(epoch_id=changed_epoch)],
        sdk_result,
    )
    strategy = _strategy(client)
    authority = read_fixed_capital_authority(strategy)

    with pytest.raises(FixedCapitalAuthorizationDenied, match="authorization"):
        _prepare(strategy, authority=authority)

    assert [name for name, _ in client.events] == ["snapshot", "intent", "prepare"]
    assert len(client.snapshots) == 1


def test_enforce_refuses_when_immutable_intent_was_not_persisted():
    from strategies.shared.strategy_capital import FixedCapitalAuthorizationDenied

    _configure(reservation_mode="enforce")
    client = _Client(_snapshot(), intent_result=False)

    with pytest.raises(FixedCapitalAuthorizationDenied, match="ENTRY_INTENT"):
        _prepare(_strategy(client))
    assert [name for name, _ in client.events] == ["snapshot", "intent"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("submitted_quantity", Decimal("0.001200000000000000")),
        ("reservation_id", "00000000-0000-0000-0000-000000000099"),
        ("claim_id", "00000000-0000-0000-0000-000000000099"),
        ("native_side", "SELL"),
    ],
)
def test_enforce_binds_sdk_result_to_immutable_request(field, value):
    from strategies.shared.strategy_capital import FixedCapitalAuthorizationDenied

    _configure(reservation_mode="enforce")
    authorization = _authorization()
    values = {
        "submitted_quantity": Decimal("0.001234567890123456"),
        "reservation_id": authorization["reservation_id"],
        "claim_id": authorization["claim_id"],
        "native_side": "BUY",
    }
    values[field] = value
    sdk_result = SimpleNamespace(
        mode="enforce",
        submitted_quantity=values["submitted_quantity"],
        authorization=authorization,
        approved_reservation_requirement=Decimal("8.100000000000000000"),
        reservation_id=values["reservation_id"],
        claim_id=values["claim_id"],
        native_side=values["native_side"],
    )
    client = _Client(_snapshot(), sdk_result)
    with pytest.raises(FixedCapitalAuthorizationDenied):
        _prepare(_strategy(client))


def _enforce_preparation(client):
    _configure(reservation_mode="enforce")
    authorization = _authorization()
    client.preparation = SimpleNamespace(
        mode="enforce",
        submitted_quantity=Decimal("0.001234567890123456"),
        observation=None,
        authorization=authorization,
        approved_reservation_requirement=Decimal("8.100000000000000000"),
        reservation_id=authorization["reservation_id"],
        claim_id=authorization["claim_id"],
        native_side="BUY",
    )
    return _prepare(_strategy(client))


def test_route_authorization_owns_opaque_ids_and_emits_exact_futures_envelope():
    from strategies.shared.strategy_capital import authorize_fixed_capital_route

    now = datetime.now(timezone.utc)
    client = _Client(_snapshot(now))
    strategy = _strategy(client)
    prepared = _enforce_preparation(client)

    def prove(lease):
        client.events.append(("risk", lease))
        return {
            "lease_id": lease["lease_id"],
            "lease_generation": lease["fencing_generation"],
            "owner_instance_id": "runner-instance-1",
            "instrument_id": "BTCUSDT-PERP.BINANCE",
            "desired_leverage": 3,
            "desired_margin_type": "ISOLATED",
            "recovery_required": False,
            "signed_readback_at": now,
        }

    route = authorize_fixed_capital_route(
        strategy,
        prepared=prepared,
        client_order_id="S6-CID-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        position_side="LONG",
        owner_instance_id="runner-instance-1",
        lease_expires_at=now + timedelta(minutes=1),
        prove_risk_configuration=prove,
        now=now,
    )

    assert [name for name, _ in client.events] == [
        "snapshot",
        "intent",
        "prepare",
        "lease",
        "risk",
        "complete",
        "activate",
    ]
    completion = next(payload for name, payload in client.events if name == "complete")
    assert completion == {
        "lease_id": "00000000-0000-0000-0000-000000000012",
        "lease_generation": 7,
        "owner_instance_id": "runner-instance-1",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "observed_leverage": Decimal("3"),
        "observed_margin_mode": "ISOLATED",
        "signed_readback_at": now,
    }
    accounting = route.params["accounting"]
    assert set(accounting) == {
        "classification",
        "request_id",
        "reservation_id",
        "approved_order_quantity",
        "approved_reservation_requirement",
        "owner_strategy_id",
        "owner_instance_id",
        "symbol",
        "position_side",
        "native_side",
        "claim_id",
        "lease_id",
        "lease_generation",
        "desired_leverage",
        "desired_margin_type",
        "recovery_required",
        "signed_config_readback",
    }
    assert accounting["classification"] == "ENTRY_INCREASE"
    assert accounting["owner_strategy_id"] == "Strategy-A-001"
    assert accounting["symbol"] == "BTCUSDT"
    assert accounting["approved_order_quantity"] == "0.001234567890123456"
    assert accounting["approved_reservation_requirement"] == "8.100000000000000000"
    assert accounting["lease_generation"] == 7
    assert accounting["desired_leverage"] == 3
    assert accounting["desired_margin_type"] == "ISOLATED"
    assert accounting["signed_config_readback"] == {
        "signed_readback_at": now.isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        ),
        "request_id": "S6-CID-1",
        "reservation_id": "00000000-0000-0000-0000-000000000010",
        "lease_id": "00000000-0000-0000-0000-000000000012",
        "lease_generation": 7,
        "owner_instance_id": "runner-instance-1",
        "symbol": "BTCUSDT",
        "desired_leverage": 3,
        "desired_margin_type": "ISOLATED",
    }


def test_route_authorization_emits_exact_spot_envelope_without_futures_fields():
    from strategies.shared.strategy_capital import authorize_fixed_capital_route

    now = datetime.now(timezone.utc)
    client = _Client(_snapshot(now, pool_key="binance_spot"))
    strategy = _strategy(client)
    _configure(reservation_mode="enforce", pool="binance_spot")
    authorization = _authorization(
        approved_order_quantity=Decimal("2.000000000000000000"),
        approved_reservation_requirement=Decimal("20.000000000000000000"),
        capital_policy_hash=_policy("binance_spot").policy_hash,
    )
    client.preparation = SimpleNamespace(
        mode="enforce",
        submitted_quantity=Decimal("2.000000000000000000"),
        authorization=authorization,
        approved_reservation_requirement=Decimal("20.000000000000000000"),
        reservation_id=authorization["reservation_id"],
        claim_id=authorization["claim_id"],
        native_side="BUY",
    )
    prepared = _prepare(
        strategy,
        quantity=Decimal("2.000000000000000000"),
        instrument_id="BTCUSDT.BINANCE",
        position_side="BOTH",
    )

    def forbidden_risk_proof(_lease):
        raise AssertionError("Spot must not acquire or prove a symbol configuration lease")

    route = authorize_fixed_capital_route(
        strategy,
        prepared=prepared,
        client_order_id="S6-CID-1",
        instrument_id="BTCUSDT.BINANCE",
        position_side="BOTH",
        owner_instance_id="runner-instance-1",
        lease_expires_at=now + timedelta(minutes=1),
        prove_risk_configuration=forbidden_risk_proof,
        now=now,
    )
    assert [name for name, _ in client.events] == [
        "snapshot", "intent", "prepare", "activate",
    ]
    accounting = route.params["accounting"]
    assert accounting["symbol"] == "BTCUSDT"
    assert accounting["position_side"] == "BOTH"
    assert "desired_leverage" not in accounting
    assert "desired_margin_type" not in accounting
    assert "owner_instance_id" not in accounting
    assert "lease_id" not in accounting
    assert "lease_generation" not in accounting
    assert "recovery_required" not in accounting


def test_route_authorization_requires_released_completion_before_activation():
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        authorize_fixed_capital_route,
    )

    now = datetime.now(timezone.utc)
    client = _Client(_snapshot(now))
    strategy = _strategy(client)
    prepared = _enforce_preparation(client)
    client.complete_symbol_risk_configuration = lambda **kwargs: {
        "reservation_id": prepared.reservation_id,
        "lease_id": kwargs["lease_id"],
        "fencing_generation": kwargs["lease_generation"],
        "state": "RECOVERY_REQUIRED",
        "block_reason": "foreground readback is stale",
        "replayed": False,
    }
    with pytest.raises(FixedCapitalAuthorizationDenied, match="completion"):
        authorize_fixed_capital_route(
            strategy,
            prepared=prepared,
            client_order_id="S6-CID-1",
            instrument_id="BTCUSDT-PERP.BINANCE",
            position_side="LONG",
            owner_instance_id="runner-instance-1",
            lease_expires_at=now + timedelta(minutes=1),
            prove_risk_configuration=lambda lease: {
                "lease_id": lease["lease_id"],
                "lease_generation": lease["fencing_generation"],
                "owner_instance_id": "runner-instance-1",
                "instrument_id": "BTCUSDT-PERP.BINANCE",
                "desired_leverage": 3,
                "desired_margin_type": "ISOLATED",
                "recovery_required": False,
                "signed_readback_at": now,
            },
            now=now,
        )
    assert "activate" not in [name for name, _ in client.events]


@pytest.mark.parametrize(
    "completion_override",
    [
        {"confirmed_at": datetime.now(timezone.utc) - timedelta(seconds=1)},
        {"replayed": "false"},
        {"fencing_generation": True},
    ],
)
def test_route_authorization_rejects_malformed_release_completion_before_activation(
    completion_override,
):
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        authorize_fixed_capital_route,
    )

    now = datetime.now(timezone.utc)
    client = _Client(_snapshot(now))
    strategy = _strategy(client)
    prepared = _enforce_preparation(client)
    baseline = {
        "reservation_id": prepared.reservation_id,
        "lease_id": "00000000-0000-0000-0000-000000000012",
        "fencing_generation": 7,
        "state": "RELEASED",
        "confirmed_at": now,
        "replayed": False,
    }
    baseline.update(completion_override)
    client.complete_symbol_risk_configuration = lambda **_: baseline
    with pytest.raises(FixedCapitalAuthorizationDenied, match="completion"):
        authorize_fixed_capital_route(
            strategy,
            prepared=prepared,
            client_order_id="S6-CID-1",
            instrument_id="BTCUSDT-PERP.BINANCE",
            position_side="LONG",
            owner_instance_id="runner-instance-1",
            lease_expires_at=now + timedelta(minutes=1),
            prove_risk_configuration=lambda lease: {
                "lease_id": lease["lease_id"],
                "lease_generation": lease["fencing_generation"],
                "owner_instance_id": "runner-instance-1",
                "instrument_id": "BTCUSDT-PERP.BINANCE",
                "desired_leverage": 3,
                "desired_margin_type": "ISOLATED",
                "recovery_required": False,
                "signed_readback_at": now,
            },
            now=now,
        )
    assert "activate" not in [name for name, _ in client.events]


@pytest.mark.parametrize(
    "risk_override",
    [
        {"lease_id": "00000000-0000-0000-0000-000000000099"},
        {"lease_generation": 8},
        {"owner_instance_id": "other-runner"},
        {"instrument_id": "ETHUSDT-PERP.BINANCE"},
        {"recovery_required": True},
        {"signed_readback_at": datetime.now(timezone.utc) - timedelta(seconds=31)},
    ],
)
def test_route_authorization_rejects_cross_identity_or_stale_risk_before_activation(
    risk_override,
):
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        authorize_fixed_capital_route,
    )

    now = datetime.now(timezone.utc)
    client = _Client(_snapshot(now))
    strategy = _strategy(client)
    prepared = _enforce_preparation(client)
    baseline = {
        "lease_id": "00000000-0000-0000-0000-000000000012",
        "lease_generation": 7,
        "owner_instance_id": "runner-instance-1",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "desired_leverage": 3,
        "desired_margin_type": "ISOLATED",
        "recovery_required": False,
        "signed_readback_at": now,
    }
    baseline.update(risk_override)

    with pytest.raises(FixedCapitalAuthorizationDenied, match="risk"):
        authorize_fixed_capital_route(
            strategy,
            prepared=prepared,
            client_order_id="S6-CID-1",
            instrument_id="BTCUSDT-PERP.BINANCE",
            position_side="LONG",
            owner_instance_id="runner-instance-1",
            lease_expires_at=now + timedelta(minutes=1),
            prove_risk_configuration=lambda _: baseline,
            now=now,
        )
    assert "activate" not in [name for name, _ in client.events]


def test_route_binding_rejects_cross_identity_and_clears_only_exact_terminal():
    from strategies.shared.strategy_capital import (
        FixedCapitalAuthorizationDenied,
        clear_fixed_capital_route_binding,
        fixed_capital_route_binding,
    )

    strategy = _strategy(_Client(_snapshot()))
    binding = {"request_id": "CID-1", "reservation_id": "reservation-1"}
    setattr(strategy, "_fixed_capital_route_bindings", {"CID-1": binding})
    assert fixed_capital_route_binding(strategy, "CID-1") == binding
    with pytest.raises(FixedCapitalAuthorizationDenied, match="identity"):
        clear_fixed_capital_route_binding(
            strategy,
            client_order_id="CID-1",
            reservation_id="reservation-other",
        )
    assert fixed_capital_route_binding(strategy, "CID-1") == binding
    assert clear_fixed_capital_route_binding(
        strategy,
        client_order_id="CID-1",
        reservation_id="reservation-1",
    ) is True
    assert fixed_capital_route_binding(strategy, "CID-1") is None
