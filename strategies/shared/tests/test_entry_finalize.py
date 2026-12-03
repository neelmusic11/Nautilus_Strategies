"""Tests for strategies.shared.entry_finalize (P7-K final-slice
entry-finalization helpers — see docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md
§3, §4, §5, §7).

Covers the two helpers:

  - ``finalize_entry``                 — happy path on FILLED order
  - ``finalize_partial_on_terminal``   — partial fill terminated by
                                         cancel / expire / reject

Test scope is the helper contract in isolation. The dispatcher wiring
(``fill_handlers.handle_entry_fill`` + the discriminator in
``handle_cancel_or_expire`` / ``handle_rejection``) lives in
tests/test_fill_handlers.py.

Patterns reused from test_fill_handlers:
  - ``submit_hard_floor_stop`` and ``record_open`` are monkey-patched at
    the entry_finalize import site so the helper logic is exercised
    without touching the real venue / PG.
  - StubOrder + StubPosition + StubCache + StrategyStub from
    tests/_fixtures.py.
"""
from __future__ import annotations

from typing import Optional

import pytest

from nautilus_trader.model.enums import OrderSide, OrderStatus, PositionSide

from strategies.shared import entry_finalize
from strategies.shared.tests._fixtures import (
    StubEntryMetadata,
    StubOrder,
    _StrategyStubCfg,
    make_cache_stub,
    make_order_canceled,
    make_order_filled,
    make_position_stub,
    make_single_fill_with_filled_order,
    make_slice_sequence,
    make_strategy_stub,
)


# -----------------------------------------------------------------------------
# Test doubles for entry_finalize module-level dependencies
# -----------------------------------------------------------------------------

class _HardFloorRecorder:
    def __init__(self):
        self.submit_calls: list[dict] = []

    def submit(self, **kwargs):
        self.submit_calls.append(kwargs)


class _RecordOpenRecorder:
    def __init__(self, return_value: Optional[int] = 1):
        self.calls: list[dict] = []
        self._return_value = return_value

    def __call__(self, pg, **kwargs):
        self.calls.append({"pg": pg, **kwargs})
        return self._return_value


@pytest.fixture
def hard_floor_recorder(monkeypatch):
    rec = _HardFloorRecorder()
    monkeypatch.setattr(entry_finalize, "submit_hard_floor_stop", rec.submit)
    return rec


@pytest.fixture
def record_open_recorder(monkeypatch):
    rec = _RecordOpenRecorder(return_value=42)
    monkeypatch.setattr(entry_finalize, "record_open", rec)
    return rec


# -----------------------------------------------------------------------------
# finalize_entry — happy path + metadata + record_open contract
# -----------------------------------------------------------------------------

def _wire_finalize_setup(
    *,
    hard_floor_pct: float = 0.15,
    dry_run: bool = False,
    last_qty: float = 0.001,
    last_px: float = 50_000.00,
    order_side: OrderSide = OrderSide.BUY,
    post_fill_qty: Optional[float] = None,
    meta: Optional[StubEntryMetadata] = None,
):
    """Return (strategy, fill, order, meta) for a FILLED single-slice
    entry. The cache contains the FILLED StubOrder + an open position
    matching the cumulative qty. The strategy's pending entry context
    is pre-registered with ``meta`` (default StubEntryMetadata)."""
    fill, order = make_single_fill_with_filled_order(
        last_qty=last_qty, last_px=last_px, order_side=order_side,
    )
    pos_side = PositionSide.LONG if order_side == OrderSide.BUY else PositionSide.SHORT
    pos_qty = post_fill_qty if post_fill_qty is not None else last_qty
    position = make_position_stub(
        side=pos_side,
        post_fill_qty=pos_qty,
        qty_precision=3,
        avg_px_open=last_px,
        position_id=fill.position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=hard_floor_pct, dry_run=dry_run),
    )
    direction = "long" if order_side == OrderSide.BUY else "short"
    if meta is None:
        meta = StubEntryMetadata(
            direction=direction,
            entry_price=last_px,
            entry_time_ns=1_700_000_000_000_000_000,
            month_key="2026-06",
            theta=0.5,
            alpha=0.1,
            L=2.0,
            is_sharpe=0.7,
            weight=0.05,
        )
    strategy.register_pending_entry(fill.client_order_id.value, meta)
    return strategy, fill, order, meta


def test_finalize_entry_happy_path_attaches_metadata_and_records_open(
    hard_floor_recorder, record_open_recorder
):
    """Happy path: pending context popped, metadata attached, record_open
    called once with cumulative qty + avg_px + meta-sourced analytics
    fields."""
    strategy, fill, order, meta = _wire_finalize_setup()

    pg_id = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert pg_id == 42
    assert strategy.get_metadata(fill.position_id.value) is meta
    # Pending context popped exactly once.
    assert fill.client_order_id.value not in strategy._pending_entry_ctx
    assert len(record_open_recorder.calls) == 1
    call = record_open_recorder.calls[0]
    assert call["symbol"] == "BTCUSDT"
    assert call["direction"] == "long"
    assert call["qty"] == pytest.approx(0.001)
    assert call["entry_price"] == pytest.approx(50_000.00)
    assert call["nt_position_id"] == fill.position_id.value
    assert call["month_key"] == "2026-06"
    assert call["theta"] == pytest.approx(0.5)
    assert call["weight"] == pytest.approx(0.05)


def test_finalize_entry_returns_record_open_pg_id_propagation(
    hard_floor_recorder, monkeypatch
):
    """The PG row id from record_open is the helper's return value. If
    record_open returns None (PG insert failed), finalize_entry returns
    None — does NOT synthesize a fake id."""
    rec = _RecordOpenRecorder(return_value=None)
    monkeypatch.setattr(entry_finalize, "record_open", rec)
    strategy, fill, order, _ = _wire_finalize_setup()

    result = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert result is None
    assert len(rec.calls) == 1


def test_finalize_entry_missing_pending_context_logs_error_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Pre-condition violation: ``pop_pending_entry_context`` returns
    None. Helper loud-fails ERROR and skips all side-effects — guards
    against double-invocation and restart-mid-cascade context loss."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup()
    # Pop the pending context BEFORE invoking so the helper sees None.
    strategy._pending_entry_ctx.clear()

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert strategy.get_metadata(fill.position_id.value) is None
    assert any(
        "finalize_entry: pending entry context missing" in r.message
        for r in caplog.records
    )


def test_finalize_entry_position_none_logs_warning_returns_none_no_attach(
    hard_floor_recorder, record_open_recorder, caplog
):
    """H9 FLAT-guard: ``cache.position(pid)`` returns None. Skip all
    side-effects (no attach, no hard-floor, no record_open) and WARN.
    Position absent at finalize time indicates NT-core never opened it
    for this pid — submitting a stop here would orphan on the venue."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup()
    # Clear cache positions so position(pid) returns None.
    strategy.cache._positions.clear()

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    # No metadata attached on the FLAT-guard path (per docstring guarantee).
    assert strategy.get_metadata(fill.position_id.value) is None
    assert any(
        "finalize_entry: cache.position(" in r.message
        and "returned None" in r.message
        for r in caplog.records
    )


def test_finalize_entry_position_flat_logs_warning_returns_none_no_attach(
    hard_floor_recorder, record_open_recorder, caplog
):
    """H9 FLAT-guard: ``position.quantity == 0`` (an exit interleaved
    between entry slices and consumed the position). Skip all
    side-effects to avoid orphaning a stop on a zero-qty position."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup(post_fill_qty=0.001)
    # Mutate the cached position to FLAT.
    flat_position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.0, qty_precision=3,
        avg_px_open=50_000.00, position_id=fill.position_id,
    )
    strategy.cache._positions[fill.position_id] = flat_position

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert strategy.get_metadata(fill.position_id.value) is None
    assert any(
        "is FLAT at finalize time" in r.message for r in caplog.records
    )


def test_finalize_entry_flat_guard_pops_pending_context_before_returning(
    hard_floor_recorder, record_open_recorder
):
    """Subtle: even on the FLAT-guard path, the pending entry context
    has already been popped (the pop happens BEFORE the FLAT check).
    Documented in finalize_entry.__doc__ Steps 1 + 2 ordering. Tests
    against a future regression where someone reorders steps and the
    pending context is left dangling after a FLAT-guard trip."""
    strategy, fill, order, _ = _wire_finalize_setup()
    strategy.cache._positions.clear()  # trigger FLAT-guard

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    # pending_entry_ctx is empty even though FLAT-guard tripped.
    assert fill.client_order_id.value not in strategy._pending_entry_ctx


def test_finalize_entry_submits_hard_floor_at_cumulative_qty_and_avg_px(
    hard_floor_recorder, record_open_recorder
):
    """hard_floor_pct > 0: submit_hard_floor_stop called with cumulative
    qty (order.filled_qty) and volume-weighted avg_px (order.avg_px),
    NOT per-slice last_qty / last_px from the event."""
    order, events = make_slice_sequence(
        slice_qtys=[67.0, 67.0, 263.0],
        slice_prices=[0.420, 0.431, 0.436],
        qty_precision=0, px_precision=3,
    )
    for evt, fq, fp in zip(events, [67.0, 67.0, 263.0], [0.420, 0.431, 0.436]):
        order.apply_slice(fq, fp, qty_precision=0, position_id=evt.position_id)
    position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=397.0, qty_precision=0,
        avg_px_open=0.4325, position_id=events[0].position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.4325)
    strategy.register_pending_entry(events[-1].client_order_id.value, meta)

    entry_finalize.finalize_entry(strategy, event=events[-1], order=order)

    assert len(hard_floor_recorder.submit_calls) == 1
    sub = hard_floor_recorder.submit_calls[0]
    assert sub["quantity"] == pytest.approx(397.0)
    # Volume-weighted: (67*0.420 + 67*0.431 + 263*0.436) / 397 ≈ 0.4325.
    expected_avg = (67.0 * 0.420 + 67.0 * 0.431 + 263.0 * 0.436) / 397.0
    assert sub["entry_price"] == pytest.approx(expected_avg, abs=1e-6)
    assert sub["floor_pct"] == pytest.approx(0.15)
    assert sub["reduce_only"] is True


def test_finalize_entry_skips_hard_floor_when_pct_zero(
    hard_floor_recorder, record_open_recorder
):
    """hard_floor_pct == 0: no submit_hard_floor_stop call (record_open
    still runs)."""
    strategy, fill, order, _ = _wire_finalize_setup(hard_floor_pct=0.0)

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert hard_floor_recorder.submit_calls == []
    assert len(record_open_recorder.calls) == 1


def test_finalize_entry_uses_order_avg_px_not_event_last_px(
    hard_floor_recorder, record_open_recorder
):
    """Per memo §5: the anchor shifts from per-slice ``last_px`` (P7-C
    behaviour) to volume-weighted ``order.avg_px`` (P7-K). This is the
    operator-visible change. Test: final-slice event carries last_px=X
    but order.avg_px=Y where Y != X (other slices contributed). The
    helper must use Y, not X, for record_open + hard_floor."""
    order, events = make_slice_sequence(
        slice_qtys=[100.0, 100.0],
        slice_prices=[10.00, 20.00],  # vol-weighted avg = 15.00
        qty_precision=0, px_precision=2,
    )
    for evt, fq, fp in zip(events, [100.0, 100.0], [10.00, 20.00]):
        order.apply_slice(fq, fp, qty_precision=0, position_id=evt.position_id)
    position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=200.0, qty_precision=0,
        avg_px_open=15.00, position_id=events[0].position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    strategy.register_pending_entry(
        events[-1].client_order_id.value,
        StubEntryMetadata(direction="long", entry_price=15.00),
    )

    entry_finalize.finalize_entry(strategy, event=events[-1], order=order)

    # Event's last_px is 20.00 (the final slice), but order.avg_px is 15.00.
    assert events[-1].last_px.as_double() == pytest.approx(20.00)
    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(15.00)
    assert hard_floor_recorder.submit_calls[0]["entry_price"] == pytest.approx(15.00)


def test_finalize_entry_falls_back_to_event_last_px_when_order_avg_px_zero(
    hard_floor_recorder, record_open_recorder
):
    """Edge: ``order.avg_px == 0`` (e.g. some adapter race or NT-core
    corner-case where avg_px hasn't been computed). Helper falls back to
    ``event.last_px`` so the price line isn't zero in PG."""
    strategy, fill, order, _ = _wire_finalize_setup(last_qty=0.001, last_px=50_000.00)
    order.avg_px = 0.0  # force fallback

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    # Falls back to fill.last_px = 50_000.00.
    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(50_000.00)


def test_finalize_entry_short_direction_resolved_correctly(
    hard_floor_recorder, record_open_recorder
):
    """SELL order_side -> direction == 'short' through _resolve_direction."""
    strategy, fill, order, _ = _wire_finalize_setup(order_side=OrderSide.SELL)

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["direction"] == "short"
    assert hard_floor_recorder.submit_calls[0]["direction"] == "short"


def test_finalize_entry_dry_run_propagates_to_record_open(
    hard_floor_recorder, record_open_recorder
):
    """dry_run=True flows through to record_open's dry_run kwarg so the
    PG writer can short-circuit. hard_floor still submits (the venue
    side isn't dry-run-gated here — strategy_config controls that)."""
    strategy, fill, order, _ = _wire_finalize_setup(dry_run=True)

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["dry_run"] is True


def test_finalize_entry_double_invocation_second_call_loud_fails_no_dup_side_effects(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Defence-in-depth: invoking the helper twice for the same event +
    order must trigger the missing-context loud-fail on the second call
    (the first call popped the context). Catches a regression where a
    refactor moves side-effects BEFORE the pop and double-invokes."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup()

    pg_1 = entry_finalize.finalize_entry(strategy, event=fill, order=order)
    assert pg_1 == 42

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        pg_2 = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert pg_2 is None
    # Side-effects fired EXACTLY once across both calls.
    assert len(record_open_recorder.calls) == 1
    assert len(hard_floor_recorder.submit_calls) == 1
    assert any(
        "pending entry context missing" in r.message
        for r in caplog.records
    )


def test_finalize_entry_uses_event_position_id_for_nt_position_id_field(
    hard_floor_recorder, record_open_recorder
):
    """nt_position_id in record_open is sourced from event.position_id
    (the canonical NT-core stamp), not from any meta or order shadow."""
    strategy, fill, order, _ = _wire_finalize_setup()

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["nt_position_id"] == fill.position_id.value


def test_finalize_entry_forwards_exact_core_identity_tuple(
    hard_floor_recorder, record_open_recorder
):
    strategy, fill, order, _ = _wire_finalize_setup()
    strategy.config.oms_type = "HEDGING"

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    call = record_open_recorder.calls[0]
    assert call["opening_order_id"] == fill.client_order_id.value
    assert call["account_id"] == str(fill.account_id)
    assert call["declared_position_mode"] == "HEDGING"
    assert call["position_mode_source"] == "runner_config"
    assert call["instrument_id"] == str(fill.instrument_id)
    assert call["nt_strategy_id"] == str(strategy.id)


def test_finalize_entry_uses_order_filled_qty_as_double_for_qty_field(
    hard_floor_recorder, record_open_recorder
):
    """qty in record_open is sourced from order.filled_qty.as_double()
    (cumulative across slices), not from event.last_qty (final slice only)."""
    order, events = make_slice_sequence(
        slice_qtys=[2.0, 3.0, 5.0],
        slice_prices=[100.0, 100.0, 100.0],
        qty_precision=0,
    )
    for evt, fq in zip(events, [2.0, 3.0, 5.0]):
        order.apply_slice(fq, 100.0, qty_precision=0, position_id=evt.position_id)
    position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=10.0, qty_precision=0,
        avg_px_open=100.0, position_id=events[0].position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.10),
    )
    strategy.register_pending_entry(
        events[-1].client_order_id.value,
        StubEntryMetadata(direction="long", entry_price=100.0),
    )

    entry_finalize.finalize_entry(strategy, event=events[-1], order=order)

    # Event last_qty was 5 (final slice). Order.filled_qty is 10 (cumulative).
    assert events[-1].last_qty.as_double() == pytest.approx(5.0)
    assert record_open_recorder.calls[0]["qty"] == pytest.approx(10.0)


# -----------------------------------------------------------------------------
# finalize_partial_on_terminal — partial entry fill terminated by cancel
# -----------------------------------------------------------------------------

def _wire_partial_finalize_setup(
    *,
    intended_qty: float = 0.003,
    filled_qty: float = 0.001,
    last_px: float = 50_000.00,
    qty_precision: int = 3,
    px_precision: int = 2,
    order_side: OrderSide = OrderSide.BUY,
    hard_floor_pct: float = 0.15,
):
    """Build (strategy, terminal_event, order, meta) for a partial fill
    terminated by an OrderCanceled. The order is paired into the cache
    with filled_qty < quantity and status == CANCELED."""
    order, events = make_slice_sequence(
        slice_qtys=[intended_qty],
        slice_prices=[last_px],
        qty_precision=qty_precision,
        px_precision=px_precision,
        order_side=order_side,
    )
    order.apply_slice(
        filled_qty, last_px,
        qty_precision=qty_precision, position_id=events[0].position_id,
    )
    order.apply_cancel()
    pos_side = PositionSide.LONG if order_side == OrderSide.BUY else PositionSide.SHORT
    position = make_position_stub(
        side=pos_side,
        post_fill_qty=filled_qty,
        qty_precision=qty_precision,
        avg_px_open=last_px,
        position_id=events[0].position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=hard_floor_pct),
    )
    direction = "long" if order_side == OrderSide.BUY else "short"
    meta = StubEntryMetadata(
        direction=direction,
        entry_price=last_px,
        entry_time_ns=1_700_000_000_000_000_000,
        weight=0.05,
    )
    strategy.register_pending_entry(order.client_order_id.value, meta)
    terminal_event = make_order_canceled(client_order_id=order.client_order_id)
    return strategy, terminal_event, order, meta


def test_finalize_partial_zero_filled_qty_returns_none_early(
    hard_floor_recorder, record_open_recorder
):
    """Caller's contract: order.filled_qty > 0 (otherwise no partial
    fill happened). If caller violates the contract, helper returns
    None without side-effects."""
    strategy, event, _, _ = _wire_partial_finalize_setup(filled_qty=0.001)
    order, events = make_slice_sequence(slice_qtys=[0.001], slice_prices=[50_000.00])
    # Zero-filled order — caller's contract violated.
    assert float(order.filled_qty.as_double()) == 0.0

    result = entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []


def test_finalize_partial_forwards_exact_core_identity_tuple(
    hard_floor_recorder, record_open_recorder
):
    strategy, event, order, _ = _wire_partial_finalize_setup()
    strategy.config.oms_type = "HEDGING"

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    call = record_open_recorder.calls[0]
    assert call["opening_order_id"] == order.client_order_id.value
    assert call["account_id"] == str(event.account_id)
    assert call["declared_position_mode"] == "HEDGING"
    assert call["position_mode_source"] == "runner_config"
    assert call["instrument_id"] == str(order.instrument_id)
    assert call["nt_strategy_id"] == str(strategy.id)


def test_finalize_partial_order_position_id_none_logs_error_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Per NT-core base.pyx:1181, position_id is stamped on the first
    fill. If filled_qty > 0 but order.position_id is None, that is an
    NT-core invariant violation — helper loud-fails ERROR rather than
    submitting a stop at a phantom pid."""
    import logging
    strategy, event, order, _ = _wire_partial_finalize_setup()
    order.position_id = None  # simulate invariant violation

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = entry_finalize.finalize_partial_on_terminal(
            strategy, event=event, order=order,
        )

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert any(
        "order.position_id is None" in r.message for r in caplog.records
    )


def test_finalize_partial_missing_pending_context_logs_error_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Caller (handle_cancel_or_expire / handle_rejection) should have
    screened pending context before invoking. Defence-in-depth: helper
    rejects + loud-fails if pending is missing."""
    import logging
    strategy, event, order, _ = _wire_partial_finalize_setup()
    strategy._pending_entry_ctx.clear()  # caller forgot to screen

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = entry_finalize.finalize_partial_on_terminal(
            strategy, event=event, order=order,
        )

    assert result is None
    assert record_open_recorder.calls == []
    assert any(
        "finalize_partial_on_terminal: pending entry context missing"
        in r.message for r in caplog.records
    )


def test_finalize_partial_avg_px_zero_falls_back_to_meta_entry_price(
    hard_floor_recorder, record_open_recorder
):
    """Edge: order.avg_px == 0 despite filled_qty > 0 (defensive NT-core
    corner-case). Helper falls back to meta.entry_price for the price
    line. Important: order.avg_px is the volume-weighted average per
    NT-core's base.pyx:1222; a zero here is unexpected but the helper
    shouldn't INSERT a zero entry_price into live_trades."""
    strategy, event, order, _ = _wire_partial_finalize_setup()
    order.avg_px = 0.0  # force fallback

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert len(record_open_recorder.calls) == 1
    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(50_000.00)


def test_finalize_partial_avg_px_zero_no_meta_entry_price_logs_error_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Both order.avg_px == 0 AND meta.entry_price == 0: cannot resolve
    a price; helper loud-fails ERROR. Prevents an INSERT with zero
    price that would later confuse PnL calculations."""
    import logging
    strategy, event, order, _ = _wire_partial_finalize_setup()
    order.avg_px = 0.0
    # Re-register meta with entry_price=0 (overwrites the helper's default).
    strategy.register_pending_entry(
        order.client_order_id.value,
        StubEntryMetadata(direction="long", entry_price=0.0),
    )

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = entry_finalize.finalize_partial_on_terminal(
            strategy, event=event, order=order,
        )

    assert result is None
    assert record_open_recorder.calls == []
    assert any(
        "cannot resolve a valid finite entry price" in r.message
        for r in caplog.records
    )


def test_finalize_partial_position_none_logs_warning_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """H9 FLAT-guard mirror: cache.position returns None despite
    filled_qty > 0. WARN + skip — submitting a stop here would orphan
    on the venue."""
    import logging
    strategy, event, order, _ = _wire_partial_finalize_setup()
    strategy.cache._positions.clear()

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_finalize.finalize_partial_on_terminal(
            strategy, event=event, order=order,
        )

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert any(
        "finalize_partial_on_terminal: cache.position(" in r.message
        for r in caplog.records
    )


def test_finalize_partial_position_flat_logs_warning_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """H9 FLAT-guard mirror: position.quantity == 0 (an exit closed the
    position between the partial fill and the terminal event). WARN +
    skip."""
    import logging
    strategy, event, order, _ = _wire_partial_finalize_setup()
    flat = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.0, qty_precision=3,
        avg_px_open=50_000.00, position_id=order.position_id,
    )
    strategy.cache._positions[order.position_id] = flat

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_finalize.finalize_partial_on_terminal(
            strategy, event=event, order=order,
        )

    assert result is None
    assert any(
        "FLAT at finalize time" in r.message for r in caplog.records
    )


def test_finalize_partial_happy_path_records_open_and_submits_floor(
    hard_floor_recorder, record_open_recorder
):
    """Happy path: filled_qty + avg_px from order, direction from
    order.side, symbol + instrument_id from order. record_open INSERTs
    the partial qty as a real live_trades row; submit_hard_floor_stop
    protects the partial position."""
    strategy, event, order, _ = _wire_partial_finalize_setup(
        intended_qty=0.003, filled_qty=0.001, last_px=50_000.00,
    )

    pg_id = entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert pg_id == 42
    assert len(record_open_recorder.calls) == 1
    rec_call = record_open_recorder.calls[0]
    assert rec_call["qty"] == pytest.approx(0.001)
    assert rec_call["entry_price"] == pytest.approx(50_000.00)
    assert rec_call["direction"] == "long"
    assert rec_call["weight"] == pytest.approx(0.05)
    assert len(hard_floor_recorder.submit_calls) == 1
    sub_call = hard_floor_recorder.submit_calls[0]
    assert sub_call["quantity"] == pytest.approx(0.001)
    assert sub_call["entry_price"] == pytest.approx(50_000.00)
    assert sub_call["direction"] == "long"


def test_finalize_partial_short_direction_resolved_correctly(
    hard_floor_recorder, record_open_recorder
):
    """SELL order -> direction == 'short' in record_open + hard_floor."""
    strategy, event, order, _ = _wire_partial_finalize_setup(
        order_side=OrderSide.SELL,
    )

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert record_open_recorder.calls[0]["direction"] == "short"
    assert hard_floor_recorder.submit_calls[0]["direction"] == "short"


def test_finalize_partial_trade_id_is_none_in_record_open(
    hard_floor_recorder, record_open_recorder
):
    """Terminal events (cancel/expire/reject) don't carry a trade_id —
    record_open's trade_id field must be None (not synthesized)."""
    strategy, event, order, _ = _wire_partial_finalize_setup()

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert record_open_recorder.calls[0]["trade_id"] is None


def test_finalize_partial_venue_order_id_passthrough_when_present(
    hard_floor_recorder, record_open_recorder
):
    """When the terminal event carries venue_order_id (OrderCanceled /
    OrderExpired both can), record_open receives the value. OrderDenied
    has no venue_order_id at all — separate test covers that."""
    strategy, event, order, _ = _wire_partial_finalize_setup()

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    # event is an OrderCanceled with DEFAULT_VENUE_ORDER_ID "V-1".
    assert record_open_recorder.calls[0]["venue_order_id"] == "V-1"


def test_finalize_partial_skips_hard_floor_when_pct_zero(
    hard_floor_recorder, record_open_recorder
):
    """cfg.hard_floor_pct == 0: record_open still runs, hard_floor doesn't.
    Operator-visible: a partial position with floor=0 is unprotected by
    a venue stop — strategy must manage exit via other means."""
    strategy, event, order, _ = _wire_partial_finalize_setup(
        hard_floor_pct=0.0,
    )

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert hard_floor_recorder.submit_calls == []
    assert len(record_open_recorder.calls) == 1


def test_finalize_partial_ts_event_propagates_to_entry_time_ns(
    hard_floor_recorder, record_open_recorder
):
    """The terminal event's ts_event becomes record_open's
    entry_time_ns — the partial fill's logical timestamp is the moment
    we're recording it, since the underlying fill events may have been
    suppressed by the dispatcher's status gate."""
    strategy, _, order, _ = _wire_partial_finalize_setup()
    # Build a terminal event with explicit ts_event.
    event = make_order_canceled(
        client_order_id=order.client_order_id,
        ts_event=1_700_000_000_555_000_000,
    )

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert record_open_recorder.calls[0]["entry_time_ns"] == 1_700_000_000_555_000_000


# -----------------------------------------------------------------------------
# R1 + R2 audit fixes (2026-06-06) — numeric guards + R2-7 ordering + R2-1
# strategy.config as canonical source (resolver helper dropped per R2-1)
# -----------------------------------------------------------------------------

def test_finalize_entry_reads_strategy_config_attribute_set_by_nt_core(
    hard_floor_recorder, record_open_recorder
):
    """R2-1: NT-core's ``Strategy.__init__`` (trading/strategy.pyx:163)
    sets ``self.config = config`` for every strategy. Shared module
    reads ``strategy.config`` directly. The test confirms an arbitrary
    config object set on ``strategy.config`` flows through to the
    hard-floor submit (e.g. hard_floor_pct comes from there)."""
    strategy, fill, order, _ = _wire_finalize_setup(hard_floor_pct=0.15)
    # Confirm the test's StrategyStub mirrors the NT-core contract:
    # config is the canonical source. (StrategyStub.config is the cfg
    # dataclass under the .cfg alias; we read .config in production.)
    strategy.config = strategy.cfg
    del strategy.cfg

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert len(hard_floor_recorder.submit_calls) == 1
    assert hard_floor_recorder.submit_calls[0]["floor_pct"] == pytest.approx(0.15)


def test_finalize_entry_hard_floor_pct_none_coerced_to_zero_no_crash(
    hard_floor_recorder, record_open_recorder
):
    """CRIT-5: operator sets ``cfg.hard_floor_pct = None`` as an opt-out
    sentinel. ``None > 0.0`` raises TypeError → leaves position
    registered but stopless. Helper coerces None to 0.0 and skips
    hard-floor submission gracefully."""
    strategy, fill, order, _ = _wire_finalize_setup(hard_floor_pct=0.0)
    strategy.cfg.hard_floor_pct = None

    # Must NOT raise.
    pg_id = entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert pg_id == 42
    assert hard_floor_recorder.submit_calls == []
    assert len(record_open_recorder.calls) == 1


def test_finalize_entry_hard_floor_pct_string_coerced_to_zero(
    hard_floor_recorder, record_open_recorder
):
    """Defensive: a misconfigured cfg with ``hard_floor_pct = "bad"``
    coerces to 0.0 rather than crashing."""
    strategy, fill, order, _ = _wire_finalize_setup(hard_floor_pct=0.0)
    strategy.cfg.hard_floor_pct = "bad-value"

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert hard_floor_recorder.submit_calls == []


def _make_mutable_fill_like(fill, **overrides):
    """Build a plain SimpleNamespace mirroring the OrderFilled surface
    that the helper reads (NT-core's OrderFilled is immutable Cython,
    so we can't override fields in-place). Defaults pull from ``fill``;
    pass kwargs to override specific attributes."""
    import types
    return types.SimpleNamespace(
        client_order_id=overrides.get("client_order_id", fill.client_order_id),
        instrument_id=overrides.get("instrument_id", fill.instrument_id),
        position_id=overrides.get("position_id", fill.position_id),
        order_side=overrides.get("order_side", fill.order_side),
        last_px=overrides.get("last_px", fill.last_px),
        last_qty=overrides.get("last_qty", fill.last_qty),
        venue_order_id=overrides.get("venue_order_id", fill.venue_order_id),
        trade_id=overrides.get("trade_id", fill.trade_id),
        ts_event=overrides.get("ts_event", fill.ts_event),
        reconciliation=overrides.get("reconciliation", fill.reconciliation),
    )


def test_finalize_entry_avg_px_nan_falls_back_to_event_last_px(
    hard_floor_recorder, record_open_recorder
):
    """CRIT-6: ``order.avg_px = nan`` is truthy in pre-R2 code and would
    propagate into the hard-floor stop. The validator rejects NaN and
    falls back to ``event.last_px`` (which NT-core guarantees is
    non-None and positive — OrderFilled.__init__ at
    events/order.pyx:4583 enforces ``Price last_px not None``)."""
    strategy, fill, order, _ = _wire_finalize_setup(
        hard_floor_pct=0.15, last_px=50_000.00,
    )
    order.avg_px = float("nan")

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    # Fell back to event.last_px = 50_000.00 (not NaN).
    assert hard_floor_recorder.submit_calls[0]["entry_price"] == pytest.approx(50_000.00)
    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(50_000.00)


def test_finalize_entry_avg_px_inf_falls_back_to_event_last_px(
    hard_floor_recorder, record_open_recorder
):
    """CRIT-6: +/- inf avg_px also rejected; fall back to event.last_px."""
    strategy, fill, order, _ = _wire_finalize_setup(
        hard_floor_pct=0.15, last_px=50_000.00,
    )
    order.avg_px = float("inf")

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert hard_floor_recorder.submit_calls[0]["entry_price"] == pytest.approx(50_000.00)


def test_finalize_entry_avg_px_zero_falls_back_to_event_last_px_when_finite(
    hard_floor_recorder, record_open_recorder
):
    """Existing fallback path stays intact post-R1: order.avg_px == 0
    → use event.last_px as anchor (assumes finite + positive)."""
    strategy, fill, order, _ = _wire_finalize_setup(last_px=50_000.00)
    order.avg_px = 0.0

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(50_000.00)


def test_finalize_entry_event_position_id_none_logs_error_keeps_meta_in_pending(
    hard_floor_recorder, record_open_recorder, caplog
):
    """R1-H6 + R2-7: inferred-fill reconciliation can publish OrderFilled
    with ``event.position_id = None`` (per ``events/order.pyx:4579``
    PositionId | None is permitted). Pre-R1 code would AttributeError on
    ``pid.value``. R2-7 ordering fix: the position_id guard runs BEFORE
    ``pop_pending_entry_context``, so the meta is NOT destroyed when
    the guard trips — operator can retry / inspect via the same coid."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup()
    fill_stub = _make_mutable_fill_like(fill, position_id=None)
    coid = fill.client_order_id.value
    assert coid in strategy._pending_entry_ctx  # registered by _wire_finalize_setup

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = entry_finalize.finalize_entry(strategy, event=fill_stub, order=order)

    assert result is None
    assert hard_floor_recorder.submit_calls == []
    assert record_open_recorder.calls == []
    assert any(
        "event.position_id is None" in r.message for r in caplog.records
    )
    # R2-7: meta STILL present in pending dict — no silent state loss.
    assert coid in strategy._pending_entry_ctx


def test_venue_form_position_key_contract_used_in_hard_floor_submit(
    hard_floor_recorder, record_open_recorder
):
    """R1-CRIT-3 fleet contract (operator decision 2026-06-06):
    finalize_entry passes ``position_key=event.instrument_id.symbol.value``
    (venue-form). Strategies migrating to the helper MUST align their
    exit-side ``cancel_hard_floor_stop`` keying. Test pins the contract."""
    strategy, fill, order, _ = _wire_finalize_setup(hard_floor_pct=0.15)
    # Fixture default instrument is BTCUSDT (venue-form == bare-form for
    # this symbol — but the contract is the venue-form .value attribute).
    expected_key = fill.instrument_id.symbol.value
    assert expected_key == "BTCUSDT"

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert hard_floor_recorder.submit_calls[0]["position_key"] == expected_key


def test_finalize_partial_reads_strategy_config_attribute(
    hard_floor_recorder, record_open_recorder
):
    """Same R2-1 contract on the partial-fill path: helper reads
    ``strategy.config``, not per-strategy aliases."""
    strategy, event, order, _ = _wire_partial_finalize_setup()
    # Confirm config is the canonical source even when .cfg alias is gone.
    strategy.config = strategy.cfg
    del strategy.cfg

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert len(hard_floor_recorder.submit_calls) == 1


def test_finalize_partial_hard_floor_pct_none_coerced_no_crash(
    hard_floor_recorder, record_open_recorder
):
    """CRIT-5 on partial-fill path."""
    strategy, event, order, _ = _wire_partial_finalize_setup()
    strategy.cfg.hard_floor_pct = None

    pg_id = entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    assert pg_id == 42
    assert hard_floor_recorder.submit_calls == []


def test_finalize_entry_writes_nui_version_to_strategy_version_column(
    hard_floor_recorder, record_open_recorder
):
    """F-1 (2026-06-06 fleet audit): the fleet's StrategyConfig dataclasses
    define ``nui_version``, NOT ``strategy_version``. Pre-fix, the shared
    helper read ``getattr(cfg, "strategy_version", "")`` → silent empty
    string in ``live_trades.strategy_version`` for every entry on the 5
    SL-port strategies (S2/S3/S4/S5/S8) already routing through the shared
    handler. Fix: read ``nui_version`` first, fall back to
    ``strategy_version`` for forward-compat with any future migration."""
    import types
    strategy, fill, order, _ = _wire_finalize_setup()
    # Cfg with ONLY nui_version set (mirrors fleet shape — no strategy_version field).
    strategy.config = types.SimpleNamespace(
        hard_floor_pct=0.0,
        dry_run=False,
        nui_strategy_id="test_strategy",
        nui_version="2.5.1",
    )

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["strategy_version"] == "2.5.1"


def test_finalize_entry_falls_back_to_strategy_version_when_nui_version_absent(
    hard_floor_recorder, record_open_recorder
):
    """F-1 forward-compat: a future strategy that defines
    ``strategy_version`` (matching the live_trades column name) but no
    ``nui_version`` must still propagate correctly."""
    import types
    strategy, fill, order, _ = _wire_finalize_setup()
    strategy.config = types.SimpleNamespace(
        hard_floor_pct=0.0,
        dry_run=False,
        nui_strategy_id="test_strategy",
        strategy_version="future-1.0.0",
    )

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["strategy_version"] == "future-1.0.0"


def test_finalize_entry_writes_empty_strategy_version_when_neither_field_set(
    hard_floor_recorder, record_open_recorder
):
    """F-1 worst case: cfg with neither nui_version nor strategy_version
    → record_open gets empty string. Operator can grep PG for empty
    strategy_version rows to find misconfigured strategies."""
    import types
    strategy, fill, order, _ = _wire_finalize_setup()
    strategy.config = types.SimpleNamespace(
        hard_floor_pct=0.0,
        dry_run=False,
        nui_strategy_id="test_strategy",
    )

    entry_finalize.finalize_entry(strategy, event=fill, order=order)

    assert record_open_recorder.calls[0]["strategy_version"] == ""


def test_finalize_entry_warns_once_when_meta_missing_analytics_fields(
    hard_floor_recorder, record_open_recorder, caplog
):
    """F-2 (2026-06-06 fleet audit): SL-port strategies' ``_EntryMeta``
    shapes omit theta/alpha/L/is_sharpe/weight/month_key — silently
    writing 0 / "" to live_trades analytics columns. Fix: one-shot
    per-strategy INFO log on first finalize listing the absent fields.
    """
    import logging
    from dataclasses import dataclass

    @dataclass
    class _MinimalMeta:
        """Mirrors S2/S3/S8 _EntryMeta shape (canon + entry_price only)."""
        direction: str = "long"
        entry_price: float = 50_000.00
        entry_time_ns: int = 0

    strategy, fill, order, _ = _wire_finalize_setup(meta=_MinimalMeta())

    with caplog.at_level(logging.INFO, logger="strategy_stub"):
        entry_finalize.finalize_entry(strategy, event=fill, order=order)

    info_logs = [
        r.message for r in caplog.records
        if r.levelno == logging.INFO and "missing analytics fields" in r.message
    ]
    assert len(info_logs) == 1
    # Lists the missing fields.
    msg = info_logs[0]
    for field in ("theta", "alpha", "L", "is_sharpe", "weight", "month_key"):
        assert field in msg


def test_finalize_entry_warns_only_once_per_strategy_lifetime(
    hard_floor_recorder, record_open_recorder, caplog
):
    """F-2 sticky semantics: a second finalize on the same strategy must
    NOT re-emit the INFO log. Sticky via strategy._p7k_analytics_logged."""
    import logging
    from dataclasses import dataclass

    @dataclass
    class _MinimalMeta:
        direction: str = "long"
        entry_price: float = 50_000.00
        entry_time_ns: int = 0

    strategy, fill1, order1, _ = _wire_finalize_setup(meta=_MinimalMeta())

    with caplog.at_level(logging.INFO, logger="strategy_stub"):
        entry_finalize.finalize_entry(strategy, event=fill1, order=order1)

        # Second finalize on a DIFFERENT coid + position but same strategy.
        fill2, order2 = make_single_fill_with_filled_order(
            last_qty=0.001, last_px=51_000.00,
        )
        pos2 = make_position_stub(
            side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
            avg_px_open=51_000.00, position_id=fill2.position_id,
        )
        strategy.cache._positions[fill2.position_id] = pos2
        strategy.cache._orders[fill2.client_order_id.value] = order2
        strategy.register_pending_entry(fill2.client_order_id.value, _MinimalMeta())
        entry_finalize.finalize_entry(strategy, event=fill2, order=order2)

    info_logs = [
        r for r in caplog.records
        if r.levelno == logging.INFO and "missing analytics fields" in r.message
    ]
    assert len(info_logs) == 1  # only first finalize emitted it


def test_finalize_entry_does_not_warn_when_meta_has_all_analytics_fields(
    hard_floor_recorder, record_open_recorder, caplog
):
    """F-2: full S6-style meta (theta/alpha/L/is_sharpe/weight/month_key
    all present) → no INFO log."""
    import logging
    strategy, fill, order, _ = _wire_finalize_setup()  # default meta has all fields

    with caplog.at_level(logging.INFO, logger="strategy_stub"):
        entry_finalize.finalize_entry(strategy, event=fill, order=order)

    info_logs = [
        r for r in caplog.records
        if r.levelno == logging.INFO and "missing analytics fields" in r.message
    ]
    assert info_logs == []


def test_finalize_partial_avg_px_nan_falls_back_to_meta_entry_price_when_valid(
    hard_floor_recorder, record_open_recorder
):
    """CRIT-6 on partial-fill path: NaN order.avg_px must be rejected;
    fall back to meta.entry_price if it's positive + finite."""
    strategy, event, order, _ = _wire_partial_finalize_setup()
    order.avg_px = float("nan")
    # Default meta has entry_price=50_000.00 from _wire_partial_finalize_setup.

    entry_finalize.finalize_partial_on_terminal(
        strategy, event=event, order=order,
    )

    # Fell back to meta.entry_price.
    assert record_open_recorder.calls[0]["entry_price"] == pytest.approx(50_000.00)
