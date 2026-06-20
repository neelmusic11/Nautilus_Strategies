"""Service-binding forwarder mixins (Phase B+ BP-003 / CR-001).

These mixins remove the copy-pasted *delegating shim* blocks that every
composed-service strategy (B-006 / B-007) was carrying verbatim. They are the
net-deletion payload of BP-003: each migrated strategy held an identical ~46-line
position-metadata forwarder block plus an identical 12-handler order-event log
block, re-typed into all six wrappers. Those bodies now live here once and the
strategies inherit them.

## What these are — and are NOT

A forwarder mixin is a *binding*, not a behaviour mixin. It holds ZERO logic: each
method forwards to a composed service the strategy constructs (``self._pos_meta``,
``self._order_log``, ``self._sl_gate``, ``self._daily_kill``). The logic lives in
``strategies/shared/services/*_service.py`` (the B-006/B-007 extractions). These
mixins exist only because fleet-wide shared code (``fill_handlers.py`` /
``entry_finalize.py``) and NT's order dispatch call methods on the strategy
``self`` — so the strategy must expose those names. Pre-BP-003 every strategy
re-declared them inline; now they are inherited.

This is deliberately the OPPOSITE of the v1 mixins that the composed-service
migration deleted (``sl_gate_mixin`` / ``position_metadata_mixin`` /
``daily_pnl_kill_mixin`` / ``order_lifecycle_mixin``): those CARRIED the behaviour
in the MRO; these only forward to a service that owns it. BP-004 deprecates the v1
mixins; these forwarders are their replacement, not a return to them.

## MRO contract (parity-critical)

A strategy declares e.g.::

    class FooStrategy(PositionMetadataForwarder, OrderEventLogForwarder,
                      RiskGateForwarder, Strategy):

The forwarders sit BEFORE the NT ``Strategy`` base — exactly the position the v1
mixins occupied (``class S5(PositionMetadataMixin, ..., Strategy)``), a shape NT
has always supported. ``OrderEventLogForwarder``'s handlers chain
``super().on_order_*`` so the NT base handler still runs; cooperative ``super()``
resolves to ``Strategy`` via the final class's MRO.

The strategy still CONSTRUCTS the services itself — ``PositionMetadataService``
takes the per-strategy ``EntryMetadata`` class, which differs per strategy, so
construction stays strategy-local. The forwarders never build a service.

## Order-event coverage — why only 11 handlers (and why NOT ``on_order_denied``)

``OrderEventLogForwarder`` provides ONLY the 11 events that EVERY composed-service
strategy logs as a uniform ``log + super()`` shim: the 9 informational events
(initialized/emulated/released/submitted/accepted/triggered/updated/
pending_cancel/pending_update) and the 2 reject-class events
(cancel_rejected/modify_rejected).

It deliberately does NOT provide:

- ``filled`` / ``rejected`` / ``canceled`` / ``expired`` — strategies hand-handle
  these with fill/failure logic (e.g. S5/S6), or keep their own thin shim (e.g.
  S11). If the forwarder also defined them, that override's ``super().on_order_*``
  would re-enter the forwarder and emit the log line a SECOND time.
- ``on_order_denied`` — this is the ONE event strategies customize across the
  fleet: it is a thin ``log_denial + super`` in S3/S5/S8/S11, but S4 adds
  ``_dispatch_order_failure`` cleanup AFTER ``super()`` (which would double-log if
  the forwarder owned denied), and S6 fully SHADOWS it (no log, no super). So
  ``on_order_denied`` is ALWAYS kept strategy-local — each strategy declares its
  own (thin or custom). This is a STRUCTURAL guarantee against double-logging,
  because the LD-22 parity harness compares trades, not log lines, and would not
  catch a double-log. ``cancel_rejected`` / ``modify_rejected`` stay in the
  forwarder because they ARE uniformly thin everywhere (no strategy customizes
  them) — pulling them out would re-introduce the duplication BP-003 deletes.

The rule for any strategy/event: if you hand-handle an event the forwarder also
provides, you get a double-log. The forwarder's set is exactly the events no
strategy hand-handles.

Logger names are unchanged (the services keep the v1 mixin logger names), so
emitted log lines stay byte-identical to v1.
"""
from __future__ import annotations

__all__ = [
    "PositionMetadataForwarder",
    "OrderEventLogForwarder",
    "RiskGateForwarder",
]


class PositionMetadataForwarder:
    """Forwards the ``PositionMetadataMixin`` surface to ``self._pos_meta``.

    Universal: every composed-service strategy holds a
    ``PositionMetadataService`` and exposes this surface, because the fleet-wide
    ``fill_handlers.py`` / ``entry_finalize.py`` call these names on ``self``
    (parity hazard H10). The strategy constructs ``self._pos_meta =
    PositionMetadataService(self, <EntryMetadata>)`` in ``__init__``; this mixin
    only forwards. Pure delegation — no ``super()`` chaining.
    """

    # ── Entry/exit context management ────────────────────────────────────
    def register_pending_entry(self, client_order_id_value: str, metadata) -> None:
        self._pos_meta.register_pending_entry(client_order_id_value, metadata)

    def register_pending_exit(self, client_order_id_value: str, symbol: str) -> None:
        self._pos_meta.register_pending_exit(client_order_id_value, symbol)

    def pop_pending_entry_context(self, client_order_id_value: str):
        return self._pos_meta.pop_pending_entry_context(client_order_id_value)

    def pop_pending_exit_context(self, client_order_id_value: str):
        return self._pos_meta.pop_pending_exit_context(client_order_id_value)

    def clear_pending_order(self, client_order_id_value: str) -> None:
        self._pos_meta.clear_pending_order(client_order_id_value)

    # ── Metadata CRUD ────────────────────────────────────────────────────
    def attach_metadata(self, position_id_value: str, metadata) -> None:
        self._pos_meta.attach_metadata(position_id_value, metadata)

    def detach_metadata(self, position_id_value: str):
        return self._pos_meta.detach_metadata(position_id_value)

    def get_metadata(self, position_id_value: str):
        # H2: returns the LIVE mutable reference (callers mutate in place).
        return self._pos_meta.get_metadata(position_id_value)

    def has_metadata(self, position_id_value: str) -> bool:
        return self._pos_meta.has_metadata(position_id_value)

    @property
    def open_metadata_count(self) -> int:
        return self._pos_meta.open_metadata_count

    def all_metadata(self) -> dict:
        return self._pos_meta.all_metadata()

    # ── Position queries (delegate to NT cache via the service) ──────────
    def open_position_count(self) -> int:
        return self._pos_meta.open_position_count()

    def is_flat_for(self, instrument_id) -> bool:
        return self._pos_meta.is_flat_for(instrument_id)

    def get_open_position_for(self, instrument_id):
        return self._pos_meta.get_open_position_for(instrument_id)

    def iter_open_positions(self):
        return self._pos_meta.iter_open_positions()

    def reconcile_metadata_with_cache(self) -> tuple[int, int]:
        return self._pos_meta.reconcile_metadata_with_cache()

    def _save_metadata_state(self) -> dict:
        # H3: same on_save key "position_metadata" as the mixin.
        return self._pos_meta.save_state()

    def _load_metadata_state(self, state: dict) -> int:
        return self._pos_meta.load_state(state)

    # ── Read-through views of the service's internal dicts under the exact
    # attribute names the mixin exposed. Shared fleet code introspects these
    # via getattr; exposing the LIVE dict objects keeps that byte-identical (H10).
    @property
    def _position_metadata(self) -> dict:
        return self._pos_meta._position_metadata

    @property
    def _pending_entry_ctx(self) -> dict:
        return self._pos_meta._pending_entry_ctx

    @property
    def _pending_exit_ctx(self) -> dict:
        return self._pos_meta._pending_exit_ctx


class OrderEventLogForwarder:
    """Forwards the 11 uniformly-thin order-event handlers to ``self._order_log``.

    Provides the 9 informational + 2 reject-class (cancel_rejected/modify_rejected)
    handlers that every composed-service strategy re-declared as ``log + super()``
    shims (parity hazard H1 — without them the per-event DEBUG/WARNING line
    vanishes once the v1 ``OrderLifecycleMixin`` leaves the MRO). Each chains
    ``super().on_order_*`` so the NT base handler still runs.

    Does NOT provide ``on_order_denied`` (strategies customize it — kept local) nor
    filled/rejected/canceled/expired (hand-handled) — see module docstring. The
    strategy constructs ``self._order_log = OrderLogService(...)`` (seeded in
    ``__init__``, re-init with ``str(self.id)`` in ``on_start``).
    """

    # ── 9 informational events (DEBUG line) ───────────────────────────────
    def on_order_initialized(self, event) -> None:
        self._order_log.log_event(event, "INITIALIZED")
        super().on_order_initialized(event)

    def on_order_emulated(self, event) -> None:
        self._order_log.log_event(event, "EMULATED")
        super().on_order_emulated(event)

    def on_order_released(self, event) -> None:
        self._order_log.log_event(event, "RELEASED")
        super().on_order_released(event)

    def on_order_submitted(self, event) -> None:
        self._order_log.log_event(event, "SUBMITTED")
        super().on_order_submitted(event)

    def on_order_accepted(self, event) -> None:
        self._order_log.log_event(event, "ACCEPTED")
        super().on_order_accepted(event)

    def on_order_triggered(self, event) -> None:
        self._order_log.log_event(event, "TRIGGERED")
        super().on_order_triggered(event)

    def on_order_updated(self, event) -> None:
        self._order_log.log_event(event, "UPDATED")
        super().on_order_updated(event)

    def on_order_pending_cancel(self, event) -> None:
        self._order_log.log_event(event, "PENDING_CANCEL")
        super().on_order_pending_cancel(event)

    def on_order_pending_update(self, event) -> None:
        self._order_log.log_event(event, "PENDING_UPDATE")
        super().on_order_pending_update(event)

    # ── 2 reject-class events (WARNING line) ──────────────────────────────
    # NB: on_order_denied is NOT here — strategies customize it (see docstring).
    def on_order_cancel_rejected(self, event) -> None:
        self._order_log.log_denial(event, "CANCEL_REJECTED", str(event.reason))
        super().on_order_cancel_rejected(event)

    def on_order_modify_rejected(self, event) -> None:
        self._order_log.log_denial(event, "MODIFY_REJECTED", str(event.reason))
        super().on_order_modify_rejected(event)


class RiskGateForwarder:
    """Forwards the SL-gate + daily-PnL-kill surface (optional, SL-gate subset).

    Applies ONLY to strategies that construct ``self._sl_gate`` (SLGateService)
    and ``self._daily_kill`` (DailyPnLKillService) — S3/S4/S5/S8. S6/S11 do not
    use these services and must NOT inherit this mixin (it would reference
    attributes they never set). Pure delegation — no ``super()`` chaining.

    The ``daily_kill_threshold`` property mirrors the mixin's read/write
    attribute so a strategy ``__init__`` assignment (``self.daily_kill_threshold
    = config.daily_kill_threshold``) routes into the service — the service MUST
    already be constructed (it is, in ``__init__`` before the assignment).
    """

    # ── SLGateMixin surface → self._sl_gate ───────────────────────────────
    def _sl_gates_init(self) -> None:
        self._sl_gate.init_gates()

    def _sl_on_btc_bar(self, high: float, low: float) -> None:
        self._sl_gate.on_btc_bar(high, low)

    def _sl_entry_blocked(self, canon: str) -> tuple[bool, str]:
        return self._sl_gate.entry_blocked(canon)

    def _sl_size_mult(self, canon: str) -> float:
        return self._sl_gate.size_mult(canon)

    # ── DailyPnLKillMixin surface → self._daily_kill ──────────────────────
    @property
    def daily_kill_threshold(self) -> float:
        return self._daily_kill.daily_kill_threshold

    @daily_kill_threshold.setter
    def daily_kill_threshold(self, value: float) -> None:
        self._daily_kill.daily_kill_threshold = float(value)

    def _daily_pnl_kill_reset_baseline(self, starting_equity: float, now_utc=None) -> None:
        self._daily_kill.reset_baseline(starting_equity, now_utc)

    def _daily_pnl_kill_check_reset(self, now_utc=None, current_equity=None) -> bool:
        return self._daily_kill.check_reset(now_utc=now_utc, current_equity=current_equity)

    def _daily_pnl_kill_blocks_entry(self, current_equity: float) -> bool:
        return self._daily_kill.blocks_entry(current_equity)
