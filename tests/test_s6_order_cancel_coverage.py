"""Regression coverage for S6 AdaptiveTrend V11 cancel/expire + exit-gate
(G2 / K-08, NT-core integration).

S6 differs structurally from S1:

- ``_pending_entries[coid]`` is a dict ``{"sym": ..., "initial_stop": ...}``
  (not a bare string), so cancel cleanup must unpack the dict shape.
- No ``exit_pending`` flag — dedupe is via ``_pending_exits`` only.
- Exits are submitted via ``order_factory.market`` (NOT ``close_position``),
  so cids land in ``_pending_exits`` under their own shadow key.

Critical integration gaps these tests protect against:

1. Venue-emitted cancels (post-only rejections, TIF expiries, partial-IOC
   tail cancels) that bypass on_order_rejected/denied — without a cancel
   handler, shadow-state entries would leak until process restart.

2. **Duplicate-exit regression**: if a new exit signal fires while a prior
   exit is still ``orders_open`` in the NT cache, the previous implementation
   happily submitted a second reduce. In HEDGING mode that risks a
   double-close.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
S6_PY = ROOT / "strategies" / "S6" / "S6_AdaptiveTrend_V11_HO_Binance" / "AdaptiveTrendV11_NT.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _stub_error_classifier() -> None:
    stub = types.ModuleType("strategies._binance_error_classifier")

    def _notify_rejection(*_args, **_kwargs) -> None:
        return None

    stub.notify_rejection = _notify_rejection
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S6_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ── test doubles ─────────────────────────────────────────────────────────────

class _InstrumentId:
    def __init__(self, raw: str) -> None:
        self._raw = raw

    def __str__(self) -> str:
        return self._raw


class _FakeOrder:
    def __init__(self, instrument_id, side) -> None:
        self.instrument_id = instrument_id
        self.side = side


class _FakeCache:
    def __init__(self) -> None:
        self._open_orders: list[_FakeOrder] = []
        self._orders_by_cid: dict[str, _FakeOrder] = {}

    def orders_open(self, strategy_id=None, instrument_id=None):
        out = []
        for o in self._open_orders:
            if instrument_id is not None and o.instrument_id is not instrument_id:
                continue
            out.append(o)
        return out

    def register_open_order(self, order: _FakeOrder) -> None:
        self._open_orders.append(order)

    def register_cid(self, cid: str, order: _FakeOrder) -> None:
        self._orders_by_cid[cid] = order

    def order(self, client_order_id):
        cid = client_order_id.value if hasattr(client_order_id, "value") else str(client_order_id)
        return self._orders_by_cid.get(cid)


class _FakeClientOrderId:
    """Stand-in for ``ClientOrderId`` — stringifies to the raw coid value.

    S6's handlers call ``str(event.client_order_id)`` and expect the bare
    cid string, mirroring NT's real ``ClientOrderId.__str__``.
    """

    def __init__(self, value: str) -> None:
        self.value = value

    def __str__(self) -> str:
        return self.value


class _FakeEvent:
    def __init__(self, oid: str) -> None:
        self.client_order_id = _FakeClientOrderId(oid)

    def __str__(self) -> str:
        return self.client_order_id.value


class _FakeOrderFactory:
    """Minimal order-factory that returns a stub order with a known coid."""

    def __init__(self, coid: str) -> None:
        self._coid = coid

    def market(self, instrument_id, order_side, quantity, time_in_force):
        return SimpleNamespace(
            client_order_id=_FakeClientOrderId(self._coid),
            side=order_side,
            quantity=quantity,
            instrument_id=instrument_id,
        )


class _FakeInstrument:
    def make_qty(self, raw):
        return raw


def _s6_strategy(module, *, cache=None) -> SimpleNamespace:
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(dry_run=False, risk_state_persistence_enabled=False)
    strategy.id = "S6-TEST"
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._open_positions = {}
    strategy._bar_buffers = {}
    strategy.cache = cache or _FakeCache()
    strategy._redis_pub = SimpleNamespace(publish=lambda *a, **kw: None)

    cls = module.AdaptiveTrendV11_NTStrategy
    strategy._sym_from_instrument_id = lambda iid: cls._sym_from_instrument_id(strategy, iid)
    # Bind on_order_canceled onto the SimpleNamespace so on_order_expired
    # can delegate via ``self.on_order_canceled(event)``.
    strategy.on_order_canceled = lambda ev: cls.on_order_canceled(strategy, ev)
    return strategy


# ── cancel handler: dict-shaped entry pending ────────────────────────────────

def test_canceled_entry_pops_dict_shaped_pending_entry():
    """S6 stores `{"sym": ..., "initial_stop": ...}` in _pending_entries —
    cleanup must handle the dict shape (not assume a bare string)."""
    module = _load_module("s6_cancel_entry")
    strategy = _s6_strategy(module)

    coid = "O-20260416-ENTRY-001"
    strategy._pending_entries[coid] = {"sym": "BTC", "initial_stop": 95.0}

    module.AdaptiveTrendV11_NTStrategy.on_order_canceled(strategy, _FakeEvent(coid))

    assert coid not in strategy._pending_entries
    assert strategy._pending_exits == {}


# ── cancel handler: exit pending ─────────────────────────────────────────────

def test_canceled_exit_pops_pending_exits():
    module = _load_module("s6_cancel_exit")
    strategy = _s6_strategy(module)

    coid = "O-20260416-EXIT-002"
    strategy._pending_exits[coid] = "ETH"

    module.AdaptiveTrendV11_NTStrategy.on_order_canceled(strategy, _FakeEvent(coid))

    assert coid not in strategy._pending_exits
    assert strategy._pending_entries == {}


# ── cancel handler: unknown cid with cache fallback ──────────────────────────

def test_canceled_unknown_cid_falls_back_to_cache_and_stays_benign():
    """Cids not in either shadow map go through `cache.order(...)`. If the
    cache has the order, log the cache-resolved symbol; otherwise no-op."""
    module = _load_module("s6_cancel_cache_fallback")
    cache = _FakeCache()
    # register an order under the "unknown" cid so the cache fallback has
    # something to resolve.
    iid = _InstrumentId("BTCUSDT-PERP.BINANCE")
    cache.register_cid("O-20260416-AUTO-999", _FakeOrder(iid, side=None))

    strategy = _s6_strategy(module, cache=cache)

    module.AdaptiveTrendV11_NTStrategy.on_order_canceled(strategy, _FakeEvent("O-20260416-AUTO-999"))

    # Must not crash; must not touch either shadow map.
    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


def test_canceled_unknown_cid_not_in_cache_is_noop():
    module = _load_module("s6_cancel_cache_miss")
    strategy = _s6_strategy(module, cache=_FakeCache())

    module.AdaptiveTrendV11_NTStrategy.on_order_canceled(strategy, _FakeEvent("O-stale-replay"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


# ── expire delegates to cancel path ──────────────────────────────────────────

def test_expired_delegates_to_canceled():
    module = _load_module("s6_expire_delegates")
    strategy = _s6_strategy(module)
    coid = "O-20260416-EXPIRE-003"
    strategy._pending_entries[coid] = {"sym": "SOL", "initial_stop": 140.0}

    module.AdaptiveTrendV11_NTStrategy.on_order_expired(strategy, _FakeEvent(coid))

    assert coid not in strategy._pending_entries


# ── exit gate: duplicate exit blocked when one is already live ───────────────

def test_submit_exit_skipped_when_matching_side_exit_already_open():
    """DUPLICATE EXIT REGRESSION: if a new signal fires while a prior
    exit is still in ``cache.orders_open`` with the same side, the new
    submission must short-circuit. Without the gate, S6 on HEDGING-mode
    Binance futures risks a double-close."""
    module = _load_module("s6_exit_gate_blocks_duplicate")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT-PERP.BINANCE")
    # Pre-register an open reduce on the SELL side (long exit).
    cache.register_open_order(_FakeOrder(iid, side=OrderSide.SELL))

    strategy = _s6_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}
    strategy._open_positions["BTC"] = SimpleNamespace(
        direction="long",
        entry_qty=0.1,
        weight=0.05,
    )
    strategy._equity = 2000.0
    strategy.order_factory = _FakeOrderFactory("O-20260416-EXIT-DUP")

    # Stub the submit_order pathway so we can detect misfires.
    submitted: list = []
    strategy.submit_order = lambda order: submitted.append(order)

    # Call _submit_exit directly. The exit-side on a long is SELL, matching
    # the already-open order — must short-circuit before submit_order.
    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy, "BTC", 100.0, pd.Timestamp("2026-04-16"), "dup_exit_gate_test",
    )

    assert submitted == [], (
        "DUPLICATE EXIT REGRESSION: exit gate must short-circuit when "
        "the cache already shows a matching-side exit open."
    )
    # No new coid should have been registered in _pending_exits either.
    assert strategy._pending_exits == {}


def test_submit_exit_allowed_when_no_matching_side_exit_open():
    """Control: the exit gate must not block legitimate first-time exits."""
    module = _load_module("s6_exit_gate_allows_first_exit")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT-PERP.BINANCE")
    # Cache is empty — no open orders on this instrument.

    strategy = _s6_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}
    strategy._open_positions["BTC"] = SimpleNamespace(
        direction="long",
        entry_qty=0.1,
        weight=0.05,
    )
    strategy._equity = 2000.0
    strategy.order_factory = _FakeOrderFactory("O-20260416-FIRST")

    # Minimal cache.instrument needed by the live-branch make_qty call.
    cache_with_instrument = _FakeCache()
    cache_with_instrument._open_orders = cache._open_orders
    cache_with_instrument.instrument = lambda iid_param: _FakeInstrument()
    # Preserve access to orders_open via the original class.
    strategy.cache = cache_with_instrument

    submitted: list = []
    strategy.submit_order = lambda order: submitted.append(order)

    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy, "BTC", 100.0, pd.Timestamp("2026-04-16"), "first_exit",
    )

    assert len(submitted) == 1
    assert submitted[0].side == OrderSide.SELL
    # And the coid should now be tracked in _pending_exits.
    assert "O-20260416-FIRST" in strategy._pending_exits


def test_submit_exit_gate_is_side_aware_hedging_mode():
    """HEDGING-mode safety: an OPEN buy (SHORT exit) on the same instrument
    must not block a SELL (long exit) — the two legs are independent."""
    module = _load_module("s6_exit_gate_side_aware")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT-PERP.BINANCE")
    # Open order on the BUY side (would be a short-leg exit).
    cache.register_open_order(_FakeOrder(iid, side=OrderSide.BUY))
    cache.instrument = lambda iid_param: _FakeInstrument()

    strategy = _s6_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}
    # Long position wanting to SELL — must not be blocked by a BUY on short leg.
    strategy._open_positions["BTC"] = SimpleNamespace(
        direction="long",
        entry_qty=0.1,
        weight=0.05,
    )
    strategy._equity = 2000.0
    strategy.order_factory = _FakeOrderFactory("O-20260416-LONG-EXIT")

    submitted: list = []
    strategy.submit_order = lambda order: submitted.append(order)

    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy, "BTC", 100.0, pd.Timestamp("2026-04-16"), "long_exit",
    )

    assert len(submitted) == 1


# ── source-level invariants ──────────────────────────────────────────────────

def test_s6_source_defines_cancel_and_expire_handlers():
    src = S6_PY.read_text()
    assert "def on_order_canceled" in src
    assert "def on_order_expired" in src


def test_s6_source_defines_exit_gate_and_sym_helper():
    src = S6_PY.read_text()
    assert "def _sym_from_instrument_id" in src
    assert "EXIT SKIPPED" in src
    assert "self.cache.orders_open" in src


def test_s6_imports_ordercanceled_and_orderexpired():
    src = S6_PY.read_text()
    assert "OrderCanceled" in src
    assert "OrderExpired" in src
