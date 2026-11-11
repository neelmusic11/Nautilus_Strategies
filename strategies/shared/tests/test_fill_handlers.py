"""Tests for strategies.shared.fill_handlers (Phase 1.2 of SLBT Gate-3
Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.2 + §4.3).

13 tests covering the L2 unified fill-handler surface:
  - _resolve_close_pnl: 5 tests (partial, full+nt, full+fallback, divergence
    warning, LONG vs SHORT direction sign)
  - handle_entry_fill: 4 tests (happy path, no-context, hard-floor on/off,
    dry-run skip)
  - handle_exit_fill: 1 test (happy path)
  - handle_rejection: 1 test (clears + notifies)
  - handle_cancel_or_expire: 1 test (clears, no notify)
  - handle_entry_fill negative case: 1 test

Tests use real NT-core OrderEvent constructors via _fixtures.py factories;
strategies/shared/{submit,cancel}_hard_floor_stop and
trade_logging.record_open are monkey-patched at the fill_handlers import
site so the L2 logic is tested in isolation.
"""
from __future__ import annotations

from typing import Optional

import pytest

from nautilus_trader.model.enums import OrderSide, OrderStatus, PositionSide

from strategies.shared import entry_finalize, fill_handlers
from strategies.shared.tests._fixtures import (
    StubEntryMetadata,
    StubOrder,
    make_cache_stub,
    make_close_fill_with_position,
    make_order_canceled,
    make_order_denied,
    make_order_expired,
    make_order_filled,
    make_order_rejected,
    make_position_stub,
    make_single_fill_with_filled_order,
    make_slice_sequence,
    make_strategy_stub,
)


# -----------------------------------------------------------------------------
# Test doubles for L2 dependencies (monkey-patched into fill_handlers module)
# -----------------------------------------------------------------------------

class _HardFloorRecorder:
    """Records `submit_hard_floor_stop` / `cancel_hard_floor_stop` calls
    AND the order in which they were issued (R1 audit H2 — assertion-
    on-order matters for the P7-C cancel-then-resubmit discipline)."""

    def __init__(self):
        self.submit_calls: list[dict] = []
        self.cancel_calls: list[dict] = []
        self.call_order: list[str] = []

    def submit(self, **kwargs):
        self.submit_calls.append(kwargs)
        self.call_order.append("submit")

    def cancel(self, **kwargs):
        self.cancel_calls.append(kwargs)
        self.call_order.append("cancel")


class _RecordOpenRecorder:
    def __init__(self, return_value: Optional[int] = 1):
        self.calls: list[dict] = []
        self._return_value = return_value

    def __call__(self, pg, **kwargs):
        self.calls.append({"pg": pg, **kwargs})
        return self._return_value


class _NotifyRejectionRecorder:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, event, *, strategy_id):
        self.calls.append({"event": event, "strategy_id": strategy_id})


@pytest.fixture
def hard_floor_recorder(monkeypatch):
    rec = _HardFloorRecorder()
    # P7-K (2026-06-06): entry-side submit moved to entry_finalize; exit-side
    # cancel still imported into fill_handlers. Patch both namespaces.
    monkeypatch.setattr(entry_finalize, "submit_hard_floor_stop", rec.submit)
    monkeypatch.setattr(fill_handlers, "cancel_hard_floor_stop", rec.cancel)
    return rec


@pytest.fixture
def record_open_recorder(monkeypatch):
    rec = _RecordOpenRecorder(return_value=42)
    # P7-K: entry record_open moved into entry_finalize; fill_handlers still
    # imports it for the exit path. Patch both so either path is captured.
    monkeypatch.setattr(entry_finalize, "record_open", rec)
    monkeypatch.setattr(fill_handlers, "record_open", rec)
    return rec


@pytest.fixture
def notify_rejection_recorder(monkeypatch):
    """notify_rejection is imported lazily inside handle_rejection (mirrors
    S6 ATV11 pattern). Patch the module-level callable that handle_rejection
    references after import."""
    rec = _NotifyRejectionRecorder()
    # The handler will do `from strategies._binance_error_classifier import notify_rejection`.
    # Patch the source module so subsequent imports pick up the recorder.
    import strategies._binance_error_classifier as classifier_mod
    monkeypatch.setattr(classifier_mod, "notify_rejection", rec)
    return rec


# -----------------------------------------------------------------------------
# _resolve_close_pnl — §4.3 hybrid PnL contract
# -----------------------------------------------------------------------------

def test_resolve_close_pnl_partial_exit_uses_arithmetic_shadow():
    """post_fill_qty > 0 (cache shows position not flat) -> use shadow
    arithmetic, source 'arithmetic_partial'."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0005,
        qty_precision=4,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # Shadow arithmetic: (51000 - 50000) * 0.0005 * 1 = 0.5 USDT
    assert pnl == pytest.approx(0.5)
    assert source == "arithmetic_partial"


def test_resolve_close_pnl_full_exit_uses_nt_core_when_available():
    """post_fill_qty == 0 with NT realized_pnl set -> source 'nt_core'."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=0.95,  # NT-core stamped this; differs slightly from shadow
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    assert pnl == pytest.approx(0.95)  # NT-core wins
    assert source == "nt_core"


def test_resolve_close_pnl_full_exit_falls_back_to_shadow_when_nt_pnl_none():
    """post_fill_qty == 0 but NT realized_pnl is None -> shadow fallback,
    source 'arithmetic_fallback'."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=None,  # NT-core hasn't stamped yet
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # Shadow: (51000 - 50000) * 0.001 * 1 = 1.0 USDT
    assert pnl == pytest.approx(1.0)
    assert source == "arithmetic_fallback"


def test_resolve_close_pnl_warns_on_divergence_above_05_percent(caplog):
    """Full exit with NT and shadow differing > 0.5% emits a log.warning."""
    import logging
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=0.50,  # NT says 0.50; shadow = 1.00 → 50% divergence
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    assert source == "nt_core"
    assert pnl == pytest.approx(0.50)
    assert [rec.getMessage() for rec in caplog.records] == [
        (
            "event=pnl_divergence "
            f"client_order_id={fill.client_order_id.value} "
            "component=FillHandler "
            "error_code=PNL_DIVERGENCE "
            f"instrument_id={fill.instrument_id} "
            "nt_pnl=0.5 "
            f"position_id={fill.position_id.value} "
            "relative_divergence=0.5 "
            "severity=WARNING "
            "shadow_pnl=1.0 "
            "threshold=0.005"
        )
    ]


def test_resolve_close_pnl_short_direction_sign_correct():
    """SHORT closed at lower price = profit; arithmetic shadow direction sign
    must be -1 so (exit - entry) * qty * (-1) yields positive PnL."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.SHORT,
        entry_price=50_000.00,
        exit_price=49_500.00,  # short profits when price drops
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=None,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="short", entry_price=50_000.00)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # Shadow: (49500 - 50000) * 0.001 * (-1) = +0.50
    assert pnl == pytest.approx(0.50)
    assert source == "arithmetic_fallback"


def test_resolve_close_pnl_meta_without_direction_infers_from_event_close_side_long():
    """F-7 (2026-06-06 fleet audit): S2/S3/S8 _EntryMeta shapes omit
    ``direction`` field. Pre-fix, ``meta.direction`` raised AttributeError
    on every exit. Fix: infer direction from the close-side event —
    close=SELL implies LONG entry. Test: LONG entry closed by SELL fill,
    meta lacks direction → PnL computed correctly with direction='long'."""
    from dataclasses import dataclass

    @dataclass
    class _MinimalMeta:
        """Mirrors S2/S3/S8 _EntryMeta (no direction field)."""
        entry_price: float = 50_000.00

    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=None,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = _MinimalMeta()

    # MUST NOT raise AttributeError.
    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # Shadow: (51000 - 50000) * 0.001 * (+1) = +1.0 — direction inferred LONG.
    assert pnl == pytest.approx(1.0)
    assert source == "arithmetic_fallback"


def test_resolve_close_pnl_meta_without_direction_infers_from_event_close_side_short():
    """F-7 mirror: SHORT entry closed by BUY fill, meta lacks direction
    → direction inferred SHORT from event.order_side==BUY."""
    from dataclasses import dataclass

    @dataclass
    class _MinimalMeta:
        entry_price: float = 50_000.00

    fill, position = make_close_fill_with_position(
        side=PositionSide.SHORT,
        entry_price=50_000.00,
        exit_price=49_500.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=None,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = _MinimalMeta()

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # Shadow: (49500 - 50000) * 0.001 * (-1) = +0.50 — direction inferred SHORT.
    assert pnl == pytest.approx(0.50)
    assert source == "arithmetic_fallback"


# -----------------------------------------------------------------------------
# handle_entry_fill — §4.2 entry-fill handler
# -----------------------------------------------------------------------------

def _wire_single_fill(
    *,
    hard_floor_pct: float = 0.0,
    dry_run: bool = False,
    last_qty: float = 0.001,
    last_px: float = 50_000.00,
    order_side: OrderSide = OrderSide.BUY,
):
    """Build a single-slice FILLED setup for P7-K dispatcher tests.

    Returns (strategy, fill, meta). The strategy's cache contains the
    FILLED StubOrder + a matching open StubPosition; the pending entry
    context is pre-registered with ``meta``.
    """
    from strategies.shared.tests._fixtures import _StrategyStubCfg

    fill, order = make_single_fill_with_filled_order(
        last_qty=last_qty, last_px=last_px, order_side=order_side,
    )
    pos_side = PositionSide.LONG if order_side == OrderSide.BUY else PositionSide.SHORT
    position = make_position_stub(
        side=pos_side,
        post_fill_qty=last_qty,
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
    meta = StubEntryMetadata(
        direction=direction,
        entry_price=last_px,
        entry_time_ns=1_700_000_000_000_000_000,
    )
    strategy.register_pending_entry(fill.client_order_id.value, meta)
    return strategy, fill, meta


def test_handle_entry_fill_happy_path_attaches_metadata_and_logs_to_pg(
    hard_floor_recorder, record_open_recorder
):
    """P7-K final-slice dispatch (single-slice happy path): order at
    ``OrderStatus.FILLED`` triggers finalize_entry, which attaches
    metadata, calls record_open with cumulative qty + avg_px, and
    returns the PG row id."""
    strategy, fill, meta = _wire_single_fill(last_qty=0.001, last_px=50_000.00)

    pg_id = fill_handlers.handle_entry_fill(strategy, fill)

    assert pg_id == 42
    assert strategy.get_metadata(fill.position_id.value) is meta
    assert len(record_open_recorder.calls) == 1
    call = record_open_recorder.calls[0]
    assert call["symbol"] == "BTCUSDT"
    assert call["direction"] == "long"
    assert call["qty"] == pytest.approx(0.001)
    assert call["entry_price"] == pytest.approx(50_000.00)
    assert call["nt_position_id"] == fill.position_id.value
    assert call["dry_run"] is False


def test_handle_entry_fill_blocks_legacy_finalize_until_reservation_fill_is_durable(
    monkeypatch,
    hard_floor_recorder,
    record_open_recorder,
):
    strategy, fill, _ = _wire_single_fill(last_qty=0.001, last_px=50_000.00)
    calls = []
    monkeypatch.setattr(
        fill_handlers,
        "consume_fixed_capital_fill",
        lambda observed_strategy, observed_fill, *, order: calls.append(
            (observed_strategy, observed_fill, order)
        )
        and False,
    )

    assert fill_handlers.handle_entry_fill(strategy, fill) is None
    assert len(calls) == 1
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []


def test_handle_entry_fill_no_pending_context_logs_error_and_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """P7-K: the dispatcher passes through to ``finalize_entry`` once
    ``order.status == FILLED``. finalize_entry's missing-context branch
    loud-fails ERROR and skips all side-effects so a double-invocation
    or restart-mid-cascade does not produce a double-INSERT."""
    import logging
    fill, order = make_single_fill_with_filled_order(last_qty=0.001, last_px=50_000.00)
    position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
        avg_px_open=50_000.00, position_id=fill.position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(cache=cache)
    # Deliberately omit register_pending_entry.

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = fill_handlers.handle_entry_fill(strategy, fill)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert strategy.get_metadata(fill.position_id.value) is None
    assert any(
        "finalize_entry: pending entry context missing" in r.message
        for r in caplog.records
    )


def test_handle_entry_fill_submits_hard_floor_when_configured(
    hard_floor_recorder, record_open_recorder
):
    """cfg.hard_floor_pct > 0 -> submit_hard_floor_stop called with
    cumulative qty + volume-weighted avg_px from the FILLED order."""
    strategy, fill, _ = _wire_single_fill(
        hard_floor_pct=0.15, last_qty=0.001, last_px=50_000.00,
    )

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.submit_calls) == 1
    call = hard_floor_recorder.submit_calls[0]
    assert call["direction"] == "long"
    assert call["entry_price"] == pytest.approx(50_000.00)
    assert call["quantity"] == pytest.approx(0.001)
    assert call["floor_pct"] == pytest.approx(0.15)
    assert call["reduce_only"] is True


def test_handle_entry_fill_skips_hard_floor_when_pct_zero(
    hard_floor_recorder, record_open_recorder
):
    """cfg.hard_floor_pct == 0 -> no submit_hard_floor_stop call (the
    record_open still happens)."""
    strategy, fill, _ = _wire_single_fill(hard_floor_pct=0.0)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert hard_floor_recorder.submit_calls == []
    assert len(record_open_recorder.calls) == 1


def test_handle_entry_fill_dry_run_passes_dry_run_true_to_record_open(
    hard_floor_recorder, record_open_recorder
):
    """dry_run=True must be propagated through finalize_entry to record_open."""
    strategy, fill, _ = _wire_single_fill(dry_run=True)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert record_open_recorder.calls[0]["dry_run"] is True


# -----------------------------------------------------------------------------
# P7-K — final-slice dispatch (supersedes P7-C cumulative resize)
#
# Architectural shift: P7-C tried to make per-slice handler cumulative
# but two filters dropped slices 2+ to the orphan branch in production
# (see docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md §1 + project_p7_k_handover
# files). P7-K defers ALL side-effects to the FINAL slice, gated by
# NT-core's canonical FSM transition ``order.status == OrderStatus.FILLED``
# (per base.pyx:117-157). Intermediate slices return None without
# touching the cache.
#
# This section exercises the dispatcher contract:
#   - reconciliation gate (H1) returns early without finalize
#   - commission check (H5) fires on every observable slice, intermediate
#     or final, so the sticky one-shot is set early
#   - cache.order lookup loud-fails ERROR on None (NT-core invariant)
#   - status gate suppresses intermediate slices
#   - final slice delegates to finalize_entry with cumulative qty + vol-
#     weighted avg_px sourced from the StubOrder (mutated BEFORE the event
#     publishes, mirroring engine.pyx:1310-1324)
#
# finalize_entry's own contract (meta, FLAT-guard, hard-floor args,
# record_open args, SHORT direction, dry-run propagation, ordering of
# FLAT-guard vs attach_metadata, double-invocation loud-fail) is covered
# in tests/test_entry_finalize.py — keep this section focused on the
# dispatcher layer.
# -----------------------------------------------------------------------------

def test_handle_entry_fill_reconciliation_event_returns_none_early(
    hard_floor_recorder, record_open_recorder
):
    """H1 reconciliation gate: ``event.reconciliation == True`` skips
    everything (the NUI bridge owns reconciliation, not the fill handler).
    Even with a fully-wired FILLED order + pending context, no commission
    check, no cache.order lookup, no finalize."""
    strategy, _, _ = _wire_single_fill(hard_floor_pct=0.15)
    recon_fill = make_order_filled(
        order_side=OrderSide.BUY,
        last_qty=0.001,
        last_px=50_000.00,
        reconciliation=True,
    )
    strategy.register_pending_entry(
        recon_fill.client_order_id.value,
        StubEntryMetadata(direction="long", entry_price=50_000.00),
    )

    result = fill_handlers.handle_entry_fill(strategy, recon_fill)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert getattr(strategy, "_commission_ccy_checked", False) is False


def test_handle_entry_fill_intermediate_slice_returns_none_no_side_effects(
    hard_floor_recorder, record_open_recorder
):
    """Status gate: ``order.status == PARTIALLY_FILLED`` returns None
    without invoking finalize_entry. The pending context stays registered
    so the FINAL slice can still pop it."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[0.0005, 0.0005],
        slice_prices=[50_000.00, 50_100.00],
        qty_precision=4,
    )
    # Advance only the first slice — order.status flips to PARTIALLY_FILLED.
    order.apply_slice(
        0.0005, 50_000.00, qty_precision=4, position_id=events[0].position_id,
    )
    assert order.status == OrderStatus.PARTIALLY_FILLED
    cache = make_cache_stub(orders=[order])
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(events[0].client_order_id.value, meta)

    result = fill_handlers.handle_entry_fill(strategy, events[0])

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    # Pending context retained for the final slice.
    assert events[0].client_order_id.value in strategy._pending_entry_ctx


def test_handle_entry_fill_cache_order_none_logs_error_and_returns_none(
    hard_floor_recorder, record_open_recorder, caplog
):
    """NT-core invariant: ``cache.order(coid)`` is always populated when
    an OrderFilled event publishes. If it returns None the handler cannot
    determine final-slice status and must loud-fail rather than guess."""
    import logging
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    fill = make_order_filled(order_side=OrderSide.BUY, last_qty=0.001, last_px=50_000.00)
    # Cache deliberately constructed WITHOUT the order — cache.order returns None.
    cache = make_cache_stub()
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = fill_handlers.handle_entry_fill(strategy, fill)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert [r.getMessage() for r in caplog.records] == [
        (
            "event=entry_fill_cache_order_missing "
            f"client_order_id={fill.client_order_id.value} "
            "component=FillHandler "
            "error_code=CACHE_ORDER_MISSING "
            "event_type=OrderFilled "
            f"instrument_id={fill.instrument_id} "
            f"position_id={fill.position_id.value} "
            "severity=ERROR"
        )
    ]


def test_handle_entry_fill_commission_check_runs_on_intermediate_slice(
    hard_floor_recorder, record_open_recorder, caplog
):
    """H5: commission-currency one-shot must fire on every observable
    slice (intermediate or final) so the sticky
    ``_commission_ccy_checked`` flag is set early in the cascade. If the
    check waited for the FILLED gate, an N-slice fill with the wrong
    currency would only emit the ERROR on slice N — operator misses N-1
    early signals."""
    import logging
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from nautilus_trader.model.objects import Currency

    bnb = Currency.from_internal_map("BNB")
    order, events = make_slice_sequence(
        slice_qtys=[0.0005, 0.0005],
        slice_prices=[50_000.00, 50_100.00],
        qty_precision=4,
    )
    # Force the first event's currency to BNB to trip the boot check.
    events[0] = make_order_filled(
        order_side=OrderSide.BUY,
        last_qty=0.0005,
        last_px=50_000.00,
        qty_precision=4,
        client_order_id=order.client_order_id,
        position_id=events[0].position_id,
        currency=bnb,
    )
    order.apply_slice(
        0.0005, 50_000.00, qty_precision=4, position_id=events[0].position_id,
    )
    cache = make_cache_stub(orders=[order])
    strategy = make_strategy_stub(cache=cache)
    import types
    strategy.cfg = types.SimpleNamespace(
        hard_floor_pct=0.0,
        dry_run=False,
        nui_strategy_id="test_strategy",
        strategy_version="1.0.0",
        settlement_currency="USDT",
    )
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(events[0].client_order_id.value, meta)

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        result = fill_handlers.handle_entry_fill(strategy, events[0])

    # Intermediate slice: dispatcher returns None (status gate), but the
    # commission check ran BEFORE the gate — sticky flag is set + ERROR
    # is logged.
    assert result is None
    assert getattr(strategy, "_commission_ccy_checked", False) is True
    assert any("COMMISSION CURRENCY MISMATCH" in r.message for r in caplog.records)


def test_handle_entry_fill_three_slice_finalizes_once_at_cumulative_qty(
    hard_floor_recorder, record_open_recorder
):
    """The audited B-trade reproduction (3 slices: 67 + 67 + 263 = 397
    units). Per-slice ``last_qty`` is 67/67/263; per-slice ``last_px`` is
    0.420/0.431/0.436; volume-weighted ``avg_px`` is
    (67*0.420 + 67*0.431 + 263*0.436) / 397 ≈ 0.4325. P7-K must invoke
    finalize_entry EXACTLY ONCE on the final slice, with
    cumulative_qty=397 + avg_px≈0.4325 — not 3 calls and not first-slice
    qty (the P7-C bug)."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[67.0, 67.0, 263.0],
        slice_prices=[0.420, 0.431, 0.436],
        qty_precision=0,
        px_precision=3,
    )
    # The mock position_id is stamped on first apply_slice; pre-set in cache.
    final_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=397.0,
        qty_precision=0,
        avg_px_open=0.4325,
        position_id=events[0].position_id,
    )
    cache = make_cache_stub(final_pos, orders=[order])
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.4325)
    strategy.register_pending_entry(events[0].client_order_id.value, meta)

    slice_fill_qtys = [67.0, 67.0, 263.0]
    slice_fill_prices = [0.420, 0.431, 0.436]
    for evt, fq, fp in zip(events, slice_fill_qtys, slice_fill_prices):
        order.apply_slice(
            fq, fp, qty_precision=0, position_id=evt.position_id,
        )
        fill_handlers.handle_entry_fill(strategy, evt)

    # Exactly ONE record_open call — on the final slice — with cumulative
    # qty + volume-weighted avg_px.
    assert len(record_open_recorder.calls) == 1
    call = record_open_recorder.calls[0]
    assert call["qty"] == pytest.approx(397.0)
    expected_avg = (67.0 * 0.420 + 67.0 * 0.431 + 263.0 * 0.436) / 397.0
    assert call["entry_price"] == pytest.approx(expected_avg, abs=1e-6)


def test_handle_entry_fill_three_slice_only_one_hard_floor_submit_at_cumulative(
    hard_floor_recorder, record_open_recorder
):
    """Three-slice cascade with hard_floor_pct=0.15: exactly one
    submit_hard_floor_stop call (on the final slice), sized to
    cumulative qty (397). Pre-P7-K (P7-C path), this would have produced
    3 submits at per-slice cumulatives; pre-P7-C, 1 submit at first-slice
    qty (the audited B-trade bug)."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[67.0, 67.0, 263.0],
        slice_prices=[0.420, 0.431, 0.436],
        qty_precision=0,
        px_precision=3,
    )
    final_pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=397.0, qty_precision=0,
        avg_px_open=0.4325, position_id=events[0].position_id,
    )
    cache = make_cache_stub(final_pos, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.4325)
    strategy.register_pending_entry(events[0].client_order_id.value, meta)

    for evt, fq, fp in zip(events, [67.0, 67.0, 263.0], [0.420, 0.431, 0.436]):
        order.apply_slice(fq, fp, qty_precision=0, position_id=evt.position_id)
        fill_handlers.handle_entry_fill(strategy, evt)

    assert len(hard_floor_recorder.submit_calls) == 1
    sub = hard_floor_recorder.submit_calls[0]
    assert sub["quantity"] == pytest.approx(397.0)
    # No cancel-then-submit dance — only the final submit. P7-K eliminates
    # the resize cancel/resubmit window by construction (closes NS issue #25).
    assert hard_floor_recorder.cancel_calls == []
    assert hard_floor_recorder.call_order == ["submit"]


def test_handle_entry_fill_three_slice_intermediate_slices_skip_finalize(
    hard_floor_recorder, record_open_recorder
):
    """Per-slice assertion: after each of the first N-1 slices, no
    record_open call and no hard-floor submit. Only the final slice
    moves the counters."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[0.001, 0.001, 0.001],
        slice_prices=[50_000.00, 50_010.00, 50_020.00],
        qty_precision=3,
    )
    final_pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.003, qty_precision=3,
        avg_px_open=50_010.00, position_id=events[0].position_id,
    )
    cache = make_cache_stub(final_pos, orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=50_010.00)
    strategy.register_pending_entry(events[0].client_order_id.value, meta)

    # Slice 1.
    order.apply_slice(0.001, 50_000.00, qty_precision=3, position_id=events[0].position_id)
    fill_handlers.handle_entry_fill(strategy, events[0])
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []

    # Slice 2.
    order.apply_slice(0.001, 50_010.00, qty_precision=3, position_id=events[1].position_id)
    fill_handlers.handle_entry_fill(strategy, events[1])
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []

    # Slice 3 = final.
    order.apply_slice(0.001, 50_020.00, qty_precision=3, position_id=events[2].position_id)
    fill_handlers.handle_entry_fill(strategy, events[2])
    assert len(record_open_recorder.calls) == 1
    assert len(hard_floor_recorder.submit_calls) == 1


# -----------------------------------------------------------------------------
# Adversarial-edge tests (operator-requested fuller coverage 2026-06-06)
# -----------------------------------------------------------------------------

def test_handle_entry_fill_final_slice_double_invocation_loud_fails_second_call(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Adversarial: a buggy strategy could invoke handle_entry_fill TWICE
    for one final-slice event (e.g. double-registration of on_order_filled
    via super() + inline dispatch). The first call fully finalizes; the
    second call's finalize_entry must loud-fail ERROR via the missing-
    context branch — preventing a double-INSERT or double-stop submit."""
    import logging
    strategy, fill, _ = _wire_single_fill(hard_floor_pct=0.15)

    pg_id_1 = fill_handlers.handle_entry_fill(strategy, fill)
    assert pg_id_1 == 42
    assert len(record_open_recorder.calls) == 1
    assert len(hard_floor_recorder.submit_calls) == 1

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        pg_id_2 = fill_handlers.handle_entry_fill(strategy, fill)

    assert pg_id_2 is None
    # Second call must NOT double-INSERT or double-submit.
    assert len(record_open_recorder.calls) == 1
    assert len(hard_floor_recorder.submit_calls) == 1
    assert any(
        "finalize_entry: pending entry context missing" in r.message
        for r in caplog.records
    )


def test_handle_entry_fill_register_pending_entry_twice_keeps_latest_meta(
    hard_floor_recorder, record_open_recorder
):
    """Adversarial: a buggy strategy could call register_pending_entry
    twice for the same coid (e.g. retry-after-Risk-deny re-stamping
    metadata). PositionMetadataMixin overwrites — the FINAL registered
    meta is the one finalize_entry sees. Test that the latest meta's
    fields propagate to record_open (entry_price + month_key)."""
    strategy, fill, _ = _wire_single_fill(last_px=50_000.00)
    later_meta = StubEntryMetadata(
        direction="long",
        entry_price=50_500.00,  # different from initial
        month_key="2026-06",
        theta=0.77,
    )
    # Second registration overwrites the first.
    strategy.register_pending_entry(fill.client_order_id.value, later_meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    call = record_open_recorder.calls[0]
    # entry_price comes from order.avg_px (50000.00), not meta.entry_price —
    # but the meta-sourced fields (month_key, theta) come from the LATEST meta.
    assert call["month_key"] == "2026-06"
    assert call["theta"] == pytest.approx(0.77)


def test_handle_entry_fill_ts_event_zero_propagates_to_record_open(
    hard_floor_recorder, record_open_recorder
):
    """Edge: an OrderFilled with ts_event=0 (the fixture default) must
    propagate that exact value to record_open's entry_time_ns. No silent
    coercion to ``time.time()`` etc. that would mask a missing-timestamp
    bug in production."""
    strategy, fill, _ = _wire_single_fill()
    assert int(fill.ts_event) == 0

    fill_handlers.handle_entry_fill(strategy, fill)

    assert record_open_recorder.calls[0]["entry_time_ns"] == 0


def test_handle_entry_fill_final_slice_with_position_id_none_on_event_uses_event_value(
    hard_floor_recorder, record_open_recorder, caplog
):
    """NT-core stamps position_id on the FIRST fill (base.pyx:1181). The
    event always carries it once published. Test that finalize_entry
    reads ``event.position_id.value`` (not ``order.position_id``) for the
    nt_position_id field in record_open — preserves bridge contract even
    if the StubOrder's position_id were unset for some reason."""
    strategy, fill, _ = _wire_single_fill()

    fill_handlers.handle_entry_fill(strategy, fill)

    assert record_open_recorder.calls[0]["nt_position_id"] == fill.position_id.value




# -----------------------------------------------------------------------------
# handle_exit_fill — §4.2 exit-fill handler
# -----------------------------------------------------------------------------

def test_handle_exit_fill_happy_path_cancels_floor_detaches_logs_close(
    hard_floor_recorder
):
    """Exit fill with pending exit context + attached metadata:
      1. cancel_hard_floor_stop called for symbol
      2. detach_metadata returns the meta
      3. _pg.log_trade_close called with PnL + exit details
      4. Returns (pnl, source)."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=1.00,
        ts_event=1_700_000_000_500_000_000,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(
        direction="long",
        entry_price=50_000.00,
        entry_time_ns=1_700_000_000_000_000_000,
    )
    strategy.attach_metadata(fill.position_id.value, meta)
    strategy.register_pending_exit(fill.client_order_id.value, "BTCUSDT")

    pnl, source = fill_handlers.handle_exit_fill(strategy, fill)

    assert pnl == pytest.approx(1.00)
    assert source == "nt_core"
    assert len(hard_floor_recorder.cancel_calls) == 1
    assert hard_floor_recorder.cancel_calls[0]["position_key"] == "BTCUSDT"
    assert strategy.get_metadata(fill.position_id.value) is None  # detached
    assert len(strategy._pg.log_trade_close_calls) == 1
    close_call = strategy._pg.log_trade_close_calls[0]
    assert close_call["symbol"] == "BTCUSDT"
    assert close_call["exit_price"] == pytest.approx(51_000.00)
    assert close_call["entry_time_ns"] == 1_700_000_000_000_000_000
    assert close_call["exit_reason"] == "fill"


# -----------------------------------------------------------------------------
# handle_rejection / handle_cancel_or_expire
# -----------------------------------------------------------------------------

def test_handle_rejection_clears_pending_and_notifies(
    notify_rejection_recorder, caplog
):
    """OrderRejected: clear pending entry + exit, call notify_rejection."""
    import logging
    event = make_order_rejected(reason="MARGIN_INSUFFICIENT")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, StubEntryMetadata())
    strategy.register_pending_exit(coid, "BTCUSDT")

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        fill_handlers.handle_rejection(strategy, event)

    # Pending dicts cleared
    assert strategy._pending_entry_ctx == {}
    assert strategy._pending_exit_ctx == {}
    assert [rec.getMessage() for rec in caplog.records] == [
        (
            "event=order_rejection "
            f"client_order_id={coid} "
            "component=FillHandler "
            "error_code=OrderRejected "
            "event_type=OrderRejected "
            f"instrument_id={event.instrument_id} "
            "reason=MARGIN_INSUFFICIENT "
            "severity=WARNING "
            "strategy_id=test_strategy"
        )
    ]
    # notify_rejection called once with strategy_id from cfg
    assert len(notify_rejection_recorder.calls) == 1
    call = notify_rejection_recorder.calls[0]
    assert call["event"] is event
    assert call["strategy_id"] == strategy.cfg.nui_strategy_id


def test_handle_rejection_handles_order_denied(notify_rejection_recorder):
    """OrderDenied (pre-submit) takes the same path as OrderRejected."""
    event = make_order_denied(reason="PRE_TRADE_RISK_BLOCKED")
    strategy = make_strategy_stub()
    strategy.register_pending_entry(event.client_order_id.value, StubEntryMetadata())

    fill_handlers.handle_rejection(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert len(notify_rejection_recorder.calls) == 1


def test_handle_cancel_or_expire_clears_pending_without_notifying(
    notify_rejection_recorder, caplog
):
    """OrderCanceled / OrderExpired clear pending state but DO NOT call
    notify_rejection (cancel/expire are normal lifecycle, not failures)."""
    import logging
    event = make_order_canceled()
    strategy = make_strategy_stub()
    strategy.register_pending_entry(event.client_order_id.value, StubEntryMetadata())
    strategy.register_pending_exit(event.client_order_id.value, "BTCUSDT")

    with caplog.at_level(logging.INFO, logger="strategy_stub"):
        fill_handlers.handle_cancel_or_expire(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert strategy._pending_exit_ctx == {}
    assert [rec.getMessage() for rec in caplog.records] == [
        (
            "event=order_terminal_cleanup "
            f"client_order_id={event.client_order_id.value} "
            "component=FillHandler "
            "event_type=OrderCanceled "
            f"instrument_id={event.instrument_id} "
            "severity=INFO "
            "strategy_id=test_strategy"
        )
    ]
    assert notify_rejection_recorder.calls == []


def test_handle_cancel_or_expire_handles_expired(notify_rejection_recorder):
    """OrderExpired takes the same path as OrderCanceled."""
    event = make_order_expired()
    strategy = make_strategy_stub()
    strategy.register_pending_entry(event.client_order_id.value, StubEntryMetadata())

    fill_handlers.handle_cancel_or_expire(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert notify_rejection_recorder.calls == []


# -----------------------------------------------------------------------------
# P7-K partial-fill termination discrimination
#
# When a pending ENTRY order partially fills then terminates (cancel /
# expire / reject) BEFORE reaching FILLED, a real Position exists on the
# venue at ``order.filled_qty`` < ``order.quantity``. The pre-P7-K flow
# treated this as "rejected entry" and wiped per-symbol state, which
# would leave the partial position unprotected by hard-floor +
# unrecorded in ``live_trades``.
#
# P7-K's discriminator (``_try_finalize_partial_entry``) uses NT-core's
# canonical ``order.filled_qty > 0`` signal to route the cleanup:
#   - partial-fill termination -> finalize_partial_on_terminal +
#     skip zero-fill cleanup (no hook, no notify, no
#     _cleanup_rejected_entry_position)
#   - zero-fill termination -> existing P7-E flow unchanged
#
# These tests verify the routing decision is correct in BOTH directions
# and that the strategy's per-symbol state stays intact on the partial
# path (because the entry DID happen).
# -----------------------------------------------------------------------------

def _spy_finalize_partial_on_terminal(monkeypatch):
    """Replace ``fill_handlers.finalize_partial_on_terminal`` with a
    recorder so the test can assert routing without exercising the
    full finalize logic (covered by test_entry_finalize.py)."""
    calls: list = []

    def _spy(strategy, *, event, order, reduce_only=True):
        calls.append({"event": event, "order": order, "reduce_only": reduce_only})
        return 99  # synthetic pg_id

    monkeypatch.setattr(fill_handlers, "finalize_partial_on_terminal", _spy)
    return calls


def _wire_partial_fill_terminated(
    *,
    intended_qty: float = 0.003,
    filled_qty: float = 0.001,
    last_px: float = 50_000.00,
    qty_precision: int = 3,
):
    """Build a (strategy, terminated_event, order) tuple representing an
    entry order that received one slice fill then terminated. The
    ``order`` is paired into the cache so
    ``_try_finalize_partial_entry`` can read ``order.filled_qty``."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[intended_qty],
        slice_prices=[last_px],
        qty_precision=qty_precision,
    )
    order.apply_slice(
        filled_qty, last_px,
        qty_precision=qty_precision, position_id=events[0].position_id,
    )
    # The terminal event (cancel/expire/reject) shares the SAME coid as
    # the order. Build it explicitly below per-test.
    cache = make_cache_stub(orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    return strategy, order


def test_handle_rejection_partial_fill_routes_through_finalize_partial_skip_cleanup(
    notify_rejection_recorder, monkeypatch
):
    """OrderRejected with ``order.filled_qty > 0`` for a pending entry:
    finalize_partial_on_terminal fires, the rejection hook + notify +
    _cleanup_rejected_entry_position do NOT fire."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    strategy, order = _wire_partial_fill_terminated(
        intended_qty=0.003, filled_qty=0.001,
    )
    coid = order.client_order_id
    rej = make_order_rejected(reason="MARGIN_INSUFFICIENT", client_order_id=coid)
    strategy.register_pending_entry(coid.value, StubEntryMetadata(direction="long"))
    # Strategy-side per-symbol state (mirrors S4-style pre-submit state set).
    strategy._positions = {"BTCUSDT": 50_000.00}
    hook_invocations = []
    strategy._on_entry_rejected = lambda c, **kw: hook_invocations.append(c)

    fill_handlers.handle_rejection(strategy, rej)

    assert len(finalize_calls) == 1
    assert finalize_calls[0]["event"] is rej
    assert finalize_calls[0]["order"] is order
    # zero-fill flow MUST NOT fire on partial route.
    assert hook_invocations == []
    assert notify_rejection_recorder.calls == []
    # Per-symbol state must STAY populated (entry DID happen).
    assert strategy._positions == {"BTCUSDT": 50_000.00}
    # Pending entry context cleared (clear_pending_order after the route).
    assert coid.value not in strategy._pending_entry_ctx


def test_handle_rejection_zero_fill_with_order_in_cache_uses_zero_fill_flow(
    notify_rejection_recorder, monkeypatch
):
    """OrderRejected with ``order.filled_qty == 0`` for a pending entry:
    routing skips finalize_partial; hook + notify fire as before."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    order, events = make_slice_sequence(
        slice_qtys=[0.001], slice_prices=[50_000.00],
    )
    # Order remains at ACCEPTED with filled_qty=0 — terminal happens before any fill.
    assert float(order.filled_qty.as_double()) == 0.0
    cache = make_cache_stub(orders=[order])
    strategy = make_strategy_stub(
        cache=cache, cfg=_StrategyStubCfg(),
    )
    coid = order.client_order_id
    rej = make_order_rejected(reason="POST_ONLY_VIOLATION", client_order_id=coid)
    strategy.register_pending_entry(coid.value, StubEntryMetadata(direction="long"))

    fill_handlers.handle_rejection(strategy, rej)

    assert finalize_calls == []
    assert len(notify_rejection_recorder.calls) == 1


def test_handle_rejection_partial_fill_on_pending_exit_skips_partial_routing(
    notify_rejection_recorder, monkeypatch
):
    """Adversarial: ``order.filled_qty > 0`` but coid is a pending EXIT
    (not entry). Discriminator must NOT route into finalize_partial —
    that helper assumes entry-side metadata + position keying. Exit
    rejection takes the zero-fill flow (hook + notify); the existing
    position stays open and protected by its own metadata + floor."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    strategy, order = _wire_partial_fill_terminated(
        intended_qty=0.002, filled_qty=0.001,
    )
    coid = order.client_order_id
    rej = make_order_rejected(reason="MARGIN_INSUFFICIENT", client_order_id=coid)
    # Register the coid as an EXIT, not entry.
    strategy.register_pending_exit(coid.value, "BTCUSDT")

    fill_handlers.handle_rejection(strategy, rej)

    assert finalize_calls == []
    assert len(notify_rejection_recorder.calls) == 1


def test_handle_rejection_order_denied_skips_partial_routing(
    notify_rejection_recorder, monkeypatch
):
    """OrderDenied is pre-submit by construction (the order never reaches
    the venue). cache.order(coid) returns None — discriminator must
    return False; existing notify_rejection + hook flow runs."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    denied = make_order_denied(reason="PRE_TRADE_RISK_BLOCKED")
    strategy = make_strategy_stub()  # default empty cache
    strategy.register_pending_entry(
        denied.client_order_id.value, StubEntryMetadata(direction="long"),
    )

    fill_handlers.handle_rejection(strategy, denied)

    assert finalize_calls == []
    assert len(notify_rejection_recorder.calls) == 1


def test_handle_cancel_or_expire_partial_fill_routes_through_finalize_partial(
    notify_rejection_recorder, monkeypatch
):
    """OrderCanceled with ``order.filled_qty > 0`` for a pending entry:
    finalize_partial_on_terminal fires; the cleanup (hook +
    _cleanup_rejected_entry_position) does NOT fire. notify_rejection is
    not called on cancel path regardless."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    strategy, order = _wire_partial_fill_terminated()
    coid = order.client_order_id
    cancel = make_order_canceled(client_order_id=coid)
    strategy.register_pending_entry(coid.value, StubEntryMetadata(direction="long"))
    strategy._positions = {"BTCUSDT": 50_000.00}
    hook_invocations = []
    strategy._on_entry_rejected = lambda c, **kw: hook_invocations.append(c)

    fill_handlers.handle_cancel_or_expire(strategy, cancel)

    assert len(finalize_calls) == 1
    assert hook_invocations == []
    assert notify_rejection_recorder.calls == []
    assert strategy._positions == {"BTCUSDT": 50_000.00}
    assert coid.value not in strategy._pending_entry_ctx


def test_handle_cancel_or_expire_partial_fill_on_expire(
    notify_rejection_recorder, monkeypatch
):
    """Same as cancel but for OrderExpired — confirms both terminal types
    share the discriminator routing."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    strategy, order = _wire_partial_fill_terminated()
    coid = order.client_order_id
    expired = make_order_expired(client_order_id=coid)
    strategy.register_pending_entry(coid.value, StubEntryMetadata(direction="long"))

    fill_handlers.handle_cancel_or_expire(strategy, expired)

    assert len(finalize_calls) == 1
    assert finalize_calls[0]["event"] is expired


def test_handle_cancel_or_expire_zero_fill_uses_existing_flow(
    notify_rejection_recorder, monkeypatch
):
    """Sanity: cancel with no fills (filled_qty == 0) skips finalize_partial."""
    finalize_calls = _spy_finalize_partial_on_terminal(monkeypatch)
    order, events = make_slice_sequence(
        slice_qtys=[0.001], slice_prices=[50_000.00],
    )
    cache = make_cache_stub(orders=[order])
    strategy = make_strategy_stub(cache=cache)
    coid = order.client_order_id
    cancel = make_order_canceled(client_order_id=coid)
    strategy.register_pending_entry(coid.value, StubEntryMetadata())

    fill_handlers.handle_cancel_or_expire(strategy, cancel)

    assert finalize_calls == []
    assert coid.value not in strategy._pending_entry_ctx


# -----------------------------------------------------------------------------
# N-13: rejected/canceled entry must clear strategy._positions[canon]
# -----------------------------------------------------------------------------

from dataclasses import dataclass as _dataclass


@_dataclass
class _EntryMetaWithCanon:
    """Mirrors S2/S3/S8 ``_EntryMeta(canon: str, entry_price: float)``."""
    canon: str
    entry_price: float = 50_000.00


def test_n13_rejection_clears_stuck_positions_canon_on_entry_rejection(
    notify_rejection_recorder, caplog
):
    """N-13: an entry order that gets rejected must clear the strategy's
    ``_positions[canon]`` shadow tracker. Otherwise the entry-gate condition
    ``if canon not in self._positions`` blocks all future signals for that
    symbol until either operator force-exit or a phantom hard-stop triggers
    (which can take days, or never)."""
    import logging
    event = make_order_rejected(reason="MARGIN_INSUFFICIENT")
    strategy = make_strategy_stub()
    strategy._positions = {"BTC": 50_000.00, "ETH": 3_000.00}  # noqa: SLF001
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    with caplog.at_level(logging.INFO, logger="strategy_stub"):
        fill_handlers.handle_rejection(strategy, event)

    # BTC popped, ETH untouched, pending context cleared.
    assert strategy._positions == {"ETH": 3_000.00}
    assert strategy._pending_entry_ctx == {}
    assert (
        "event=rejected_entry_shadow_cleared "
        "canon=BTC "
        f"client_order_id={coid} "
        "component=FillHandler "
        "severity=INFO "
        "strategy_id=test_strategy"
    ) in [rec.getMessage() for rec in caplog.records]


def test_n13_rejection_does_not_touch_positions_on_exit_rejection(
    notify_rejection_recorder,
):
    """N-13 negative case: an EXIT order rejection must leave
    ``_positions[canon]`` intact — the live position still exists, the
    strategy just couldn't close it on this attempt."""
    event = make_order_rejected(reason="REDUCE_ONLY_REJECTED")
    strategy = make_strategy_stub()
    strategy._positions = {"BTC": 50_000.00}  # noqa: SLF001
    coid = event.client_order_id.value
    # Register as EXIT, not entry. Entry context stays empty -> no canon
    # lookup -> no shadow-dict cleanup.
    strategy.register_pending_exit(coid, "BTCUSDT")

    fill_handlers.handle_rejection(strategy, event)

    assert strategy._positions == {"BTC": 50_000.00}  # unchanged


def test_n13_cancel_or_expire_clears_stuck_positions_on_entry_cancel(
    notify_rejection_recorder,
):
    """N-13: same cleanup applies to cancel/expire — an entry order that
    cancels or expires before fill must clear ``_positions[canon]``."""
    event = make_order_canceled()
    strategy = make_strategy_stub()
    strategy._positions = {"BTC": 50_000.00}  # noqa: SLF001
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    fill_handlers.handle_cancel_or_expire(strategy, event)

    assert strategy._positions == {}
    assert strategy._pending_entry_ctx == {}


def test_n13_silent_noop_when_strategy_has_no_positions_attr(
    notify_rejection_recorder,
):
    """N-13 defensive: strategies that don't have a ``_positions`` shadow
    dict (e.g. RR-W1-001-migrated strategies relying on NT cache) must not
    crash. Helper is a silent no-op."""
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()  # no _positions attr
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    # Should not raise.
    fill_handlers.handle_rejection(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert not hasattr(strategy, "_positions")


def test_n13_silent_noop_when_metadata_lacks_canon(
    notify_rejection_recorder,
):
    """N-13 defensive: if the entry metadata doesn't have a ``canon``
    attribute (e.g. an older strategy version), the helper must not crash
    and must not touch ``_positions``."""
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()
    strategy._positions = {"BTC": 50_000.00}  # noqa: SLF001
    coid = event.client_order_id.value
    # StubEntryMetadata has no canon field.
    strategy.register_pending_entry(coid, StubEntryMetadata())

    fill_handlers.handle_rejection(strategy, event)

    # _positions untouched because no canon was resolvable.
    assert strategy._positions == {"BTC": 50_000.00}
    assert strategy._pending_entry_ctx == {}


# -----------------------------------------------------------------------------
# P7-E: strategy-side rejected-entry state restoration hook
# -----------------------------------------------------------------------------


def test_p7e_invokes_on_entry_rejected_hook_with_coid_and_reason(
    notify_rejection_recorder
):
    """P7-E: if the strategy exposes ``_on_entry_rejected``, the shared
    rejection handler must invoke it with the rejected coid AND a
    reason kwarg (R1-M2 2026-06-05)."""
    event = make_order_rejected(reason="-4131 PERCENT_PRICE")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    hook_calls = []
    strategy._on_entry_rejected = (  # noqa: SLF001
        lambda c, *, reason="": hook_calls.append((c, reason))
    )

    fill_handlers.handle_rejection(strategy, event)

    assert hook_calls == [(coid, "-4131 PERCENT_PRICE")], (
        f"hook must be called once with (coid, reason); got {hook_calls!r}"
    )
    # Normal cleanup still ran.
    assert strategy._pending_entry_ctx == {}
    assert len(notify_rejection_recorder.calls) == 1


def test_p7e_invokes_hook_via_back_compat_signature_when_kwarg_unsupported(
    notify_rejection_recorder
):
    """R1-M2 back-compat: a strategy implementing the hook with the
    legacy ``(coid)`` signature is detected via signature introspection
    (R2-H1) and called without the kwarg."""
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    legacy_calls = []

    def legacy_hook(coid_arg):
        # No reason kwarg accepted — older impl.
        legacy_calls.append(coid_arg)

    strategy._on_entry_rejected = legacy_hook  # noqa: SLF001

    fill_handlers.handle_rejection(strategy, event)

    assert legacy_calls == [coid], (
        f"legacy hook must still be invoked; got {legacy_calls!r}"
    )


def test_p7e_inner_body_typeerror_does_not_double_invoke_hook(
    notify_rejection_recorder, caplog
):
    """R2-H1 contract: a TypeError raised from INSIDE the hook body must
    NOT trigger the back-compat retry. Pre-R2-H1 code caught TypeError
    blanket and retried hook(coid), producing double-invocation.
    R2-H1 fix: signature introspection runs ONCE before the call;
    inner exceptions land in the generic except branch (single call).
    """
    import logging
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    call_count = [0]

    def hook_with_inner_typeerror(coid_arg, *, reason=""):
        # Modern signature (accepts reason kwarg). Body raises TypeError
        # for an unrelated reason — e.g. a buggy helper invocation.
        call_count[0] += 1
        # Force a TypeError from the body — mimics a hook impl that
        # internally does `self.cfg.foo + None` or similar.
        raise TypeError("simulated inner-body TypeError")

    strategy._on_entry_rejected = hook_with_inner_typeerror  # noqa: SLF001

    with caplog.at_level(logging.WARNING):
        fill_handlers.handle_rejection(strategy, event)

    assert call_count[0] == 1, (
        f"R2-H1 contract: inner-body TypeError must NOT trigger "
        f"back-compat retry; expected single hook invocation, got "
        f"{call_count[0]}"
    )
    # Failure WARN still fires.
    assert (
        "event=entry_failed_hook_exception "
        f"client_order_id={coid} "
        "component=FillHandler "
        "error_code=STATE_RESTORATION_FAILED "
        "error_description=\"simulated inner-body TypeError\" "
        "exception_type=TypeError "
        "reason=ANY "
        "severity=WARNING"
    ) in [rec.getMessage() for rec in caplog.records]


def test_p7e_hook_failure_warn_dedupes_per_exception_class(
    notify_rejection_recorder, caplog
):
    """R2-M2: repeated hook failures with the same exception class produce
    ONE WARN per strategy lifetime, not one per rejection."""
    import logging

    strategy = make_strategy_stub()

    def always_raises(coid_arg, *, reason=""):
        raise RuntimeError("recurring bug")

    strategy._on_entry_rejected = always_raises  # noqa: SLF001

    with caplog.at_level(logging.WARNING):
        for i in range(3):
            event = make_order_rejected(reason=f"reason-{i}")
            coid = event.client_order_id.value
            strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))
            fill_handlers.handle_rejection(strategy, event)

    helper_warns = [
        rec for rec in caplog.records
        if "RuntimeError" in rec.getMessage()
        and "recurring bug" in rec.getMessage()
    ]
    assert len(helper_warns) == 1, (
        f"R2-M2 contract: identical hook failures must dedup to one "
        f"WARN per strategy lifetime; got {len(helper_warns)} "
        f"({[r.getMessage() for r in helper_warns]!r})"
    )


def test_p7e_hook_runs_before_clear_pending_order(notify_rejection_recorder):
    """P7-E contract: the hook runs BEFORE ``clear_pending_order`` so it
    can read the meta via ``_pending_entry_ctx[coid]`` to discover which
    symbol's state to reset. If the order were reversed, the meta would
    be gone by the time the hook runs."""
    event = make_order_rejected(reason="-4131 PERCENT_PRICE")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    meta = _EntryMetaWithCanon(canon="BTC")
    strategy.register_pending_entry(coid, meta)

    observed_meta = []

    def hook(coid_arg, *, reason=""):
        # The meta must still be present in _pending_entry_ctx when the
        # hook fires. If it's already None, clear_pending_order ran first
        # and the contract is broken.
        observed_meta.append(strategy._pending_entry_ctx.get(coid_arg))

    strategy._on_entry_rejected = hook  # noqa: SLF001

    fill_handlers.handle_rejection(strategy, event)

    assert observed_meta == [meta], (
        f"hook must see the meta when it fires; got {observed_meta!r}"
    )
    # Then cleanup ran AFTER the hook.
    assert strategy._pending_entry_ctx == {}


def test_p7e_no_hook_on_strategy_is_silent_noop(notify_rejection_recorder):
    """P7-E defensive: strategies that don't expose ``_on_entry_rejected``
    (e.g. S2/S3/S8/demo whose state pattern doesn't bleed across submits)
    must not crash. The hook lookup is via ``getattr`` so absent attribute
    is a no-op."""
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))
    assert not hasattr(strategy, "_on_entry_rejected")

    # Must not raise.
    fill_handlers.handle_rejection(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert len(notify_rejection_recorder.calls) == 1


def test_p7e_hook_exception_caught_and_rest_of_cleanup_runs(
    notify_rejection_recorder, caplog
):
    """P7-E defensive: a buggy hook implementation must NOT block the
    rest of the rejection cleanup. clear_pending_order + notify_rejection
    must still fire even if the hook raises. The hook exception is
    logged as WARNING for operator visibility."""
    import logging
    event = make_order_rejected(reason="ANY")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    def bad_hook(_coid, *, reason=""):
        raise RuntimeError("simulated hook bug")

    strategy._on_entry_rejected = bad_hook  # noqa: SLF001

    with caplog.at_level(logging.WARNING):
        fill_handlers.handle_rejection(strategy, event)

    # Cleanup STILL ran despite the hook exception.
    assert strategy._pending_entry_ctx == {}
    # notify_rejection STILL fired (operator must see the rejection).
    assert len(notify_rejection_recorder.calls) == 1
    # Operator-visible WARN includes the hook's exception text.
    messages = [rec.getMessage() for rec in caplog.records]
    assert (
        "event=entry_failed_hook_exception "
        f"client_order_id={coid} "
        "component=FillHandler "
        "error_code=STATE_RESTORATION_FAILED "
        "error_description=\"simulated hook bug\" "
        "exception_type=RuntimeError "
        "reason=ANY "
        "severity=WARNING"
    ) in messages
    # R1-M3: a second WARN with the elevated `[P7-E STATE RESTORATION
    # FAILED]` marker fires so log monitoring can flag it. The event's
    # `reason` is frozen on NT-core dataclasses; the elevated WARN line
    # carries the marker instead.
    assert (
        "event=entry_state_restoration_failed "
        f"client_order_id={coid} "
        "component=FillHandler "
        "error_code=STATE_RESTORATION_FAILED "
        "reason=ANY "
        "severity=WARNING "
        "strategy_id=test_strategy"
    ) in messages


def test_p7e_hook_invoked_on_cancel(notify_rejection_recorder):
    """P7-E R1-H1 (2026-06-05): the hook IS invoked on Cancel because
    S4/S5 produce the same phantom state regardless of which failure
    event ends the order. Reason carries the event type name so the
    strategy can discriminate cancel vs reject if it wants to."""
    event = make_order_canceled()
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    hook_calls = []
    strategy._on_entry_rejected = (  # noqa: SLF001
        lambda c, *, reason="": hook_calls.append((c, reason))
    )

    fill_handlers.handle_cancel_or_expire(strategy, event)

    assert hook_calls == [(coid, "OrderCanceled")], (
        f"R1-H1: handle_cancel_or_expire must invoke "
        f"_on_entry_rejected; got {hook_calls!r}"
    )
    # No telegram alert for normal lifecycle.
    assert notify_rejection_recorder.calls == []


def test_p7e_hook_invoked_on_expire(notify_rejection_recorder):
    """P7-E R1-H1: same coverage for OrderExpired (IOC TTL elapsed
    before fill on Binance)."""
    event = make_order_expired()
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    hook_calls = []
    strategy._on_entry_rejected = (  # noqa: SLF001
        lambda c, *, reason="": hook_calls.append((c, reason))
    )

    fill_handlers.handle_cancel_or_expire(strategy, event)

    assert hook_calls == [(coid, "OrderExpired")], (
        f"R1-H1: handle_cancel_or_expire must invoke hook on Expire too; "
        f"got {hook_calls!r}"
    )


# -----------------------------------------------------------------------------
# Audit-driven additions (Phase 1.2 lens C: untested branches + Lens A/B fixes)
# -----------------------------------------------------------------------------

def test_handle_exit_fill_no_metadata_returns_none_no_metadata_source(
    hard_floor_recorder, caplog
):
    """Lens C CRITICAL-1: detach_metadata returns None (post-restart or
    out-of-band exit) -> (None, 'no_metadata') without crashing or PG write."""
    import logging
    fill, _ = make_close_fill_with_position(side=PositionSide.LONG, post_fill_qty=0.0)
    cache = make_cache_stub()  # empty
    strategy = make_strategy_stub(cache=cache)
    # Deliberately no attach_metadata.

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        pnl, source = fill_handlers.handle_exit_fill(strategy, fill)

    assert pnl is None
    assert source == "no_metadata"
    assert strategy._pg.log_trade_close_calls == []
    assert [rec.getMessage() for rec in caplog.records] == [
        (
            "event=exit_fill_metadata_missing "
            f"client_order_id={fill.client_order_id.value} "
            "component=FillHandler "
            "error_code=METADATA_MISSING "
            "event_type=OrderFilled "
            f"instrument_id={fill.instrument_id} "
            f"position_id={fill.position_id.value} "
            "severity=WARNING "
            "strategy_id=test_strategy"
        )
    ]


def test_handle_exit_fill_pg_none_skips_log_trade_close_no_crash(
    hard_floor_recorder
):
    """Lens C CRITICAL-2: handle_exit_fill with strategy._pg=None must not
    crash; PnL still resolved + returned."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG, post_fill_qty=0.0, realized_pnl_usdt=0.50,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache, pg=None)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.attach_metadata(fill.position_id.value, meta)

    pnl, source = fill_handlers.handle_exit_fill(strategy, fill)

    assert pnl == pytest.approx(0.50)
    assert source == "nt_core"
    # No assertion on log_trade_close_calls — strategy._pg is None.


def test_handle_exit_fill_pnl_pct_position_relative_when_no_equity_attr(
    hard_floor_recorder
):
    """Lens C CRITICAL-3 + Lens B fix: when strategy has no _equity,
    pnl_pct uses position-notional relative formula
    (pnl / (entry_price * abs(qty)))."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=1.00,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    # Do NOT set strategy._equity
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.attach_metadata(fill.position_id.value, meta)

    fill_handlers.handle_exit_fill(strategy, fill)

    close_call = strategy._pg.log_trade_close_calls[0]
    # 1.00 USDT / (50000 * 0.001) = 0.02 = 2%
    assert close_call["pnl_pct"] == pytest.approx(0.02)
    assert close_call["pnl_abs"] == pytest.approx(1.00)


def test_handle_exit_fill_pnl_pct_equity_relative_when_strategy_tracks_equity(
    hard_floor_recorder
):
    """Lens B fix: when strategy._equity is set (S6 ATV11 pattern), use
    portfolio-relative pnl_pct = pnl / (equity - pnl) — matches gold
    standard at AdaptiveTrendV11_NT.py:2339."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=1.00,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    strategy._equity = 1000.00  # S6 pattern: strategy maintains portfolio equity
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.attach_metadata(fill.position_id.value, meta)

    fill_handlers.handle_exit_fill(strategy, fill)

    close_call = strategy._pg.log_trade_close_calls[0]
    # S6 formula: 1.00 / (1000 - 1.00) = 1.00 / 999.00 ≈ 0.001001 (~0.1%)
    assert close_call["pnl_pct"] == pytest.approx(1.00 / 999.00)


def test_handle_exit_fill_pnl_pct_equity_minus_pnl_zero_falls_through_to_notional(
    hard_floor_recorder
):
    """Phase-1-closeout boundary pin: when ``strategy._equity == pnl``
    exactly, ``(equity - pnl) == 0`` → the S6 portfolio-relative formula
    would divide by zero, so the code (fill_handlers.py:245) falls through
    to the notional-relative branch.

    Boundary scenario: strategy tracked _equity=1000.00, and a single
    position closed with realized_pnl=1000.00 (wiping out the tracker).
    Expected pnl_pct uses notional = entry_price * |qty| = 50000 * 0.001
    = 50.0; pnl_pct = 1000.0 / 50.0 = 20.0 (the notional-relative
    formula). NOT 0.0 (which would indicate a div-by-zero / silent loss).
    """
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=1000.00,  # exactly equal to _equity below
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    strategy._equity = 1000.00  # boundary: equity == pnl → (equity - pnl) == 0
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.attach_metadata(fill.position_id.value, meta)

    fill_handlers.handle_exit_fill(strategy, fill)

    close_call = strategy._pg.log_trade_close_calls[0]
    # Notional-relative fallback: 1000.0 / (50000 * 0.001) = 1000.0 / 50.0 = 20.0
    assert close_call["pnl_pct"] == pytest.approx(20.0), (
        "equity - pnl == 0 must fall through to notional-relative formula, "
        "not trigger div-by-zero or yield 0.0 (silent loss of pnl_pct signal)"
    )
    assert close_call["pnl_abs"] == pytest.approx(1000.0)


def test_resolve_close_pnl_position_none_in_cache_falls_back_to_shadow(
    hard_floor_recorder
):
    """Lens C ❓: cache.position(pid) returns None (post-restart cache miss).
    With post_fill_qty defaulting to 0.0, takes the FULL exit branch with
    no NT pnl available -> arithmetic_fallback."""
    fill = make_order_filled(
        order_side=OrderSide.SELL,  # closing a LONG = SELL
        last_qty=0.001,
        last_px=51_000.00,
    )
    cache = make_cache_stub()  # Empty — cache.position(pid) returns None
    strategy = make_strategy_stub(cache=cache)
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # No position in cache → post_fill_qty=0.0 → FULL exit branch.
    # No NT pnl → arithmetic_fallback. Shadow: (51000-50000)*0.001*1 = 1.0
    assert source == "arithmetic_fallback"
    assert pnl == pytest.approx(1.0)


def test_handle_entry_fill_record_open_returns_none_propagates_to_caller(
    hard_floor_recorder, monkeypatch
):
    """Lens C HIGH-5: when record_open returns None (PG insert failure,
    e.g. connection drop), handle_entry_fill propagates None — does not
    synthesize a fake row id or hide the failure. Wired through the full
    P7-K final-slice path (FILLED order + open position) so the test
    exercises the production code path, not an early-out branch."""
    rec = _RecordOpenRecorder(return_value=None)
    monkeypatch.setattr(entry_finalize, "record_open", rec)
    monkeypatch.setattr(fill_handlers, "record_open", rec)
    strategy, fill, _ = _wire_single_fill()

    pg_id = fill_handlers.handle_entry_fill(strategy, fill)

    assert pg_id is None
    assert len(rec.calls) == 1  # record_open WAS called; it returned None


def test_handle_entry_fill_invokes_commission_currency_first_fill_check(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Phase 1.4 wiring: handle_entry_fill must call
    check_commission_currency_on_first_fill so the §4.7 HI-5 check fires
    automatically for all SLBT-port strategies without per-strategy L1 wiring.

    Single-fill happy path (final slice) so the commission check runs
    BEFORE the status gate AND the full finalize completes. Verifies the
    one-shot semantic by checking that the sticky
    ``_commission_ccy_checked`` flag is set, AND that a mismatched
    commission currency triggers the ERROR log."""
    import logging
    import types

    from nautilus_trader.model.objects import Currency

    bnb = Currency.from_internal_map("BNB")
    fill, order = make_single_fill_with_filled_order(
        order_side=OrderSide.BUY, last_qty=0.001, last_px=50_000.00,
    )
    # Patch the fill's currency: rebuild a fresh OrderFilled with BNB,
    # then reuse the same coid + position_id so the cached StubOrder still
    # matches via cache.order(coid).
    fill = make_order_filled(
        order_side=OrderSide.BUY,
        last_qty=0.001,
        last_px=50_000.00,
        client_order_id=order.client_order_id,
        position_id=fill.position_id,
        currency=bnb,
    )
    position = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
        avg_px_open=50_000.00, position_id=fill.position_id,
    )
    cache = make_cache_stub(position, orders=[order])
    strategy = make_strategy_stub(cache=cache)
    strategy.cfg = types.SimpleNamespace(
        hard_floor_pct=0.0,
        dry_run=False,
        nui_strategy_id="test_strategy",
        strategy_version="1.0.0",
        settlement_currency="USDT",
    )
    meta = StubEntryMetadata(direction="long", entry_price=50_000.0)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        fill_handlers.handle_entry_fill(strategy, fill)

    # The L2 wiring must have invoked the boot check.
    assert getattr(strategy, "_commission_ccy_checked", False) is True
    # Mismatched currency must have produced the ERROR log.
    assert any("COMMISSION CURRENCY MISMATCH" in r.message for r in caplog.records)


def test_resolve_close_pnl_full_exit_with_meta_entry_price_zero_no_shadow(
    hard_floor_recorder
):
    """Lens A CRITICAL-1+2 fix: when meta.entry_price is 0 (or None), the
    §4.3-aligned impl computes shadow_pnl=None and returns nt_pnl-only
    (or 0.0 if nt_pnl also unavailable). Pre-fix this path crashed or
    produced misleading values."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=1.00,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(cache=cache)
    # Meta with entry_price=0 simulates malformed/post-restart-recovered metadata.
    meta = StubEntryMetadata(direction="long", entry_price=0.0)

    pnl, source = fill_handlers._resolve_close_pnl(strategy, fill, meta)

    # NT pnl available, shadow_pnl=None due to entry_price=0 guard. No
    # divergence check fires (both must be non-None).
    assert pnl == pytest.approx(1.00)
    assert source == "nt_core"
