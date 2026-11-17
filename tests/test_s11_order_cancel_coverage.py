"""Regression coverage for S11 ns4dca cancel/expire + exit-gate
(G2 / K-08, NT-core integration).

S11 is a NETTING-mode spot strategy and dispatches lifecycle events through
a single ``on_event`` typeswitch. This module verifies:

1. ``on_event`` now dispatches ``OrderCanceled`` / ``OrderExpired`` to a
   new branch that pops from the shadow maps and falls back to
   ``cache.order(cid)`` for NT-auto cids.

2. ``_close_position`` (live branch) short-circuits via
   ``cache.orders_open(...)`` when a prior SELL on the same instrument is
   still open. Without this, a re-fire signal could submit a duplicate
   reduce, drifting the pending maps (the venue would reject the second
   order, but shadow state drift is still bad hygiene).
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
S11_PY = ROOT / "strategies" / "S11" / "S11_ns4dca_Binance" / "Newstrategy4dcaCTL_NT.py"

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
    spec = importlib.util.spec_from_file_location(name, S11_PY)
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


class _FakeClientOrderId:
    def __init__(self, value: str) -> None:
        self.value = value

    def __str__(self) -> str:
        return self.value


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

    def order(self, client_order_id):
        cid = client_order_id.value if hasattr(client_order_id, "value") else str(client_order_id)
        return self._orders_by_cid.get(cid)

    def register_cid(self, cid: str, order: _FakeOrder) -> None:
        self._orders_by_cid[cid] = order


class _CanceledEvent:
    """Stand-in for ``OrderCanceled`` — isinstance-checked in on_event.

    Tests must monkeypatch this class onto the module under ``OrderCanceled``
    so the ``isinstance(event, OrderCanceled)`` dispatch branch matches.
    """

    def __init__(self, oid: str) -> None:
        self.client_order_id = _FakeClientOrderId(oid)
        self.instrument_id = _InstrumentId("UNKNOWN.BINANCE")


class _ExpiredEvent:
    def __init__(self, oid: str) -> None:
        self.client_order_id = _FakeClientOrderId(oid)
        self.instrument_id = _InstrumentId("UNKNOWN.BINANCE")


def _patch_event_types(monkeypatch, module) -> None:
    """Monkeypatch the module-level event type names so isinstance() checks
    in ``on_event`` dispatch to our fake event classes."""
    monkeypatch.setattr(module, "OrderCanceled", _CanceledEvent)
    monkeypatch.setattr(module, "OrderExpired", _ExpiredEvent)
    # Tighten dispatch so the other isinstance branches in on_event don't
    # match our fakes accidentally.
    monkeypatch.setattr(module, "OrderFilled", type("_NoOrderFilled", (), {}))
    monkeypatch.setattr(module, "OrderDenied", type("_NoOrderDenied", (), {}))
    monkeypatch.setattr(module, "OrderRejected", type("_NoOrderRejected", (), {}))
    monkeypatch.setattr(module, "TimeEvent", type("_NoTimeEvent", (), {}))


class _FakeInstrument:
    def make_qty(self, raw):
        return raw


class _FakeOrderFactory:
    def __init__(self, coid: str) -> None:
        self._coid = coid

    def market(self, instrument_id, order_side, quantity, time_in_force, tags=None):
        return SimpleNamespace(
            client_order_id=_FakeClientOrderId(self._coid),
            side=order_side,
            instrument_id=instrument_id,
            quantity=quantity,
        )


def _s11_strategy(module, *, cache=None) -> SimpleNamespace:
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(
        dry_run=False,
        fee=0.001,
        risk_state_persistence_enabled=False,
    )
    strategy.id = "S11-TEST"
    strategy.log = SimpleNamespace(info=lambda *_args, **_kwargs: None)
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._open_positions = {}
    strategy._instrument_ids = {}
    strategy.cache = cache or _FakeCache()
    strategy._redis_pub = SimpleNamespace(publish=lambda *a, **kw: None)
    strategy.clear_pending_order = lambda coid: None
    strategy.pop_pending_entry_context = lambda coid: None
    strategy.pop_pending_exit_context = lambda coid: None
    strategy.register_pending_exit = lambda coid, sym: None
    strategy._lookup_pg_open_qty = lambda sym: None
    strategy._lookup_spot_free_qty = lambda sym: None
    strategy._lookup_pg_position_id = lambda sym, trade_row_id=None: None

    def _get_sym_position_and_metadata(sym: str):
        pos = strategy._open_positions.get(sym)
        iid = strategy._instrument_ids.get(sym)
        if pos is None or iid is None:
            return None, None
        entry_price = float(getattr(pos, "entry_price", 0.0) or 0.0)
        size_usdt = float(getattr(pos, "size_usdt", 0.0) or 0.0)
        qty = (size_usdt / entry_price) if entry_price > 0.0 else 0.0
        nt_pos = SimpleNamespace(
            id=SimpleNamespace(value=f"{sym}USDT.BINANCE-S11-TEST-LONG"),
            instrument_id=iid,
            side="LONG",
            avg_px_open=entry_price,
            quantity=qty,
        )
        return nt_pos, None

    strategy._get_sym_position_and_metadata = _get_sym_position_and_metadata

    cls = module.Newstrategy4dcaCTL_NTStrategy
    strategy._sym_from_instrument_id = lambda iid: cls._sym_from_instrument_id(strategy, iid)
    return strategy


# ── 1. canceled branch: structured entry cid ────────────────────────────────

def test_canceled_structured_entry_cid_is_popped(monkeypatch):
    module = _load_module("s11_cancel_entry")
    _patch_event_types(monkeypatch, module)
    strategy = _s11_strategy(module)
    strategy._pending_entries["entry-coid-1"] = "BTC"

    module.Newstrategy4dcaCTL_NTStrategy.on_event(strategy, _CanceledEvent("entry-coid-1"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


# ── 2. canceled branch: exit cid ─────────────────────────────────────────────

def test_canceled_exit_cid_is_popped(monkeypatch):
    module = _load_module("s11_cancel_exit")
    _patch_event_types(monkeypatch, module)
    strategy = _s11_strategy(module)
    strategy._pending_exits["exit-coid-2"] = "ETH"

    module.Newstrategy4dcaCTL_NTStrategy.on_event(strategy, _CanceledEvent("exit-coid-2"))

    assert strategy._pending_exits == {}
    assert strategy._pending_entries == {}


# ── 3. expired branch: delegates to same cleanup ─────────────────────────────

def test_expired_entry_cid_is_popped(monkeypatch):
    module = _load_module("s11_expire_entry")
    _patch_event_types(monkeypatch, module)
    strategy = _s11_strategy(module)
    strategy._pending_entries["expire-coid-3"] = "SOL"

    module.Newstrategy4dcaCTL_NTStrategy.on_event(strategy, _ExpiredEvent("expire-coid-3"))

    assert strategy._pending_entries == {}


# ── 4. cache fallback for NT-auto cids ───────────────────────────────────────

def test_canceled_unknown_cid_falls_back_to_cache_and_resolves_sym(monkeypatch):
    module = _load_module("s11_cancel_cache_fallback")
    _patch_event_types(monkeypatch, module)
    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT.BINANCE")
    cache.register_cid("O-20260416-auto-cid", _FakeOrder(iid, side=None))

    strategy = _s11_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}

    # Must not crash; must not touch the shadow maps.
    module.Newstrategy4dcaCTL_NTStrategy.on_event(strategy, _CanceledEvent("O-20260416-auto-cid"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


def test_canceled_unknown_cid_not_in_cache_is_noop(monkeypatch):
    module = _load_module("s11_cancel_cache_miss")
    _patch_event_types(monkeypatch, module)
    strategy = _s11_strategy(module)

    module.Newstrategy4dcaCTL_NTStrategy.on_event(strategy, _CanceledEvent("O-stale-replay"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


# ── 5. exit gate: duplicate exit blocked ─────────────────────────────────────

def test_close_position_skipped_when_sell_already_open():
    """DUPLICATE EXIT REGRESSION: if a SELL on the instrument is still in
    ``cache.orders_open`` from a prior signal bar, a new _close_position
    call must short-circuit rather than submit a second reduce."""
    module = _load_module("s11_exit_gate_blocks_duplicate")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT.BINANCE")
    cache.register_open_order(_FakeOrder(iid, side=OrderSide.SELL))

    strategy = _s11_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}
    strategy._open_positions["BTC"] = SimpleNamespace(
        entry_price=100.0,
        size_usdt=1000.0,
    )
    strategy._equity = 5000.0
    strategy._peak_equity = 5000.0
    strategy.order_factory = _FakeOrderFactory("O-DUP-BLOCKED")
    submitted: list = []
    strategy.submit_order = lambda order, **kwargs: submitted.append((order, kwargs))

    module.Newstrategy4dcaCTL_NTStrategy._close_position(
        strategy, "BTC", 95.0, "retest_exit",
    )

    assert submitted == [], (
        "DUPLICATE EXIT REGRESSION: _close_position must short-circuit "
        "when cache already shows a SELL open on this instrument."
    )
    assert strategy._pending_exits == {}


def test_close_position_proceeds_when_no_sell_open():
    """Control: exit gate must not block first-time exits."""
    module = _load_module("s11_exit_gate_allows_first")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("ETHUSDT.BINANCE")
    # no open SELL orders
    cache.instrument = lambda iid_param: _FakeInstrument()

    strategy = _s11_strategy(module, cache=cache)
    strategy._instrument_ids = {"ETH": iid}
    strategy._open_positions["ETH"] = SimpleNamespace(
        entry_price=3000.0,
        size_usdt=500.0,
    )
    strategy._equity = 5000.0
    strategy._peak_equity = 5000.0
    strategy.order_factory = _FakeOrderFactory("O-FIRST-EXIT")
    submitted: list = []
    strategy.submit_order = lambda order, **kwargs: submitted.append((order, kwargs))

    module.Newstrategy4dcaCTL_NTStrategy._close_position(
        strategy, "ETH", 2950.0, "profit_taker",
    )

    assert len(submitted) == 1
    assert submitted[0][0].side == OrderSide.SELL
    assert "position_id" in submitted[0][1]
    assert submitted[0][1]["params"] == {
        "accounting": {"classification": "EXIT_REDUCE"},
    }
    assert "O-FIRST-EXIT" in strategy._pending_exits


def test_close_position_gate_ignores_non_sell_orders_on_instrument():
    """If the only open order on the instrument is a BUY (an entry),
    the gate must NOT block a SELL (exit) — gate is side-aware."""
    module = _load_module("s11_exit_gate_side_aware")
    OrderSide = module.OrderSide

    cache = _FakeCache()
    iid = _InstrumentId("BTCUSDT.BINANCE")
    # Open BUY (entry) on the same instrument must not block SELL (exit).
    cache.register_open_order(_FakeOrder(iid, side=OrderSide.BUY))
    cache.instrument = lambda iid_param: _FakeInstrument()

    strategy = _s11_strategy(module, cache=cache)
    strategy._instrument_ids = {"BTC": iid}
    strategy._open_positions["BTC"] = SimpleNamespace(
        entry_price=100.0,
        size_usdt=1000.0,
    )
    strategy._equity = 5000.0
    strategy._peak_equity = 5000.0
    strategy.order_factory = _FakeOrderFactory("O-EXIT-OK")
    submitted: list = []
    strategy.submit_order = lambda order, **kwargs: submitted.append((order, kwargs))

    module.Newstrategy4dcaCTL_NTStrategy._close_position(
        strategy, "BTC", 95.0, "exit_while_entry_open",
    )

    assert len(submitted) == 1
    assert "position_id" in submitted[0][1]
    assert submitted[0][1]["params"] == {
        "accounting": {"classification": "EXIT_REDUCE"},
    }


def test_spot_exit_caps_native_quantity_when_accounting_authority_is_unavailable():
    """Protective Spot exits remain live and cannot sell above venue inventory."""
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
    )

    policy = parse_capital_policy(
        {
            "pool": "binance_spot",
            "allocation_pct": None,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {
                "mode": "equal_max_open_trade_fraction",
                "fraction": None,
            },
        }
    )
    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        module = _load_module("s11_exit_inventory_cap_without_authority")
        cache = _FakeCache()
        iid = _InstrumentId("BTCUSDT.BINANCE")
        cache.instrument = lambda iid_param: _FakeInstrument()

        strategy = _s11_strategy(module, cache=cache)
        strategy._instrument_ids = {"BTC": iid}
        strategy._open_positions["BTC"] = SimpleNamespace(
            entry_price=100.0,
            size_usdt=1000.0,
        )
        strategy._lookup_spot_free_qty = lambda sym: 2.5
        strategy._equity = 5000.0
        strategy._peak_equity = 5000.0
        strategy.order_factory = _FakeOrderFactory("O-INVENTORY-CAPPED")
        submitted: list = []
        strategy.submit_order = lambda order, **kwargs: submitted.append((order, kwargs))

        result = module.Newstrategy4dcaCTL_NTStrategy._close_position(
            strategy,
            "BTC",
            95.0,
            "protective_stop",
        )

        assert result is True
        assert len(submitted) == 1
        assert float(submitted[0][0].quantity) == 2.5
        assert submitted[0][0].side == module.OrderSide.SELL
        assert submitted[0][1]["params"] == {
            "accounting": {"classification": "EXIT_REDUCE"},
        }
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_spot_entry_missing_authority_reads_once_and_submits_nothing():
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        bind_fixed_capital_entry_authority,
        configure_strategy_capital_runtime,
    )

    policy = parse_capital_policy(
        {
            "pool": "binance_spot",
            "allocation_pct": None,
            "compounding": "realized_only",
            "compounding_enabled": False,
            "safety_buffer_pct": "0.00",
            "sizing_basis": "realized_wallet",
            "slicing": {"mode": "fixed_fraction", "fraction": "0.25"},
        }
    )

    class MissingAuthorityClient:
        def __init__(self):
            self.reads = []

        def read_strategy_capital_snapshot(self, *, pool):
            self.reads.append(pool)
            return None

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        module = _load_module("s11_entry_missing_authority")
        iid = _InstrumentId("BTCUSDT.BINANCE")
        cache = _FakeCache()
        cache.instrument = lambda iid_param: _FakeInstrument()
        client = MissingAuthorityClient()
        strategy = _s11_strategy(module, cache=cache)
        strategy._cfg.max_open_trades = 10
        strategy._cfg.initial_equity = 400.0
        strategy._recovery_complete = True
        strategy._nui_client = client
        strategy._instrument_ids = {"BTC": iid}
        strategy.order_factory = SimpleNamespace(
            generate_client_order_id=lambda: _FakeClientOrderId("S11-DENIED"),
            market=lambda **kwargs: (_ for _ in ()).throw(
                AssertionError("missing authority created an order")
            ),
        )
        submitted = []
        strategy.submit_order = lambda *args, **kwargs: submitted.append((args, kwargs))
        bind_fixed_capital_entry_authority(
            strategy=strategy,
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages=None,
            futures_margin_types=None,
            futures_default_margin_type=None,
        )

        module.Newstrategy4dcaCTL_NTStrategy._open_position(
            strategy,
            "BTC",
            100.0,
            "signal",
        )

        assert client.reads == ["binance_spot"]
        assert submitted == []
        assert strategy._pending_entries == {}
    finally:
        _reset_strategy_capital_runtime_for_tests()


# ── 6. source-level invariants ───────────────────────────────────────────────

def test_s11_source_defines_cancel_expire_branch_and_sym_helper():
    src = S11_PY.read_text()
    assert "OrderCanceled" in src
    assert "OrderExpired" in src
    assert "isinstance(event, (OrderCanceled, OrderExpired))" in src
    assert "def _sym_from_instrument_id" in src
    assert "exit already open" in src
