from __future__ import annotations

import inspect
import os
import sys
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.common.component import MessageBus
from nautilus_trader.execution.messages import GeneratePositionStatusReports
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import AccountId
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.test_kit.stubs.component import TestComponentStubs

try:
    from nautilus_trader.execution.messages import GeneratePositionReadiness
    from nautilus_trader.execution.reports import PositionReadinessEnvelope
    from nautilus_trader.execution.reports import PositionReadinessHealth
    from nautilus_trader.execution.reports import PositionReadinessOutcome
    from nautilus_trader.execution.reports import PositionReadinessRequest
    from nautilus_trader.execution.reports import PositionReportProvenance
except ImportError:
    if os.environ.get("NTV3_NT_CORE_BUILD_MODE", "").strip().lower() in {
        "local",
        "release-wheel",
    }:
        raise
    pytest.skip("Task 0 public position-readiness contracts unavailable", allow_module_level=True)

from strategies.shared import nui_bridge_actor as bridge_module


NOW_NS = 100_000_000_000
INSTRUMENT_ID = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")
ACCOUNT_ID = AccountId("BINANCE-001")
POSITION_ID = PositionId("ETHUSDT-PERP.BINANCE-LONG")


class _ExternalPositionOpened:
    strategy_id = StrategyId("EXTERNAL")
    instrument_id = INSTRUMENT_ID
    account_id = ACCOUNT_ID
    position_id = POSITION_ID
    opening_order_id = ClientOrderId("O-20261010-040008-NT-S8-1")


def _routing_stub(*, configured_client="BINANCE", cached_client=None, order_id_tag="S8"):
    sent: list[tuple[str, object]] = []
    stub = SimpleNamespace(
        _strategy_id="s8_elliotv5ho_5m_binance_nt",
        _order_id_tag=order_id_tag,
        _configured_nt_strategy_id=f"Strategy-{order_id_tag}",
        _msgbus=SimpleNamespace(
            send=lambda endpoint, msg: sent.append((endpoint, msg)),
        ),
        cache=SimpleNamespace(client_id=lambda opening_order_id: cached_client),
        clock=SimpleNamespace(timestamp_ns=lambda: NOW_NS),
        config=SimpleNamespace(
            position_readiness_client_id=configured_client,
            position_readiness_deadline_secs=5,
            position_readiness_freshness_secs=5,
            position_readiness_state_limit=8,
        ),
        _position_readiness_pending={},
        _position_readiness_evidence={},
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    stub._capture_nt_strategy_id = lambda event: None
    stub._note_external_position_echo = lambda event: None
    return stub, sent


def _request_pending(stub) -> bridge_module._PositionReadinessPending:
    original_position_opened = bridge_module.PositionOpened
    bridge_module.PositionOpened = _ExternalPositionOpened
    try:
        assert bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
            stub,
            _ExternalPositionOpened(),
        )
    finally:
        bridge_module.PositionOpened = original_position_opened
    return next(iter(stub._position_readiness_pending.values()))


def test_identity_mismatch_classifier_preserves_canonical_identity_tuple(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, _ = _routing_stub(configured_client="BYBIT", cached_client=ClientId("BYBIT"))

    mismatch = bridge_module.NUIBridgeActor._classify_position_identity_mismatch(
        stub,
        _ExternalPositionOpened(),
    )

    assert isinstance(mismatch, bridge_module._PositionIdentityMismatch)
    assert mismatch.manager_strategy_id == "s8_elliotv5ho_5m_binance_nt"
    assert mismatch.nt_strategy_id == "Strategy-S8"
    assert mismatch.order_id_tag == "S8"
    assert mismatch.opening_client_order_id == str(_ExternalPositionOpened.opening_order_id)
    assert mismatch.client_id == ClientId("BYBIT")
    assert mismatch.account_id == ACCOUNT_ID
    assert mismatch.instrument_id == INSTRUMENT_ID
    assert mismatch.cache_position_id == str(POSITION_ID)
    assert mismatch.venue == "BINANCE"


def _position_report(
    *,
    account_id=ACCOUNT_ID,
    instrument_id=INSTRUMENT_ID,
    position_id=POSITION_ID,
    side=PositionSide.LONG,
    quantity: Quantity | None = None,
    avg_px_open: Decimal | None = Decimal("100"),
    ts_last=NOW_NS,
    ts_init=NOW_NS,
) -> PositionStatusReport:
    return PositionStatusReport(
        account_id=account_id,
        instrument_id=instrument_id,
        position_side=side,
        quantity=(
            quantity
            if quantity is not None
            else Quantity.from_str("0" if side is PositionSide.FLAT else "1")
        ),
        report_id=UUID4(),
        ts_last=ts_last,
        ts_init=ts_init,
        venue_position_id=position_id,
        avg_px_open=avg_px_open,
    )


def _envelope(
    pending: bridge_module._PositionReadinessPending,
    *,
    request_id: str | None = None,
    client_id: ClientId | None = None,
    account_id: AccountId | None = None,
    instrument_id: InstrumentId | None = None,
    generation: int = 1,
    mode_generation: int = 1,
    completed_at_ns: int = NOW_NS,
    mode_source_timestamp_ns: int = NOW_NS,
    position_mode: str = "HEDGING",
    outcome=PositionReadinessOutcome.COMPLETE,
    health=PositionReadinessHealth.HEALTHY,
    provenance=(PositionReportProvenance.NATIVE,),
    reports: tuple[PositionStatusReport, ...] | None = None,
) -> PositionReadinessEnvelope:
    request = PositionReadinessRequest(
        client_id=client_id or pending.client_id,
        account_id=account_id or pending.account_id,
        instrument_id=instrument_id or pending.instrument_id,
        request_id=request_id or pending.request_id,
        generation=generation,
    )
    if reports is None:
        reports = (_position_report(account_id=request.account_id, instrument_id=request.instrument_id),)
    return PositionReadinessEnvelope(
        request=request,
        outcome=outcome,
        health=health,
        position_mode=position_mode if health is PositionReadinessHealth.HEALTHY else "UNKNOWN",
        mode_source_timestamp_ns=(
            mode_source_timestamp_ns if health is PositionReadinessHealth.HEALTHY else None
        ),
        mode_source_generation=(
            mode_generation if health is PositionReadinessHealth.HEALTHY else None
        ),
        completed_at_ns=completed_at_ns,
        raw_reports=reports,
        report_provenance=provenance,
    )


def _stored_evidence(
    pending: bridge_module._PositionReadinessPending,
    *,
    request_generation: int = 1,
    mode_source_generation: int = 1,
) -> bridge_module._PositionReadinessEvidence:
    return bridge_module._PositionReadinessEvidence(
        pending=pending,
        request_generation=request_generation,
        mode_source_generation=mode_source_generation,
        mode_source_timestamp_ns=NOW_NS,
        completed_at_ns=NOW_NS,
        received_at_ns=NOW_NS,
        position_mode="HEDGING",
        report_observed_at_ns=NOW_NS,
        reported_position_id=pending.cache_position_id,
        position_side="LONG",
        quantity="1",
        reported_entry_price="100",
        outcome="COMPLETE",
        health="HEALTHY",
        provenance=("NATIVE",),
        freshness_ns=5_000_000_000,
    )


def test_local_tagged_external_event_sends_only_readiness_command(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert len(sent) == 1
    endpoint, command = sent[0]
    assert endpoint == "ExecEngine.generate_position_readiness"
    assert isinstance(command, GeneratePositionReadiness)
    assert command.client_id.value == "BINANCE"
    assert command.account_id == ACCOUNT_ID
    assert command.instrument_id == INSTRUMENT_ID
    assert command.ts_init == NOW_NS
    assert command.request_id
    assert len(stub._position_readiness_pending) == 1


def test_explicit_runner_order_tag_is_bridge_authority_not_manager_id_mapping(monkeypatch):
    class ExplicitTagExternalPosition(_ExternalPositionOpened):
        opening_order_id = ClientOrderId("O-20261010-040008-TRADER-QA7-1")

    monkeypatch.setattr(bridge_module, "PositionOpened", ExplicitTagExternalPosition)
    stub, sent = _routing_stub(order_id_tag="QA7")

    bridge_module.NUIBridgeActor._on_position_event(stub, ExplicitTagExternalPosition())

    assert len(sent) == 1
    assert sent[0][0] == "ExecEngine.generate_position_readiness"


def test_standard_client_order_id_tag_parser_does_not_hardcode_trader_tag():
    assert bridge_module._extract_nt_client_order_tag(
        "O-20261010-040008-TRADER-QA7-36",
    ) == "QA7"


@pytest.mark.parametrize(
    "client_order_id",
    [
        "S1-ENTRY-BTCUSDT-1",
        "O-20261010-040008-TRADER-QA7-NONNUMERIC",
        "O-20261010-040008-QA7-36",
        "O-20261010-040008-TRADER-000-36",
        "550e8400-e29b-41d4-a716-446655440000",
    ],
)
def test_nonstandard_or_legacy_client_order_ids_are_ineligible(client_order_id):
    assert bridge_module._extract_nt_client_order_tag(client_order_id) is None


def test_arbitrary_configured_client_id_is_used_without_venue_inference(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub(configured_client="BYBIT")

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert len(sent) == 1
    assert sent[0][0] == "ExecEngine.generate_position_readiness"
    assert sent[0][1].client_id == ClientId("BYBIT")


def test_cached_client_id_must_match_configured_client(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub(
        configured_client="BYBIT",
        cached_client=ClientId("KRAKEN"),
    )

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert sent == []
    assert stub._position_readiness_pending == {}


def test_matching_cached_client_id_allows_request(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub(
        configured_client="BYBIT",
        cached_client=ClientId("BYBIT"),
    )

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert len(sent) == 1
    assert sent[0][1].client_id == ClientId("BYBIT")


def test_cache_client_lookup_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub(configured_client="BYBIT")

    def unavailable(_opening_order_id):
        raise RuntimeError("cache unavailable")

    stub.cache.client_id = unavailable

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert sent == []
    assert stub._position_readiness_pending == {}


def test_request_helper_rejects_non_external_position_even_with_local_tag(monkeypatch):
    class OwnedPositionOpened(_ExternalPositionOpened):
        strategy_id = StrategyId("Strategy-S8")

    monkeypatch.setattr(bridge_module, "PositionOpened", OwnedPositionOpened)
    stub, sent = _routing_stub()

    assert (
        bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
            stub,
            OwnedPositionOpened(),
        )
        is False
    )
    assert sent == []
    assert stub._position_readiness_pending == {}


def test_readiness_request_is_dispatched_before_external_event_suppression(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, _sent = _routing_stub()
    trace = []
    stub._msgbus.send = lambda endpoint, msg: trace.append(("request", endpoint, msg))
    stub._note_external_position_echo = lambda event: trace.append(("suppressed", event))

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert [entry[0] for entry in trace] == ["request", "suppressed"]


def test_external_identity_trigger_rejects_missing_position_id(monkeypatch):
    class MissingPositionId(_ExternalPositionOpened):
        position_id = None

    monkeypatch.setattr(bridge_module, "PositionOpened", MissingPositionId)
    stub, sent = _routing_stub()

    bridge_module.NUIBridgeActor._on_position_event(stub, MissingPositionId())

    assert sent == []
    assert stub._position_readiness_pending == {}


def test_external_identity_trigger_rejects_subclasses_and_duck_objects(monkeypatch):
    class PositionOpenedSubclass(_ExternalPositionOpened):
        pass

    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()
    duck = SimpleNamespace(
        strategy_id=StrategyId("EXTERNAL"),
        instrument_id=INSTRUMENT_ID,
        account_id=ACCOUNT_ID,
        position_id=POSITION_ID,
        opening_order_id=ClientOrderId("O-20261010-040008-NT-S8-1"),
    )

    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
        stub,
        PositionOpenedSubclass(),
    )
    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, duck)
    assert sent == []
    assert stub._position_readiness_pending == {}


def test_cache_client_evidence_must_be_exact_client_id(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub(cached_client="BINANCE")

    bridge_module.NUIBridgeActor._on_position_event(stub, _ExternalPositionOpened())

    assert sent == []
    assert stub._position_readiness_pending == {}


def test_position_event_with_malformed_strategy_id_fails_closed_without_dispatch(monkeypatch):
    class MalformedPositionOpened(_ExternalPositionOpened):
        strategy_id = "EXTERNAL"

    monkeypatch.setattr(bridge_module, "PositionOpened", MalformedPositionOpened)
    stub, sent = _routing_stub()

    bridge_module.NUIBridgeActor._on_position_event(stub, MalformedPositionOpened())

    assert sent == []
    assert stub._position_readiness_pending == {}


@pytest.mark.parametrize(
    ("opening_order_id", "configured_client", "account_id", "instrument_id"),
    [
        (ClientOrderId("O-20261010-040008-NT-S4-1"), "BINANCE", ACCOUNT_ID, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-000-1"), "BINANCE", ACCOUNT_ID, INSTRUMENT_ID),
        (None, "BINANCE", ACCOUNT_ID, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "", ACCOUNT_ID, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "   ", ACCOUNT_ID, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "BINANCE", None, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "BINANCE", ACCOUNT_ID, None),
        ("O-20261010-040008-NT-S8-1", "BINANCE", ACCOUNT_ID, INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "BINANCE", "BINANCE-001", INSTRUMENT_ID),
        (ClientOrderId("O-20261010-040008-NT-S8-1"), "BINANCE", ACCOUNT_ID, str(INSTRUMENT_ID)),
    ],
)
def test_external_identity_trigger_fails_closed(
    monkeypatch,
    opening_order_id,
    configured_client,
    account_id,
    instrument_id,
):
    class ExternalEvent(_ExternalPositionOpened):
        pass

    ExternalEvent.opening_order_id = opening_order_id
    ExternalEvent.account_id = account_id
    ExternalEvent.instrument_id = instrument_id
    monkeypatch.setattr(bridge_module, "PositionOpened", ExternalEvent)
    stub, sent = _routing_stub(configured_client=configured_client)

    bridge_module.NUIBridgeActor._on_position_event(stub, ExternalEvent())

    assert sent == []
    assert stub._position_readiness_pending == {}


def test_orphan_report_request_never_routes_readiness():
    sent: list[tuple[str, object]] = []
    stub = SimpleNamespace(
        clock=SimpleNamespace(timestamp_ns=lambda: NOW_NS),
        config=SimpleNamespace(recon_native_trigger_cooldown_ms=0),
        _last_flat_report_request_ns={},
        trader_id="TRADER-001",
        _msgbus=SimpleNamespace(send=lambda endpoint, msg: sent.append((endpoint, msg))),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge_module.NUIBridgeActor._request_venue_position_report(
        stub,
        INSTRUMENT_ID,
        expected_route=(
            "BINANCE",
            str(ACCOUNT_ID),
            "HEDGING",
            str(INSTRUMENT_ID),
        ),
    )

    assert len(sent) == 1
    endpoint, command = sent[0]
    assert endpoint == "ExecEngine.generate_position_report"
    assert isinstance(command, GeneratePositionStatusReports)
    assert not isinstance(command, GeneratePositionReadiness)


def test_duplicate_inflight_identity_is_coalesced_before_dispatch(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()
    event = _ExternalPositionOpened()

    assert bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, event)
    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, event)

    assert len(sent) == 1
    assert len(stub._position_readiness_pending) == 1


def test_expired_pending_is_reclaimed_only_after_deadline(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    now = [NOW_NS]
    stub, sent = _routing_stub()
    stub.clock = SimpleNamespace(timestamp_ns=lambda: now[0])
    event = _ExternalPositionOpened()

    assert bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, event)
    first = next(iter(stub._position_readiness_pending.values()))

    now[0] = first.deadline_ns
    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, event)
    assert next(iter(stub._position_readiness_pending.values())) is first

    now[0] = first.deadline_ns + 1
    assert bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(stub, event)
    assert len(sent) == 2
    assert len(stub._position_readiness_pending) == 1
    assert next(iter(stub._position_readiness_pending.values())) is not first


def test_request_id_collision_never_overwrites_pending(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()
    existing = bridge_module._PositionReadinessPending(
        request_id="collision-id",
        client_id=ClientId("BINANCE"),
        account_id=AccountId("BINANCE-OTHER"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        manager_strategy_id="other-strategy",
        nt_strategy_id="Other-S1",
        order_id_tag="S1",
        opening_client_order_id="O-20261010-040008-NT-S1-1",
        cache_position_id="BTCUSDT-PERP.BINANCE-LONG",
        venue="BINANCE",
        requested_at_ns=NOW_NS,
        deadline_ns=NOW_NS + 5_000_000_000,
    )
    stub._position_readiness_pending[existing.request_id] = existing
    monkeypatch.setattr(bridge_module.uuid, "uuid4", lambda: "collision-id")

    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
        stub,
        _ExternalPositionOpened(),
    )
    assert stub._position_readiness_pending == {"collision-id": existing}
    assert sent == []


def test_send_failure_removes_only_local_pending_reservation(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, _sent = _routing_stub()
    existing = bridge_module._PositionReadinessPending(
        request_id="existing-id",
        client_id=ClientId("BINANCE"),
        account_id=AccountId("BINANCE-OTHER"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        manager_strategy_id="other-strategy",
        nt_strategy_id="Other-S1",
        order_id_tag="S1",
        opening_client_order_id="O-20261010-040008-NT-S1-1",
        cache_position_id="BTCUSDT-PERP.BINANCE-LONG",
        venue="BINANCE",
        requested_at_ns=NOW_NS,
        deadline_ns=NOW_NS + 5_000_000_000,
    )
    stub._position_readiness_pending[existing.request_id] = existing
    stub._msgbus.send = lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("send failed"))

    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
        stub,
        _ExternalPositionOpened(),
    )
    assert stub._position_readiness_pending == {"existing-id": existing}


def test_new_identity_is_not_dispatched_when_accepted_state_is_full(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()
    stub.config.position_readiness_state_limit = 1
    stub._position_readiness_evidence[("other", "BINANCE", "BINANCE-OTHER", "HEDGING", "other")] = object()

    assert not bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
        stub,
        _ExternalPositionOpened(),
    )
    assert sent == []
    assert stub._position_readiness_pending == {}


def test_fresh_native_exact_position_is_stored_as_scoped_immutable_evidence():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(pending)

    accepted = bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope)

    evidence_key = pending.evidence_key("HEDGING")
    assert accepted is True
    assert stub._position_readiness_pending == {}
    assert stub._position_readiness_evidence[evidence_key] == bridge_module._PositionReadinessEvidence(
        pending=pending,
        request_generation=1,
        mode_source_generation=1,
        mode_source_timestamp_ns=NOW_NS,
        completed_at_ns=NOW_NS,
        received_at_ns=NOW_NS,
        position_mode="HEDGING",
        report_observed_at_ns=NOW_NS,
        reported_position_id=str(POSITION_ID),
        position_side="LONG",
        quantity="1",
        reported_entry_price="100",
        outcome="COMPLETE",
        health="HEALTHY",
        provenance=("NATIVE",),
        freshness_ns=5_000_000_000,
    )


def test_hedge_envelope_accepts_one_exact_target_among_native_sibling_reports():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    sibling = _position_report(
        position_id=PositionId("ETHUSDT-PERP.BINANCE-SHORT"),
        side=PositionSide.SHORT,
    )
    envelope = _envelope(
        pending,
        reports=(_position_report(), sibling),
        provenance=(PositionReportProvenance.NATIVE, PositionReportProvenance.NATIVE),
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is True
    assert len(stub._position_readiness_evidence) == 1


@pytest.mark.parametrize("zero_target", [True, False])
def test_zero_quantity_target_or_sibling_consumes_and_rejects_terminal(zero_target):
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    target = _position_report(
        quantity=Quantity.zero() if zero_target else Quantity.from_int(1),
    )
    sibling = _position_report(
        position_id=PositionId("ETHUSDT-PERP.BINANCE-SHORT"),
        side=PositionSide.SHORT,
        quantity=Quantity.from_int(1) if zero_target else Quantity.zero(),
    )
    envelope = _envelope(
        pending,
        reports=(target, sibling),
        provenance=(PositionReportProvenance.NATIVE, PositionReportProvenance.NATIVE),
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False
    assert stub._position_readiness_pending == {}
    assert stub._position_readiness_evidence == {}


def test_duplicate_reported_id_or_hedge_side_consumes_and_rejects_terminal():
    for sibling in (
        _position_report(position_id=POSITION_ID, side=PositionSide.SHORT),
        _position_report(
            position_id=PositionId("ETHUSDT-PERP.BINANCE-OTHER"),
            side=PositionSide.LONG,
        ),
    ):
        stub, _sent = _routing_stub()
        pending = _request_pending(stub)
        envelope = _envelope(
            pending,
            reports=(_position_report(), sibling),
            provenance=(PositionReportProvenance.NATIVE, PositionReportProvenance.NATIVE),
        )

        assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False
        assert stub._position_readiness_pending == {}
        assert stub._position_readiness_evidence == {}


def test_late_joining_caller_accepts_fresh_mode_sample_from_existing_core_flight():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(
        pending,
        mode_source_timestamp_ns=pending.requested_at_ns - 1,
        completed_at_ns=pending.requested_at_ns,
        reports=(_position_report(ts_last=pending.requested_at_ns),),
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is True


@pytest.mark.parametrize("position_mode", ["ONE_WAY", "UNKNOWN", "", "hedging-unknown"])
def test_unactionable_position_mode_is_rejected(position_mode):
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)

    envelope = _envelope(pending)
    object.__setattr__(envelope, "position_mode", position_mode)

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False


def test_stale_report_observation_is_rejected_even_when_envelope_completed_now():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(
        pending,
        reports=(_position_report(ts_last=NOW_NS - 6_000_000_000),),
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False


def test_pending_retains_full_canonical_identity_context():
    stub, _sent = _routing_stub(order_id_tag="S8")
    pending = _request_pending(stub)

    assert pending.manager_strategy_id == "s8_elliotv5ho_5m_binance_nt"
    assert pending.nt_strategy_id == "Strategy-S8"
    assert pending.order_id_tag == "S8"
    assert pending.opening_client_order_id == str(_ExternalPositionOpened.opening_order_id)
    assert pending.cache_position_id == str(POSITION_ID)
    assert pending.venue == "BINANCE"


def test_evidence_watermark_key_contains_the_full_request_identity():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    baseline = pending.evidence_key("HEDGING")

    variants = (
        replace(pending, client_id=ClientId("BYBIT")),
        replace(pending, nt_strategy_id="Strategy-OTHER"),
        replace(
            pending,
            instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        ),
        replace(
            pending,
            opening_client_order_id="O-20261010-040008-NT-S8-999",
        ),
    )

    assert all(item.evidence_key("HEDGING") != baseline for item in variants)


def test_same_identity_accepts_componentwise_generation_advance():
    stub, _sent = _routing_stub()
    stub.config.position_readiness_state_limit = 1
    first = _request_pending(stub)
    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(first, generation=1, mode_generation=1),
    )

    second = _request_pending(stub)
    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(second, generation=1, mode_generation=2),
    )
    assert len(stub._position_readiness_evidence) == 1

    third = _request_pending(stub)
    assert not bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(third, generation=1, mode_generation=1),
    )
    assert len(stub._position_readiness_evidence) == 1


def test_distinct_hedge_identity_accepts_same_coalesced_generation_pair():
    stub, _sent = _routing_stub()
    first = _request_pending(stub)
    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(first, generation=1, mode_generation=1),
    )

    short_event = _ExternalPositionOpened()
    short_event.position_id = PositionId("ETHUSDT-PERP.BINANCE-SHORT")
    original_position_opened = bridge_module.PositionOpened
    bridge_module.PositionOpened = _ExternalPositionOpened
    try:
        assert bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
            stub,
            short_event,
        )
    finally:
        bridge_module.PositionOpened = original_position_opened
    second = next(iter(stub._position_readiness_pending.values()))
    short_report = _position_report(
        position_id=short_event.position_id,
        side=PositionSide.SHORT,
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(
            second,
            generation=1,
            mode_generation=1,
            reports=(short_report,),
        ),
    )


@pytest.mark.parametrize(
    "variant",
    [
        "stale",
        "future",
        "late",
        "degraded",
        "complete_empty",
        "derived",
        "synthetic",
        "flat",
        "missing_identity",
        "wrong_identity",
        "duplicate_identity",
        "stale_request_generation",
        "stale_mode_generation",
        "bool_request_generation",
        "bool_mode_generation",
        "zero_request_generation",
        "zero_mode_generation",
        "negative_completed_timestamp",
        "bool_completed_timestamp",
        "negative_mode_timestamp",
        "bool_mode_timestamp",
        "failed",
        "timeout",
        "cancelled",
        "late_response",
        "raw_wrong_account",
        "raw_wrong_instrument",
        "invalid_side",
        "raw_reports_list",
        "provenance_list",
        "invalid_report_type",
        "bool_report_timestamp",
        "report_init_after_completion",
        "invalid_quantity_type",
    ],
)
def test_correlated_invalid_terminal_is_rejected_and_clears_pending(variant):
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    kwargs = {}

    if variant == "stale":
        kwargs.update(
            completed_at_ns=NOW_NS - 6_000_000_000,
            mode_source_timestamp_ns=NOW_NS - 6_000_000_000,
        )
    elif variant == "future":
        kwargs.update(
            completed_at_ns=NOW_NS + 1,
            mode_source_timestamp_ns=NOW_NS + 1,
        )
    elif variant == "late":
        kwargs.update(
            completed_at_ns=pending.deadline_ns + 1,
            mode_source_timestamp_ns=pending.deadline_ns + 1,
        )
    elif variant == "degraded":
        kwargs.update(health=PositionReadinessHealth.DEGRADED)
    elif variant == "complete_empty":
        kwargs.update(
            outcome=PositionReadinessOutcome.COMPLETE_EMPTY,
            reports=(),
            provenance=(),
        )
    elif variant == "derived":
        kwargs.update(provenance=(PositionReportProvenance.DERIVED,))
    elif variant == "synthetic":
        kwargs.update(provenance=(PositionReportProvenance.SYNTHETIC,))
    elif variant == "flat":
        kwargs.update(reports=(_position_report(side=PositionSide.FLAT),))
    elif variant == "missing_identity":
        kwargs.update(reports=(_position_report(position_id=None),))
    elif variant == "wrong_identity":
        kwargs.update(reports=(_position_report(position_id=PositionId("OTHER-POSITION")),))
    elif variant == "duplicate_identity":
        report = _position_report()
        kwargs.update(
            reports=(report, report),
            provenance=(PositionReportProvenance.NATIVE, PositionReportProvenance.NATIVE),
        )
    elif variant == "stale_request_generation":
        stub._position_readiness_evidence[pending.evidence_key("HEDGING")] = _stored_evidence(
            pending,
            request_generation=2,
        )
    elif variant == "stale_mode_generation":
        stub._position_readiness_evidence[pending.evidence_key("HEDGING")] = _stored_evidence(
            pending,
            mode_source_generation=2,
        )
    elif variant == "failed":
        kwargs.update(health=PositionReadinessHealth.DEGRADED)
        kwargs["outcome"] = PositionReadinessOutcome.FAILED
    elif variant == "timeout":
        kwargs.update(health=PositionReadinessHealth.DEGRADED)
        kwargs["outcome"] = PositionReadinessOutcome.TIMEOUT
    elif variant == "cancelled":
        kwargs.update(health=PositionReadinessHealth.DEGRADED)
        kwargs["outcome"] = PositionReadinessOutcome.CANCELLED
    elif variant == "late_response":
        kwargs.update(health=PositionReadinessHealth.DEGRADED)
        kwargs["outcome"] = PositionReadinessOutcome.LATE_RESPONSE
    elif variant == "report_init_after_completion":
        kwargs.update(reports=(_position_report(ts_init=NOW_NS + 1),))

    envelope = _envelope(pending, **kwargs)
    if variant == "bool_request_generation":
        object.__setattr__(envelope.request, "generation", True)
    elif variant == "bool_mode_generation":
        object.__setattr__(envelope, "mode_source_generation", True)
    elif variant == "zero_request_generation":
        object.__setattr__(envelope.request, "generation", 0)
    elif variant == "zero_mode_generation":
        object.__setattr__(envelope, "mode_source_generation", 0)
    elif variant == "negative_completed_timestamp":
        object.__setattr__(envelope, "completed_at_ns", -1)
    elif variant == "bool_completed_timestamp":
        object.__setattr__(envelope, "completed_at_ns", True)
    elif variant == "negative_mode_timestamp":
        object.__setattr__(envelope, "mode_source_timestamp_ns", -1)
    elif variant == "bool_mode_timestamp":
        object.__setattr__(envelope, "mode_source_timestamp_ns", True)
    elif variant == "raw_wrong_account":
        envelope.raw_reports[0].account_id = AccountId("BINANCE-OTHER")
    elif variant == "raw_wrong_instrument":
        envelope.raw_reports[0].instrument_id = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    elif variant == "invalid_side":
        envelope.raw_reports[0].position_side = None
    elif variant == "raw_reports_list":
        object.__setattr__(envelope, "raw_reports", list(envelope.raw_reports))
    elif variant == "provenance_list":
        object.__setattr__(envelope, "report_provenance", list(envelope.report_provenance))
    elif variant == "invalid_report_type":
        object.__setattr__(envelope, "raw_reports", (object(),))
    elif variant == "bool_report_timestamp":
        envelope.raw_reports[0].ts_last = True
    elif variant == "invalid_quantity_type":
        envelope.raw_reports[0].quantity = "1"

    accepted = bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope)

    assert accepted is False
    assert stub._position_readiness_pending == {}
    if variant in {"stale_request_generation", "stale_mode_generation"}:
        assert len(stub._position_readiness_evidence) == 1
    else:
        assert stub._position_readiness_evidence == {}


@pytest.mark.parametrize(
    "variant",
    [
        "unhashable_request_id",
        "request_id_subclass",
        "wrong_request_id",
        "wrong_envelope_contract",
        "bool_envelope_contract",
        "wrong_request_contract",
        "bool_request_contract",
        "wrong_client_type",
        "wrong_client_value",
        "wrong_account_type",
        "wrong_account_value",
        "wrong_instrument_type",
        "wrong_instrument_value",
    ],
)
def test_uncorrelated_terminal_retains_pending_then_accepts_valid_terminal(variant):
    class RequestIdSubclass(str):
        pass

    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(pending)

    if variant == "unhashable_request_id":
        object.__setattr__(envelope.request, "request_id", [])
    elif variant == "request_id_subclass":
        object.__setattr__(envelope.request, "request_id", RequestIdSubclass(pending.request_id))
    elif variant == "wrong_request_id":
        object.__setattr__(envelope.request, "request_id", "other-request")
    elif variant == "wrong_envelope_contract":
        object.__setattr__(envelope, "contract_version", 2)
    elif variant == "bool_envelope_contract":
        object.__setattr__(envelope, "contract_version", True)
    elif variant == "wrong_request_contract":
        object.__setattr__(envelope.request, "contract_version", 2)
    elif variant == "bool_request_contract":
        object.__setattr__(envelope.request, "contract_version", True)
    elif variant == "wrong_client_type":
        object.__setattr__(envelope.request, "client_id", "BINANCE")
    elif variant == "wrong_client_value":
        object.__setattr__(envelope.request, "client_id", ClientId("OTHER"))
    elif variant == "wrong_account_type":
        object.__setattr__(envelope.request, "account_id", "BINANCE-001")
    elif variant == "wrong_account_value":
        object.__setattr__(envelope.request, "account_id", AccountId("BINANCE-OTHER"))
    elif variant == "wrong_instrument_type":
        object.__setattr__(envelope.request, "instrument_id", str(INSTRUMENT_ID))
    elif variant == "wrong_instrument_value":
        object.__setattr__(
            envelope.request,
            "instrument_id",
            InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False
    assert stub._position_readiness_pending == {pending.request_id: pending}

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(pending),
    ) is True


def test_malformed_terminal_does_not_interrupt_later_message_bus_subscribers():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(pending)
    object.__setattr__(envelope.request, "request_id", [])
    bus = MessageBus(
        trader_id=TraderId("TRADER-READINESS-TOTAL"),
        clock=TestComponentStubs.clock(),
    )
    delivered = []
    bus.subscribe(
        topic="reports.position_readiness.BINANCE",
        handler=lambda msg: bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, msg),
    )
    bus.subscribe(topic="reports.position_readiness.BINANCE", handler=delivered.append)

    bus.publish(topic="reports.position_readiness.BINANCE", msg=envelope)

    assert delivered == [envelope]
    assert stub._position_readiness_pending == {pending.request_id: pending}


def test_response_arriving_after_request_deadline_is_rejected_even_if_proof_was_completed_before_it():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    stub.clock = SimpleNamespace(timestamp_ns=lambda: pending.deadline_ns + 1)
    envelope = _envelope(
        pending,
        completed_at_ns=pending.deadline_ns - 1,
        mode_source_timestamp_ns=pending.deadline_ns - 1,
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False
    assert stub._position_readiness_pending == {}
    assert stub._position_readiness_evidence == {}


def test_unknown_request_and_non_envelope_cannot_consume_pending():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, object()) is False
    assert (
        bridge_module.NUIBridgeActor._on_position_readiness_envelope(
            stub,
            _envelope(pending, request_id="unknown-request"),
        )
        is False
    )

    assert stub._position_readiness_pending == {pending.request_id: pending}
    assert stub._position_readiness_evidence == {}


def test_envelope_subclass_is_not_treated_as_core_owned_terminal():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)

    class EnvelopeSubclass(PositionReadinessEnvelope):
        pass

    envelope = _envelope(pending)
    subclass = EnvelopeSubclass(**envelope.__dict__)

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, subclass) is False
    assert pending.request_id in stub._position_readiness_pending


def test_accepted_envelope_is_one_shot():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(pending)

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is True
    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope) is False
    assert len(stub._position_readiness_evidence) == 1


def test_full_accepted_state_rejects_new_identity_without_eviction():
    stub, _sent = _routing_stub()
    stub.config.position_readiness_state_limit = 2
    accepted = []
    warnings = []
    stub.log.warning = warnings.append

    for index in range(3):
        account_id = AccountId(f"BINANCE-00{index + 1}")
        instrument_id = InstrumentId.from_str(f"ASSET{index}USDT-PERP.BINANCE")
        position_id = f"ASSET{index}USDT-PERP.BINANCE-LONG"
        pending = bridge_module._PositionReadinessPending(
            request_id=f"request-{index}",
            client_id=ClientId("BINANCE"),
            account_id=account_id,
            instrument_id=instrument_id,
            manager_strategy_id="s8_elliotv5ho_5m_binance_nt",
            nt_strategy_id="Strategy-S8",
            order_id_tag="S8",
            opening_client_order_id=f"O-20261010-040008-NT-S8-{index + 1}",
            cache_position_id=position_id,
            venue="BINANCE",
            requested_at_ns=NOW_NS,
            deadline_ns=NOW_NS + 5_000_000_000,
        )
        stub._position_readiness_pending[pending.request_id] = pending
        envelope = _envelope(
            pending,
            generation=index + 1,
            mode_generation=index + 1,
            reports=(
                _position_report(
                    account_id=account_id,
                    instrument_id=instrument_id,
                    position_id=PositionId(position_id),
                ),
            ),
        )
        before = dict(stub._position_readiness_evidence)
        accepted.append(
            bridge_module.NUIBridgeActor._on_position_readiness_envelope(stub, envelope),
        )
        if index == 2:
            assert stub._position_readiness_evidence == before

    assert len(stub._position_readiness_pending) <= 2
    assert accepted == [True, True, False]
    assert len(stub._position_readiness_evidence) == 2
    assert any("capacity" in message for message in warnings)


def test_pending_registry_is_bounded_before_any_response(monkeypatch):
    monkeypatch.setattr(bridge_module, "PositionOpened", _ExternalPositionOpened)
    stub, sent = _routing_stub()
    stub.config.position_readiness_state_limit = 2
    events = []
    for index in range(3):
        event = _ExternalPositionOpened()
        event.position_id = PositionId(f"ETHUSDT-PERP.BINANCE-LONG-{index}")
        event.opening_order_id = ClientOrderId(
            f"O-20261010-040008-NT-S8-{index + 1}",
        )
        events.append(event)

    accepted = []
    for event in events:
        accepted.append(bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
            stub,
            event,
        ))

    assert accepted == [True, True, False]
    assert len(sent) == 2
    assert len(stub._position_readiness_pending) == 2


def test_readiness_handler_has_no_persistence_reconciliation_or_cache_side_effects():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden identity-readiness side effect")

    for name in (
        "_pg_notify",
        "_request_native_execution_reconciliation",
        "_run_reconciliation",
        "_trigger_reconciliation",
        "_request_venue_position_report",
        "_capture_native_position_report",
        "_update_live_trade_from_position_report",
        "_maybe_trigger_orphan_close_on_flat",
    ):
        setattr(stub, name, forbidden)
    stub.cache = SimpleNamespace(
        add_position=forbidden,
        update_position=forbidden,
        purge_position=forbidden,
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(pending),
    )


def test_identity_path_does_not_reference_forbidden_legacy_or_private_paths():
    source = inspect.getsource(bridge_module.NUIBridgeActor._on_position_readiness_envelope)
    request_source = inspect.getsource(
        bridge_module.NUIBridgeActor._request_position_readiness_for_external_event,
    )
    resolver_source = inspect.getsource(
        bridge_module.NUIBridgeActor._resolve_position_readiness_client,
    )
    forbidden = (
        "GenerateExecutionMassStatus",
        "recon_adopt",
        "mark-close",
        "purge_position",
        "live_trades",
        "nt_position_id",
        "_request_native_execution_reconciliation",
        "_run_reconciliation",
        "_trigger_reconciliation",
        "_request_venue_position_report",
        "_capture_native_",
        "_update_live_trade_from_position_report",
        "_maybe_trigger_orphan_close_on_flat",
    )

    assert all(token not in source for token in forbidden)
    assert all(token not in request_source for token in forbidden)
    assert all(
        token not in resolver_source
        for token in ("topics", ".venue", "issuer", "symbol", "direction")
    )


def test_dedicated_subscription_is_exact_and_has_no_execution_crossover(monkeypatch):
    calls = []
    stub = SimpleNamespace(
        config=SimpleNamespace(position_readiness_client_id="BINANCE"),
        _msgbus=SimpleNamespace(
            subscribe=lambda **kwargs: calls.append(("subscribe", kwargs)),
            unsubscribe=lambda **kwargs: calls.append(("unsubscribe", kwargs)),
        ),
        _on_position_readiness_envelope=lambda envelope: envelope,
    )
    monkeypatch.setattr(bridge_module, "_POSITION_READINESS_AVAILABLE", True)

    bridge_module.NUIBridgeActor._subscribe_position_readiness(stub)
    bridge_module.NUIBridgeActor._unsubscribe_position_readiness(stub)

    assert [call[1]["topic"] for call in calls] == [
        "reports.position_readiness.BINANCE",
        "reports.position_readiness.BINANCE",
    ]
    assert all(call[1]["handler"] == stub._on_position_readiness_envelope for call in calls)
    assert all("reports.execution" not in call[1]["topic"] for call in calls)


def test_lifecycle_orders_response_subscription_before_position_triggers_and_clears_pending_last():
    start_source = inspect.getsource(bridge_module.NUIBridgeActor.on_start)
    stop_source = inspect.getsource(bridge_module.NUIBridgeActor.on_stop)
    init_source = inspect.getsource(bridge_module.NUIBridgeActor.__init__)

    assert start_source.index("self._subscribe_position_readiness()") < start_source.index(
        'self._event_topics("events.position")',
    )
    position_unsubscribe = stop_source.index('self._event_topics("events.position")')
    response_unsubscribe = stop_source.index("self._unsubscribe_position_readiness()")
    pending_clear = stop_source.index("self._position_readiness_pending.clear()")
    assert position_unsubscribe < response_unsubscribe < pending_clear
    assert "_position_readiness_evidence.clear" not in stop_source
    assert "_position_readiness_generation" not in init_source


def test_old_wheel_capability_does_not_subscribe(monkeypatch):
    calls = []
    stub = SimpleNamespace(
        _msgbus=SimpleNamespace(
            subscribe=lambda **kwargs: calls.append(kwargs),
            unsubscribe=lambda **kwargs: calls.append(kwargs),
        ),
    )
    monkeypatch.setattr(bridge_module, "_POSITION_READINESS_AVAILABLE", False)

    bridge_module.NUIBridgeActor._subscribe_position_readiness(stub)
    bridge_module.NUIBridgeActor._unsubscribe_position_readiness(stub)

    assert calls == []


def test_accepted_readiness_persists_best_effort_without_changing_acceptance(monkeypatch):
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    persisted = []
    monkeypatch.setattr(
        bridge_module.NUIBridgeActor,
        "_schedule_position_readiness_observation",
        lambda _self, evidence: persisted.append(evidence) or False,
        raising=False,
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(pending),
    ) is True
    assert persisted == [next(iter(stub._position_readiness_evidence.values()))]


def test_observation_exception_cannot_reverse_accepted_readiness(monkeypatch):
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)

    def fail(_self, _evidence):
        raise RuntimeError("observation unavailable")

    monkeypatch.setattr(
        bridge_module.NUIBridgeActor,
        "_schedule_position_readiness_observation",
        fail,
        raising=False,
    )

    assert bridge_module.NUIBridgeActor._on_position_readiness_envelope(
        stub,
        _envelope(pending),
    ) is True
    assert len(stub._position_readiness_evidence) == 1


def _observation_ready_stub_and_evidence():
    stub, _sent = _routing_stub()
    pending = _request_pending(stub)
    envelope = _envelope(pending)
    evidence = bridge_module.NUIBridgeActor._build_position_readiness_evidence(
        stub,
        envelope=envelope,
        request=envelope.request,
        pending=pending,
        received_at_ns=NOW_NS,
    )
    assert evidence is not None
    cache_position = SimpleNamespace(
        id=POSITION_ID,
        account_id=ACCOUNT_ID,
        instrument_id=INSTRUMENT_ID,
        opening_order_id=_ExternalPositionOpened.opening_order_id,
        side=PositionSide.LONG,
        quantity=Quantity.from_int(1),
        avg_px_open=100.0,
    )
    cache_order = SimpleNamespace(
        client_order_id=_ExternalPositionOpened.opening_order_id,
        strategy_id=StrategyId("Strategy-S8"),
        instrument_id=INSTRUMENT_ID,
    )
    stub.cache = SimpleNamespace(
        position=lambda position_id: cache_position if position_id == POSITION_ID else None,
        order=lambda client_order_id: (
            cache_order
            if client_order_id == _ExternalPositionOpened.opening_order_id
            else None
        ),
        client_id=lambda client_order_id: (
            ClientId("BINANCE")
            if client_order_id == _ExternalPositionOpened.opening_order_id
            else None
        ),
    )
    stub._pg_available = True
    stub.config.pg_dsn = "postgresql://strategy-role"
    return stub, pending, evidence


def test_passive_observation_revalidates_exact_cache_and_journal_before_task14_api(monkeypatch):
    stub, pending, evidence = _observation_ready_stub_and_evidence()
    seed = bridge_module.NUIBridgeActor._prepare_position_readiness_observation(stub, evidence)
    assert seed is not None
    journal_row = (
        301, "P-LEGACY-301", "HEDGING", "runner_config",
        str(_ExternalPositionOpened.opening_order_id), "987654321", "LONG",
        Decimal("1"), Decimal("100"), 7,
    )

    stub._pg_conn = SimpleNamespace(
        cursor=lambda: (_ for _ in ()).throw(AssertionError("hot connection must not be used")),
    )
    captured = {}

    class _Request:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    record = object()
    monkeypatch.setattr(
        bridge_module,
        "_import_identity_repair_observation_sdk",
        lambda: (_Request, record),
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_read_identity_repair_journal_rows",
        lambda dsn, params: captured.update(read_dsn=dsn, read_params=params) or [journal_row],
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_persist_identity_repair_observation_transaction",
        lambda dsn, request, record_fn: captured.update(
            dsn=dsn,
            request=request,
            record_fn=record_fn,
        ) or {"repair_id": 41},
        raising=False,
    )

    assert bridge_module.NUIBridgeActor._persist_position_readiness_observation(
        stub,
        seed,
    ) is True
    assert captured["dsn"] == "postgresql://strategy-role"
    assert captured["read_dsn"] == "postgresql://strategy-role"
    assert captured["record_fn"] is record
    assert captured["request"].kwargs == {
        "manager_strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "nt_strategy_id": "Strategy-S8",
        "venue": "BINANCE",
        "account_id": "BINANCE-001",
        "position_mode": "HEDGING",
        "readiness_client_id": "BINANCE",
        "cache_position_id": str(POSITION_ID),
        "cache_opening_client_order_id": str(_ExternalPositionOpened.opening_order_id),
        "reported_position_id": str(POSITION_ID),
        "cache_instrument_id": str(INSTRUMENT_ID),
        "cache_direction": "LONG",
        "cache_quantity": "1",
        "reported_quantity": "1",
        "reported_position_side": "LONG",
        "cache_entry_price": "100.0",
        "reported_entry_price": "100",
        "outcome": "COMPLETE",
        "health": "HEALTHY",
        "provenance": ("NATIVE",),
        "request_id": pending.request_id,
        "request_generation": 1,
        "mode_source_generation": 1,
        "mode_source_timestamp_ns": NOW_NS,
        "requested_at_ns": NOW_NS,
        "reported_observed_at_ns": NOW_NS,
        "completed_at_ns": NOW_NS,
        "readiness_evidence_received_at_ns": NOW_NS,
        "deadline_ns": NOW_NS + 5_000_000_000,
        "freshness_ns": 5_000_000_000,
        "journal_trade_id": 301,
        "journal_cache_position_id": "P-LEGACY-301",
        "journal_declared_position_mode": "HEDGING",
        "journal_position_mode_source": "runner_config",
        "journal_opening_client_order_id": str(_ExternalPositionOpened.opening_order_id),
        "journal_opening_venue_order_id": "987654321",
        "journal_direction": "LONG",
        "journal_quantity": "1",
        "journal_entry_price": "100",
        "journal_identity_revision": 7,
    }
    assert captured["read_params"] == (
        "s8_elliotv5ho_5m_binance_nt", "Strategy-S8", "BINANCE",
        "BINANCE-001", "HEDGING", str(INSTRUMENT_ID),
        str(_ExternalPositionOpened.opening_order_id),
    )


@pytest.mark.parametrize("row_count", (0, 2))
def test_passive_observation_rejects_missing_or_ambiguous_exact_journal(monkeypatch, row_count):
    stub, _pending, evidence = _observation_ready_stub_and_evidence()
    seed = bridge_module.NUIBridgeActor._prepare_position_readiness_observation(stub, evidence)
    assert seed is not None
    row = (
        301, "P-LEGACY-301", "HEDGING", "runner_config",
        str(_ExternalPositionOpened.opening_order_id), "987654321", "LONG",
        Decimal("1"), Decimal("100"), 7,
    )

    stub._pg_conn = SimpleNamespace(
        cursor=lambda: (_ for _ in ()).throw(AssertionError("hot connection must not be used")),
    )
    called = []
    monkeypatch.setattr(
        bridge_module,
        "_import_identity_repair_observation_sdk",
        lambda: (object(), object()),
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_read_identity_repair_journal_rows",
        lambda *_args: [row] * row_count,
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_persist_identity_repair_observation_transaction",
        lambda *_args: called.append(True),
        raising=False,
    )

    assert not bridge_module.NUIBridgeActor._persist_position_readiness_observation(stub, seed)
    assert called == []


def test_passive_observation_rejects_journal_side_mismatch(monkeypatch):
    stub, _pending, evidence = _observation_ready_stub_and_evidence()
    seed = bridge_module.NUIBridgeActor._prepare_position_readiness_observation(stub, evidence)
    assert seed is not None

    stub._pg_conn = SimpleNamespace(
        cursor=lambda: (_ for _ in ()).throw(AssertionError("hot connection must not be used")),
    )
    called = []
    monkeypatch.setattr(
        bridge_module,
        "_import_identity_repair_observation_sdk",
        lambda: (lambda **kwargs: SimpleNamespace(**kwargs), object()),
    )
    monkeypatch.setattr(
        bridge_module,
        "_read_identity_repair_journal_rows",
        lambda *_args: [(
            301, "P-LEGACY-301", "HEDGING", "runner_config",
            str(_ExternalPositionOpened.opening_order_id), "987654321", "SHORT",
            Decimal("1"), Decimal("100"), 7,
        )],
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_persist_identity_repair_observation_transaction",
        lambda *_args: called.append(True),
    )

    assert not bridge_module.NUIBridgeActor._persist_position_readiness_observation(stub, seed)
    assert called == []


def test_passive_observation_rejects_changed_cached_order_owner_before_journal(monkeypatch):
    stub, _pending, evidence = _observation_ready_stub_and_evidence()
    original_cache = stub.cache
    stub.cache = SimpleNamespace(
        position=original_cache.position,
        order=lambda _client_order_id: SimpleNamespace(
            client_order_id=_ExternalPositionOpened.opening_order_id,
            strategy_id=StrategyId("Strategy-OTHER"),
            instrument_id=INSTRUMENT_ID,
        ),
        client_id=original_cache.client_id,
    )
    stub._pg_conn = SimpleNamespace(
        cursor=lambda: (_ for _ in ()).throw(AssertionError("journal must not be queried")),
    )
    called = []
    monkeypatch.setattr(
        bridge_module,
        "_import_identity_repair_observation_sdk",
        lambda: (object(), object()),
    )
    monkeypatch.setattr(
        bridge_module,
        "_persist_identity_repair_observation_transaction",
        lambda *_args: called.append(True),
    )

    assert bridge_module.NUIBridgeActor._prepare_position_readiness_observation(stub, evidence) is None
    assert called == []


def test_passive_observation_transaction_uses_fresh_non_autocommit_connection(monkeypatch):
    calls = {}

    class _Connection:
        autocommit = True

        def rollback(self):
            calls["rollback"] = calls.get("rollback", 0) + 1

        def close(self):
            calls["closed"] = True

    connection = _Connection()

    def connect(dsn, **kwargs):
        calls["connect"] = (dsn, kwargs)
        return connection

    monkeypatch.setitem(sys.modules, "psycopg2", SimpleNamespace(connect=connect))
    request = object()

    def record(conn, received_request):
        calls["record"] = (conn, received_request, conn.autocommit)
        return {"repair_id": 41}

    result = bridge_module._persist_identity_repair_observation_transaction(
        "postgresql://strategy-role",
        request,
        record,
    )

    assert result == {"repair_id": 41}
    assert calls["connect"] == (
        "postgresql://strategy-role",
        {"connect_timeout": 1, "options": "-c statement_timeout=2000"},
    )
    assert calls["record"] == (connection, request, False)
    assert calls["closed"] is True
    assert "rollback" not in calls


def test_passive_observation_journal_read_uses_fresh_rolled_back_connection(monkeypatch):
    calls = {}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            calls["query"] = (sql, params)

        def fetchall(self):
            return [(301,)]

    class _Connection:
        autocommit = True

        def cursor(self):
            return _Cursor()

        def rollback(self):
            calls["rollback"] = calls.get("rollback", 0) + 1

        def close(self):
            calls["closed"] = True

    connection = _Connection()
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        SimpleNamespace(connect=lambda dsn, **kwargs: calls.update(connect=(dsn, kwargs)) or connection),
    )
    params = ("manager", "Strategy-S8", "BINANCE", "BINANCE-001", "HEDGING", "ETH", "O-1")

    rows = bridge_module._read_identity_repair_journal_rows(
        "postgresql://strategy-role",
        params,
    )

    assert rows == [(301,)]
    sql, actual_params = calls["query"]
    assert "FROM live_trades" in sql
    assert "status = 'open'" in sql
    assert "position_mode_source = 'runner_config'" in sql
    assert "LIMIT 2" in sql
    assert actual_params == params
    assert connection.autocommit is False
    assert calls["rollback"] == 1
    assert calls["closed"] is True


def test_passive_observation_transaction_rolls_back_and_closes_on_failure(monkeypatch):
    calls = {}

    class _Connection:
        autocommit = True

        def rollback(self):
            calls["rollback"] = calls.get("rollback", 0) + 1

        def close(self):
            calls["closed"] = True

    connection = _Connection()
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        SimpleNamespace(connect=lambda *_args, **_kwargs: connection),
    )

    def fail(_connection, _request):
        raise RuntimeError("record failed")

    with pytest.raises(RuntimeError, match="record failed"):
        bridge_module._persist_identity_repair_observation_transaction(
            "postgresql://strategy-role",
            object(),
            fail,
        )

    assert calls == {"rollback": 1, "closed": True}


def test_passive_observation_scheduler_is_deferred_and_single_flight(monkeypatch):
    stub, _pending, evidence = _observation_ready_stub_and_evidence()
    targets = []
    persisted = []

    class _Thread:
        def __init__(self, *, target, name, daemon):
            assert name == "nui-identity-observation"
            assert daemon is True
            self.target = target

        def start(self):
            targets.append(self.target)

    monkeypatch.setattr(bridge_module.threading, "Thread", _Thread)
    monkeypatch.setattr(
        bridge_module.NUIBridgeActor,
        "_persist_position_readiness_observation",
        lambda _self, value: persisted.append(value) or True,
    )

    assert bridge_module.NUIBridgeActor._schedule_position_readiness_observation(stub, evidence)
    assert persisted == []
    assert not bridge_module.NUIBridgeActor._schedule_position_readiness_observation(stub, evidence)
    assert len(targets) == 1

    targets[0]()

    assert len(persisted) == 1
    assert persisted[0].evidence == evidence
    assert stub._identity_repair_observation_inflight is False
