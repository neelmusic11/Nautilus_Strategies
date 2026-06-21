"""Unit tests for the Phase-15 3G-D force_exit protective-order cancel helpers
in ``strategies.shared.hard_floor_stop``:

  * ``cancel_protective_orders_for_positions`` — position-scoped cancel via the
    NT cache order→position index. Precise under HEDGING (multiple positions per
    instrument), works for spot (no Position object but the index is set at
    submit), catches reduce-only TP/SL, never cancels a cmd:<id> close.
  * ``resolve_force_exit_target_position_ids`` — read-only pre-submit resolver
    returning the exact nt_position_id(s) a force_exit will close (single OR
    'all'), PG-based via resolve_force_exit_targets (spot + futures).

These cover the helpers in isolation; the handler wiring (single + close-all +
hedging + spot + submit-failure) is covered in test_nui_pg_wiring.py.
"""
from __future__ import annotations

import logging

from strategies.shared.hard_floor_stop import (
    cancel_protective_orders_for_positions,
    resolve_force_exit_target_position_ids,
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
    """orders_open(strategy_id=) + position_id(coid). ``order_positions`` maps a
    client_order_id -> nt_position_id string (NT-core's submit-time index)."""

    def __init__(self, *, orders=(), order_positions=None, raise_on_orders=False):
        self._orders = list(orders)
        self._order_positions = dict(order_positions or {})
        self._raise = raise_on_orders

    def orders_open(self, *, instrument_id=None, strategy_id=None, **_kw):
        if self._raise:
            raise RuntimeError("cache exploded")
        out = [o for o in self._orders if o.is_open]
        if instrument_id is not None:
            out = [o for o in out if o.instrument_id == instrument_id]
        return out

    def position_id(self, client_order_id):
        return self._order_positions.get(client_order_id)


class _Strategy:
    def __init__(self, cache, *, hard_floor_stops=None):
        self.id = "STRAT"
        self.cache = cache
        self.log = logging.getLogger("hf_test")
        self.cancelled = []
        if hard_floor_stops is not None:
            self._hard_floor_stops = hard_floor_stops

    def cancel_order(self, order):
        self.cancelled.append(order)


class _Client:
    def __init__(self, targets=(), *, raise_resolve=False):
        self._targets = list(targets)
        self._raise = raise_resolve
        self.calls = []

    def resolve_force_exit_targets(self, payload):
        self.calls.append(dict(payload))
        if self._raise:
            raise RuntimeError("resolve failed")
        return list(self._targets)


IID = "BTCUSDT-PERP.BINANCE"
PID = "S8-BTC-1-LONG"


# ── cancel_protective_orders_for_positions ───────────────────────────────────

def test_empty_targets_is_noop():
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[floor], order_positions={"O-F": PID}))
    assert cancel_protective_orders_for_positions(s, []) == 0
    assert cancel_protective_orders_for_positions(s, None) == 0
    assert s.cancelled == []


def test_cancels_hard_floor_tagged_order_for_target():
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[floor], order_positions={"O-F": PID}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 1
    assert s.cancelled == [floor]


def test_cancels_reduce_only_tp_sl_without_hard_floor_tag():
    tp = _Order("O-TP", IID, tags=[], reduce_only=True, order_type="LIMIT")
    s = _Strategy(_Cache(orders=[tp], order_positions={"O-TP": PID}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 1


def test_cancels_spot_hard_floor_without_reduce_only():
    """Spot hard-floor stop_limit carries the tag but NOT reduce_only — the tag
    alone qualifies it. The position has no NT Position object but the
    order→position index is still set."""
    spot_floor = _Order("O-SF", "DOGEUSDT.BINANCE", tags=["hard_floor"],
                        reduce_only=False, order_type="STOP_LIMIT")
    s = _Strategy(_Cache(orders=[spot_floor], order_positions={"O-SF": "S11-DOGE-1-LONG"}))
    assert cancel_protective_orders_for_positions(s, ["S11-DOGE-1-LONG"]) == 1


def test_hedging_only_cancels_target_position_not_sibling():
    """Two positions on ONE instrument; cancel only the target's stop."""
    fa = _Order("O-A", IID, tags=["hard_floor"], reduce_only=True)
    fb = _Order("O-B", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[fa, fb],
                         order_positions={"O-A": "P-1", "O-B": "P-2"}))
    assert cancel_protective_orders_for_positions(s, ["P-1"]) == 1
    assert s.cancelled == [fa]


def test_skips_non_protective_working_order():
    entry = _Order("O-E", IID, tags=[], reduce_only=False, order_type="LIMIT")
    s = _Strategy(_Cache(orders=[entry], order_positions={"O-E": PID}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 0
    assert s.cancelled == []


def test_never_cancels_cmd_tagged_close():
    close = _Order("O-C", IID, tags=["cmd:7"], reduce_only=True, order_type="MARKET")
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[close, floor],
                         order_positions={"O-C": PID, "O-F": PID}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 1
    assert s.cancelled == [floor]


def test_unstamped_protective_order_not_cancelled():
    """A protective order with no position index entry is NOT cancelled (cannot
    prove it belongs to the target — would re-open the HEDGING hole)."""
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[floor], order_positions={}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 0
    assert s.cancelled == []


def test_order_for_other_position_not_cancelled():
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[floor], order_positions={"O-F": "P-OTHER"}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 0


def test_skips_already_closed_order():
    gone = _Order("O-G", IID, tags=["hard_floor"], reduce_only=True, is_open=False)
    s = _Strategy(_Cache(orders=[gone], order_positions={"O-G": PID}))
    assert cancel_protective_orders_for_positions(s, [PID]) == 0


def test_drops_hard_floor_bookkeeping_for_cancelled_coid():
    floor = _Order("O-F", IID, tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[floor], order_positions={"O-F": PID}),
                  hard_floor_stops={"BTCUSDT-PERP": "O-F", "OTHER": "O-Z"})
    cancel_protective_orders_for_positions(s, [PID])
    assert s._hard_floor_stops == {"OTHER": "O-Z"}


def test_orders_open_failure_is_best_effort():
    s = _Strategy(_Cache(raise_on_orders=True))
    assert cancel_protective_orders_for_positions(s, [PID]) == 0  # no raise


def test_multiple_targets_cancel_each():
    fa = _Order("O-A", IID, tags=["hard_floor"], reduce_only=True)
    fb = _Order("O-B", "ETHUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    s = _Strategy(_Cache(orders=[fa, fb],
                         order_positions={"O-A": "P-1", "O-B": "P-2"}))
    assert cancel_protective_orders_for_positions(s, ["P-1", "P-2"]) == 2


# ── resolve_force_exit_target_position_ids ───────────────────────────────────

def test_resolve_single_returns_target_pid():
    s = _Strategy(_Cache())
    c = _Client(targets=["S8-BTC-1-LONG"])
    assert resolve_force_exit_target_position_ids(s, {"tradeid": "2"}, c) == ["S8-BTC-1-LONG"]


def test_resolve_all_returns_all_open_pids():
    s = _Strategy(_Cache())
    c = _Client(targets=["P-1", "P-2"])
    assert resolve_force_exit_target_position_ids(s, {"tradeid": "all"}, c) == ["P-1", "P-2"]


def test_resolve_stringifies_pids():
    class _Pid:
        def __str__(self):
            return "PID-STR"
    s = _Strategy(_Cache())
    c = _Client(targets=[_Pid()])
    assert resolve_force_exit_target_position_ids(s, {"tradeid": "2"}, c) == ["PID-STR"]


def test_resolve_failure_returns_empty():
    s = _Strategy(_Cache())
    c = _Client(raise_resolve=True)
    assert resolve_force_exit_target_position_ids(s, {"tradeid": "2"}, c) == []


# ── universal force_exit fix (2026-06-21): cross-repo delegation contract ─────
# The cache-authoritative resolution lives in the SDK (`resolve_force_exit_targets`
# now returns the LIVE cache id, not the stale open-time `live_trades.nt_position_id`,
# after a restart re-adopted the position under the venue PositionId). NS hard_floor
# is a PURE DELEGATE — it must pass the SDK's resolved ids through VERBATIM so the
# 3G-D protective-cancel scope (`cache.position_id(coid)`) and the projection target
# set stay aligned on the same cache id. This test locks that contract: if NS ever
# starts re-deriving target ids from PG itself (the old, now-stale path), it breaks.
def test_resolve_passes_through_sdk_cache_ids_verbatim():
    s = _Strategy(_Cache())
    # SDK returns the VENUE-namespace cache id (what a re-adopted position carries),
    # NOT the strategy-namespace open-time id — NS must forward it unchanged.
    venue_cache_id = "BCHUSDT-PERP.BINANCE-LONG"
    c = _Client(targets=[venue_cache_id])
    assert resolve_force_exit_target_position_ids(s, {"tradeid": "3"}, c) == [venue_cache_id]
    # and the payload was delegated to the SDK resolver (not resolved locally)
    assert c.calls == [{"tradeid": "3"}]
