"""Behavioral tests for the fleet-standardized HEDGING position-id base.

These drive the actual decision logic in
``strategies.shared.prefixed_hedging_strategy.PrefixedHedgingStrategy`` —
entry auto-mint, side derivation, explicit pass-through, reduce-only
resolution, restart-safe sequence seeding, spot opt-out, and the fail-closed
missing-prefix guard — using duck-typed stubs (no fully-registered NT node).

The wrapper ``submit_order`` is two lines (compute id, call super); all logic
lives in the pure ``_effective_position_id`` path exercised here. Structural
enforcement that every strategy inherits this base lives in the fleet-lint
gate ``strategies/tests/test_prefixed_position_id_fleet_gate.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from nautilus_trader.model.enums import OrderSide, PositionSide
from nautilus_trader.model.identifiers import PositionId

from strategies.shared.prefixed_hedging_strategy import PrefixedHedgingStrategy


# ── duck-typed stubs ──────────────────────────────────────────────────────────
@dataclass
class _Symbol:
    value: str


@dataclass
class _InstrumentId:
    symbol: _Symbol

    def __str__(self) -> str:  # for warning messages
        return self.symbol.value


def _inst(sym: str) -> _InstrumentId:
    return _InstrumentId(_Symbol(sym))


@dataclass
class _Order:
    instrument_id: _InstrumentId
    side: OrderSide
    is_reduce_only: bool = False
    client_order_id: str = "O-TEST-1"


_OWN_ID = "S3-MACHETE-V8B-BINANCE-NT-001"


@dataclass
class _Position:
    id: PositionId
    side: PositionSide
    strategy_id: str = _OWN_ID


class _Cache:
    def __init__(self, open_positions=(), all_positions=None):
        self._open = list(open_positions)
        self._all = list(all_positions if all_positions is not None else open_positions)

    def positions_open(self, *, instrument_id=None, strategy_id=None, **_):
        # Mirror NT-core: when strategy_id is given, scope to that strategy.
        pos = list(self._open)
        if strategy_id is not None:
            pos = [p for p in pos if p.strategy_id == strategy_id]
        return pos

    def positions(self, *, strategy_id=None, **_):
        pos = list(self._all)
        if strategy_id is not None:
            pos = [p for p in pos if p.strategy_id == strategy_id]
        return pos

    def position_snapshots(self):
        return None


class _Log:
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, msg, *a, **k):
        self.warnings.append(str(msg))


@dataclass
class _Cfg:
    position_id_prefix: str = "S3-MACHETE-"


class _Probe:
    """Plain object bound to the REAL PrefixedHedgingStrategy methods.

    The Cython ``Strategy`` base cannot be allocated via ``object.__new__``
    and its ``__init__`` needs a fully-registered node, so we reuse the actual
    method objects on a lightweight stand-in. The methods only touch
    ``self.cfg/cache/log/id`` and set ``self._pfx_seq*`` — no ``super()`` /
    venue side effects — so this exercises the genuine implementation.
    """

    HEDGING_POSITION_IDS = PrefixedHedgingStrategy.HEDGING_POSITION_IDS
    submit_order = PrefixedHedgingStrategy.submit_order
    _effective_position_id = PrefixedHedgingStrategy._effective_position_id
    _mint_entry_position_id = PrefixedHedgingStrategy._mint_entry_position_id
    _ensure_seq_seeded = PrefixedHedgingStrategy._ensure_seq_seeded
    _resolve_reduce_only_position_id = (
        PrefixedHedgingStrategy._resolve_reduce_only_position_id
    )
    _position_id_prefix = PrefixedHedgingStrategy._position_id_prefix


def _make(cfg_prefix="S3-MACHETE-", open_positions=(), all_positions=None,
          hedging=True):
    """Build a probe bound to the real base methods (no NT registration)."""
    strat = _Probe()
    strat.cfg = _Cfg(cfg_prefix) if cfg_prefix is not None else _Cfg("")
    strat.cache = _Cache(open_positions, all_positions)
    strat.log = _Log()
    strat.id = _OWN_ID
    if not hedging:
        strat.HEDGING_POSITION_IDS = False
    return strat


# ── entry auto-mint ───────────────────────────────────────────────────────────
def test_entry_buy_mints_prefixed_long_id():
    s = _make()
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.BUY)
    pid = s._effective_position_id(order, None)
    assert str(pid) == "S3-MACHETE-BTCUSDT-PERP-1-LONG"


def test_entry_sell_mints_prefixed_short_id():
    s = _make()
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL)
    pid = s._effective_position_id(order, None)
    assert str(pid) == "S3-MACHETE-BTCUSDT-PERP-1-SHORT"


def test_sequence_increments_per_symbol_independently():
    s = _make()
    b1 = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    b2 = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    e1 = s._effective_position_id(_Order(_inst("ETHUSDT-PERP"), OrderSide.BUY), None)
    assert str(b1).endswith("-1-LONG")
    assert str(b2).endswith("-2-LONG")
    assert str(e1).endswith("-1-LONG")  # ETH counter independent of BTC


def test_prefix_trailing_hyphen_is_stripped():
    s = _make(cfg_prefix="S3-MACHETE-")
    pid = s._effective_position_id(_Order(_inst("XUSDT-PERP"), OrderSide.BUY), None)
    assert str(pid) == "S3-MACHETE-XUSDT-PERP-1-LONG"  # no double hyphen


# ── explicit pass-through ─────────────────────────────────────────────────────
def test_explicit_position_id_passes_through_untouched():
    s = _make()
    explicit = PositionId("S8-ELLIOT-BTCUSDT-PERP-9-LONG")
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.BUY)
    assert s._effective_position_id(order, explicit) is explicit
    # counter must NOT advance when caller supplied an id
    minted = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    assert str(minted).endswith("-1-LONG")


# ── spot / NETTING opt-out ────────────────────────────────────────────────────
def test_spot_optout_never_mints():
    s = _make(hedging=False)
    order = _Order(_inst("BTCUSDT"), OrderSide.BUY)
    assert s._effective_position_id(order, None) is None


# ── reduce-only resolution ────────────────────────────────────────────────────
def test_reduce_only_sell_resolves_unique_long():
    pos = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-4-LONG"), PositionSide.LONG)
    s = _make(open_positions=[pos])
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL, is_reduce_only=True)
    assert s._effective_position_id(order, None) == pos.id


def test_reduce_only_buy_resolves_unique_short():
    pos = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-2-SHORT"), PositionSide.SHORT)
    s = _make(open_positions=[pos])
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.BUY, is_reduce_only=True)
    assert s._effective_position_id(order, None) == pos.id


def test_reduce_only_zero_matches_passes_through_and_warns():
    s = _make(open_positions=[])
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL, is_reduce_only=True)
    assert s._effective_position_id(order, None) is None
    assert any("could not be routed" in w for w in s.log.warnings)


def test_reduce_only_ambiguous_passes_through_and_warns():
    p1 = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-1-LONG"), PositionSide.LONG)
    p2 = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-2-LONG"), PositionSide.LONG)
    s = _make(open_positions=[p1, p2])
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL, is_reduce_only=True)
    # never denies a safety order — passes through unrouted rather than raising
    assert s._effective_position_id(order, None) is None
    assert any("2 candidates" in w for w in s.log.warnings)


def test_reduce_only_scoped_to_this_strategy_ignores_other_strategy_position():
    # Shared account: another strategy holds a same-symbol, same-side LONG.
    # The resolver must scope to THIS strategy (strategy_id=self.id) and never
    # attach the other strategy's position to our reduce order.
    own = _Position(
        PositionId("S3-MACHETE-BTCUSDT-PERP-1-LONG"), PositionSide.LONG, _OWN_ID,
    )
    other = _Position(
        PositionId("S8-ELLIOT-BTCUSDT-PERP-1-LONG"), PositionSide.LONG,
        "S8-ELLIOTV5HO-5M-BINANCE-NT-001",
    )
    s = _make(open_positions=[own, other])
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL, is_reduce_only=True)
    assert s._effective_position_id(order, None) == own.id


def test_reduce_only_ignores_wrong_side_position():
    short = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-1-SHORT"), PositionSide.SHORT)
    s = _make(open_positions=[short])
    # reduce-only SELL wants a LONG; the lone SHORT must not be matched
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.SELL, is_reduce_only=True)
    assert s._effective_position_id(order, None) is None


# ── restart-safe sequence seeding ─────────────────────────────────────────────
def test_sequence_seeded_from_existing_open_position_avoids_collision():
    # A position from before restart is still open at seq 5; the next mint
    # after restart must be 6, never re-mint 1 (which would collide).
    existing = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-5-LONG"), PositionSide.LONG)
    s = _make(open_positions=[existing], all_positions=[existing])
    pid = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    assert str(pid) == "S3-MACHETE-BTCUSDT-PERP-6-LONG"


def test_seeding_happens_once():
    existing = _Position(PositionId("S3-MACHETE-BTCUSDT-PERP-5-LONG"), PositionSide.LONG)
    s = _make(open_positions=[existing], all_positions=[existing])
    a = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    b = s._effective_position_id(_Order(_inst("BTCUSDT-PERP"), OrderSide.BUY), None)
    assert str(a).endswith("-6-LONG")
    assert str(b).endswith("-7-LONG")  # not re-seeded back to 6


# ── fail-closed missing prefix ────────────────────────────────────────────────
def test_missing_prefix_raises():
    s = _make(cfg_prefix="")  # empty prefix
    order = _Order(_inst("BTCUSDT-PERP"), OrderSide.BUY)
    with pytest.raises(ValueError, match="position_id_prefix"):
        s._effective_position_id(order, None)
