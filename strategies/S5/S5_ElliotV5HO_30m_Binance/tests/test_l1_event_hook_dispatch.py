"""Phase 3a PG-5 + PG-7 — SL-11 L1 event hook dispatch.

Per SLBT plan §5.1 PG-5 (SL-11 inherits via §5.2): override
on_order_filled / on_order_rejected / on_order_canceled / on_order_expired
to delegate to the L2 fill_handlers helpers, with super() chained for
OrderLifecycleMixin structured logging.

Pending-state registration at submit sites is a separate concern (left
to a follow-up commit); these tests pin the dispatch wiring only.

Test pattern: use the `_fixtures.py:make_order_*` factories from Phase
1.1 to build real NT OrderEvent instances (not Mocks); construct a
minimal SL-11 strategy stub via __new__ bypass (same pattern as
test_smoke_pipeline.py); monkeypatch the 4 L2 handlers to record calls.
"""
from __future__ import annotations

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)
from strategies.shared.tests._fixtures import (
    make_order_canceled,
    make_order_expired,
    make_order_filled,
    make_order_rejected,
)


def _build_strategy_stub():
    """Minimal SL-11 stub for L1 hook tests. Bypasses NT engine init via
    __new__; sets the dicts the PositionMetadataMixin would create."""
    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-l1-test", universe=("BTC",))
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    # PositionMetadataMixin state — set manually since _init_metadata_mixin
    # would otherwise need to run inside on_start.
    s._pending_entry_ctx = {}
    s._pending_exit_ctx = {}
    s._position_metadata = {}
    # OrderLifecycleMixin stub: _olm_log(event, label) is called by every
    # OLM hook in super() chain. Record calls so tests can also assert
    # OLM-logging fires alongside the L2 dispatch.
    s._olm_log_calls = []
    s._olm_log = lambda event, label: s._olm_log_calls.append(label)
    return s


# ---------------------------------------------------------------------------
# on_order_filled dispatch
# ---------------------------------------------------------------------------

def test_on_order_filled_delegates_to_handle_entry_fill_when_pending_entry(
    monkeypatch,
):
    """coid present in `_pending_entry_ctx` -> L2 `handle_entry_fill`."""
    from strategies.shared import fill_handlers

    entry_calls: list = []
    exit_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_entry_fill",
        lambda strategy, event: entry_calls.append(event),
    )
    monkeypatch.setattr(
        fill_handlers, "handle_exit_fill",
        lambda strategy, event: exit_calls.append(event),
    )

    s = _build_strategy_stub()
    fill = make_order_filled()
    s._pending_entry_ctx[fill.client_order_id.value] = "fake-metadata"

    s.on_order_filled(fill)

    assert len(entry_calls) == 1, (
        "L1 hook must dispatch to handle_entry_fill when coid is in "
        f"_pending_entry_ctx. Got entry={len(entry_calls)}, exit={len(exit_calls)}"
    )
    assert entry_calls[0] is fill
    assert exit_calls == []


def test_on_order_filled_delegates_to_handle_exit_fill_when_pending_exit(
    monkeypatch,
):
    """coid present in `_pending_exit_ctx` -> L2 `handle_exit_fill`."""
    from strategies.shared import fill_handlers

    entry_calls: list = []
    exit_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_entry_fill",
        lambda strategy, event: entry_calls.append(event),
    )
    monkeypatch.setattr(
        fill_handlers, "handle_exit_fill",
        lambda strategy, event: exit_calls.append(event),
    )

    s = _build_strategy_stub()
    fill = make_order_filled()
    s._pending_exit_ctx[fill.client_order_id.value] = "BTCUSDT"

    s.on_order_filled(fill)

    assert len(exit_calls) == 1
    assert exit_calls[0] is fill
    assert entry_calls == []


def test_on_order_filled_no_op_when_no_pending_state(monkeypatch):
    """coid absent from both pending dicts -> NEITHER L2 helper fires.
    Could be a fill for an order not tracked by this strategy
    (cross-strategy reconciliation pickup, manual venue order). super()
    chain still runs for OLM logging."""
    from strategies.shared import fill_handlers

    entry_calls: list = []
    exit_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_entry_fill",
        lambda strategy, event: entry_calls.append(event),
    )
    monkeypatch.setattr(
        fill_handlers, "handle_exit_fill",
        lambda strategy, event: exit_calls.append(event),
    )

    s = _build_strategy_stub()
    fill = make_order_filled()
    # NEITHER pending dict has this coid.

    s.on_order_filled(fill)

    assert entry_calls == []
    assert exit_calls == []


# ---------------------------------------------------------------------------
# on_order_rejected / canceled / expired dispatch
# ---------------------------------------------------------------------------

def test_on_order_rejected_delegates_to_handle_rejection(monkeypatch):
    from strategies.shared import fill_handlers

    rejected_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_rejection",
        lambda strategy, event: rejected_calls.append(event),
    )

    s = _build_strategy_stub()
    rej = make_order_rejected()

    s.on_order_rejected(rej)

    assert len(rejected_calls) == 1
    assert rejected_calls[0] is rej


def test_on_order_canceled_delegates_to_handle_cancel_or_expire(monkeypatch):
    from strategies.shared import fill_handlers

    co_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_cancel_or_expire",
        lambda strategy, event: co_calls.append(event),
    )

    s = _build_strategy_stub()
    cancel = make_order_canceled()

    s.on_order_canceled(cancel)

    assert len(co_calls) == 1
    assert co_calls[0] is cancel


def test_on_order_expired_delegates_to_handle_cancel_or_expire(monkeypatch):
    from strategies.shared import fill_handlers

    co_calls: list = []
    monkeypatch.setattr(
        fill_handlers, "handle_cancel_or_expire",
        lambda strategy, event: co_calls.append(event),
    )

    s = _build_strategy_stub()
    expired = make_order_expired()

    s.on_order_expired(expired)

    assert len(co_calls) == 1
    assert co_calls[0] is expired
