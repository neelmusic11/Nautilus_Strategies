"""OrderLogService — composed-service extraction of OrderLifecycleMixin.

Faithful 1:1 extraction of the structured order-event logging in
``strategies/shared/order_lifecycle_mixin.py`` (RR-W1-002 / AL-P1-OEVT-001).
The mixin's only behavior is: (a) emit a structured DEBUG line for each of the 12
non-failure order events and a structured WARNING line for the 4 denial-class
events, and (b) chain ``super().on_order_*`` so the NT base handler always runs.

In the composed-service form the strategy holds ``self._order_log =
OrderLogService(strategy_id=str(self.id))`` and its order-event handlers call
``self._order_log.log_event(event, "FILLED")`` (or ``log_denial(...)``) and then
``super().on_order_*(event)`` directly — ``super()`` now reaches the NT
``Strategy`` base, since the mixin is no longer in the MRO. Migrated strategies
re-add thin overrides for the events they don't otherwise handle, so the DEBUG
log for those events is preserved (parity hazard H1).

The log lines are byte-identical to the mixin's so log-based observability and any
log-scraping stay unchanged.
"""
from __future__ import annotations

import logging

log = logging.getLogger("strategies.shared.order_lifecycle_mixin")
# NB: keep the mixin's logger name so emitted lines are byte-identical to v1.


class OrderLogService:
    """Structured per-strategy order-event logging, by composition.

    Mirrors ``OrderLifecycleMixin._olm_log`` / ``_olm_log_denial`` exactly.
    """

    def __init__(self, strategy_id: str = "") -> None:
        self._olm_strategy_id: str = str(strategy_id)

    def log_event(self, event: object, event_type: str) -> None:
        """DEBUG log for a non-failure order event (mirrors ``_olm_log``)."""
        sid = self._olm_strategy_id or str(getattr(event, "strategy_id", ""))
        log.debug(
            "[OrderLifecycle] %s | client_order_id=%s instrument_id=%s strategy_id=%s",
            event_type,
            str(getattr(event, "client_order_id", "")),
            str(getattr(event, "instrument_id", "")),
            sid,
        )

    def log_denial(self, event: object, event_type: str, reason: str) -> None:
        """WARNING log for a denial-class order event (mirrors ``_olm_log_denial``)."""
        sid = self._olm_strategy_id or str(getattr(event, "strategy_id", ""))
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
