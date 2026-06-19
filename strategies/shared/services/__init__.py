"""Composed services for the Phase B LD-11 mixin-retirement migration.

Each service is a faithful 1:1 extraction of a shared mixin's behavior, held by
composition (``self._order_log = OrderLogService(...)``) instead of inherited via
the 4-mixin MRO. A migrated strategy keeps thin delegating shims for any method
that the fleet-wide shared modules (``fill_handlers.py`` / ``entry_finalize.py``)
call on ``self`` — so behavior stays byte-identical and the migration stays
strategy-local. The deprecated mixin classes remain in ``strategies/shared/`` as
re-export shims until all 10 strategies migrate (canonical plan 04_PHASE_B.md:256).

First consumer: S6 / AdaptiveTrendV11 (B-006, the M5 first deletion).
"""
from strategies.shared.services.daily_pnl_kill_service import DailyPnLKillService
from strategies.shared.services.forwarders import (
    OrderEventLogForwarder,
    PositionMetadataForwarder,
    RiskGateForwarder,
)
from strategies.shared.services.order_log_service import OrderLogService
from strategies.shared.services.position_metadata_service import (
    PositionMetadataService,
)
from strategies.shared.services.sl_gate_service import SLGateService

__all__ = [
    "OrderLogService",
    "PositionMetadataService",
    "SLGateService",
    "DailyPnLKillService",
    # BP-003 service-binding forwarder mixins (net-deletion of per-strategy shims)
    "PositionMetadataForwarder",
    "OrderEventLogForwarder",
    "RiskGateForwarder",
]
