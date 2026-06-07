"""Tests for strategies.shared.seq_recovery — both the original CID-based
helpers and the P7-I position_id-based helpers added 2026-06-07.

The P7-I additions extend the same pattern to ``PositionId`` minting (S4
and S5 risk position_id collision on restart with reset entry_sequence).
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from strategies.shared.seq_recovery import (
    hedging_position_id_parser,
    prefix_sym_seq_parser,
    recover_max_order_seq,
    recover_max_position_id_seq,
)


# ─── Stubs ──────────────────────────────────────────────────────────────────


@dataclass
class _StubOrder:
    """Minimal Order stub — only `client_order_id` is read."""

    client_order_id: str


@dataclass
class _StubPosition:
    """Minimal Position stub — only `.id` is read by the helper."""

    id: str


@dataclass
class _StubPositionSnapshot:
    """Minimal closed-position snapshot — `.id` is read by the helper."""

    id: str


class _StubCache:
    """Cache duck-typed to seq_recovery's surface."""

    def __init__(
        self,
        orders: list[_StubOrder] | None = None,
        positions: list[_StubPosition] | None = None,
        position_snapshots: list[_StubPositionSnapshot] | None = None,
    ):
        self._orders = orders or []
        self._positions = positions or []
        self._snapshots = position_snapshots

    def orders(self, *, strategy_id=None, **_):
        return list(self._orders)

    def positions(self, *, strategy_id=None, **_):
        return list(self._positions)

    def position_snapshots(self):
        # Return None to simulate older cache that doesn't expose snapshots.
        return self._snapshots


class _StubStrategy:
    def __init__(self, cache: _StubCache, strategy_id: str = "S4-TEST-000"):
        self.cache = cache
        self.id = strategy_id


# ─── CID-based recovery (pre-P7-I, smoke check that nothing regressed) ─────


def test_recover_max_order_seq_returns_empty_for_fresh_cache():
    cache = _StubCache(orders=[])
    strategy = _StubStrategy(cache)

    result = recover_max_order_seq(
        strategy,
        parse_cid=prefix_sym_seq_parser("V12-LENTRY"),
    )
    assert result == {}


def test_recover_max_order_seq_picks_max_per_symbol():
    cache = _StubCache(orders=[
        _StubOrder(client_order_id="V12-LENTRY-BTC-3"),
        _StubOrder(client_order_id="V12-LENTRY-BTC-7"),
        _StubOrder(client_order_id="V12-LENTRY-ETH-2"),
        _StubOrder(client_order_id="V12-LENTRY-BTC-1"),
    ])
    strategy = _StubStrategy(cache)

    result = recover_max_order_seq(
        strategy,
        parse_cid=prefix_sym_seq_parser("V12-LENTRY"),
    )
    assert result == {"BTC": 7, "ETH": 2}


# ─── P7-I: hedging_position_id_parser ───────────────────────────────────────


def test_hedging_position_id_parser_extracts_sym_and_seq():
    parser = hedging_position_id_parser("S4-RALLI")
    assert parser("S4-RALLI-BTC-7-LONG") == ("BTC", 7)
    assert parser("S4-RALLI-ETHUSDT-0-SHORT") == ("ETHUSDT", 0)


def test_hedging_position_id_parser_rejects_wrong_prefix():
    parser = hedging_position_id_parser("S4-RALLI")
    assert parser("V12-LENTRY-BTC-7-LONG") is None


def test_hedging_position_id_parser_rejects_invalid_suffix():
    parser = hedging_position_id_parser("S4-RALLI")
    # Suffix must be exactly LONG or SHORT.
    assert parser("S4-RALLI-BTC-7-Long") is None
    assert parser("S4-RALLI-BTC-7-BOTH") is None
    assert parser("S4-RALLI-BTC-7") is None


def test_hedging_position_id_parser_rejects_non_integer_seq():
    parser = hedging_position_id_parser("S4-RALLI")
    assert parser("S4-RALLI-BTC-abc-LONG") is None
    assert parser("S4-RALLI-BTC--LONG") is None


def test_hedging_position_id_parser_handles_hyphenated_symbol():
    """Defensive: if a future Binance ticker contains a hyphen, the parser
    still extracts the seq from the last numeric token before the suffix."""
    parser = hedging_position_id_parser("S4-RALLI")
    # "BTC-PERP" as the sym component; seq=5; side=LONG.
    assert parser("S4-RALLI-BTC-PERP-5-LONG") == ("BTC-PERP", 5)


# ─── P7-I: recover_max_position_id_seq ──────────────────────────────────────


def test_recover_max_position_id_seq_empty_cache():
    cache = _StubCache(positions=[])
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {}


def test_recover_max_position_id_seq_open_positions_only():
    cache = _StubCache(positions=[
        _StubPosition(id="S4-RALLI-BTC-0-LONG"),
        _StubPosition(id="S4-RALLI-BTC-2-LONG"),
        _StubPosition(id="S4-RALLI-ETH-1-LONG"),
    ])
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 2, "ETH": 1}


def test_recover_max_position_id_seq_includes_closed_snapshots():
    """A closed position's PositionId is still "used" — must not be re-minted.
    The recovery union includes both open and closed positions."""
    cache = _StubCache(
        positions=[
            _StubPosition(id="S4-RALLI-BTC-5-LONG"),
        ],
        position_snapshots=[
            # Closed positions with higher seq than any open — must be picked.
            _StubPositionSnapshot(id="S4-RALLI-BTC-9-LONG"),
            _StubPositionSnapshot(id="S4-RALLI-ETH-3-LONG"),
        ],
    )
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 9, "ETH": 3}


def test_recover_max_position_id_seq_dedups_when_pid_in_both_open_and_snapshot():
    """A PositionId appearing in both open and snapshot lists is counted once
    (not double-counted, which would only matter for the max — but the seen
    set guards against future logic changes that aggregate)."""
    cache = _StubCache(
        positions=[
            _StubPosition(id="S4-RALLI-BTC-2-LONG"),
        ],
        position_snapshots=[
            _StubPositionSnapshot(id="S4-RALLI-BTC-2-LONG"),  # same as open
        ],
    )
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 2}


def test_recover_max_position_id_seq_skips_non_matching_prefix():
    """Cache may contain positions from other strategies (unlikely if
    strategy_id filter works, but defensive): the parser returns None
    and they're skipped."""
    cache = _StubCache(positions=[
        _StubPosition(id="V12-LENTRY-BTC-99-LONG"),  # not S4-RALLI prefix
        _StubPosition(id="S4-RALLI-BTC-1-LONG"),
    ])
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 1}


def test_recover_max_position_id_seq_handles_cache_without_snapshots():
    """If cache.position_snapshots is absent (older NT-core or test stub
    without it), only open positions are scanned. No raise."""
    cache = _StubCache(
        positions=[_StubPosition(id="S4-RALLI-BTC-4-LONG")],
        position_snapshots=None,  # Falsy snapshots return
    )
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 4}


def test_recover_max_position_id_seq_short_side_recognised():
    """SHORT-suffixed PositionIds are recognised alongside LONG."""
    cache = _StubCache(positions=[
        _StubPosition(id="S4-RALLI-BTC-3-LONG"),
        _StubPosition(id="S4-RALLI-BTC-5-SHORT"),  # higher seq, SHORT
    ])
    strategy = _StubStrategy(cache)

    result = recover_max_position_id_seq(
        strategy,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 5}


def test_recover_max_position_id_seq_strategy_id_filter_falls_back():
    """If the test stub's `cache.positions` doesn't accept the strategy_id
    kwarg (older signature), the helper falls back to the no-kwarg call."""

    class _OldStyleCache:
        def __init__(self, positions):
            self._positions = positions

        def positions(self):
            return self._positions

    class _OldStyleStub:
        def __init__(self, positions):
            self.cache = _OldStyleCache(positions)
            self.id = "S4-test"

    stub = _OldStyleStub([_StubPosition(id="S4-RALLI-BTC-7-LONG")])
    result = recover_max_position_id_seq(
        stub,
        parse_position_id=hedging_position_id_parser("S4-RALLI"),
    )
    assert result == {"BTC": 7}
