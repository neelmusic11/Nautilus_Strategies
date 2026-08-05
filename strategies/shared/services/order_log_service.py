"""OrderLogService — composed-service extraction of OrderLifecycleMixin.

Structured order-event logging for strategies that migrated away from
``strategies/shared/order_lifecycle_mixin.py`` (RR-W1-002 / AL-P1-OEVT-001).
The service emits a DEBUG line for each non-failure order event and a WARNING
line for denial-class events; the forwarder or strategy handler owns chaining
``super().on_order_*`` so the NT base handler always runs.

In the composed-service form the strategy holds ``self._order_log =
OrderLogService(strategy_id=str(self.id))`` and its order-event handlers call
``self._order_log.log_event(event, "FILLED")`` (or ``log_denial(...)``) and then
``super().on_order_*(event)`` directly — ``super()`` now reaches the NT
``Strategy`` base, since the mixin is no longer in the MRO. Migrated strategies
re-add thin overrides for the events they don't otherwise handle, so the DEBUG
log for those events is preserved (parity hazard H1).
"""
from __future__ import annotations

import logging

from strategies.shared.structured_logging import log_event

log = logging.getLogger("strategies.shared.order_lifecycle_mixin")
# NB: keep the mixin's logger name so existing logger routing still works.


class OrderLogService:
    """Structured per-strategy order-event logging, by composition.

    Mirrors ``OrderLifecycleMixin._olm_log`` / ``_olm_log_denial`` exactly.
    """

    def __init__(self, strategy_id: str = "") -> None:
        self._olm_strategy_id: str = str(strategy_id)

    def log_event(self, event: object, event_type: str) -> None:
        """DEBUG log for a non-failure order event."""
        sid = self._olm_strategy_id or str(getattr(event, "strategy_id", ""))
        log_event(
            log,
            "debug",
            "order_lifecycle_event",
            client_order_id=str(getattr(event, "client_order_id", "")),
            instrument_id=str(getattr(event, "instrument_id", "")),
            strategy_id=sid,
            event_type=event_type,
            component="OrderLifecycle",
        )

    def log_denial(self, event: object, event_type: str, reason: str) -> None:
        """WARNING log for a denial-class order event."""
        sid = self._olm_strategy_id or str(getattr(event, "strategy_id", ""))
        log_event(
            log,
            "warning",
            "order_lifecycle_denial",
            client_order_id=str(getattr(event, "client_order_id", "")),
            instrument_id=str(getattr(event, "instrument_id", "")),
            strategy_id=sid,
            event_type=event_type,
            component="OrderLifecycle",
            error_code=event_type,
            reason=reason,
            severity="WARNING",
        )
