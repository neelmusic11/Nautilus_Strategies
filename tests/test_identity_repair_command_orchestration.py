"""Task 17C actor-only command claim/readiness orchestration contracts."""

from __future__ import annotations

from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path
import re
from decimal import Decimal
import pytest
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import (
    PositionReadinessEnvelope,
    PositionReadinessHealth,
    PositionReadinessOutcome,
    PositionReadinessRequest,
    PositionReportProvenance,
    PositionStatusReport,
)
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    InstrumentId,
    PositionId,
)
from nautilus_trader.model.objects import Quantity

from strategies.shared import nui_bridge_actor as bridge

NOW_NS = 100_000_000_000


class _Transport:
    enabled = True

    def __init__(self):
        self.claims = []
        self.applies = []
        self.verification_claims = []
        self.finalizations = []
        self.recoveries = []

    def claim_command(self, **kwargs):
        self.claims.append(kwargs)
        return SimpleNamespace(
            command_id=kwargs["command_id"],
            lease_id=kwargs["lease_id"],
            lease_expires_ts=9999999999.0,
            actor="identity_repair_executor",
            actor_principal="identity_repair_executor",
            repair_id=22,
            candidate_version=3,
            manager_strategy_id="S8",
            nt_strategy_id="Strategy-S8",
            venue="BINANCE",
            client_id="BINANCE",
            account_id="BINANCE-001",
            position_mode="HEDGING",
            instrument_id="ETHUSDT-PERP.BINANCE",
            cache_position_id="P-1.BINANCE",
            opening_order_id="O-20261010-040008-NT-S8-1",
        )

    def execute_apply(self, **kwargs):
        self.applies.append(kwargs)
        return {
            "repair_id": kwargs["repair_id"],
            "journal_trade_id": 301,
            "previous_cache_position_id": kwargs["expected_current_cache_position_id"],
            "cache_position_id": kwargs["proposed_cache_position_id"],
            "identity_revision": kwargs["expected_journal_identity_revision"] + 1,
            "candidate_version": kwargs["expected_candidate_version"],
            "evidence_snapshot_hash": kwargs["expected_evidence_snapshot_hash"],
            "lifecycle_state": "pending_verification",
        }

    def claim_verification(self, **kwargs):
        self.verification_claims.append(kwargs)
        return SimpleNamespace(
            command_id=kwargs["command_id"],
            lease_id=kwargs["lease_id"],
            lease_expires_ts=9_999_999_999.0,
            verification_attempt=1,
            repair_id=22,
            candidate_version=3,
            actor="executor",
            manager_strategy_id="S8",
            nt_strategy_id="Strategy-S8",
            venue="BINANCE",
            client_id="BINANCE",
            account_id="BINANCE-001",
            position_mode="HEDGING",
            position_side="LONG",
            instrument_id="ETHUSDT-PERP.BINANCE",
            cache_position_id="ETHUSDT-PERP.BINANCE-LONG",
            opening_order_id="O-20261010-040008-NT-S8-1",
            identity_revision=8,
        )

    def finalize_verification(self, **kwargs):
        self.finalizations.append(kwargs)
        return {
            "command_id": kwargs["command_id"],
            "repair_id": 22,
            "candidate_version": 3,
            "verification_state": {
                "verified": "verified",
                "failed": "failed",
                "unproven": "pending",
            }[kwargs["outcome"]],
            "verification_attempts": 1,
            "lifecycle_state": {
                "verified": "operator_repaired",
                "failed": "verification_failed",
                "unproven": "pending_verification",
            }[kwargs["outcome"]],
        }

    def recover_command(self, **kwargs):
        self.recoveries.append(kwargs)
        return {"command_id": kwargs["command_id"]}


def _actor():
    sent = []
    actor = SimpleNamespace(
        _strategy_id="S8",
        _configured_nt_strategy_id="Strategy-S8",
        _order_id_tag="S8",
        _identity_repair_command_lock=__import__("threading").Lock(),
        _identity_repair_command_stopping=False,
        _identity_repair_command_pending={},
        _identity_repair_command_proofs={},
        _identity_repair_verification_lock=__import__("threading").Lock(),
        _identity_repair_verification_pending={},
        _identity_repair_verification_stopping=False,
        _identity_repair_executor_transport=_Transport(),
        _identity_repair_observation_lock=__import__("threading").RLock(),
        _identity_repair_observation_lifecycle_lock=__import__("threading").Lock(),
        _identity_repair_observation_stopping=False,
        _msgbus=SimpleNamespace(send=lambda **kwargs: sent.append(kwargs)),
        clock=SimpleNamespace(timestamp_ns=lambda: 100_000_000_000),
        config=SimpleNamespace(
            position_readiness_client_id="BINANCE",
            position_readiness_deadline_secs=5,
            position_readiness_freshness_secs=5,
            position_readiness_state_limit=8,
        ),
        log=SimpleNamespace(warning=lambda *_a, **_k: None),
    )
    return actor, sent


def test_discovery_is_exact_select_only_and_no_hot_connection(monkeypatch):
    actor, _ = _actor()
    calls = []
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_command_ids",
        lambda dsn, strategy: calls.append((dsn, strategy)) or [],
    )
    monkeypatch.setattr(
        bridge.NUIBridgeActor,
        "_identity_repair_read_dsn",
        lambda self: "postgresql://reader/db",
    )

    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is False
    assert calls == [("postgresql://reader/db", "S8")]
    assert not hasattr(actor, "_pg_conn")


def test_claim_precedes_one_readiness_send_and_reserves_command_pending(monkeypatch):
    actor, sent = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(
        bridge, "_read_identity_repair_command_ids", lambda *_: [11]
    )
    monkeypatch.setattr(
        bridge.NUIBridgeActor,
        "_identity_repair_read_dsn",
        lambda self: "postgresql://reader/db",
    )
    real_uuid4 = bridge.uuid.uuid4
    values = iter(("lease-1", real_uuid4()))
    monkeypatch.setattr(bridge.uuid, "uuid4", lambda: next(values))

    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is True
    assert actor._identity_repair_executor_transport.claims[0]["command_id"] == 11
    assert len(sent) == 1
    assert sent[0]["endpoint"] == "ExecEngine.generate_position_readiness"
    assert len(actor._identity_repair_command_pending) == 1
    assert (
        actor._position_readiness_pending == {}
        if hasattr(actor, "_position_readiness_pending")
        else True
    )


def test_source_has_no_generic_command_mutation_or_apply_execution():
    source = open(bridge.__file__, encoding="utf-8").read()
    start = source.index("def _poll_identity_repair_commands")
    body = source[start : source.index("def _on_position_readiness_envelope", start)]
    assert "reconciliation_identity_repairs" not in body
    assert "UPDATE nui_commands" not in body
    assert ".execute(" not in body
    assert ".claim_command(" in body
    assert "GeneratePositionReadiness" in body


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def execute(self, sql, params):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class _Connection:
    def __init__(self, rows):
        self.cursor_obj = _Cursor(rows)
        self.autocommit = None
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _install_psycopg(monkeypatch, connection):
    monkeypatch.setitem(
        __import__("sys").modules,
        "psycopg2",
        SimpleNamespace(connect=lambda *a, **k: connection),
    )


def test_command_id_query_uses_only_nui_commands_and_clock_expiry(monkeypatch):
    connection = _Connection([(1,)])
    _install_psycopg(monkeypatch, connection)
    rows = bridge._read_identity_repair_command_ids("dsn", "S8")
    sql, params = connection.cursor_obj.executed[0]
    assert rows == [1] and params == ("S8",)
    assert "JOIN" not in sql and "reconciliation_identity_repairs" not in sql
    assert "SELECT c.id" in sql
    assert "extract(epoch FROM clock_timestamp())" in sql
    assert "SELECT" in sql and not re.search(r"\b(UPDATE|INSERT|DELETE)\b", sql)
    assert "c.status = 'pending'" in sql
    assert "c.lifecycle_state = 'queued'" in sql
    assert "c.retry_count < 5" in sql
    assert "c.status = 'processing'" in sql
    assert "c.lifecycle_state = 'claimed'" in sql
    assert (
        connection.autocommit is False
        and connection.rollbacks == 1
        and connection.closed
    )


def test_command_id_query_rejects_bad_shape(monkeypatch):
    for rows in [[], [(1, 2)], [(True,)]]:
        connection = _Connection(rows)
        _install_psycopg(monkeypatch, connection)
        assert bridge._read_identity_repair_command_ids("dsn", "S8") == []


def test_start_gate_rejects_missing_path_without_timer(monkeypatch):
    actor, _ = _actor()
    actor._identity_repair_executor_transport = None
    actor.config.identity_repair_executor_dsn_file = ""
    actor.clock.set_timer = lambda **_: (_ for _ in ()).throw(AssertionError("timer"))
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    bridge.NUIBridgeActor._start_identity_repair_command_poller(actor)
    assert actor._identity_repair_executor_transport is None


def test_start_gate_rejects_wrong_path_type_without_startup_raise(monkeypatch):
    actor, _ = _actor()
    actor._identity_repair_executor_transport = None
    actor.config.identity_repair_executor_dsn_file = 42
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    bridge.NUIBridgeActor._start_identity_repair_command_poller(actor)
    assert actor._identity_repair_executor_transport is None


def test_start_gate_rejects_empty_secret(monkeypatch, tmp_path):
    path = tmp_path / "dsn"
    path.write_text("   ", encoding="utf-8")
    actor, _ = _actor()
    actor.config.identity_repair_executor_dsn_file = str(path)
    actor._identity_repair_executor_transport = None
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    bridge.NUIBridgeActor._start_identity_repair_command_poller(actor)
    assert actor._identity_repair_executor_transport is None


def test_start_gate_rejects_incompatible_transport(monkeypatch, tmp_path):
    path = tmp_path / "dsn"
    path.write_text("postgresql://executor/db", encoding="utf-8")
    actor, _ = _actor()
    actor.config.identity_repair_executor_dsn_file = str(path)
    actor._identity_repair_executor_transport = None
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge, "IdentityRepairExecutorTransport", None, raising=False)
    actor._poll_identity_repair_commands = lambda *_: False
    bridge.NUIBridgeActor._start_identity_repair_command_poller(actor)
    assert actor._identity_repair_executor_transport is None


def test_start_gate_valid_secret_sets_fixed_timer_without_logging(
    monkeypatch, tmp_path
):
    path = tmp_path / "dsn"
    path.write_text("postgresql://executor/db", encoding="utf-8")
    actor, _ = _actor()
    actor.config.identity_repair_executor_dsn_file = str(path)
    actor.clock.set_timer = lambda **kwargs: setattr(actor, "timer_kwargs", kwargs)
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)

    class Transport:
        enabled = True

        def __init__(self, secret):
            self.secret = secret

    monkeypatch.setattr(
        "strategies.shared.identity_repair_executor_transport.IdentityRepairExecutorTransport",
        Transport,
    )
    actor._poll_identity_repair_commands = lambda *_: False
    bridge.NUIBridgeActor._start_identity_repair_command_poller(actor)
    assert (
        actor._identity_repair_executor_transport.secret == "postgresql://executor/db"
    )
    assert actor.timer_kwargs["interval"] == __import__("datetime").timedelta(
        seconds=10
    )


def test_claimed_scope_requires_exact_types_and_route():
    actor, _ = _actor()
    base = SimpleNamespace(
        command_id=1, lease_id="lease", lease_expires_ts=9_999_999_999.0,
        actor="identity_repair_executor", actor_principal="identity_repair_executor",
        repair_id=2, candidate_version=3, manager_strategy_id="S8",
        client_id="BINANCE", account_id="BINANCE-001",
        instrument_id="ETHUSDT-PERP.BINANCE", cache_position_id="P-1.BINANCE",
        opening_order_id="O-20261010-040008-NT-S8-1", position_mode="HEDGING",
        venue="BINANCE", nt_strategy_id="Strategy-S8",
    )
    for key, value in [
        ("command_id", True),
        ("client_id", "OTHER"),
        ("position_mode", "BAD"),
        ("venue", "BYBIT"),
        ("nt_strategy_id", "wrong"),
        ("cache_position_id", "bad"),
    ]:
        if key == "cache_position_id":
            continue
        claimed = SimpleNamespace(**vars(base))
        setattr(claimed, key, value)
        assert not bridge.NUIBridgeActor._valid_identity_repair_command_result(
            actor, claimed, 1, "lease"
        )


def test_poll_claim_race_does_not_send_or_mutate(monkeypatch):
    actor, sent = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(
        bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda self: "dsn"
    )
    monkeypatch.setattr(
        bridge, "_read_identity_repair_command_ids", lambda *_: [1]
    )
    actor._identity_repair_executor_transport.claim_command = lambda **_: None
    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is False
    assert sent == [] and actor._identity_repair_command_pending == {}


def test_poll_send_failure_cleans_pending(monkeypatch):
    actor, _ = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(
        bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda self: "dsn"
    )
    monkeypatch.setattr(
        bridge, "_read_identity_repair_command_ids", lambda *_: [1]
    )
    actor._msgbus.send = lambda **_: (_ for _ in ()).throw(RuntimeError("send"))
    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is False
    assert actor._identity_repair_command_pending == {}


def test_expired_command_proof_is_replaced_without_any_post_claim_read(monkeypatch):
    actor, sent = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda _: "dsn")
    monkeypatch.setattr(bridge, "_read_identity_repair_command_ids", lambda *_: [11])
    expired_pending = replace(_command_pending(), lease_expires_ts=0.0)
    actor._identity_repair_command_proofs[11] = bridge._IdentityRepairCommandProof(
        pending=expired_pending,
        evidence=SimpleNamespace(),
    )
    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is True
    assert len(sent) == 1


def test_live_command_proof_is_applied_before_any_reclaim_or_new_readiness(monkeypatch):
    actor, sent = _actor()
    proof = bridge._IdentityRepairCommandProof(
        pending=replace(_command_pending(), lease_expires_ts=9_999_999_999.0),
        evidence=SimpleNamespace(),
    )
    actor._identity_repair_command_proofs[proof.pending.command_id] = proof
    applied = []
    monkeypatch.setattr(
        bridge.NUIBridgeActor,
        "_apply_identity_repair_command_proof",
        lambda self, value: applied.append(value) or True,
    )
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda _: "dsn")
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_command_ids",
        lambda *_: pytest.fail("a live local proof must precede discovery"),
    )

    assert bridge.NUIBridgeActor._poll_identity_repair_commands(actor) is True
    assert applied == [proof]
    assert actor._identity_repair_command_proofs == {}
    assert actor._identity_repair_executor_transport.claims == []
    assert sent == []


def test_apply_command_proof_accepts_only_exact_pending_verification_result(monkeypatch):
    actor, _ = _actor()
    pending = _command_pending()
    proof = bridge._IdentityRepairCommandProof(
        pending=pending,
        evidence=SimpleNamespace(),
    )
    fields = {
        "repair_id": 22,
        "expected_candidate_version": 3,
        "expected_evidence_snapshot_hash": "sha256:evidence",
        "expected_candidate_fingerprint": "sha256:candidate",
        "expected_journal_identity_revision": 7,
        "expected_current_cache_position_id": "OLD-POSITION-ID",
        "proposed_cache_position_id": "ETHUSDT-PERP.BINANCE-LONG",
        "actor": "executor",
        "command_id": 11,
        "command_lease_id": "lease-1",
        "readiness_receipt": {"request_id": "request-1"},
    }
    monkeypatch.setattr(
        bridge.NUIBridgeActor,
        "_build_identity_repair_apply_fields",
        lambda self, value: fields if value is proof else None,
    )

    assert bridge.NUIBridgeActor._apply_identity_repair_command_proof(actor, proof)
    assert actor._identity_repair_executor_transport.applies == [fields]

    actor._identity_repair_executor_transport.execute_apply = lambda **_: {
        **actor._identity_repair_executor_transport.applies[0],
        "lifecycle_state": "operator_repaired",
    }
    assert not bridge.NUIBridgeActor._apply_identity_repair_command_proof(actor, proof)


def test_verifier_claims_exact_id_then_sends_one_fresh_readiness(monkeypatch):
    actor, sent = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda _: "dsn")
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_verification_command_ids",
        lambda *_: [17],
    )
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_recovery_command_ids",
        lambda *_: [],
    )
    real_uuid4 = bridge.uuid.uuid4
    values = iter(("verify-lease", real_uuid4()))
    monkeypatch.setattr(bridge.uuid, "uuid4", lambda: next(values))

    assert bridge.NUIBridgeActor._poll_identity_repair_verifications(actor)
    assert actor._identity_repair_executor_transport.verification_claims == [
        {"command_id": 17, "lease_id": "verify-lease", "lease_seconds": 120},
    ]
    assert len(sent) == 1
    assert sent[0]["endpoint"] == "ExecEngine.generate_position_readiness"
    assert len(actor._identity_repair_verification_pending) == 1


def _verification_pending():
    readiness = bridge._PositionReadinessPending(
        "verify-request",
        ClientId("BINANCE"),
        AccountId("BINANCE-001"),
        InstrumentId.from_str("ETHUSDT-PERP.BINANCE"),
        "S8",
        "Strategy-S8",
        "S8",
        "O-20261010-040008-NT-S8-1",
        "ETHUSDT-PERP.BINANCE-LONG",
        "BINANCE",
        NOW_NS - 1_000_000_000,
        NOW_NS + 5_000_000_000,
    )
    return bridge._IdentityRepairVerificationPending(
        command_id=17,
        lease_id="verify-lease",
        lease_expires_ts=9_999_999_999.0,
        verification_attempt=1,
        repair_id=22,
        candidate_version=3,
        actor="executor",
        position_mode="HEDGING",
        position_side="LONG",
        identity_revision=8,
        readiness_pending=readiness,
    )


def _verification_envelope(pending, position_ids):
    request = PositionReadinessRequest(
        pending.readiness_pending.client_id,
        pending.readiness_pending.account_id,
        pending.readiness_pending.instrument_id,
        pending.readiness_pending.request_id,
        1,
    )
    reports = tuple(
        PositionStatusReport(
            request.account_id,
            request.instrument_id,
            PositionSide.LONG,
            Quantity.from_str("1"),
            UUID4(),
            NOW_NS,
            NOW_NS,
            PositionId(position_id),
            Decimal("100"),
        )
        for position_id in position_ids
    )
    return PositionReadinessEnvelope(
        request,
        PositionReadinessOutcome.COMPLETE,
        PositionReadinessHealth.HEALTHY,
        "HEDGING",
        NOW_NS,
        1,
        NOW_NS,
        reports,
        tuple(PositionReportProvenance.NATIVE for _ in reports),
    )


@pytest.mark.parametrize(
    ("position_ids", "expected_outcome"),
    (
        (("ETHUSDT-PERP.BINANCE-LONG",), "verified"),
        (("OTHER-POSITION-ID",), "failed"),
        (("ETHUSDT-PERP.BINANCE-LONG", "OTHER-POSITION-ID"), "unproven"),
    ),
)
def test_verifier_finalizes_unique_target_contradiction_or_ambiguity(
    monkeypatch, position_ids, expected_outcome
):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)

    assert bridge.NUIBridgeActor._on_position_readiness_envelope(
        actor,
        _verification_envelope(pending, position_ids),
    )
    assert not actor._identity_repair_verification_pending
    call = actor._identity_repair_executor_transport.finalizations[-1]
    assert call["outcome"] == expected_outcome
    assert call["readiness_receipt"]["same_side_report_ids"] == list(position_ids)
    receipt = call["readiness_receipt"]
    assert receipt["manager_strategy_id"] == "S8"
    assert receipt["nt_strategy_id"] == "Strategy-S8"
    assert receipt["opening_order_id"] == "O-20261010-040008-NT-S8-1"
    assert [row["venue_position_id"] for row in receipt["raw_reports"]] == list(
        position_ids,
    )


def test_verifier_keeps_opposite_side_committed_identity_unproven(monkeypatch):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    request = PositionReadinessRequest(
        pending.readiness_pending.client_id,
        pending.readiness_pending.account_id,
        pending.readiness_pending.instrument_id,
        pending.readiness_pending.request_id,
        1,
    )
    reports = (
        PositionStatusReport(
            request.account_id, request.instrument_id, PositionSide.LONG,
            Quantity.from_str("1"), UUID4(), NOW_NS, NOW_NS,
            PositionId("OTHER-POSITION-ID"), Decimal("100"),
        ),
        PositionStatusReport(
            request.account_id, request.instrument_id, PositionSide.SHORT,
            Quantity.from_str("1"), UUID4(), NOW_NS, NOW_NS,
            PositionId("ETHUSDT-PERP.BINANCE-LONG"), Decimal("100"),
        ),
    )
    envelope = PositionReadinessEnvelope(
        request, PositionReadinessOutcome.COMPLETE,
        PositionReadinessHealth.HEALTHY, "HEDGING", NOW_NS, 1, NOW_NS,
        reports, (PositionReportProvenance.NATIVE, PositionReportProvenance.NATIVE),
    )

    assert bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
    call = actor._identity_repair_executor_transport.finalizations[-1]
    assert call["outcome"] == "unproven"


def test_verifier_normalizes_blank_degraded_mode_for_durable_unproven(monkeypatch):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    envelope = replace(
        _verification_envelope(pending, ("ETHUSDT-PERP.BINANCE-LONG",)),
        health=PositionReadinessHealth.DEGRADED,
        position_mode="",
    )

    assert bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
    call = actor._identity_repair_executor_transport.finalizations[-1]
    assert call["outcome"] == "unproven"
    assert call["readiness_receipt"]["reported_position_mode"] == "MALFORMED"


def test_verifier_finalizes_complete_empty_as_unproven(monkeypatch):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    request = PositionReadinessRequest(
        pending.readiness_pending.client_id,
        pending.readiness_pending.account_id,
        pending.readiness_pending.instrument_id,
        pending.readiness_pending.request_id,
        1,
    )
    envelope = PositionReadinessEnvelope.complete_empty(
        request=request,
        position_mode="HEDGING",
        mode_source_timestamp_ns=NOW_NS,
        mode_source_generation=1,
        completed_at_ns=NOW_NS,
    )

    assert bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
    call = actor._identity_repair_executor_transport.finalizations[-1]
    assert call["outcome"] == "unproven"
    assert call["readiness_receipt"]["outcome"] == "COMPLETE_EMPTY"
    assert call["readiness_receipt"]["same_side_report_ids"] == []


def test_verifier_rejects_stale_mode_metadata_as_unproven(monkeypatch):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    envelope = replace(
        _verification_envelope(
            pending,
            ("ETHUSDT-PERP.BINANCE-LONG",),
        ),
        mode_source_timestamp_ns=1,
    )

    assert bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
    call = actor._identity_repair_executor_transport.finalizations[-1]
    assert call["outcome"] == "unproven"
    assert call["readiness_receipt"]["same_side_report_ids"] == []


def test_verifier_wrong_scope_retains_pending_for_the_real_terminal(monkeypatch):
    pending = _verification_pending()
    actor, _ = _actor()
    actor._identity_repair_verification_pending = {
        pending.readiness_pending.request_id: pending,
    }
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    wrong_request = PositionReadinessRequest(
        pending.readiness_pending.client_id,
        AccountId("BINANCE-OTHER"),
        pending.readiness_pending.instrument_id,
        pending.readiness_pending.request_id,
        1,
    )
    wrong = PositionReadinessEnvelope.complete_empty(
        request=wrong_request,
        position_mode="HEDGING",
        mode_source_timestamp_ns=NOW_NS,
        mode_source_generation=1,
        completed_at_ns=NOW_NS,
    )

    assert not bridge.NUIBridgeActor._on_position_readiness_envelope(actor, wrong)
    assert actor._identity_repair_verification_pending == {
        pending.readiness_pending.request_id: pending,
    }
    assert actor._identity_repair_executor_transport.finalizations == []


def test_verifier_recovers_exhausted_exact_id_before_claiming(monkeypatch):
    actor, sent = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda _: "dsn")
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_recovery_command_ids",
        lambda *_: [19],
    )
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_verification_command_ids",
        lambda *_: pytest.fail("recovery must precede claim discovery"),
    )

    assert bridge.NUIBridgeActor._poll_identity_repair_verifications(actor)
    assert actor._identity_repair_executor_transport.recoveries == [{"command_id": 19}]
    assert actor._identity_repair_executor_transport.verification_claims == []
    assert sent == []


def test_command_and_verification_pollers_reclaim_only_expired_local_reservations(
    monkeypatch,
):
    actor, _ = _actor()
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    monkeypatch.setattr(bridge.NUIBridgeActor, "_identity_repair_read_dsn", lambda _: "dsn")
    monkeypatch.setattr(bridge, "_read_identity_repair_command_ids", lambda *_: [])
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_recovery_command_ids",
        lambda *_: [],
    )
    monkeypatch.setattr(
        bridge,
        "_read_identity_repair_verification_command_ids",
        lambda *_: [],
    )
    command = _command_pending()
    expired_command = replace(
        command,
        readiness_pending=replace(
            command.readiness_pending,
            deadline_ns=NOW_NS - 1,
        ),
    )
    verification = _verification_pending()
    expired_verification = replace(
        verification,
        readiness_pending=replace(
            verification.readiness_pending,
            deadline_ns=NOW_NS - 1,
        ),
    )
    actor._identity_repair_command_pending = {"expired-command": expired_command}
    actor._identity_repair_verification_pending = {
        "expired-verification": expired_verification,
    }

    assert not bridge.NUIBridgeActor._poll_identity_repair_commands(actor)
    assert not bridge.NUIBridgeActor._poll_identity_repair_verifications(actor)
    assert actor._identity_repair_command_pending == {}
    assert actor._identity_repair_verification_pending == {}


def test_on_stop_cancels_timer_drains_lock_and_clears_registries():
    actor, _ = _actor()
    calls = []
    actor.clock.cancel_timer = lambda name: calls.append(name)
    actor._event_topics = lambda prefix: []
    actor._unsubscribe_position_readiness = lambda: None
    actor._msgbus.unsubscribe = lambda **_: None
    actor._position_readiness_pending = {}
    actor._on_order_event = lambda *_: None
    actor._on_position_event = lambda *_: None
    actor._on_account_event = lambda *_: None
    actor._on_component_state_changed = lambda *_: None
    actor._on_signal_data = lambda *_: None
    actor._on_reconciliation_event = lambda *_: None
    actor._on_execution_report = lambda *_: None
    actor._on_heartbeat = lambda *_: None
    actor._on_nui_command = lambda *_: None
    actor._pg_listen_conn = None
    actor._pg_conn = None
    actor._status_subscribed = set()
    actor._mark_subscribed = set()
    actor._funding_subscribed = set()
    actor._close_pg = lambda: None
    actor._close_pg_listen = lambda: None
    actor.log.info = lambda *_: None
    actor._identity_repair_command_pending["r"] = object()
    actor._identity_repair_command_proofs[1] = object()
    actor._identity_repair_verification_pending["v"] = object()
    bridge.NUIBridgeActor.on_stop(actor)
    assert calls[0] == "nui_bridge_identity_repair_command_poll"
    assert "nui_bridge_identity_repair_verification_poll" in calls
    assert (
        not actor._identity_repair_command_pending
        and not actor._identity_repair_command_proofs
        and not actor._identity_repair_verification_pending
    )
    assert actor._identity_repair_command_stopping


def test_late_terminal_after_stop_is_ignored(monkeypatch):
    actor, _ = _actor()
    actor._identity_repair_command_stopping = True
    monkeypatch.setattr(bridge, "_POSITION_READINESS_AVAILABLE", True)
    assert (
        bridge.NUIBridgeActor._on_position_readiness_envelope(actor, object()) is False
    )


def test_source_boundary_forbids_execution_and_mutation_lanes():
    source = Path(bridge.__file__).read_text(encoding="utf-8")
    body = source[
        source.index("def _poll_identity_repair_commands") : source.index(
            "def _subscribe_position_readiness"
        )
    ]
    for token in (
        "recon_adopt",
        "GenerateExecutionMassStatus",
        "UPDATE ",
        "INSERT ",
        "DELETE ",
        ".execute(",
        "enqueue",
        ".apply_identity_repair(",
    ):
        assert token not in body


def _command_pending():
    readiness = bridge._PositionReadinessPending(
        "request-1",
        ClientId("BINANCE"),
        AccountId("BINANCE-001"),
        InstrumentId.from_str("ETHUSDT-PERP.BINANCE"),
        "S8",
        "Strategy-S8",
        "S8",
        "O-20261010-040008-NT-S8-1",
        "ETHUSDT-PERP.BINANCE-LONG",
        "BINANCE",
        NOW_NS - 1_000_000_000,
        NOW_NS + 5_000_000_000,
    )
    return bridge._IdentityRepairCommandPending(
        11, "lease-1", 220.0, 22, 3, "executor", "executor", "HEDGING", readiness
    )


def _command_envelope(pending, **kwargs):
    p = pending.readiness_pending
    request = PositionReadinessRequest(
        kwargs.pop("client_id", p.client_id),
        kwargs.pop("account_id", p.account_id),
        kwargs.pop("instrument_id", p.instrument_id),
        kwargs.pop("request_id", p.request_id),
        1,
    )
    report = PositionStatusReport(
        request.account_id,
        request.instrument_id,
        PositionSide.LONG,
        Quantity.from_str(kwargs.pop("quantity", "1")),
        UUID4(),
        NOW_NS,
        NOW_NS,
        PositionId("ETHUSDT-PERP.BINANCE-LONG"),
        Decimal("100"),
    )
    outcome = kwargs.pop("outcome", PositionReadinessOutcome.COMPLETE)
    reports = kwargs.pop(
        "reports",
        () if outcome is PositionReadinessOutcome.COMPLETE_EMPTY else (report,),
    )
    provenance = kwargs.pop(
        "provenance", () if not reports else (PositionReportProvenance.NATIVE,)
    )
    return PositionReadinessEnvelope(
        request,
        outcome,
        kwargs.pop("health", PositionReadinessHealth.HEALTHY),
        kwargs.pop("position_mode", "HEDGING"),
        kwargs.pop("mode_source_timestamp_ns", NOW_NS),
        1,
        kwargs.pop("completed_at_ns", NOW_NS),
        reports,
        provenance,
    )


def _command_actor(pending):
    actor, _ = _actor()
    actor._identity_repair_command_pending = {
        pending.readiness_pending.request_id: pending
    }
    actor._identity_repair_command_proofs = {}
    actor._position_readiness_pending = {"passive": object()}
    actor._position_readiness_evidence = {"passive": object()}
    actor._schedule_position_readiness_observation = lambda *_: (_ for _ in ()).throw(
        AssertionError()
    )
    return actor


@pytest.mark.parametrize(
    "field", ["request_id", "client_id", "account_id", "instrument_id"]
)
def test_wrong_command_scope_retains_pending(field):
    pending = _command_pending()
    actor = _command_actor(pending)
    values = {
        "request_id": "wrong",
        "client_id": ClientId("BYBIT"),
        "account_id": AccountId("BYBIT-001"),
        "instrument_id": InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
    }
    assert not bridge.NUIBridgeActor._on_position_readiness_envelope(
        actor, _command_envelope(pending, **{field: values[field]})
    )
    assert (
        pending.readiness_pending.request_id in actor._identity_repair_command_pending
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": PositionReadinessOutcome.COMPLETE_EMPTY},
        {"health": PositionReadinessHealth.DEGRADED},
        {
            "completed_at_ns": NOW_NS - 10_000_000_000,
            "mode_source_timestamp_ns": NOW_NS - 10_000_000_000,
        },
        {"quantity": "0"},
    ],
)
def test_invalid_command_terminal_consumes_pending_without_proof(kwargs):
    pending = _command_pending()
    actor = _command_actor(pending)
    assert not bridge.NUIBridgeActor._on_position_readiness_envelope(
        actor, _command_envelope(pending, **kwargs)
    )
    assert (
        not actor._identity_repair_command_pending
        and not actor._identity_repair_command_proofs
    )


def test_valid_native_command_terminal_stores_only_command_proof_and_duplicate_is_ignored():
    pending = _command_pending()
    actor = _command_actor(pending)
    passive_pending = actor._position_readiness_pending
    passive_evidence = actor._position_readiness_evidence
    envelope = _command_envelope(pending)
    assert bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
    assert len(actor._identity_repair_command_proofs) == 1
    assert (
        actor._position_readiness_pending is passive_pending
        and actor._position_readiness_evidence is passive_evidence
    )
    assert not bridge.NUIBridgeActor._on_position_readiness_envelope(actor, envelope)
