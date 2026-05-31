"""Phase 3b — verify SL-11 registers pending entry/exit context at the
submit sites so L1 hook dispatch (Phase 3a PG-5+PG-7, commit 14da0a5)
actually drives L2 fill_handlers.

Per SLBT plan §5.1 (SL-11 inherits via §5.2) + STRATEGY_DEVELOPMENT_
GUIDE.md §5 "Submitting an entry order" + "Submitting an exit order".

Until this lands, the L1 hooks shipped in PG-5/PG-7 dispatched correctly
but L2 helpers no-oped on the missing pending state per fill_handlers.py
:225-230. Phase 3b closes that gap.

Three target changes:

1. **S5EntryMetadata augmented** with L2-required fields:
   - direction (read by ``_resolve_close_pnl`` at fill_handlers.py:79)
   - entry_price (read by ``_resolve_close_pnl`` at lines 88, 100 +
     ``handle_exit_fill`` at line 248 for pnl_pct fallback)
   - entry_time_ns (read by ``handle_exit_fill`` at line 237 via getattr
     with fallback to event.ts_event)

2. **_open_position** builds the order BEFORE submit, captures the
   client_order_id, builds an S5EntryMetadata with the new fields, and
   calls ``self.register_pending_entry(coid, meta)`` BEFORE
   ``self.submit_order(order, position_id=pid)``.

3. **_close_position** switches from the NT ``self.close_position(
   position)`` helper (which mints the close order internally and
   gives the strategy no handle on the coid) to the explicit pattern
   used by live S11 NS4DCA at Newstrategy4dcaCTL_NT_Futures.py:1218-
   1233: build a market(reduce_only=True) order, capture coid, call
   ``self.register_pending_exit(coid, symbol)``, then
   ``self.submit_order(order, position_id=pid)``.

Test boundaries:
  - Functional: S5EntryMetadata round-trip (to_dict/from_dict) includes
    the 3 new fields. Defaults are correct for the SL-11 long-only path.
  - Inspect-based wiring: _open_position / _close_position source
    contains the right call sites. Inspect tests are brittle but pin the
    integration without requiring full NT engine wiring (cache /
    order_factory are Cython properties not stubbable on __new__
    instances).
"""
from __future__ import annotations

import inspect

import pytest

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    S5EntryMetadata,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)


# ---------------------------------------------------------------------------
# S5EntryMetadata schema — Phase 3b augmentation for L2 compatibility
# ---------------------------------------------------------------------------

def test_s5_entry_metadata_has_direction_field():
    """L2 ``_resolve_close_pnl`` at fill_handlers.py:79 reads
    ``meta.direction`` directly (not via getattr) — direct attribute
    access. SL-11 is long-only so the default must be \"long\"."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "direction"), (
        "S5EntryMetadata must have a 'direction' field so L2 "
        "_resolve_close_pnl at fill_handlers.py:79 doesn't AttributeError "
        "on exit fills."
    )
    assert meta.direction == "long", (
        "SL-11 is long-only futures; default direction must be 'long'"
    )


def test_s5_entry_metadata_has_entry_price_field():
    """L2 ``_resolve_close_pnl`` at fill_handlers.py:88+100 and
    ``handle_exit_fill`` at line 248 read ``meta.entry_price`` directly
    for hybrid PnL resolution and pnl_pct fallback."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "entry_price"), (
        "S5EntryMetadata must have an 'entry_price' field — L2 reads it "
        "directly at fill_handlers.py:88+100+248."
    )
    assert isinstance(meta.entry_price, float)


def test_s5_entry_metadata_has_entry_time_ns_field():
    """L2 ``handle_exit_fill`` at line 237 reads
    ``getattr(meta, 'entry_time_ns', 0) or event.ts_event``. The
    explicit field lets the strategy stamp the entry timestamp at
    register-pending time rather than inferring at exit time."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "entry_time_ns"), (
        "S5EntryMetadata must have 'entry_time_ns' so log_trade_close "
        "writes the correct entry timestamp via the strategy-stamped "
        "value rather than falling back to event.ts_event."
    )
    assert isinstance(meta.entry_time_ns, int)


def test_s5_entry_metadata_to_dict_includes_new_fields():
    """The to_dict() serialiser must include all 3 new fields so
    on_save / on_load preserves them across container restart."""
    meta = S5EntryMetadata(
        entry_tag="dca_dip",
        peak_price=100.0,
        size_usdt=1_000.0,
        entry_bar_count=42,
        direction="long",
        entry_price=99.5,
        entry_time_ns=1_700_000_000_000_000_000,
    )
    d = meta.to_dict()
    assert d["direction"] == "long"
    assert d["entry_price"] == 99.5
    assert d["entry_time_ns"] == 1_700_000_000_000_000_000


def test_s5_entry_metadata_from_dict_restores_new_fields():
    """Round-trip: from_dict() must restore the 3 new fields."""
    d = {
        "entry_tag": "dca_dip",
        "peak_price": 100.0,
        "size_usdt": 1_000.0,
        "entry_bar_count": 42,
        "direction": "long",
        "entry_price": 99.5,
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S5EntryMetadata.from_dict(d)
    assert meta.direction == "long"
    assert meta.entry_price == pytest.approx(99.5)
    assert meta.entry_time_ns == 1_700_000_000_000_000_000


def test_s5_entry_metadata_from_dict_back_compat_for_missing_new_fields():
    """on_load of a pre-Phase-3b saved state (missing new fields) must
    still restore — defaults applied. Prevents container-restart breakage
    when an old on_save state is loaded by a new container."""
    old_state = {
        "entry_tag": "legacy_entry",
        "peak_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
        # NEW fields absent — pre-Phase-3b on_save format
    }
    meta = S5EntryMetadata.from_dict(old_state)
    assert meta.entry_tag == "legacy_entry"
    assert meta.direction == "long", "default applied for legacy state"
    assert meta.entry_price == 0.0
    assert meta.entry_time_ns == 0


# ---------------------------------------------------------------------------
# _open_position wiring — register_pending_entry before submit_order
# ---------------------------------------------------------------------------

def test_open_position_source_calls_register_pending_entry():
    """The live-path _open_position must call ``self.register_pending_entry(
    coid, meta)`` so PG-5 L1 dispatch lands in L2 handle_entry_fill
    rather than no-opping on empty pending dict."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    assert "register_pending_entry" in src, (
        "Phase 3b: _open_position must call self.register_pending_entry("
        "coid, meta) BEFORE self.submit_order(...). Without this, the "
        "Phase 3a PG-5 L1 hook dispatch lands in L2 handle_entry_fill "
        "but pop_pending_entry_context returns None (fill_handlers.py:"
        "133-139), and the entry never reaches PG."
    )


def test_open_position_source_registers_before_submit():
    """Ordering: register_pending_entry MUST come BEFORE submit_order in
    source order. Otherwise the fill event could arrive (synchronously
    in some test paths or fast venues) before the pending dict is
    populated, causing the L1 dispatch to no-op."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    reg_idx = src.find("register_pending_entry")
    sub_idx = src.find("submit_order")
    assert reg_idx != -1, "register_pending_entry call missing"
    assert sub_idx != -1, "submit_order call missing"
    assert reg_idx < sub_idx, (
        "register_pending_entry MUST appear before submit_order in source. "
        "Otherwise a fast/synchronous fill could arrive before the pending "
        "dict is populated."
    )


def test_open_position_source_constructs_metadata_with_l2_fields():
    """The pending-entry metadata must be built with the L2-required
    fields (direction, entry_price, entry_time_ns) so L2 handle_exit_fill
    can resolve hybrid PnL at close time."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    assert "direction=" in src or '"direction"' in src, (
        "_open_position must build S5EntryMetadata with explicit "
        "direction= kwarg (or equivalent) so L2 _resolve_close_pnl can "
        "read meta.direction at exit time."
    )
    assert "entry_price=" in src or "entry_price =" in src, (
        "_open_position must set entry_price on the pending metadata"
    )


# ---------------------------------------------------------------------------
# _close_position wiring — switch to explicit market(reduce_only) +
# register_pending_exit (matches live S11 NS4DCA pattern at
# Newstrategy4dcaCTL_NT_Futures.py:1218-1233)
# ---------------------------------------------------------------------------

def test_close_position_source_calls_register_pending_exit():
    """The live-path _close_position must call ``self.register_pending_exit
    (coid, symbol)`` so PG-5 L1 dispatch lands in L2 handle_exit_fill —
    same rationale as the entry side."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "register_pending_exit" in src, (
        "Phase 3b: _close_position must call self.register_pending_exit("
        "coid, symbol) BEFORE self.submit_order(...). Without this, the "
        "Phase 3a PG-5 L1 hook dispatch lands in L2 handle_exit_fill "
        "but the no-metadata branch fires (fill_handlers.py:223-229), "
        "and the close never updates live_trades to status='closed'."
    )


def test_close_position_source_uses_explicit_reduce_only_market_order():
    """Per STRATEGY_DEVELOPMENT_GUIDE.md §5 + live S11 NS4DCA pattern:
    use ``self.order_factory.market(..., reduce_only=True)`` so we get
    the coid for register_pending_exit. NT's ``self.close_position(
    position)`` helper mints the close order internally — operator
    loses the handle, can't wire pending state."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "order_factory.market" in src, (
        "Phase 3b: _close_position must use self.order_factory.market(..., "
        "reduce_only=True) to build the close order explicitly so the "
        "client_order_id is available for register_pending_exit. "
        "self.close_position(position) — the NT helper — mints the close "
        "order internally and loses the coid."
    )
    assert "reduce_only=True" in src, (
        "perp futures close: reduce_only=True is mandatory so the close "
        "order doesn't accidentally open an opposite-side position if NT "
        "thinks the long is already flat."
    )


def test_close_position_source_no_longer_calls_nt_close_position_helper():
    """The NT ``self.close_position(position)`` helper is REPLACED by the
    explicit market(reduce_only=True) pattern in Phase 3b. Calling it in
    parallel would double-close the position (one explicit order + one
    NT-helper-minted order)."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "self.close_position(" not in src, (
        "Phase 3b: _close_position must NOT call the NT helper "
        "self.close_position(...) — it's replaced by the explicit "
        "order_factory.market(reduce_only=True) pattern. Keeping both "
        "would double-close (one explicit + one NT-minted)."
    )


def test_close_position_source_registers_pending_exit_before_submit():
    """Ordering: register_pending_exit MUST come BEFORE submit_order in
    source order — same race protection as the entry side."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    reg_idx = src.find("register_pending_exit")
    sub_idx = src.find("submit_order")
    if reg_idx == -1 or sub_idx == -1:
        pytest.skip("Wiring not yet present; covered by other tests")
    assert reg_idx < sub_idx, (
        "register_pending_exit MUST appear before submit_order in source"
    )
