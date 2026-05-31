"""Smoke tests for strategies.shared.tests._fixtures factories.

Phase 1.1 of the SLBT Gate-3 Remediation workstream
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md sec 7 + sec A.1 finding ME-15).

Verifies each factory returns a real NT-core event/object (not a Mock)
with expected field types and HEDGING-correct PositionId suffix.

These factories themselves are exercised end-to-end by the L2 tests
(test_fill_handlers.py) once Phase 1.2 lands; this file is the
isolated smoke check that the helpers behave per their contract.
"""
from __future__ import annotations

import pytest

from nautilus_trader.model.enums import (
    LiquiditySide,
    OrderSide,
    OrderType,
    PositionSide,
)
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import ClientOrderId, PositionId, TradeId
from nautilus_trader.model.objects import Money, Quantity

from strategies.shared.tests._fixtures import (
    DEFAULT_ACCOUNT_ID,
    DEFAULT_INSTRUMENT_ID,
    DEFAULT_STRATEGY_ID,
    DEFAULT_TRADER_ID,
    DEFAULT_VENUE_ORDER_ID,
    USDT,
    StubCache,
    StubPosition,
    _default_position_id,
    make_cache_stub,
    make_close_fill_with_position,
    make_order_canceled,
    make_order_denied,
    make_order_expired,
    make_order_filled,
    make_order_rejected,
    make_position_stub,
)


# -----------------------------------------------------------------------------
# make_order_filled
# -----------------------------------------------------------------------------

def test_make_order_filled_default_returns_real_orderfilled():
    f = make_order_filled()
    assert isinstance(f, OrderFilled)
    assert f.order_side == OrderSide.BUY
    assert f.order_type == OrderType.MARKET
    assert f.liquidity_side == LiquiditySide.TAKER
    assert f.last_qty.as_double() == pytest.approx(0.001)
    assert f.last_px.as_double() == pytest.approx(50_000.00)
    assert f.commission.currency == USDT
    assert f.commission.as_double() == pytest.approx(0.025)
    assert f.instrument_id == DEFAULT_INSTRUMENT_ID


def test_make_order_filled_buy_default_position_id_is_long_suffixed():
    """BUY default must mint a HEDGING-LONG-suffixed PositionId for
    Binance adapter compliance (see strategies/shared/position_id.py)."""
    f = make_order_filled(order_side=OrderSide.BUY)
    assert f.position_id is not None
    assert f.position_id.value.endswith("-LONG")


def test_make_order_filled_sell_default_position_id_is_short_suffixed():
    f = make_order_filled(order_side=OrderSide.SELL)
    assert f.position_id is not None
    assert f.position_id.value.endswith("-SHORT")


def test_make_order_filled_overrides_take_precedence():
    custom_pid = PositionId("CUSTOM-1-LONG")
    f = make_order_filled(
        order_side=OrderSide.BUY,
        last_qty=0.5,
        last_px=60_000.00,
        commission_usdt=1.50,
        position_id=custom_pid,
    )
    assert f.last_qty.as_double() == pytest.approx(0.5)
    assert f.last_px.as_double() == pytest.approx(60_000.00)
    assert f.commission.as_double() == pytest.approx(1.50)
    assert f.position_id == custom_pid


def test_make_order_filled_rejects_zero_qty():
    """OrderFilled.__init__ enforces Condition.positive_int(last_qty._mem.raw)
    at order.pyx:4594 — the factory must surface that ValueError."""
    with pytest.raises(ValueError):
        make_order_filled(last_qty=0.0)


def test_make_order_filled_yields_unique_client_order_ids_within_test():
    """Repeated factory calls within one test must yield unique
    client_order_ids so events can be distinguished by L2 dedup logic."""
    a = make_order_filled()
    b = make_order_filled()
    assert a.client_order_id != b.client_order_id
    assert a.trade_id != b.trade_id


# -----------------------------------------------------------------------------
# Other event factories
# -----------------------------------------------------------------------------

def test_make_order_rejected_returns_real_event_with_full_field_set():
    """Audit LEGIT 1: assert on every required NT-core field, not just type."""
    e = make_order_rejected(reason="MARGIN_INSUFFICIENT")
    assert isinstance(e, OrderRejected)
    assert e.reason == "MARGIN_INSUFFICIENT"
    assert e.trader_id == DEFAULT_TRADER_ID
    assert e.strategy_id == DEFAULT_STRATEGY_ID
    assert e.instrument_id == DEFAULT_INSTRUMENT_ID
    assert e.account_id == DEFAULT_ACCOUNT_ID
    assert e.client_order_id is not None  # auto-minted
    assert e.due_post_only is False  # default


def test_make_order_canceled_returns_real_event_with_full_field_set():
    """Audit LEGIT 1: assert on every required NT-core field, not just type."""
    e = make_order_canceled()
    assert isinstance(e, OrderCanceled)
    assert e.trader_id == DEFAULT_TRADER_ID
    assert e.strategy_id == DEFAULT_STRATEGY_ID
    assert e.instrument_id == DEFAULT_INSTRUMENT_ID
    assert e.account_id == DEFAULT_ACCOUNT_ID
    assert e.venue_order_id == DEFAULT_VENUE_ORDER_ID
    assert e.client_order_id is not None  # auto-minted


def test_make_order_canceled_accepts_none_optional_fields():
    """OrderCanceled constructor allows venue_order_id and account_id None
    (order.pyx:2291-2292) — verify factory honors nullability."""
    e = make_order_canceled(venue_order_id=None, account_id=None)
    assert e.venue_order_id is None
    assert e.account_id is None


def test_make_order_expired_returns_real_event_with_full_field_set():
    """Audit LEGIT 1: same field-rigor as OrderCanceled."""
    e = make_order_expired()
    assert isinstance(e, OrderExpired)
    assert e.trader_id == DEFAULT_TRADER_ID
    assert e.strategy_id == DEFAULT_STRATEGY_ID
    assert e.instrument_id == DEFAULT_INSTRUMENT_ID
    assert e.account_id == DEFAULT_ACCOUNT_ID
    assert e.venue_order_id == DEFAULT_VENUE_ORDER_ID
    assert e.client_order_id is not None


def test_make_order_denied_returns_real_event_with_full_field_set():
    """Audit LEGIT 1: assert reason AND identity fields. OrderDenied has
    no account_id (pre-submit denial — order.pyx:663-682)."""
    e = make_order_denied(reason="PRE_TRADE_RISK_BLOCKED")
    assert isinstance(e, OrderDenied)
    assert e.reason == "PRE_TRADE_RISK_BLOCKED"
    assert e.trader_id == DEFAULT_TRADER_ID
    assert e.strategy_id == DEFAULT_STRATEGY_ID
    assert e.instrument_id == DEFAULT_INSTRUMENT_ID
    assert e.client_order_id is not None
    # OrderDenied has no account_id attribute by NT-core constructor design.
    assert not hasattr(e, "account_id") or e.account_id is None  # tolerate either


# -----------------------------------------------------------------------------
# StubPosition / make_position_stub
# -----------------------------------------------------------------------------

def test_make_position_stub_partial_exit_branch():
    """post_fill_qty > 0 simulates partial-exit cache state where NT-core's
    realized_pnl stays 0 until FLAT (sec 4.3 hybrid PnL contract)."""
    p = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0005,
        qty_precision=4,
        avg_px_open=50_000.00,
        realized_pnl_usdt=None,
    )
    assert isinstance(p, StubPosition)
    assert p.quantity.as_double() == pytest.approx(0.0005)
    assert p.realized_pnl is None
    assert p.id.value.endswith("-LONG")


def test_make_position_stub_full_exit_branch():
    """post_fill_qty == 0 with realized_pnl set simulates FLAT-close cache
    state where L2 reads NT-core realized_pnl as primary."""
    p = make_position_stub(
        side=PositionSide.SHORT,
        post_fill_qty=0.0,
        avg_px_open=50_000.00,
        realized_pnl_usdt=12.34,
    )
    assert p.quantity.as_double() == 0.0
    assert isinstance(p.realized_pnl, Money)
    assert p.realized_pnl.as_double() == pytest.approx(12.34)
    assert p.realized_pnl.currency == USDT
    assert p.id.value.endswith("-SHORT")


def test_make_position_stub_rejects_flat_side():
    """HEDGING PositionId requires LONG or SHORT — FLAT is invalid."""
    with pytest.raises(ValueError):
        make_position_stub(side=PositionSide.FLAT)


def test_make_position_stub_quantity_exposes_as_double_for_l2():
    """L2 _resolve_close_pnl reads position.quantity.as_double() — verify
    the stub's Quantity carries that interface."""
    p = make_position_stub(side=PositionSide.LONG, post_fill_qty=0.123, qty_precision=3)
    assert hasattr(p.quantity, "as_double")
    assert isinstance(p.quantity.as_double(), float)


def test_make_position_stub_realized_pnl_exposes_as_double_for_l2():
    """L2 _resolve_close_pnl reads position.realized_pnl.as_double() when
    not None — verify the stub's Money carries that interface."""
    p = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=-7.5,
    )
    assert hasattr(p.realized_pnl, "as_double")
    assert p.realized_pnl.as_double() == pytest.approx(-7.5)


# -----------------------------------------------------------------------------
# Audit LEGIT 5 — StubPosition.ts_opened (S11-style entry_time_ns fallback)
# -----------------------------------------------------------------------------

def test_make_position_stub_carries_ts_opened_for_s11_pattern():
    """S11 reads nt_pos.ts_opened in log_trade_close at
    Newstrategy4dcaCTL_NT.py:1369 — stub must round-trip the field for
    SLBT ports that fall back to cache when metadata is missing."""
    p = make_position_stub(side=PositionSide.LONG, ts_opened=1_700_000_000_000_000_000)
    assert p.ts_opened == 1_700_000_000_000_000_000


def test_make_position_stub_default_ts_opened_is_zero():
    p = make_position_stub(side=PositionSide.LONG)
    assert p.ts_opened == 0


# -----------------------------------------------------------------------------
# Audit LEGIT 2 — _default_position_id raises on non-BUY/SELL OrderSide
# -----------------------------------------------------------------------------

def test_default_position_id_rejects_no_order_side():
    """Helper raises ValueError on non-BUY/SELL — guards against future
    OrderSide-enum additions silently producing a wrong-suffix PositionId."""
    with pytest.raises(ValueError, match="BUY or SELL"):
        _default_position_id(OrderSide.NO_ORDER_SIDE)


# -----------------------------------------------------------------------------
# Audit LEGIT 3 — explicit override paths for client_order_id and trade_id
# -----------------------------------------------------------------------------

def test_make_order_filled_preserves_explicit_client_order_id():
    """Override-path coverage: passing client_order_id must skip the
    _next_client_order_id() fallback and round-trip the explicit value."""
    explicit = ClientOrderId("O-EXPLICIT-001")
    f = make_order_filled(client_order_id=explicit)
    assert f.client_order_id == explicit


def test_make_order_filled_preserves_explicit_trade_id():
    """Override-path coverage for trade_id (parallel to client_order_id)."""
    explicit = TradeId("T-EXPLICIT-001")
    f = make_order_filled(trade_id=explicit)
    assert f.trade_id == explicit


def test_make_order_canceled_preserves_explicit_client_order_id():
    explicit = ClientOrderId("O-CANCELED-EXPLICIT")
    e = make_order_canceled(client_order_id=explicit)
    assert e.client_order_id == explicit


def test_make_order_rejected_preserves_explicit_client_order_id():
    explicit = ClientOrderId("O-REJECTED-EXPLICIT")
    e = make_order_rejected(client_order_id=explicit)
    assert e.client_order_id == explicit


# -----------------------------------------------------------------------------
# Audit LEGIT 4 — StubCache + make_close_fill_with_position
# -----------------------------------------------------------------------------

def test_make_cache_stub_returns_stored_position_by_id():
    long_pos = make_position_stub(side=PositionSide.LONG)
    short_pos = make_position_stub(side=PositionSide.SHORT)
    cache = make_cache_stub(long_pos, short_pos)
    assert isinstance(cache, StubCache)
    assert cache.position(long_pos.id) is long_pos
    assert cache.position(short_pos.id) is short_pos


def test_make_cache_stub_returns_none_for_unknown_position_id():
    """Mirrors NT Cache.position(...) None-return on unknown id."""
    cache = make_cache_stub(make_position_stub(side=PositionSide.LONG))
    assert cache.position(PositionId("UNKNOWN-1-LONG")) is None


def test_make_cache_stub_empty():
    cache = make_cache_stub()
    assert cache.position(PositionId("ANY-1-LONG")) is None


def test_make_close_fill_with_position_partial_exit_pair():
    """§4.3 partial-exit branch: closing fill reduces qty but doesn't flatten.
    Both legs share the same position_id so cache.position(event.position_id)
    in L2 _resolve_close_pnl finds the stub."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.LONG,
        entry_price=50_000.00,
        exit_price=51_000.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0005,
        qty_precision=4,
    )
    assert isinstance(fill, OrderFilled)
    assert isinstance(position, StubPosition)
    assert fill.position_id == position.id
    assert fill.order_side == OrderSide.SELL  # LONG closed by SELL
    assert fill.last_qty.as_double() == pytest.approx(0.0005)  # closing leg
    assert position.quantity.as_double() == pytest.approx(0.0005)  # remaining
    assert position.realized_pnl is None  # NT-core stays 0 on partial


def test_make_close_fill_with_position_full_exit_pair():
    """§4.3 full-exit branch: closing fill flattens to 0 and NT-core stamps
    realized_pnl on the FLAT-close."""
    fill, position = make_close_fill_with_position(
        side=PositionSide.SHORT,
        entry_price=50_000.00,
        exit_price=49_500.00,
        pre_fill_qty=0.001,
        post_fill_qty=0.0,
        realized_pnl_usdt=0.50,  # +0.50 USDT from short profit
    )
    assert fill.position_id == position.id
    assert fill.order_side == OrderSide.BUY  # SHORT closed by BUY
    assert fill.last_qty.as_double() == pytest.approx(0.001)  # full size
    assert position.quantity.as_double() == 0.0
    assert position.realized_pnl.as_double() == pytest.approx(0.50)


def test_make_close_fill_with_position_rejects_non_reducing_qty():
    """Closing fill must reduce qty — pre <= post is a contradiction."""
    with pytest.raises(ValueError, match="reduce qty"):
        make_close_fill_with_position(pre_fill_qty=0.001, post_fill_qty=0.001)


def test_make_close_fill_with_position_rejects_flat_side():
    with pytest.raises(ValueError, match="LONG or SHORT"):
        make_close_fill_with_position(side=PositionSide.FLAT)
