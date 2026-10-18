"""NEW-3: NUIBridgeActor per-container subscription isolation smoke test.

Verifies that events published on one MessageBus instance are NOT delivered
to handlers subscribed on a DIFFERENT MessageBus instance.

This locks in the §1.2 per-container isolation claim:
  component.pyx:2759-2791 — the NT-core MessageBus is a process-local object.
  Two containers → two TradingNodes → two separate MessageBus instances → no
  cross-talk even when both buses carry events for the same topic string.

The test is intentionally lightweight: it exercises NT-core MessageBus
directly rather than wiring a full NUIBridgeActor, so it stays fast and
avoids Docker/PG dependencies. The claim being tested is an NT-core property.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

from nautilus_trader.common.component import MessageBus
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.test_kit.stubs.component import TestComponentStubs


def _make_bus(trader_id: str) -> MessageBus:
    clock = TestComponentStubs.clock()
    return MessageBus(
        trader_id=TraderId(trader_id),
        clock=clock,
    )


# ── NEW-3a: two buses are independent objects ─────────────────────────────────

def test_separate_msgbus_instances_do_not_share_handlers():
    """Handler registered on bus_a is NOT called when bus_b publishes."""
    bus_a = _make_bus("TRADER-CONTAINER-A")
    bus_b = _make_bus("TRADER-CONTAINER-B")

    fired_on_a: list = []
    bus_a.subscribe(topic="events.order.*", handler=lambda e: fired_on_a.append(e))

    # Publish on bus_b — bus_a handler must NOT fire.
    bus_b.publish(topic="events.order.strategy_1", msg="fill_event_from_container_b")

    assert fired_on_a == [], (
        "events published on bus_b leaked into bus_a — "
        "per-container isolation broken"
    )


# ── NEW-3b: same bus delivers to its own handler ─────────────────────────────

def test_same_msgbus_delivers_to_own_handler():
    """Control: handler on bus_a IS called when bus_a publishes."""
    bus_a = _make_bus("TRADER-CONTAINER-A")

    fired_on_a: list = []
    bus_a.subscribe(topic="events.order.*", handler=lambda e: fired_on_a.append(e))

    bus_a.publish(topic="events.order.strategy_1", msg="fill_event")

    assert fired_on_a == ["fill_event"], (
        "bus_a handler should receive its own published event"
    )


def test_bridge_uses_one_execution_report_wildcard_subscription():
    """Core's ``*`` wildcard spans dots, so a nested wildcard would double-deliver."""
    from strategies.shared.nui_bridge_actor import NUIBridgeActor

    start_source = inspect.getsource(NUIBridgeActor.on_start)
    stop_source = inspect.getsource(NUIBridgeActor.on_stop)

    assert 'topic="reports.execution.*.*"' not in start_source
    assert 'topic="reports.execution.*.*"' not in stop_source
    assert start_source.count('topic="reports.execution.*"') == 1
    assert stop_source.count('topic="reports.execution.*"') == 1


# ── NEW-3c: wildcard isolation — two buses, same wildcard topic ───────────────

def test_wildcard_subscription_does_not_cross_bus_boundary():
    """Wildcard topic on bus_a doesn't match events published on bus_b."""
    bus_a = _make_bus("TRADER-A")
    bus_b = _make_bus("TRADER-B")

    a_events: list = []
    b_events: list = []

    bus_a.subscribe(topic="events.*", handler=lambda e: a_events.append(("A", e)))
    bus_b.subscribe(topic="events.*", handler=lambda e: b_events.append(("B", e)))

    bus_a.publish(topic="events.order.s1", msg="event_from_a")
    bus_b.publish(topic="events.position.s2", msg="event_from_b")

    # Each bus only sees its own events.
    assert a_events == [("A", "event_from_a")], f"unexpected: {a_events}"
    assert b_events == [("B", "event_from_b")], f"unexpected: {b_events}"


def test_bridge_position_topics_deliver_local_and_external_events_only():
    """The exact local subscription must not make EXTERNAL events unreachable."""
    from strategies.shared import nui_bridge_actor as bridge_module

    bus = _make_bus("TRADER-IDENTITY-ROUTING")
    received: list[str] = []
    stub = SimpleNamespace(_configured_nt_strategy_id="Strategy-S8")

    for topic in bridge_module.NUIBridgeActor._event_topics(stub, "events.position"):
        bus.subscribe(topic=topic, handler=received.append)

    bus.publish(topic="events.position.EXTERNAL", msg="external")
    bus.publish(topic="events.position.Strategy-S8", msg="local")
    bus.publish(topic="events.position.Strategy-OTHER", msg="foreign")

    assert received == ["external", "local"]


def test_bridge_imports_and_readiness_fails_closed_when_public_contracts_are_unavailable():
    from strategies.shared import nui_bridge_actor as bridge_module

    try:
        from nautilus_trader.execution.messages import GeneratePositionReadiness  # noqa: F401
        from nautilus_trader.execution.reports import PositionReadinessEnvelope  # noqa: F401
        from nautilus_trader.execution.reports import PositionReadinessHealth  # noqa: F401
        from nautilus_trader.execution.reports import PositionReadinessOutcome  # noqa: F401
        from nautilus_trader.execution.reports import PositionReadinessRequest  # noqa: F401
        from nautilus_trader.execution.reports import PositionReportProvenance  # noqa: F401
    except ImportError:
        assert bridge_module._POSITION_READINESS_AVAILABLE is False
        calls = []
        stub = SimpleNamespace(
            _msgbus=SimpleNamespace(
                subscribe=lambda **kwargs: calls.append(("subscribe", kwargs)),
                send=lambda endpoint, msg: calls.append(("send", endpoint, msg)),
            ),
        )

        bridge_module.NUIBridgeActor._subscribe_position_readiness(stub)
        assert (
            bridge_module.NUIBridgeActor._request_position_readiness_for_external_event(
                stub,
                object(),
            )
            is False
        )
        assert calls == []
    else:
        assert bridge_module._POSITION_READINESS_AVAILABLE is True


def test_position_event_handler_never_backfills_journal_identity_directly():
    from strategies.shared import nui_bridge_actor as bridge_module

    source = inspect.getsource(bridge_module.NUIBridgeActor._on_position_event)
    assert "SET opening_order_id" not in source
    assert "SET nt_position_id" not in source


def test_bridge_never_assigns_cache_position_identity_during_projection_or_reconciliation():
    from strategies.shared import nui_bridge_actor as bridge_module

    source = inspect.getsource(bridge_module.NUIBridgeActor)
    assert "SET nt_position_id" not in source
    assert "nt_position_id = COALESCE" not in source
