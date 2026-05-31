"""Phase 3c — SL-08 Phase-3b pending-state registration at submit sites.

Mirrors strategies/S5/.../tests/test_pending_state_registration.py with
SL-08 class names. S4EntryMetadata already has entry_price; adds direction
and entry_time_ns for L2 _resolve_close_pnl / handle_exit_fill compat.

Per SLBT plan §5.1 + STRATEGY_DEVELOPMENT_GUIDE.md §5.
"""
from __future__ import annotations

import inspect

import pytest

from strategies.S4.S4_RalliV1_Binance.core.config import S4EntryMetadata
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy


# ---------------------------------------------------------------------------
# S4EntryMetadata schema — Phase 3b augmentation
# ---------------------------------------------------------------------------

def test_s4_entry_metadata_has_direction_field():
    """L2 _resolve_close_pnl reads meta.direction directly. SL-08 is
    long-only futures so default must be 'long'."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "direction"), (
        "S4EntryMetadata must have a 'direction' field so L2 "
        "_resolve_close_pnl doesn't AttributeError on exit fills."
    )
    assert meta.direction == "long", (
        "SL-08 is long-only futures; default direction must be 'long'"
    )


def test_s4_entry_metadata_has_entry_price_field():
    """L2 fill_handlers reads meta.entry_price directly."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "entry_price")
    assert isinstance(meta.entry_price, float)


def test_s4_entry_metadata_has_entry_time_ns_field():
    """L2 handle_exit_fill reads getattr(meta, 'entry_time_ns', 0)."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "entry_time_ns"), (
        "S4EntryMetadata must have 'entry_time_ns' so log_trade_close "
        "writes the correct entry timestamp."
    )
    assert isinstance(meta.entry_time_ns, int)


def test_s4_entry_metadata_to_dict_includes_all_fields():
    """to_dict() must include direction and entry_time_ns."""
    meta = S4EntryMetadata(
        entry_tag="A1",
        entry_price=99.5,
        size_usdt=1_000.0,
        entry_bar_count=42,
        direction="long",
        entry_time_ns=1_700_000_000_000_000_000,
    )
    d = meta.to_dict()
    assert d["direction"] == "long"
    assert d["entry_time_ns"] == 1_700_000_000_000_000_000


def test_s4_entry_metadata_from_dict_restores_new_fields():
    """Round-trip: from_dict restores direction and entry_time_ns."""
    d = {
        "entry_tag": "B2",
        "entry_price": 99.5,
        "size_usdt": 1_000.0,
        "entry_bar_count": 42,
        "direction": "long",
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S4EntryMetadata.from_dict(d)
    assert meta.direction == "long"
    assert meta.entry_time_ns == 1_700_000_000_000_000_000


def test_s4_entry_metadata_from_dict_back_compat_for_missing_fields():
    """Pre-Phase-3b on_save state missing new fields must still restore."""
    old_state = {
        "entry_tag": "legacy",
        "entry_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
    }
    meta = S4EntryMetadata.from_dict(old_state)
    assert meta.entry_tag == "legacy"
    assert meta.direction == "long", "default applied for legacy state"
    assert meta.entry_time_ns == 0


# ---------------------------------------------------------------------------
# _open_position wiring — register_pending_entry before submit_order
# ---------------------------------------------------------------------------

def test_open_position_source_calls_register_pending_entry():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    assert "register_pending_entry" in src, (
        "Phase 3b: _open_position must call self.register_pending_entry("
        "coid, meta) BEFORE self.submit_order(...)."
    )


def test_open_position_source_registers_before_submit():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    reg_idx = src.find("register_pending_entry")
    sub_idx = src.find("submit_order")
    assert reg_idx != -1, "register_pending_entry call missing"
    assert sub_idx != -1, "submit_order call missing"
    assert reg_idx < sub_idx, (
        "register_pending_entry MUST appear before submit_order in source"
    )


def test_open_position_source_constructs_metadata_with_l2_fields():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    assert "direction=" in src or '"direction"' in src, (
        "_open_position must build S4EntryMetadata with direction= kwarg"
    )
    assert "entry_time_ns=" in src or "entry_time_ns =" in src, (
        "_open_position must set entry_time_ns on the pending metadata"
    )


# ---------------------------------------------------------------------------
# _close_position wiring — explicit reduce_only market order
# ---------------------------------------------------------------------------

def test_close_position_source_calls_register_pending_exit():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "register_pending_exit" in src, (
        "Phase 3b: _close_position must call self.register_pending_exit("
        "coid, symbol) BEFORE self.submit_order(...)."
    )


def test_close_position_source_uses_explicit_reduce_only_market_order():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "order_factory.market" in src, (
        "Phase 3b: _close_position must use self.order_factory.market(..., "
        "reduce_only=True) to get the coid for register_pending_exit."
    )
    assert "reduce_only=True" in src, (
        "perp futures close: reduce_only=True is mandatory"
    )


def test_close_position_source_no_longer_calls_nt_close_position_helper():
    """The NT self.close_position(position) helper is replaced."""
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "self.close_position(" not in src, (
        "Phase 3b: _close_position must NOT call NT helper self.close_position("
        "). It's replaced by order_factory.market(reduce_only=True)."
    )


def test_close_position_source_registers_pending_exit_before_submit():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    reg_idx = src.find("register_pending_exit")
    sub_idx = src.find("submit_order")
    if reg_idx == -1 or sub_idx == -1:
        pytest.skip("Wiring not yet present; covered by other tests")
    assert reg_idx < sub_idx, (
        "register_pending_exit MUST appear before submit_order in source"
    )
