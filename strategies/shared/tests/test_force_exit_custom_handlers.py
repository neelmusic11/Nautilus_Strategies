"""Phase 15 3G-D handler-level coverage for the TWO strategies whose custom
``_handle_force_exit_command`` the C1/C2 criticals are about:

  * S6 (AdaptiveTrendV11_NTStrategy) — oms_type=HEDGING (R1 C1: a single
    force_exit must NOT strip a sibling position's stop on the same instrument).
  * S11 (Newstrategy4dcaCTL_NTStrategy) — Binance SPOT (R1 C2: the spot stop must
    still be cancelled via the order→position index).

These drive the real bound handler method on a minimal fake ``self`` (the full
strategy is engine-bound and can't be instantiated in a unit test), verifying
the WIRING: resolve-before-submit, cancel-only-after-a-successful-close
(A5/DF-2), position-scoped cancel, single + close-all.
"""
from __future__ import annotations

import logging

import pytest

from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT import (
    AdaptiveTrendV11_NTStrategy as S6Strategy,
)
from strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT import (
    Newstrategy4dcaCTL_NTStrategy as S11Strategy,
)


class _Order:
    def __init__(self, coid, iid, *, tags=(), reduce_only=False, is_open=True,
                 order_type="STOP_MARKET"):
        self.client_order_id = coid
        self.instrument_id = iid
        self.tags = list(tags)
        self.is_reduce_only = reduce_only
        self.is_open = is_open
        self.order_type = order_type


class _Cache:
    def __init__(self, *, orders=(), order_positions=None):
        self._orders = list(orders)
        self._order_positions = dict(order_positions or {})

    def orders_open(self, *, instrument_id=None, strategy_id=None, **_kw):
        out = [o for o in self._orders if o.is_open]
        if instrument_id is not None:
            out = [o for o in out if o.instrument_id == instrument_id]
        return out

    def position_id(self, client_order_id):
        return self._order_positions.get(client_order_id)


class _Client:
    """Records close_position / close_all_positions + serves resolve targets."""

    def __init__(self, *, targets=(), close_ok=True, close_all_n=1):
        self.targets = list(targets)
        self.close_ok = close_ok
        self.close_all_n = close_all_n
        self.close_calls = []
        self.close_all_calls = []

    def resolve_force_exit_targets(self, payload):
        return list(self.targets)

    def close_position(self, raw_tid, *, order_type="market", limit_price=None,
                       reduce_only=True, command_id=None):
        self.close_calls.append(raw_tid)
        return self.close_ok

    def close_all_positions(self, *, order_type="market", symbol=None, command_id=None):
        self.close_all_calls.append({"symbol": symbol})
        return self.close_all_n


class _FakeSelf:
    """Minimal stand-in for the engine-bound strategy `self` the handler uses."""

    def __init__(self, client, cache):
        self._nui_client = client
        self.cache = cache
        self.id = "STRAT"
        self.cancelled = []
        # Real S6/S11 are NT Strategy subclasses with a `.log`; the shared cancel
        # helper logs via strategy.log.
        self.log = logging.getLogger("fe_handler_test")

    def cancel_order(self, order):
        self.cancelled.append(order)

    # S11 uses self._nui_log(level, msg); S6 uses the module logger.
    def _nui_log(self, level, msg):
        logging.getLogger("fe_handler_test").log(logging.INFO, msg)


HANDLERS = [
    pytest.param(S6Strategy, id="S6-hedging"),
    pytest.param(S11Strategy, id="S11-spot"),
]


@pytest.mark.parametrize("cls", HANDLERS)
def test_single_close_cancels_only_target_position(cls):
    iid = "BTCUSDT-PERP.BINANCE"
    floor_a = _Order("O-A", iid, tags=["hard_floor"], reduce_only=True)
    floor_b = _Order("O-B", iid, tags=["hard_floor"], reduce_only=True)  # sibling
    client = _Client(targets=["P-1"], close_ok=True)
    cache = _Cache(orders=[floor_a, floor_b],
                   order_positions={"O-A": "P-1", "O-B": "P-2"})
    s = _FakeSelf(client, cache)

    n = cls._handle_force_exit_command(s, {"tradeid": "1", "symbol": "BTC"}, 5)

    assert n == 1
    assert client.close_calls == ["1"]
    # C1: only the target position's stop is cancelled; the sibling survives.
    assert s.cancelled == [floor_a]


@pytest.mark.parametrize("cls", HANDLERS)
def test_single_close_submit_failure_leaves_protection_intact(cls):
    """close_position returns False → handler raises → NO cancel (A5/DF-2)."""
    iid = "BTCUSDT-PERP.BINANCE"
    floor = _Order("O-A", iid, tags=["hard_floor"], reduce_only=True)
    client = _Client(targets=["P-1"], close_ok=False)
    cache = _Cache(orders=[floor], order_positions={"O-A": "P-1"})
    s = _FakeSelf(client, cache)

    with pytest.raises(RuntimeError):
        cls._handle_force_exit_command(s, {"tradeid": "1", "symbol": "BTC"}, 5)
    assert s.cancelled == []


@pytest.mark.parametrize("cls", HANDLERS)
def test_close_all_cancels_each_closed_positions_stop(cls):
    f1 = _Order("O-1", "BTCUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    f2 = _Order("O-2", "ETHUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    client = _Client(targets=["P-1", "P-2"], close_all_n=2)
    cache = _Cache(orders=[f1, f2], order_positions={"O-1": "P-1", "O-2": "P-2"})
    s = _FakeSelf(client, cache)

    n = cls._handle_force_exit_command(s, {"tradeid": "all"}, 9)

    assert n == 2
    assert client.close_all_calls == [{"symbol": None}]
    assert sorted(o.client_order_id for o in s.cancelled) == ["O-1", "O-2"]


@pytest.mark.parametrize("cls", HANDLERS)
def test_spot_style_stop_without_reduce_only_is_cancelled(cls):
    """Spot hard-floor is a stop_limit: tagged 'hard_floor' but NOT reduce_only.
    Still cancelled via the order→position index (C2)."""
    iid = "DOGEUSDT.BINANCE"
    spot_floor = _Order("O-DOGE", iid, tags=["hard_floor"], reduce_only=False,
                        order_type="STOP_LIMIT")
    client = _Client(targets=["P-DOGE"], close_ok=True)
    cache = _Cache(orders=[spot_floor], order_positions={"O-DOGE": "P-DOGE"})
    s = _FakeSelf(client, cache)

    n = cls._handle_force_exit_command(s, {"tradeid": "1", "symbol": "DOGE"}, 7)
    assert n == 1
    assert s.cancelled == [spot_floor]
