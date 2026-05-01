"""RR-W1-002: Strategy-side order lifecycle mixin for full order event tracking.

Provides structured warning/debug logging and super() delegation for all 16 NT
order event types. NUIBridgeActor already handles PG persistence for order events
via MessageBus; this mixin adds per-strategy structured log entries and a clean
super()-chain hook for every event type — including the 15 types strategies do not
currently handle at all.

Usage::

    class MyStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy):
        def on_start(self) -> None:
            self._init_order_lifecycle()
            ...

        def on_order_filled(self, event: OrderFilled) -> None:
            # strategy-specific fill logic first
            self._process_fill(event)
            super().on_order_filled(event)  # triggers mixin log + base handler

MRO contract: OrderLifecycleMixin must appear BEFORE Strategy in the inheritance
list. Strategies that override event handlers must call super() at the end so the
mixin's super()-chain reaches the NT Strategy base handler cleanly.

AL-P1-OEVT-001 acceptance criteria addressed here:
  - All 16 order event types have a handler (super() ensures NT base is always called)
  - Denial-class events (REJECTED, DENIED, CANCEL_REJECTED, MODIFY_REJECTED) log at
    WARNING level with error_code and reason fields — visible in structured log search
  - Other events log at DEBUG level — no log noise during normal operation
  - Live strategies are unaffected because super() delegation is unconditional
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nautilus_trader.model.events.order import (
        OrderAccepted,
        OrderCanceled,
        OrderCancelRejected,
        OrderDenied,
        OrderEmulated,
        OrderExpired,
        OrderFilled,
        OrderInitialized,
        OrderModifyRejected,
        OrderPendingCancel,
        OrderPendingUpdate,
        OrderRejected,
        OrderReleased,
        OrderSubmitted,
        OrderTriggered,
        OrderUpdated,
    )

log = logging.getLogger(__name__)


class OrderLifecycleMixin:
    """Mix into a Strategy subclass to add structured logging for all 16 NT order events.

    Call ``_init_order_lifecycle()`` in ``on_start()``.
    """

    def _init_order_lifecycle(self) -> None:
        self._olm_strategy_id: str = str(getattr(self, "id", ""))

    # ── Non-failure event handlers (DEBUG level) ──────────────────────────────

    def on_order_initialized(self, event: "OrderInitialized") -> None:
        self._olm_log(event, "INITIALIZED")
        super().on_order_initialized(event)  # type: ignore[misc]

    def on_order_emulated(self, event: "OrderEmulated") -> None:
        self._olm_log(event, "EMULATED")
        super().on_order_emulated(event)  # type: ignore[misc]

    def on_order_released(self, event: "OrderReleased") -> None:
        self._olm_log(event, "RELEASED")
        super().on_order_released(event)  # type: ignore[misc]

    def on_order_submitted(self, event: "OrderSubmitted") -> None:
        self._olm_log(event, "SUBMITTED")
        super().on_order_submitted(event)  # type: ignore[misc]

    def on_order_accepted(self, event: "OrderAccepted") -> None:
        self._olm_log(event, "ACCEPTED")
        super().on_order_accepted(event)  # type: ignore[misc]

    def on_order_canceled(self, event: "OrderCanceled") -> None:
        self._olm_log(event, "CANCELED")
        super().on_order_canceled(event)  # type: ignore[misc]

    def on_order_expired(self, event: "OrderExpired") -> None:
        self._olm_log(event, "EXPIRED")
        super().on_order_expired(event)  # type: ignore[misc]

    def on_order_triggered(self, event: "OrderTriggered") -> None:
        self._olm_log(event, "TRIGGERED")
        super().on_order_triggered(event)  # type: ignore[misc]

    def on_order_updated(self, event: "OrderUpdated") -> None:
        self._olm_log(event, "UPDATED")
        super().on_order_updated(event)  # type: ignore[misc]

    def on_order_pending_cancel(self, event: "OrderPendingCancel") -> None:
        self._olm_log(event, "PENDING_CANCEL")
        super().on_order_pending_cancel(event)  # type: ignore[misc]

    def on_order_pending_update(self, event: "OrderPendingUpdate") -> None:
        self._olm_log(event, "PENDING_UPDATE")
        super().on_order_pending_update(event)  # type: ignore[misc]

    def on_order_filled(self, event: "OrderFilled") -> None:
        self._olm_log(event, "FILLED")
        super().on_order_filled(event)  # type: ignore[misc]

    # ── Denial/failure event handlers (WARNING level) ─────────────────────────

    def on_order_denied(self, event: "OrderDenied") -> None:
        self._olm_log_denial(event, "DENIED", str(event.reason))
        super().on_order_denied(event)  # type: ignore[misc]

    def on_order_rejected(self, event: "OrderRejected") -> None:
        self._olm_log_denial(event, "REJECTED", str(event.reason))
        super().on_order_rejected(event)  # type: ignore[misc]

    def on_order_cancel_rejected(self, event: "OrderCancelRejected") -> None:
        self._olm_log_denial(event, "CANCEL_REJECTED", str(event.reason))
        super().on_order_cancel_rejected(event)  # type: ignore[misc]

    def on_order_modify_rejected(self, event: "OrderModifyRejected") -> None:
        self._olm_log_denial(event, "MODIFY_REJECTED", str(event.reason))
        super().on_order_modify_rejected(event)  # type: ignore[misc]

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _olm_log(self, event: object, event_type: str) -> None:
        sid = getattr(self, "_olm_strategy_id", None) or str(getattr(self, "id", ""))
        log.debug(
            "[OrderLifecycle] %s | client_order_id=%s instrument_id=%s strategy_id=%s",
            event_type,
            str(getattr(event, "client_order_id", "")),
            str(getattr(event, "instrument_id", "")),
            sid,
        )

    def _olm_log_denial(self, event: object, event_type: str, reason: str) -> None:
        sid = getattr(self, "_olm_strategy_id", None) or str(getattr(self, "id", ""))
        log.warning(
            "[OrderLifecycle] %s | client_order_id=%s instrument_id=%s "
            "strategy_id=%s error_code=%s reason=%r severity=WARNING",
            event_type,
            str(getattr(event, "client_order_id", "")),
            str(getattr(event, "instrument_id", "")),
            sid,
            event_type,
            reason,
        )
