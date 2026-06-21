"""Unit guards for the BP-003 service-binding forwarder mixins.

Pure-Python (no nautilus_trader) — exercises the forwarder mixins in isolation
against recording stand-ins for the composed services and the NT ``Strategy``
tail. Complements the per-strategy LD-22 parity gates (which prove the converted
S5/S11 are byte-identical to their v1-frozen 4-mixin selves) by pinning the three
structural invariants the parity harness cannot isolate:

  1. every forwarder method delegates to the right service;
  2. each of the 12 order-event handlers chains ``super().on_order_*`` exactly
     once (cooperative MRO);
  3. ``OrderEventLogForwarder`` does NOT define filled/rejected/canceled/expired
     — the structural reason a strategy's hand-written terminal handler logs once,
     never twice (no double-log).
"""
from __future__ import annotations

import pytest

from strategies.shared.services.forwarders import (
    OrderEventLogForwarder,
    PositionMetadataForwarder,
    RiskGateForwarder,
)


_ALL_ORDER_EVENTS = [
    "on_order_initialized", "on_order_emulated", "on_order_released",
    "on_order_submitted", "on_order_accepted", "on_order_triggered",
    "on_order_updated", "on_order_pending_cancel", "on_order_pending_update",
    "on_order_denied", "on_order_cancel_rejected", "on_order_modify_rejected",
    "on_order_filled", "on_order_rejected", "on_order_canceled", "on_order_expired",
]


class _RecordingStrategyTail:
    """Stand-in for the NT ``Strategy`` base — records on_order_* dispatch.

    Like the real (Cython) ``Strategy``, every ``on_order_*`` is a REAL method on
    this class, so ``super().on_order_*`` in the forwarder resolves to it (a
    ``super()`` lookup searches class ``__dict__``s, not instance ``__getattr__``).
    """

    def __init__(self) -> None:
        self._super_calls: list[str] = []


def _make_recorder(name: str):
    def _rec(self, event) -> None:
        self._super_calls.append(name)
    _rec.__name__ = name
    return _rec


for _ev in _ALL_ORDER_EVENTS:
    setattr(_RecordingStrategyTail, _ev, _make_recorder(_ev))


class _RecordingService:
    """Records (method, args) and returns a sentinel so delegation is observable.

    Carries the real attributes the read-through forwarder properties expect
    (``open_metadata_count`` + the three live context dicts) so identity can be
    asserted; any other attribute access yields a recording callable (a method).
    """

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        # state for the daily_kill_threshold property round-trip
        self.daily_kill_threshold = 0.08
        # read-through targets (LIVE objects the forwarder must hand back as-is)
        self.open_metadata_count = 3
        self._position_metadata: dict = {}
        self._pending_entry_ctx: dict = {}
        self._pending_exit_ctx: dict = {}

    def __getattr__(self, name: str):
        def _rec(*args, **kwargs):
            object.__getattribute__(self, "calls").append((name, args, kwargs))
            return ("RET", name)
        return _rec


class _Event:
    def __init__(self, reason: str = "boom") -> None:
        self.reason = reason
        self.client_order_id = "COID"
        self.instrument_id = "BTCUSDT-PERP"
        self.strategy_id = "SID"


class _DummyStrat(
    PositionMetadataForwarder,
    OrderEventLogForwarder,
    RiskGateForwarder,
    _RecordingStrategyTail,
):
    def __init__(self) -> None:
        _RecordingStrategyTail.__init__(self)
        self._pos_meta = _RecordingService()
        self._order_log = _RecordingService()
        self._sl_gate = _RecordingService()
        self._daily_kill = _RecordingService()


# ── 1. position-metadata delegation ──────────────────────────────────────────
_POS_FORWARDS = [
    ("register_pending_entry", ("c", "m")),
    ("register_pending_exit", ("c", "BTC")),
    ("pop_pending_entry_context", ("c",)),
    ("pop_pending_exit_context", ("c",)),
    ("clear_pending_order", ("c",)),
    ("attach_metadata", ("p", "m")),
    ("detach_metadata", ("p",)),
    ("get_metadata", ("p",)),
    ("has_metadata", ("p",)),
    ("all_metadata", ()),
    ("open_position_count", ()),
    ("is_flat_for", ("iid",)),
    ("get_open_position_for", ("iid",)),
    ("iter_open_positions", ()),
    ("reconcile_metadata_with_cache", ()),
    ("_save_metadata_state", ()),
    ("_load_metadata_state", ({},)),
]


@pytest.mark.parametrize("method,args", _POS_FORWARDS)
def test_position_metadata_forwards_to_service(method: str, args: tuple) -> None:
    s = _DummyStrat()
    getattr(s, method)(*args)
    # the service method (mirror name; _save/_load map to save_state/load_state)
    expected = {
        "_save_metadata_state": "save_state",
        "_load_metadata_state": "load_state",
    }.get(method, method)
    assert s._pos_meta.calls, f"{method} did not delegate"
    assert s._pos_meta.calls[0][0] == expected


def test_position_metadata_property_reads_through() -> None:
    s = _DummyStrat()
    # open_metadata_count passes the scalar through; the three dict views must
    # hand back the SAME live service objects (H10 — shared fleet code mutates
    # them in place), not copies.
    assert s.open_metadata_count == 3
    assert s._position_metadata is s._pos_meta._position_metadata
    assert s._pending_entry_ctx is s._pos_meta._pending_entry_ctx
    assert s._pending_exit_ctx is s._pos_meta._pending_exit_ctx


# ── 2. the 12 order-event handlers: log + super() exactly once ────────────────
_INFO_EVENTS = [
    ("on_order_initialized", "INITIALIZED"),
    ("on_order_emulated", "EMULATED"),
    ("on_order_released", "RELEASED"),
    ("on_order_submitted", "SUBMITTED"),
    ("on_order_accepted", "ACCEPTED"),
    ("on_order_triggered", "TRIGGERED"),
    ("on_order_updated", "UPDATED"),
    ("on_order_pending_cancel", "PENDING_CANCEL"),
    ("on_order_pending_update", "PENDING_UPDATE"),
]
# on_order_denied is NOT here — strategies customize it, so it stays strategy-local
# (see test_denied_absent_from_order_forwarder).
_DENIAL_EVENTS = [
    ("on_order_cancel_rejected", "CANCEL_REJECTED"),
    ("on_order_modify_rejected", "MODIFY_REJECTED"),
]


@pytest.mark.parametrize("handler,tag", _INFO_EVENTS)
def test_info_handler_logs_event_and_chains_super_once(handler: str, tag: str) -> None:
    s = _DummyStrat()
    getattr(s, handler)(_Event())
    log_calls = [c for c in s._order_log.calls if c[0] == "log_event"]
    assert len(log_calls) == 1 and log_calls[0][1][1] == tag
    assert s._super_calls == [handler]  # chained super exactly once


@pytest.mark.parametrize("handler,tag", _DENIAL_EVENTS)
def test_denial_handler_logs_denial_and_chains_super_once(handler: str, tag: str) -> None:
    s = _DummyStrat()
    getattr(s, handler)(_Event(reason="why"))
    denial_calls = [c for c in s._order_log.calls if c[0] == "log_denial"]
    assert len(denial_calls) == 1
    assert denial_calls[0][1][1] == tag and denial_calls[0][1][2] == "why"
    assert s._super_calls == [handler]


# ── 3. structural no-double-log: terminal events NOT on the forwarder ─────────
@pytest.mark.parametrize("absent", [
    # 4 terminal events (hand-handled with fill/failure logic) ...
    "on_order_filled", "on_order_rejected", "on_order_canceled", "on_order_expired",
    # ... + on_order_denied (customized across the fleet: S4 adds cleanup after
    # super(), S6 fully shadows). Keeping it out of the forwarder is the
    # STRUCTURAL no-double-log guarantee the parity harness can't enforce.
    "on_order_denied",
])
def test_event_absent_from_order_forwarder(absent: str) -> None:
    # The forwarder must NOT define these — a strategy's own handler chains
    # super() through to the NT base directly, so its embedded log fires exactly
    # once. If the forwarder defined them, super() would re-enter and double-log.
    assert absent not in vars(OrderEventLogForwarder)


# ── 4. risk-gate delegation + threshold property round-trip ───────────────────
def test_risk_gate_forwards_to_services() -> None:
    s = _DummyStrat()
    s._sl_gates_init()
    s._sl_on_btc_bar(1.0, 2.0)
    s._sl_entry_blocked("BTCUSDT")
    s._sl_size_mult("BTCUSDT")
    sl_methods = [c[0] for c in s._sl_gate.calls]
    assert sl_methods == ["init_gates", "on_btc_bar", "entry_blocked", "size_mult"]

    s._daily_pnl_kill_reset_baseline(1000.0)
    s._daily_pnl_kill_check_reset()
    s._daily_pnl_kill_blocks_entry(900.0)
    dk_methods = [c[0] for c in s._daily_kill.calls]
    assert dk_methods == ["reset_baseline", "check_reset", "blocks_entry"]


def test_daily_kill_threshold_property_round_trips_to_service() -> None:
    s = _DummyStrat()
    assert s.daily_kill_threshold == 0.08          # read-through
    s.daily_kill_threshold = 0.12                  # setter routes into service
    assert s._daily_kill.daily_kill_threshold == 0.12
    assert s.daily_kill_threshold == 0.12


def test_s11_shape_has_no_risk_gate_forwarder() -> None:
    # Guard the documented divergence: a 2-service strategy (S11 shape) must not
    # inherit RiskGateForwarder, else it references services it never builds.
    class _TwoService(PositionMetadataForwarder, OrderEventLogForwarder,
                      _RecordingStrategyTail):
        pass

    assert not issubclass(_TwoService, RiskGateForwarder)
    # and it still exposes the universal surfaces
    assert hasattr(_TwoService, "register_pending_entry")
    assert hasattr(_TwoService, "on_order_submitted")
