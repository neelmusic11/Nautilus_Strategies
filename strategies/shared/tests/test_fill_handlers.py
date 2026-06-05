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

from nautilus_trader.model.enums import OrderSide, PositionSide

from strategies.shared import fill_handlers
from strategies.shared.tests._fixtures import (
    StubEntryMetadata,
    make_cache_stub,
    make_close_fill_with_position,
    make_order_canceled,
    make_order_denied,
    make_order_expired,
    make_order_filled,
    make_order_rejected,
    make_position_stub,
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
    monkeypatch.setattr(fill_handlers, "submit_hard_floor_stop", rec.submit)
    monkeypatch.setattr(fill_handlers, "cancel_hard_floor_stop", rec.cancel)
    return rec


@pytest.fixture
def record_open_recorder(monkeypatch):
    rec = _RecordOpenRecorder(return_value=42)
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
    assert any("PnL divergence" in rec.message for rec in caplog.records)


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


# -----------------------------------------------------------------------------
# handle_entry_fill — §4.2 entry-fill handler
# -----------------------------------------------------------------------------

def test_handle_entry_fill_happy_path_attaches_metadata_and_logs_to_pg(
    hard_floor_recorder, record_open_recorder
):
    """Entry fill with pending context: attaches metadata, calls record_open,
    returns PG row id."""
    fill = make_order_filled(order_side=OrderSide.BUY, last_qty=0.001, last_px=50_000.00)
    strategy = make_strategy_stub()
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00, entry_time_ns=1_700_000_000_000_000_000)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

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


def test_handle_entry_fill_no_pending_context_returns_none_and_skips_pg(
    hard_floor_recorder, record_open_recorder
):
    """If no pending entry context for this client_order_id (e.g. a fill for
    an out-of-band or stale order), return None without side effects."""
    fill = make_order_filled()
    strategy = make_strategy_stub()
    # No register_pending_entry call.

    result = fill_handlers.handle_entry_fill(strategy, fill)

    assert result is None
    assert record_open_recorder.calls == []
    assert hard_floor_recorder.submit_calls == []
    assert strategy.get_metadata(fill.position_id.value) is None


def test_handle_entry_fill_submits_hard_floor_when_configured(
    hard_floor_recorder, record_open_recorder
):
    """cfg.hard_floor_pct > 0 -> submit_hard_floor_stop called with correct args."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    fill = make_order_filled(order_side=OrderSide.BUY, last_qty=0.001, last_px=50_000.00)
    strategy = make_strategy_stub(cfg=_StrategyStubCfg(hard_floor_pct=0.15))
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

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
    """cfg.hard_floor_pct == 0 -> no submit_hard_floor_stop call."""
    fill = make_order_filled()
    strategy = make_strategy_stub()  # default cfg has hard_floor_pct=0.0
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert hard_floor_recorder.submit_calls == []


def test_handle_entry_fill_dry_run_passes_dry_run_true_to_record_open(
    hard_floor_recorder, record_open_recorder
):
    """dry_run=True must be propagated to record_open."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    fill = make_order_filled()
    strategy = make_strategy_stub(cfg=_StrategyStubCfg(dry_run=True))
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert record_open_recorder.calls[0]["dry_run"] is True


# -----------------------------------------------------------------------------
# P7-C — hard-floor stop resize-on-each-fill (multi-slice safety)
#
# Audit 2026-06-04 (S4 RalliV1) surfaced two related CRITs:
#   - P7-CRIT-A1: hard-floor stop submitted at intended_qty before first
#     fill, denied by RiskEngine, then re-submitted at first-slice qty
#     only.
#   - P7-CRIT-C2: multi-slice fills only recorded the FIRST slice's qty
#     because ``pop_pending_entry_context`` consumed on first OrderFilled.
# Net result on the audited B trade: 67 of 397 units (17%) had an
# exchange-side catastrophic stop; the other 330 units were unprotected.
# See project_telegram_killswitch_incident_2026_06_04.md §11.3.
#
# The fix in fill_handlers.handle_entry_fill cancels any prior stop for
# this position_key and resubmits a new stop sized to cumulative
# ``cache.position(pid).quantity``. On the first fill the cancel is a
# no-op; on subsequent fills it removes the prior stop before the new one
# is submitted so the venue carries exactly one stop matching current
# position size.
# -----------------------------------------------------------------------------

def test_p7c_first_fill_cancels_then_submits_at_fill_qty_when_cache_empty(
    hard_floor_recorder, record_open_recorder
):
    """First fill with empty cache: cancel is a no-op, submit happens at
    ``last_qty`` (the only signal available). Confirms cancel-then-submit
    ordering and the fill_qty fallback path."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )
    # Default make_strategy_stub provides an empty StubCache where
    # cache.position(pid) returns None.
    strategy = make_strategy_stub(cfg=_StrategyStubCfg(hard_floor_pct=0.15))
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.cancel_calls) == 1
    assert hard_floor_recorder.cancel_calls[0]["position_key"] == fill.instrument_id.symbol.value
    assert len(hard_floor_recorder.submit_calls) == 1
    call = hard_floor_recorder.submit_calls[0]
    assert call["quantity"] == pytest.approx(0.067)
    assert call["position_key"] == fill.instrument_id.symbol.value
    # R1-H2: assertion on cancel-before-submit ordering. A bad
    # implementation that submitted first then cancelled would silently
    # produce zero-protection between the two calls; counts alone don't
    # catch it.
    assert hard_floor_recorder.call_order == ["cancel", "submit"]


def test_p7c_first_fill_uses_cumulative_qty_from_cache_when_available(
    hard_floor_recorder, record_open_recorder
):
    """If the NT cache has already been updated with the first-slice
    quantity before handle_entry_fill is invoked, the stop must be sized
    to the cumulative cache quantity (not the per-fill last_qty)."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from nautilus_trader.model.enums import PositionSide
    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )
    # Cache reports the position at the cumulative size already.
    position = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.397,
        qty_precision=3,
        avg_px_open=0.42,
        position_id=fill.position_id,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.submit_calls) == 1
    assert hard_floor_recorder.submit_calls[0]["quantity"] == pytest.approx(0.397)


def test_p7c_three_slice_sequence_each_fill_resizes_to_cumulative(
    hard_floor_recorder, record_open_recorder
):
    """Reproduces the audited B trade: slice fills 67 / 67 / 263 with
    cumulative position 67 -> 134 -> 397. Each fill must produce one
    cancel + one submit; the final submit must be sized to the full
    cumulative qty 397 (NOT the first-slice 67 which was the audited bug).
    """
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from nautilus_trader.model.enums import PositionSide
    strategy = make_strategy_stub(cfg=_StrategyStubCfg(hard_floor_pct=0.15))
    # The strategy fixture lazy-rebuilds its cache; capture and reassign
    # so the same StubCache is mutated across slices.
    fills_and_cumulative = [
        (67.0, 67.0, 0.420),
        (67.0, 134.0, 0.431),
        (263.0, 397.0, 0.436),
    ]
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    # Slice 1 — drive cache to qty=67 BEFORE handle_entry_fill runs so
    # the cumulative read returns 67.
    for fill_qty, cumulative, fill_px in fills_and_cumulative:
        fill = make_order_filled(
            order_side=OrderSide.BUY,
            last_qty=fill_qty,
            last_px=fill_px,
            qty_precision=0,
            px_precision=3,
            client_order_id=None,  # auto-mint
        )
        position = make_position_stub(
            side=PositionSide.LONG,
            post_fill_qty=cumulative,
            qty_precision=0,
            avg_px_open=0.42,
            position_id=fill.position_id,
        )
        strategy.cache = make_cache_stub(position)
        strategy.register_pending_entry(fill.client_order_id.value, meta)
        fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.cancel_calls) == 3
    assert len(hard_floor_recorder.submit_calls) == 3
    submitted_quantities = [c["quantity"] for c in hard_floor_recorder.submit_calls]
    assert submitted_quantities[0] == pytest.approx(67.0)
    assert submitted_quantities[1] == pytest.approx(134.0)
    # Final submit MUST be sized to full cumulative 397 — the audit
    # discovered a stop sized to 67 protecting only ~17% of the position.
    assert submitted_quantities[2] == pytest.approx(397.0)
    # R1-H2: each slice must cancel BEFORE submit. A bad implementation
    # that submitted first then cancelled would silently leave the
    # position briefly with TWO stops then ZERO stops on each slice.
    assert hard_floor_recorder.call_order == [
        "cancel", "submit",
        "cancel", "submit",
        "cancel", "submit",
    ]


def test_p7c_resize_skipped_when_hard_floor_pct_zero(
    hard_floor_recorder, record_open_recorder
):
    """Regression guard: cfg.hard_floor_pct == 0 must skip both cancel
    and submit. The resize discipline only kicks in when a hard-floor
    stop is actually configured."""
    fill = make_order_filled()
    strategy = make_strategy_stub()  # default cfg has hard_floor_pct=0.0
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert hard_floor_recorder.submit_calls == []
    assert hard_floor_recorder.cancel_calls == []


def test_p7c_falls_back_to_fill_qty_when_cache_position_flat(
    hard_floor_recorder, record_open_recorder
):
    """Defensive path: if the cache returns a position with qty 0 (e.g.
    racy state where an exit fill arrived before this entry-fill handler),
    submit at the per-fill last_qty rather than skipping protection
    entirely."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from nautilus_trader.model.enums import PositionSide
    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )
    position = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.001,  # near-zero (Quantity rejects exactly 0)
        qty_precision=3,
        avg_px_open=0.42,
        position_id=fill.position_id,
    )
    # Manually patch the cached qty to 0 after construction so the
    # fallback branch is exercised.
    from nautilus_trader.model.objects import Quantity
    position.quantity = Quantity(0.0, precision=3)
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.submit_calls) == 1
    # Fell back to fill_qty rather than the cached zero.
    assert hard_floor_recorder.submit_calls[0]["quantity"] == pytest.approx(0.067)


def test_p7c_l1_fills_back_to_fill_qty_when_cached_smaller_than_slice(
    hard_floor_recorder, record_open_recorder
):
    """R1-L1: if the cached qty is STRICTLY LESS than this slice's
    last_qty, the cache must be stale (cumulative qty cannot decrease
    while open). Fall back to the visible per-fill qty rather than
    silently shipping a smaller stop. The old `cached_qty > 0.0` check
    would have accepted a stale 0.001 vs an arriving 0.067 slice."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from nautilus_trader.model.enums import PositionSide
    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )
    # Cache reports a STALE qty smaller than the current slice.
    position = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.020,
        qty_precision=3,
        avg_px_open=0.42,
        position_id=fill.position_id,
    )
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.submit_calls) == 1
    # Fell back to fill_qty (0.067), NOT the stale cached 0.020.
    assert hard_floor_recorder.submit_calls[0]["quantity"] == pytest.approx(0.067)


def test_p7c_m1_cache_exception_logs_warning_once_per_exception_type(
    hard_floor_recorder, record_open_recorder, caplog
):
    """R1-M1: cache.position() raising must emit a one-time WARN log
    so production sees the silent-fallback signal. Subsequent fills
    that trip the same exception type must NOT repeat the WARN.
    """
    import logging
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    # Reset the module-global once-state so this test sees the WARN.
    fill_handlers._FLOOR_CACHE_WARN_FIRED.clear()

    class _ExplodingCache:
        def position(self, _pid):
            raise RuntimeError("simulated cache failure")

    strategy = make_strategy_stub(
        cache=_ExplodingCache(),
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    # Drive 3 fills with the same exception path.
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            fill = make_order_filled(
                order_side=OrderSide.BUY,
                last_qty=0.067,
                last_px=0.42,
            )
            meta = StubEntryMetadata(direction="long", entry_price=0.42)
            strategy.register_pending_entry(fill.client_order_id.value, meta)
            fill_handlers.handle_entry_fill(strategy, fill)

    warn_records = [
        r for r in caplog.records
        if "hard-floor cumulative-qty cache lookup raised" in r.message
    ]
    assert len(warn_records) == 1, (
        f"expected exactly 1 WARN, got {len(warn_records)}: "
        f"{[r.message for r in warn_records]}"
    )
    # All 3 fills still got their stops (defensive fall-back).
    assert len(hard_floor_recorder.submit_calls) == 3
    # Cleanup so other tests aren't affected by leftover state.
    fill_handlers._FLOOR_CACHE_WARN_FIRED.clear()


def test_p7c_m2_quantity_as_double_exception_logs_warning_and_falls_back(
    hard_floor_recorder, record_open_recorder, caplog
):
    """R2-M2 (R2 audit 2026-06-05): the INNER exception path
    (``position.quantity.as_double()`` raising after a successful
    ``cache.position()`` lookup) had zero behavioural coverage. A future
    regression that swapped the inner except for ``pass`` would ship
    silently. This test wires a position whose ``quantity`` property
    raises, asserts exactly one WARN is emitted, and asserts the
    submit falls back to ``fill_qty`` rather than skipping the stop
    entirely."""
    import logging
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    from strategies.shared.tests._fixtures import StubPosition
    from nautilus_trader.model.enums import PositionSide
    fill_handlers._FLOOR_CACHE_WARN_FIRED.clear()

    class _PoisonQuantity:
        def as_double(self):
            raise RuntimeError("simulated quantity contract failure")

    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )
    position = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.397,
        qty_precision=3,
        avg_px_open=0.42,
        position_id=fill.position_id,
    )
    # Replace the well-formed Quantity with the poison object so the
    # inner ``cached_qty = float(position.quantity.as_double())`` raises.
    position.quantity = _PoisonQuantity()
    cache = make_cache_stub(position)
    strategy = make_strategy_stub(
        cache=cache,
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    with caplog.at_level(logging.WARNING):
        fill_handlers.handle_entry_fill(strategy, fill)

    warn_records = [
        r for r in caplog.records
        if "hard-floor cumulative-qty cache lookup raised" in r.message
    ]
    assert len(warn_records) == 1, (
        f"expected exactly 1 WARN, got {len(warn_records)}"
    )
    # Submit still happened — fell back to fill_qty (0.067) rather than
    # skipping protection entirely.
    assert len(hard_floor_recorder.submit_calls) == 1
    assert hard_floor_recorder.submit_calls[0]["quantity"] == pytest.approx(0.067)
    fill_handlers._FLOOR_CACHE_WARN_FIRED.clear()


def test_p7c_falls_back_to_fill_qty_when_cache_raises(
    hard_floor_recorder, record_open_recorder
):
    """Defensive path: cache.position(pid) raising (e.g. stale id, race
    during shutdown) must not break the protection submit; fall back to
    per-fill last_qty so the floor still exists."""
    from strategies.shared.tests._fixtures import _StrategyStubCfg
    fill = make_order_filled(
        order_side=OrderSide.BUY, last_qty=0.067, last_px=0.42,
    )

    class _ExplodingCache:
        def position(self, _pid):
            raise RuntimeError("simulated cache failure")

    strategy = make_strategy_stub(
        cache=_ExplodingCache(),
        cfg=_StrategyStubCfg(hard_floor_pct=0.15),
    )
    meta = StubEntryMetadata(direction="long", entry_price=0.42)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    fill_handlers.handle_entry_fill(strategy, fill)

    assert len(hard_floor_recorder.submit_calls) == 1
    assert hard_floor_recorder.submit_calls[0]["quantity"] == pytest.approx(0.067)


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

def test_handle_rejection_clears_pending_and_notifies(notify_rejection_recorder):
    """OrderRejected: clear pending entry + exit, call notify_rejection."""
    event = make_order_rejected(reason="MARGIN_INSUFFICIENT")
    strategy = make_strategy_stub()
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, StubEntryMetadata())
    strategy.register_pending_exit(coid, "BTCUSDT")

    fill_handlers.handle_rejection(strategy, event)

    # Pending dicts cleared
    assert strategy._pending_entry_ctx == {}
    assert strategy._pending_exit_ctx == {}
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
    notify_rejection_recorder
):
    """OrderCanceled / OrderExpired clear pending state but DO NOT call
    notify_rejection (cancel/expire are normal lifecycle, not failures)."""
    event = make_order_canceled()
    strategy = make_strategy_stub()
    strategy.register_pending_entry(event.client_order_id.value, StubEntryMetadata())
    strategy.register_pending_exit(event.client_order_id.value, "BTCUSDT")

    fill_handlers.handle_cancel_or_expire(strategy, event)

    assert strategy._pending_entry_ctx == {}
    assert strategy._pending_exit_ctx == {}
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
# N-13: rejected/canceled entry must clear strategy._positions[canon]
# -----------------------------------------------------------------------------

from dataclasses import dataclass as _dataclass


@_dataclass
class _EntryMetaWithCanon:
    """Mirrors S2/S3/S8 ``_EntryMeta(canon: str, entry_price: float)``."""
    canon: str
    entry_price: float = 50_000.00


def test_n13_rejection_clears_stuck_positions_canon_on_entry_rejection(
    notify_rejection_recorder,
):
    """N-13: an entry order that gets rejected must clear the strategy's
    ``_positions[canon]`` shadow tracker. Otherwise the entry-gate condition
    ``if canon not in self._positions`` blocks all future signals for that
    symbol until either operator force-exit or a phantom hard-stop triggers
    (which can take days, or never)."""
    event = make_order_rejected(reason="MARGIN_INSUFFICIENT")
    strategy = make_strategy_stub()
    strategy._positions = {"BTC": 50_000.00, "ETH": 3_000.00}  # noqa: SLF001
    coid = event.client_order_id.value
    strategy.register_pending_entry(coid, _EntryMetaWithCanon(canon="BTC"))

    fill_handlers.handle_rejection(strategy, event)

    # BTC popped, ETH untouched, pending context cleared.
    assert strategy._positions == {"ETH": 3_000.00}
    assert strategy._pending_entry_ctx == {}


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
    p7e_warns = [
        rec for rec in caplog.records
        if "[P7-E]" in rec.getMessage() and "TypeError" in rec.getMessage()
    ]
    assert p7e_warns, (
        f"expected a hook-failure WARN; captured "
        f"{[r.getMessage() for r in caplog.records]}"
    )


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
    p7e_warns = [
        rec for rec in caplog.records
        if "[P7-E]" in rec.getMessage()
        and "simulated hook bug" in rec.getMessage()
    ]
    assert p7e_warns, (
        f"expected a P7-E hook-failure WARN; captured "
        f"{[rec.getMessage() for rec in caplog.records]}"
    )
    # R1-M3: a second WARN with the elevated `[P7-E STATE RESTORATION
    # FAILED]` marker fires so log monitoring can flag it. The event's
    # `reason` is frozen on NT-core dataclasses; the elevated WARN line
    # carries the marker instead.
    elevated_warns = [
        rec for rec in caplog.records
        if "[P7-E STATE RESTORATION FAILED]" in rec.getMessage()
    ]
    assert elevated_warns, (
        f"R1-M3 contract: expected an elevated WARN with "
        f"`[P7-E STATE RESTORATION FAILED]` marker; captured "
        f"{[rec.getMessage() for rec in caplog.records]}"
    )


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
    hard_floor_recorder
):
    """Lens C CRITICAL-1: detach_metadata returns None (post-restart or
    out-of-band exit) -> (None, 'no_metadata') without crashing or PG write."""
    fill, _ = make_close_fill_with_position(side=PositionSide.LONG, post_fill_qty=0.0)
    cache = make_cache_stub()  # empty
    strategy = make_strategy_stub(cache=cache)
    # Deliberately no attach_metadata.

    pnl, source = fill_handlers.handle_exit_fill(strategy, fill)

    assert pnl is None
    assert source == "no_metadata"
    assert strategy._pg.log_trade_close_calls == []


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
    synthesize a fake row id or hide the failure."""
    rec = _RecordOpenRecorder(return_value=None)
    monkeypatch.setattr(fill_handlers, "record_open", rec)
    fill = make_order_filled()
    strategy = make_strategy_stub()
    meta = StubEntryMetadata(direction="long", entry_price=50_000.00)
    strategy.register_pending_entry(fill.client_order_id.value, meta)

    pg_id = fill_handlers.handle_entry_fill(strategy, fill)

    assert pg_id is None
    assert len(rec.calls) == 1  # record_open WAS called; it returned None


def test_handle_entry_fill_invokes_commission_currency_first_fill_check(
    hard_floor_recorder, record_open_recorder, caplog
):
    """Phase 1.4 wiring: handle_entry_fill must call
    check_commission_currency_on_first_fill so the §4.7 HI-5 check fires
    automatically for all SLBT-port strategies without per-strategy L1 wiring.

    Verifies the one-shot semantic by checking that the sticky
    _commission_ccy_checked flag is set after a single fill, AND that a
    mismatched commission currency triggers the ERROR log."""
    import logging
    import types

    from nautilus_trader.model.objects import Currency

    bnb = Currency.from_internal_map("BNB")
    fill = make_order_filled(order_side=OrderSide.BUY, currency=bnb)
    strategy = make_strategy_stub()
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
