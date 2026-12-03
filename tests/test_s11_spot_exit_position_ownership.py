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
    stub.notify_rejection = lambda *_args, **_kwargs: None
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S11_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _FakeInstrumentId:
    def __init__(self, raw: str) -> None:
        self._raw = raw

    def __str__(self) -> str:
        return self._raw


class _FakeOrderFactory:
    def market(self, instrument_id, order_side, quantity, time_in_force, tags=None):
        return SimpleNamespace(
            client_order_id=SimpleNamespace(value="O-S11-EXIT-1"),
            instrument_id=instrument_id,
            side=order_side,
            quantity=quantity,
            time_in_force=time_in_force,
            tags=tags,
        )


class _FakeInstrument:
    def make_qty(self, raw):
        return raw


class _FakeCache:
    def __init__(self, instrument):
        self._instrument = instrument

    def orders_open(self, strategy_id=None, instrument_id=None):
        return []

    def instrument(self, instrument_id):
        return self._instrument


def _build_strategy(module, *, iid_text: str):
    instrument_id = _FakeInstrumentId(iid_text)
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(dry_run=False, fee=0.001, risk_state_persistence_enabled=False)
    strategy.id = "S11-TEST"
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._instrument_ids = {"AUDIO": instrument_id}
    strategy.cache = _FakeCache(_FakeInstrument())
    strategy.order_factory = _FakeOrderFactory()
    strategy._redis_pub = SimpleNamespace(publish=lambda *args, **kwargs: None)
    strategy.register_pending_exit = lambda coid, sym: None
    strategy._lookup_pg_open_qty = lambda sym: None
    strategy._lookup_spot_free_qty = lambda sym: None
    strategy._lookup_pg_position_id = lambda sym, trade_row_id=None: None
    strategy._get_sym_position_and_metadata = lambda sym: (None, None)
    return strategy


def test_s11_spot_close_binds_position_id_from_nt_cache():
    module = _load_module("s11_spot_exit_bind_nt")
    strategy = _build_strategy(module, iid_text="AUDIOUSDT.BINANCE")

    nt_position = SimpleNamespace(
        id=SimpleNamespace(value="AUDIOUSDT.BINANCE-S11-NT-001-LONG"),
        instrument_id=strategy._instrument_ids["AUDIO"],
        side="LONG",
        avg_px_open=0.2,
        quantity=50.34,
    )
    strategy._get_sym_position_and_metadata = lambda sym: (nt_position, None)

    submissions = []
    strategy.submit_order = lambda order, **kwargs: submissions.append((order, kwargs))

    ok = module.Newstrategy4dcaCTL_NTStrategy._close_position(
        strategy,
        "AUDIO",
        0.25,
        "managed_exit",
    )

    assert ok is True
    assert len(submissions) == 1
    order, kwargs = submissions[0]
    assert order.side == module.OrderSide.SELL
    assert str(kwargs["position_id"]) == "AUDIOUSDT.BINANCE-S11-NT-001-LONG"


def test_s11_spot_close_uses_pg_position_id_when_nt_cache_misses():
    module = _load_module("s11_spot_exit_bind_pg")
    strategy = _build_strategy(module, iid_text="AUDIOUSDT.BINANCE")
    strategy._lookup_spot_free_qty = lambda sym: 3.24
    strategy._lookup_pg_position_id = lambda sym, trade_row_id=None: "AUDIOUSDT.BINANCE-S11-PG-001-LONG"

    submissions = []
    strategy.submit_order = lambda order, **kwargs: submissions.append((order, kwargs))

    ok = module.Newstrategy4dcaCTL_NTStrategy._close_position(
        strategy,
        "AUDIO",
        5.0,
        "pg_managed_exit",
    )

    assert ok is True
    assert len(submissions) == 1
    _order, kwargs = submissions[0]
    assert str(kwargs["position_id"]) == "AUDIOUSDT.BINANCE-S11-PG-001-LONG"
