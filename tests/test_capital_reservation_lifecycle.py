from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from strategies.shared import strategy_capital


POOL = "binance_usdtm_futures"
STRATEGY = "s3_machete_v8b_binance_nt"
RESERVATION = "00000000-0000-0000-0000-000000000101"
CLAIM = "00000000-0000-0000-0000-000000000201"
EPOCH = "00000000-0000-0000-0000-000000000301"
LEASE = "00000000-0000-0000-0000-000000000401"


def _row(**overrides):
    row = {
        "claim_id": CLAIM,
        "reservation_id": RESERVATION,
        "pool_key": POOL,
        "epoch_id": EPOCH,
        "strategy_id": STRATEGY,
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "position_side": "LONG",
        "venue_position_id": "BTCUSDT-PERP.BINANCE-LONG",
        "request_id": "ENTRY-S3-001",
        "claim_lifecycle_state": "ACTIVE",
        "reservation_state": "SUBMITTING",
        "client_order_id": "ENTRY-S3-001",
        "venue_order_id": None,
        "held_quantity": Decimal("10"),
        "committed_quantity": Decimal("0"),
        "lease_id": LEASE,
        "lease_fencing_generation": 4,
        "lease_state": "MUTATING",
        "lease_expires_at": datetime(2026, 11, 10, 1, tzinfo=timezone.utc),
    }
    row.update(overrides)
    return row


class _Client:
    def __init__(self, rows=(), *, consume_result=None, submitted_result=None):
        self.rows = tuple(rows)
        self.consume_result = consume_result
        self.submitted_result = submitted_result
        self.bootstrap_calls = []
        self.release_calls = []
        self.submitted_calls = []
        self.consume_calls = []

    def read_strategy_reservation_bootstrap(self, *, pool):
        self.bootstrap_calls.append(pool)
        return self.rows

    def release_proven_unsubmitted_strategy_reservation(self, reservation_id):
        self.release_calls.append(reservation_id)
        return {
            "reservation_id": reservation_id,
            "claim_id": CLAIM,
            "state": "RELEASED",
            "claim_state": "ACTIVE",
            "proof_order_event_id": 91,
            "replayed": False,
        }

    def mark_strategy_reservation_submitted(
        self,
        reservation_id,
        client_order_id,
        venue_order_id,
    ):
        self.submitted_calls.append(
            (reservation_id, client_order_id, venue_order_id),
        )
        return self.submitted_result or {
            "reservation_id": reservation_id,
            "state": "SUBMITTED",
            "replayed": False,
        }

    def consume_strategy_reservation(
        self,
        reservation_id,
        venue_order_id,
        venue_fill_id,
        filled_requirement,
        binance_reflected_at,
    ):
        self.consume_calls.append(
            (
                reservation_id,
                venue_order_id,
                venue_fill_id,
                filled_requirement,
                binance_reflected_at,
            ),
        )
        return self.consume_result or {
            "reservation_id": reservation_id,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("7.5"),
            "committed_quantity": Decimal("2.5"),
            "replayed": False,
        }


@pytest.fixture(autouse=True)
def _clean_lifecycle_state():
    strategy_capital._reset_fixed_capital_lifecycle_for_tests()
    yield
    strategy_capital._reset_fixed_capital_lifecycle_for_tests()


def test_bootstrap_reads_once_and_registers_exact_claims_without_wildcard():
    client = _Client([_row()])
    registered = []

    rows = strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )

    assert client.bootstrap_calls == [POOL]
    assert len(rows) == 1
    assert registered == [
        strategy_capital.FixedCapitalBootstrapClaim(
            strategy_id=STRATEGY,
            pool_key=POOL,
            claim_id=CLAIM,
            reservation_id=RESERVATION,
            instrument_id="BTCUSDT-PERP.BINANCE",
            position_side="LONG",
            venue_position_id="BTCUSDT-PERP.BINANCE-LONG",
            request_id="ENTRY-S3-001",
            client_order_id="ENTRY-S3-001",
            claim_lifecycle_state="ACTIVE",
            reservation_state="SUBMITTING",
        ),
    ]
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is True
    with pytest.raises(RuntimeError, match="already bootstrapped"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )
    assert client.bootstrap_calls == [POOL]


def test_bootstrap_registers_claim_but_does_not_retain_terminal_filled_binding():
    client = _Client(
        [
            _row(
                reservation_state="FILLED",
                venue_order_id="9001",
                held_quantity=Decimal("0"),
                committed_quantity=Decimal("10"),
            ),
        ],
    )
    registered = []

    rows = strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )

    assert len(rows) == 1
    assert len(registered) == 1
    assert registered[0].claim_id == CLAIM
    assert registered[0].reservation_state == "FILLED"
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is True
    assert (STRATEGY, "ENTRY-S3-001") not in (
        strategy_capital._fixed_capital_lifecycle_bindings
    )


@pytest.mark.parametrize(
    ("reservation_state", "venue_order_id"),
    [
        ("HELD", None),
        ("SUBMITTING", None),
        ("SUBMITTED", "9001"),
        ("PARTIALLY_FILLED", "9001"),
        ("RELEASE_PENDING", "9001"),
        ("EXPIRED_BLOCKED", "9001"),
    ],
)
def test_bootstrap_rejects_nonterminal_binding_without_exact_client_order_id(
    reservation_state,
    venue_order_id,
):
    client = _Client([
        _row(
            reservation_state=reservation_state,
            venue_order_id=venue_order_id,
            client_order_id=None,
        ),
    ])
    registered = []

    with pytest.raises(RuntimeError, match="client order"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False
    assert strategy_capital._fixed_capital_lifecycle_bindings == {}
    assert strategy_capital.fixed_capital_lifecycle_client(STRATEGY) is None


def test_malformed_second_pool_preserves_first_pool_domain_and_shared_client():
    second_pool = "binance_spot"
    client = _Client([_row()])
    registered = []
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )
    first_binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    client.rows = (
        _row(
            pool_key=second_pool,
            claim_id="00000000-0000-0000-0000-000000000202",
            reservation_id="00000000-0000-0000-0000-000000000102",
            request_id="ENTRY-S3-002",
            client_order_id=None,
            instrument_id="AUDIOUSDT.BINANCE",
            position_side="BOTH",
            venue_position_id=None,
        ),
    )

    with pytest.raises(RuntimeError, match="client order"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=second_pool,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is True
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, second_pool) is False
    assert strategy_capital._fixed_capital_lifecycle_bindings == {
        (STRATEGY, "ENTRY-S3-001"): first_binding,
    }
    assert strategy_capital.fixed_capital_lifecycle_client(STRATEGY) is client
    assert len(registered) == 1


def test_valid_second_pool_rejects_distinct_lifecycle_client_before_registration():
    second_pool = "binance_spot"
    client_a = _Client([_row()])
    registered = []
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client_a,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )
    first_binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    client_b = _Client([
        _row(
            pool_key=second_pool,
            claim_id="00000000-0000-0000-0000-000000000202",
            reservation_id="00000000-0000-0000-0000-000000000102",
            request_id="ENTRY-S3-002",
            client_order_id="ENTRY-S3-002",
            instrument_id="AUDIOUSDT.BINANCE",
            position_side="BOTH",
            venue_position_id=None,
        ),
    ])

    with pytest.raises(RuntimeError, match="lifecycle client"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client_b,
            pool=second_pool,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert client_b.bootstrap_calls == [second_pool]
    assert len(registered) == 1
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is True
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, second_pool) is False
    assert strategy_capital._fixed_capital_lifecycle_bindings == {
        (STRATEGY, "ENTRY-S3-001"): first_binding,
    }
    assert strategy_capital.fixed_capital_lifecycle_client(STRATEGY) is client_a


def test_valid_second_pool_accepts_same_lifecycle_client_identity():
    second_pool = "binance_spot"
    client = _Client([_row()])
    registered = []
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )
    client.rows = (
        _row(
            pool_key=second_pool,
            claim_id="00000000-0000-0000-0000-000000000202",
            reservation_id="00000000-0000-0000-0000-000000000102",
            request_id="ENTRY-S3-002",
            client_order_id="ENTRY-S3-002",
            instrument_id="AUDIOUSDT.BINANCE",
            position_side="BOTH",
            venue_position_id=None,
        ),
    )

    rows = strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=second_pool,
        strategy_id=STRATEGY,
        register_claim=registered.append,
    )

    assert len(rows) == 1
    assert [claim.client_order_id for claim in registered] == [
        "ENTRY-S3-001",
        "ENTRY-S3-002",
    ]
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is True
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, second_pool) is True
    assert set(strategy_capital._fixed_capital_lifecycle_bindings) == {
        (STRATEGY, "ENTRY-S3-001"),
        (STRATEGY, "ENTRY-S3-002"),
    }
    assert strategy_capital.fixed_capital_lifecycle_client(STRATEGY) is client


def test_bridge_writer_resolves_only_the_exact_bound_reservation_identity():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.fixed_capital_lifecycle_reservation_id(
        strategy_id=STRATEGY,
        client_order_id="ENTRY-S3-001",
        instrument_id="BTCUSDT-PERP.BINANCE",
    ) == RESERVATION
    assert strategy_capital.fixed_capital_lifecycle_reservation_id(
        strategy_id=STRATEGY,
        client_order_id="UNBOUND-EXIT",
        instrument_id="BTCUSDT-PERP.BINANCE",
    ) is None
    with pytest.raises(
        strategy_capital.FixedCapitalAuthorizationDenied,
        match="contradictory",
    ):
        strategy_capital.fixed_capital_lifecycle_reservation_id(
            strategy_id=STRATEGY,
            client_order_id="ENTRY-S3-001",
            instrument_id="ETHUSDT-PERP.BINANCE",
        )


@pytest.mark.parametrize(
    "rows,match",
    [
        ([_row(), _row()], "duplicate reservation"),
        ([_row(strategy_id="other")], "cross-strategy"),
        ([_row(pool_key="other")], "cross-pool"),
        ([_row(position_side="BOTH", venue_position_id="*-BOTH")], "venue position"),
    ],
)
def test_bootstrap_rejects_ambiguous_rows_and_leaves_execution_unavailable(rows, match):
    client = _Client(rows)
    registered = []
    with pytest.raises(RuntimeError, match=match):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )
    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False


def test_bootstrap_rejects_reused_claim_with_contradictory_exact_identity():
    second_reservation = "00000000-0000-0000-0000-000000000102"
    client = _Client(
        [
            _row(),
            _row(
                reservation_id=second_reservation,
                request_id="ENTRY-S3-002",
                client_order_id="ENTRY-S3-002",
                instrument_id="ETHUSDT-PERP.BINANCE",
                venue_position_id="ETHUSDT-PERP.BINANCE-LONG",
            ),
        ],
    )
    registered = []

    with pytest.raises(RuntimeError, match="claim identity"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False


@pytest.mark.parametrize(
    "reservation_state,venue_order_id",
    [
        ("SUBMITTING", "9001"),
        ("SUBMITTED", None),
        ("PARTIALLY_FILLED", ""),
        ("FILLED", " 9001 "),
    ],
)
def test_bootstrap_rejects_contradictory_or_noncanonical_venue_route_identity(
    reservation_state,
    venue_order_id,
):
    client = _Client([
        _row(
            reservation_state=reservation_state,
            venue_order_id=venue_order_id,
        ),
    ])
    registered = []

    with pytest.raises((RuntimeError, ValueError), match=r"venue[_ ]order"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False


def test_bootstrap_rejects_lifecycle_registry_overflow_before_registration(
    monkeypatch,
):
    monkeypatch.setattr(
        strategy_capital,
        "_MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY",
        1,
        raising=False,
    )
    client = _Client([
        _row(),
        _row(
            claim_id="00000000-0000-0000-0000-000000000202",
            reservation_id="00000000-0000-0000-0000-000000000102",
            request_id="ENTRY-S3-002",
            client_order_id="ENTRY-S3-002",
        ),
    ])
    registered = []

    with pytest.raises(RuntimeError, match="lifecycle registry is full"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False


def test_bootstrap_rejects_oversized_raw_response_before_row_validation(monkeypatch):
    monkeypatch.setattr(
        strategy_capital,
        "_MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY",
        1,
    )
    client = _Client([_row(), object()])
    registered = []

    with pytest.raises(RuntimeError, match="lifecycle registry is full"):
        strategy_capital.bootstrap_fixed_capital_reservations(
            client=client,
            pool=POOL,
            strategy_id=STRATEGY,
            register_claim=registered.append,
        )

    assert registered == []
    assert strategy_capital.fixed_capital_execution_ready(STRATEGY, POOL) is False
    assert strategy_capital._fixed_capital_lifecycle_bindings == {}


def test_runtime_route_rejects_global_lifecycle_overflow_before_activation(
    monkeypatch,
):
    monkeypatch.setattr(
        strategy_capital,
        "_MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY",
        1,
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=_Client([_row()]),
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    strategy = SimpleNamespace(
        id=STRATEGY,
        _fixed_capital_route_bindings={},
    )

    with pytest.raises(
        strategy_capital.FixedCapitalAuthorizationDenied,
        match="lifecycle registry is full",
    ):
        strategy_capital._ensure_fixed_route_slot(
            strategy,
            "ENTRY-S3-002",
            "00000000-0000-0000-0000-000000000102",
        )

    assert strategy._fixed_capital_route_bindings == {}


def test_durable_local_denial_releases_once():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    denied = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id=None,
    )
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=denied,
        event_type="DENIED",
        durable_event_id=91,
        client=client,
    ) is True
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=denied,
        event_type="DENIED",
        durable_event_id=91,
        client=client,
    ) is True
    assert client.release_calls == [RESERVATION]


def test_durable_local_denial_clears_only_the_exact_live_route_binding():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    strategy = SimpleNamespace(
        id=STRATEGY,
        _fixed_capital_route_bindings={
            "ENTRY-S3-001": {"reservation_id": RESERVATION},
        },
    )
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    binding.route_strategy = strategy

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id=None,
        ),
        event_type="DENIED",
        durable_event_id=91,
        client=client,
    ) is True
    assert strategy._fixed_capital_route_bindings == {}
    assert (STRATEGY, "ENTRY-S3-001") not in (
        strategy_capital._fixed_capital_lifecycle_bindings
    )


def test_restart_replays_only_durable_local_denial_capability():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    assert strategy_capital.replay_fixed_capital_local_denials(
        strategy_id=STRATEGY,
        client=client,
        has_durable_local_denial=lambda binding: binding.client_order_id == "ENTRY-S3-001",
    ) == 1
    assert client.release_calls == [RESERVATION]


def test_accepted_and_each_fill_slice_update_durable_lifecycle_exactly_once():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    accepted = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id="9001",
    )
    fill = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id="9001",
        trade_id="fill-1",
        last_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
        ts_event=1_799_999_999_000_000_000,
        reconciliation=False,
    )
    order = SimpleNamespace(
        quantity=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=accepted,
        event_type="ACCEPTED",
        durable_event_id=101,
        client=client,
    ) is True
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=fill,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=fill,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert client.submitted_calls == [(RESERVATION, "ENTRY-S3-001", "9001")]
    assert len(client.consume_calls) == 1
    assert client.consume_calls[0][3] == Decimal("2.50")
    assert client.consume_calls[0][4] == datetime(
        2027, 1, 15, 7, 59, 59, tzinfo=timezone.utc,
    )


@pytest.mark.parametrize(
    ("order_status", "last_qty", "filled_qty", "consume_result", "requirement"),
    [
        (
            "PARTIALLY_FILLED",
            Decimal("0.25"),
            Decimal("0.25"),
            {
                "reservation_id": RESERVATION,
                "state": "PARTIALLY_FILLED",
                "held_quantity": Decimal("7.5"),
                "committed_quantity": Decimal("2.5"),
                "replayed": False,
            },
            Decimal("2.5"),
        ),
        (
            "FILLED",
            Decimal("1"),
            Decimal("1"),
            {
                "reservation_id": RESERVATION,
                "state": "FILLED",
                "held_quantity": Decimal("0"),
                "committed_quantity": Decimal("10"),
                "replayed": False,
            },
            Decimal("10"),
        ),
    ],
    ids=["partial", "final"],
)
def test_reconciliation_fill_consumes_durable_reservation_exactly_once(
    order_status,
    last_qty,
    filled_qty,
    consume_result,
    requirement,
):
    client = _Client(
        [_row(reservation_state="SUBMITTED", venue_order_id="9001")],
        consume_result=consume_result,
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    event = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id="9001",
        trade_id="reconciliation-fill-1",
        last_qty=SimpleNamespace(as_decimal=lambda: last_qty),
        ts_event=1_799_999_999_000_000_000,
        reconciliation=True,
    )
    order = SimpleNamespace(
        quantity=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        filled_qty=SimpleNamespace(as_decimal=lambda: filled_qty),
        status=order_status,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert client.consume_calls == [
        (
            RESERVATION,
            "9001",
            "reconciliation-fill-1",
            requirement,
            datetime(2027, 1, 15, 7, 59, 59, tzinfo=timezone.utc),
        ),
    ]
    binding = strategy_capital._fixed_capital_lifecycle_bindings.get(
        (STRATEGY, "ENTRY-S3-001"),
    )
    if order_status == "FILLED":
        assert binding is None
    else:
        assert binding is not None
        assert binding.reservation_state == "PARTIALLY_FILLED"
        assert binding.held_quantity == Decimal("7.5")
        assert binding.committed_quantity == Decimal("2.5")

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert len(client.consume_calls) == 1


def test_restart_accepts_exact_already_applied_partial_fill_replay():
    client = _Client(
        [
            _row(
                reservation_state="PARTIALLY_FILLED",
                venue_order_id="9001",
                held_quantity=Decimal("7.5"),
                committed_quantity=Decimal("2.5"),
            ),
        ],
        consume_result={
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("7.5"),
            "committed_quantity": Decimal("2.5"),
            "replayed": True,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="fill-before-restart",
            last_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
            ts_event=1_799_999_999_000_000_000,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(
            quantity=SimpleNamespace(as_decimal=lambda: Decimal("1")),
            filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
        ),
    ) is True
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    assert binding.held_quantity == Decimal("7.5")
    assert binding.committed_quantity == Decimal("2.5")
    assert binding.consumed_fill_ids == {"fill-before-restart"}


def test_restart_replay_uses_positive_quantum_when_isolated_slice_rounds_zero():
    client = _Client(
        [
            _row(
                reservation_state="PARTIALLY_FILLED",
                venue_order_id="9001",
                held_quantity=Decimal("0.000000000000000009"),
                committed_quantity=Decimal("0.000000000000000001"),
            ),
        ],
        consume_result={
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("0.000000000000000009"),
            "committed_quantity": Decimal("0.000000000000000001"),
            "replayed": True,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="fill-quantum-replay",
            last_qty=SimpleNamespace(as_decimal=lambda: Decimal("1")),
            ts_event=1_799_999_999_000_000_000,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(
            quantity=SimpleNamespace(as_decimal=lambda: Decimal("100")),
            filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("5")),
        ),
    ) is True
    assert client.consume_calls[0][3] == Decimal("0.000000000000000001")


def test_ambiguous_fill_commit_accepts_exact_replayed_post_transition():
    client = _Client([_row(reservation_state="SUBMITTED", venue_order_id="9001")])
    replayed_result = {
        "reservation_id": RESERVATION,
        "state": "PARTIALLY_FILLED",
        "held_quantity": Decimal("7.5"),
        "committed_quantity": Decimal("2.5"),
        "replayed": True,
    }
    attempts = 0

    def consume_after_ambiguous_commit(
        reservation_id,
        venue_order_id,
        venue_fill_id,
        filled_requirement,
        binance_reflected_at,
    ):
        nonlocal attempts
        attempts += 1
        client.consume_calls.append(
            (
                reservation_id,
                venue_order_id,
                venue_fill_id,
                filled_requirement,
                binance_reflected_at,
            ),
        )
        if attempts == 1:
            raise TimeoutError("response lost after durable commit")
        return replayed_result

    client.consume_strategy_reservation = consume_after_ambiguous_commit
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    event = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id="9001",
        trade_id="fill-ambiguous-commit",
        last_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
        ts_event=1_799_999_999_000_000_000,
        reconciliation=False,
    )
    order = SimpleNamespace(
        quantity=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is False
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    assert binding.held_quantity == Decimal("10")
    assert binding.committed_quantity == Decimal("0")

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert binding.held_quantity == Decimal("7.5")
    assert binding.committed_quantity == Decimal("2.5")
    assert binding.consumed_fill_ids == {"fill-ambiguous-commit"}


def test_accepted_rejects_cross_reservation_sdk_response_before_local_binding():
    client = _Client(
        [_row()],
        submitted_result={
            "reservation_id": "00000000-0000-0000-0000-000000000999",
            "state": "SUBMITTED",
            "replayed": False,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
        ),
        event_type="ACCEPTED",
        durable_event_id=101,
        client=client,
    ) is False
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    assert binding.reservation_state == "SUBMITTING"
    assert binding.venue_order_id is None


@pytest.mark.parametrize(
    ("last_qty", "order_quantity", "ts_event"),
    [
        (None, SimpleNamespace(as_decimal=lambda: Decimal("1")), 1_799_999_999_000_000_000),
        (
            SimpleNamespace(as_decimal=lambda: "0.25"),
            SimpleNamespace(as_decimal=lambda: Decimal("1")),
            1_799_999_999_000_000_000,
        ),
        (SimpleNamespace(as_decimal=lambda: Decimal("0.25")), None, 1_799_999_999_000_000_000),
        (
            SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
            SimpleNamespace(as_decimal=lambda: Decimal("1")),
            10**30,
        ),
    ],
    ids=["missing-fill-quantity", "non-decimal-fill", "missing-order-quantity", "timestamp-overflow"],
)
def test_malformed_fill_input_fails_closed_without_escaping_actor_callback(
    last_qty,
    order_quantity,
    ts_event,
):
    client = _Client([_row(reservation_state="SUBMITTED", venue_order_id="9001")])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="malformed-fill",
            last_qty=last_qty,
            ts_event=ts_event,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(quantity=order_quantity),
    ) is False
    assert client.consume_calls == []


@pytest.mark.parametrize(
    "consume_result",
    [
        {
            "reservation_id": "00000000-0000-0000-0000-000000000999",
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("7.5"),
            "committed_quantity": Decimal("2.5"),
        },
        {
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("NaN"),
            "committed_quantity": Decimal("2.5"),
        },
        {
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("7.5"),
            "committed_quantity": Decimal("Infinity"),
        },
        {
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("7.5"),
            "committed_quantity": Decimal("2.4"),
        },
    ],
    ids=["cross-reservation", "nan-held", "infinite-committed", "quantity-sum-drift"],
)
def test_malformed_fill_sdk_response_never_mutates_local_authority(consume_result):
    client = _Client(
        [_row(reservation_state="SUBMITTED", venue_order_id="9001")],
        consume_result=consume_result,
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="fill-malformed-response",
            last_qty=SimpleNamespace(as_decimal=lambda: Decimal("0.25")),
            ts_event=1_799_999_999_000_000_000,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(
            quantity=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        ),
    ) is False
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    assert binding.reservation_state == "SUBMITTED"
    assert binding.held_quantity == Decimal("10")
    assert binding.committed_quantity == Decimal("0")
    assert "fill-malformed-response" not in binding.consumed_fill_ids


def test_fill_requirement_is_bounded_to_exact_numeric_38_18_decimal():
    client = _Client(
        [_row()],
        consume_result={
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("6.666666666666666667"),
            "committed_quantity": Decimal("3.333333333333333333"),
            "replayed": False,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
        ),
        event_type="ACCEPTED",
        durable_event_id=101,
        client=client,
    ) is True
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="fill-repeating-ratio",
            last_qty=SimpleNamespace(as_decimal=lambda: Decimal("1")),
            ts_event=1_799_999_999_000_000_000,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(
            quantity=SimpleNamespace(as_decimal=lambda: Decimal("3")),
            filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        ),
    ) is True

    requirement = client.consume_calls[0][3]
    assert requirement == Decimal("3.333333333333333333")
    assert requirement.as_tuple().exponent == -18


def test_fill_requirement_uses_authoritative_positive_numeric_rounding():
    client = _Client(
        [_row()],
        consume_result={
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("3.333333333333333333"),
            "committed_quantity": Decimal("6.666666666666666667"),
            "replayed": False,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
        ),
        event_type="ACCEPTED",
        durable_event_id=101,
        client=client,
    ) is True

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
            trade_id="fill-round-up",
            last_qty=SimpleNamespace(as_decimal=lambda: Decimal("2")),
            ts_event=1_799_999_999_000_000_000,
            reconciliation=False,
        ),
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=SimpleNamespace(
            quantity=SimpleNamespace(as_decimal=lambda: Decimal("3")),
            filled_qty=SimpleNamespace(as_decimal=lambda: Decimal("2")),
        ),
    ) is True
    assert client.consume_calls[0][3] == Decimal("6.666666666666666667")


def test_successive_partial_fills_use_cumulative_target_rounding_carry():
    client = _Client([_row(reservation_state="SUBMITTED", venue_order_id="9001")])
    results = iter(
        [
            {
                "reservation_id": RESERVATION,
                "state": "PARTIALLY_FILLED",
                "held_quantity": Decimal("6.666666666666666667"),
                "committed_quantity": Decimal("3.333333333333333333"),
                "replayed": False,
            },
            {
                "reservation_id": RESERVATION,
                "state": "PARTIALLY_FILLED",
                "held_quantity": Decimal("3.333333333333333333"),
                "committed_quantity": Decimal("6.666666666666666667"),
                "replayed": False,
            },
        ],
    )

    def consume_with_cumulative_carry(
        reservation_id,
        venue_order_id,
        venue_fill_id,
        filled_requirement,
        binance_reflected_at,
    ):
        client.consume_calls.append(
            (
                reservation_id,
                venue_order_id,
                venue_fill_id,
                filled_requirement,
                binance_reflected_at,
            ),
        )
        return next(results)

    client.consume_strategy_reservation = consume_with_cumulative_carry
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )

    for sequence in (1, 2):
        assert strategy_capital.process_fixed_capital_order_event(
            strategy_id=STRATEGY,
            event=SimpleNamespace(
                client_order_id="ENTRY-S3-001",
                venue_order_id="9001",
                trade_id=f"fill-carry-{sequence}",
                last_qty=SimpleNamespace(as_decimal=lambda: Decimal("1")),
                ts_event=1_799_999_999_000_000_000 + sequence,
                reconciliation=False,
            ),
            event_type="FILLED",
            durable_event_id=101 + sequence,
            client=client,
            order=SimpleNamespace(
                quantity=SimpleNamespace(as_decimal=lambda: Decimal("3")),
                filled_qty=SimpleNamespace(
                    as_decimal=lambda value=sequence: Decimal(value),
                ),
            ),
        ) is True

    assert [call[3] for call in client.consume_calls] == [
        Decimal("3.333333333333333333"),
        Decimal("3.333333333333333334"),
    ]


def test_final_fill_consumes_exact_held_dust_and_requires_filled_response():
    client = _Client(
        [
            _row(
                reservation_state="PARTIALLY_FILLED",
                venue_order_id="9001",
                held_quantity=Decimal("0.000000000000000001"),
                committed_quantity=Decimal("9.999999999999999999"),
            ),
        ],
        consume_result={
            "reservation_id": RESERVATION,
            "state": "PARTIALLY_FILLED",
            "held_quantity": Decimal("0.000000000000000001"),
            "committed_quantity": Decimal("9.999999999999999999"),
            "replayed": False,
        },
    )
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    event = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id="9001",
        trade_id="fill-final",
        last_qty=SimpleNamespace(as_decimal=lambda: Decimal("1")),
        ts_event=1_799_999_999_000_000_000,
        reconciliation=False,
    )
    order = SimpleNamespace(
        quantity=SimpleNamespace(as_decimal=lambda: Decimal("3")),
        status="FILLED",
    )

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is False
    assert client.consume_calls[0][3] == Decimal("0.000000000000000001")
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    assert "fill-final" not in binding.consumed_fill_ids

    client.consume_result = {
        "reservation_id": RESERVATION,
        "state": "FILLED",
        "held_quantity": Decimal("0"),
        "committed_quantity": Decimal("10"),
        "replayed": False,
    }
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=event,
        event_type="FILLED",
        durable_event_id=102,
        client=client,
        order=order,
    ) is True
    assert len(client.consume_calls) == 2
    assert (STRATEGY, "ENTRY-S3-001") not in (
        strategy_capital._fixed_capital_lifecycle_bindings
    )


def test_missing_terminal_venue_proof_never_releases_remaining_hold():
    client = _Client([_row()])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    canceled_without_venue = SimpleNamespace(
        client_order_id="ENTRY-S3-001",
        venue_order_id=None,
    )
    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=canceled_without_venue,
        event_type="CANCELED",
        durable_event_id=103,
        client=client,
    ) is False
    assert client.release_calls == []
    assert client.consume_calls == []


@pytest.mark.parametrize("event_type", ["REJECTED", "CANCELED", "EXPIRED"])
def test_terminal_venue_evidence_clears_only_local_registry_not_reservation(
    event_type,
):
    client = _Client([_row(reservation_state="SUBMITTED", venue_order_id="9001")])
    strategy_capital.bootstrap_fixed_capital_reservations(
        client=client,
        pool=POOL,
        strategy_id=STRATEGY,
        register_claim=lambda claim: None,
    )
    strategy = SimpleNamespace(
        id=STRATEGY,
        _fixed_capital_route_bindings={
            "ENTRY-S3-001": {"reservation_id": RESERVATION},
        },
    )
    binding = strategy_capital._fixed_capital_lifecycle_bindings[
        (STRATEGY, "ENTRY-S3-001")
    ]
    binding.route_strategy = strategy

    assert strategy_capital.process_fixed_capital_order_event(
        strategy_id=STRATEGY,
        event=SimpleNamespace(
            client_order_id="ENTRY-S3-001",
            venue_order_id="9001",
        ),
        event_type=event_type,
        durable_event_id=103,
        client=client,
    ) is True
    assert client.release_calls == []
    assert strategy._fixed_capital_route_bindings == {}
    assert (STRATEGY, "ENTRY-S3-001") not in (
        strategy_capital._fixed_capital_lifecycle_bindings
    )
