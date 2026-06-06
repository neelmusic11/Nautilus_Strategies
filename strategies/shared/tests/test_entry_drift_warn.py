"""Tests for strategies.shared.entry_drift_warn (P7-K H8 helper).

Covers the one-shot startup WARN scanner for the P7-C-era multi-slice
under-recording bug. The helper compares ``cache.positions_open``
quantities against ``live_trades.qty`` and emits an operator-readable
WARN per drift instance. See docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md
§7 (H8).
"""
from __future__ import annotations

from typing import Iterable, Optional

import logging
import pytest

from nautilus_trader.model.enums import PositionSide

from strategies.shared import entry_drift_warn
from strategies.shared.tests._fixtures import (
    DEFAULT_STRATEGY_ID,
    _StrategyStubCfg,
    make_position_stub,
    make_strategy_stub,
)


class _StubCursor:
    def __init__(self, rows: Iterable[tuple]):
        self._rows = list(rows)
        self._query: Optional[str] = None
        self._params = None
        self.executed: list = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self._rows)


class _StubConn:
    def __init__(self, rows: Iterable[tuple], raise_on_execute: bool = False):
        self._rows = list(rows)
        self._raise = raise_on_execute
        self.rollback_called = False
        self._cursor: Optional[_StubCursor] = None

    def cursor(self):
        cur = _StubCursor(self._rows)
        if self._raise:
            def _raise(*_a, **_kw):
                raise RuntimeError("simulated PG failure")
            cur.execute = _raise  # type: ignore[assignment]
        self._cursor = cur
        return cur

    def rollback(self):
        self.rollback_called = True


class _StubPg:
    """Mirrors the relevant slice of ``PgTradeWriter``:
      - ``.connected`` (bool property)
      - ``._conn`` (psycopg2-like connection)
      - ``._strategy_id`` (the nui_strategy_id-derived write-side key)
    The H8 helper reads all three after R2-5 simplification."""

    def __init__(
        self,
        rows: Iterable[tuple] = (),
        connected: bool = True,
        raise_on_execute: bool = False,
        no_conn: bool = False,
        strategy_id: Optional[str] = "test_strategy",
    ):
        self._connected = connected
        self._conn = None if no_conn else _StubConn(
            rows, raise_on_execute=raise_on_execute,
        )
        self._strategy_id = strategy_id

    @property
    def connected(self):
        return self._connected


def _make_strategy_with_positions(positions, pg=None):
    """Build a strategy stub whose ``cache.positions_open`` returns the
    given positions and whose ``_pg`` is the given _StubPg."""
    strategy = make_strategy_stub()
    if pg is not None:
        strategy._pg = pg

    def _positions_open(strategy_id=None):
        return list(positions)

    strategy.cache.positions_open = _positions_open  # type: ignore[assignment]
    return strategy


# -----------------------------------------------------------------------------
# Short-circuit / silent no-op paths
# -----------------------------------------------------------------------------

def test_pg_none_returns_zero_silently(caplog):
    """No PG writer wired -> helper returns 0 without WARN."""
    strategy = make_strategy_stub()
    strategy._pg = None

    with caplog.at_level(logging.WARNING):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    assert caplog.records == []


def test_pg_not_connected_returns_zero_silently(caplog):
    """PG present but not connected -> skip silently."""
    strategy = _make_strategy_with_positions(
        [], pg=_StubPg(connected=False),
    )

    with caplog.at_level(logging.WARNING):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    assert caplog.records == []


def test_no_open_positions_returns_zero(caplog):
    """Strategy has zero open positions -> no scan, no WARN."""
    strategy = _make_strategy_with_positions([], pg=_StubPg(rows=()))

    with caplog.at_level(logging.WARNING):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    assert caplog.records == []


def test_pg_conn_none_returns_zero_silently(caplog):
    """PG writer present, connected, but _conn is None (e.g. between
    reconnect attempts) -> skip silently. Caller's responsibility to
    rerun the helper later, not the helper's to retry."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    strategy = _make_strategy_with_positions(
        [pos], pg=_StubPg(no_conn=True),
    )

    with caplog.at_level(logging.WARNING):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    assert caplog.records == []


# -----------------------------------------------------------------------------
# Drift detection — happy path + edge cases
# -----------------------------------------------------------------------------

def test_single_drift_emits_warn_with_operator_actionable_message(caplog):
    """Cache shows qty=397, PG shows qty=67 (the audited B-trade pattern).
    WARN must contain: nt_position_id, symbol, cache_qty, pg_qty, the
    P7-C/P7-K context, and an operator action hint."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=397.0, qty_precision=0,
    )
    pg = _StubPg(rows=[(pos.id.value, 67.0)])
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 1
    warns = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    msg = warns[0]
    assert "[P7-K H8]" in msg
    assert pos.id.value in msg
    assert "BTCUSDT" in msg
    assert "quantity=397" in msg
    assert "live_trades.qty=67" in msg
    assert "330" in msg  # cache - pg drift
    # Operator action hint present.
    assert "close this position" in msg or "manual SQL UPDATE" in msg


def test_no_drift_no_warn(caplog):
    """Cache and PG agree -> no WARN, count=0."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
    )
    pg = _StubPg(rows=[(pos.id.value, 0.001)])
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warns == []


def test_pg_qty_greater_than_cache_no_warn(caplog):
    """Defensive: PG > cache is NOT the P7-C bug class (that pattern
    would be PG over-recording). Helper does not WARN — only emits on
    cache > pg drift."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=100.0, qty_precision=0,
    )
    pg = _StubPg(rows=[(pos.id.value, 250.0)])
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0


def test_position_absent_from_pg_skipped(caplog):
    """Cache shows a position with no matching open PG row. This is the
    different "bridge reconciliation" drift class — H8 explicitly skips
    it and lets the bridge handle it."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
    )
    pg = _StubPg(rows=[])  # no matching PG rows
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_position_with_zero_cache_qty_skipped(caplog):
    """Cache position with qty=0 (transient FLAT moment during a
    cascade) -> skip. Comparing 0 against a PG row would always satisfy
    the cache > pg gate falsely."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=0.001, qty_precision=3,
    )
    # Mutate to FLAT.
    from nautilus_trader.model.objects import Quantity
    pos.quantity = Quantity(0.0, precision=3)
    pg = _StubPg(rows=[(pos.id.value, 100.0)])  # phantom large pg row
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0


def test_drift_below_fuzz_threshold_no_warn(caplog):
    """Drift below the 1e-9 absolute fuzz floor is treated as float-
    arithmetic noise, not a real under-recording."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=1.0, qty_precision=0,
    )
    pg = _StubPg(rows=[(pos.id.value, 1.0 - 1e-12)])  # tiny noise
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0


def test_multiple_positions_emits_one_warn_per_drift(caplog):
    """Two open positions, only one with drift -> 1 WARN. Confirms the
    helper iterates correctly and doesn't bail after the first WARN."""
    from strategies.shared.position_id import build_hedging_position_id
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    pos_drifted = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=397.0,
        qty_precision=0,
        position_id=build_hedging_position_id("S4", "BTCUSDT", 1, PositionSide.LONG),
        instrument_id=InstrumentId(Symbol("BTCUSDT"), Venue("BINANCE")),
    )
    pos_clean = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.001,
        qty_precision=3,
        position_id=build_hedging_position_id("S4", "ETHUSDT", 2, PositionSide.LONG),
        instrument_id=InstrumentId(Symbol("ETHUSDT"), Venue("BINANCE")),
    )
    pg = _StubPg(rows=[
        (pos_drifted.id.value, 67.0),  # drift
        (pos_clean.id.value, 0.001),   # clean
    ])
    strategy = _make_strategy_with_positions([pos_drifted, pos_clean], pg=pg)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 1
    warns = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    # WARN is for the drifted position, not the clean one.
    assert pos_drifted.id.value in warns[0]
    assert pos_clean.id.value not in warns[0]


def test_pg_query_failure_logs_error_returns_zero(caplog):
    """PG query raises -> helper catches, logs ERROR once via the module
    logger, returns 0. Does NOT propagate the exception."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    pg = _StubPg(rows=[], raise_on_execute=True)
    strategy = _make_strategy_with_positions([pos], pg=pg)

    with caplog.at_level(logging.ERROR):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0
    errs = [
        r for r in caplog.records
        if r.levelno == logging.ERROR
        and "PG query for live_trades.qty failed" in r.message
    ]
    assert len(errs) == 1


def test_pg_query_executes_with_strategy_id_and_status_open_filter():
    """Validate the canonical query shape: SELECT nt_position_id, qty
    WHERE strategy_id = %s AND status = 'open' AND nt_position_id
    IS NOT NULL. A regression that drops the open-filter would silently
    surface closed-row qty as drift signal."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    pg = _StubPg(rows=[(pos.id.value, 0.001)])
    strategy = _make_strategy_with_positions([pos], pg=pg)

    entry_drift_warn.warn_on_currently_open_drift(strategy)

    sql, params = pg._conn._cursor.executed[0]
    assert "FROM live_trades" in sql
    assert "WHERE strategy_id = %s" in sql
    assert "status = 'open'" in sql
    assert "nt_position_id IS NOT NULL" in sql
    # R1-CRIT-1 + R2-5: filter key sourced from ``pg._strategy_id`` (the
    # PgTradeWriter's own attribute populated from cfg.nui_strategy_id at
    # construction). NOT NT-core's ``StrategyId.value``.
    assert params == (pg._strategy_id,)


def test_pg_query_rollback_runs_in_finally_after_success():
    """Mirrors the log_truth pattern: after a SELECT, the implicit
    transaction must be rolled back so the conn doesn't end up
    'idle in transaction'. This was a real incident on 2026-05-16."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    pg = _StubPg(rows=[(pos.id.value, 0.001)])
    strategy = _make_strategy_with_positions([pos], pg=pg)

    entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert pg._conn.rollback_called is True


def test_pg_query_rollback_runs_in_finally_after_failure():
    """The rollback must fire even when the query raises."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    pg = _StubPg(rows=[], raise_on_execute=True)
    strategy = _make_strategy_with_positions([pos], pg=pg)

    entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert pg._conn.rollback_called is True


def test_h8_uses_pg_writer_strategy_id_attribute_directly(caplog):
    """R2-5: the PG ``live_trades.strategy_id`` column is written by
    PgTradeWriter using its own ``self._strategy_id`` (set from
    cfg.nui_strategy_id at construction, pg_trade_writer.py:116). The
    H8 helper reads the writer's attribute directly — eliminates the
    cfg-resolver dependency and works regardless of the strategy's cfg
    alias (cfg / _cfg / config). Test: strip every cfg alias from the
    strategy; the H8 query still uses pg._strategy_id."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=397.0, qty_precision=0,
    )
    pg = _StubPg(rows=[(pos.id.value, 67.0)])
    pg._strategy_id = "explicit_writer_id"
    strategy = _make_strategy_with_positions([pos], pg=pg)
    # Strip all cfg aliases to prove the helper doesn't depend on them.
    for attr in ("cfg", "_cfg", "config"):
        if hasattr(strategy, attr):
            delattr(strategy, attr)

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 1
    sql, params = pg._conn._cursor.executed[0]
    # Filter key sourced from pg._strategy_id, NOT any cfg attribute.
    assert params == ("explicit_writer_id",)


def test_h8_short_circuits_when_pg_writer_has_no_strategy_id(caplog):
    """Defence-in-depth: a PgTradeWriter without ``_strategy_id`` set
    must short-circuit cleanly rather than send a query with None /
    empty string (which would silently match nothing or worse)."""
    pos = make_position_stub(post_fill_qty=0.001, qty_precision=3)
    pg = _StubPg(rows=[])
    pg._strategy_id = None
    strategy = _make_strategy_with_positions([pos], pg=pg)

    result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert result == 0


def test_positions_open_with_strategy_id_kwarg_fallback_to_no_arg(caplog):
    """Compat: older cache shims may not accept ``strategy_id=`` kwarg.
    Helper falls back to ``positions_open()`` no-arg call rather than
    raising."""
    pos = make_position_stub(
        side=PositionSide.LONG, post_fill_qty=397.0, qty_precision=0,
    )
    pg = _StubPg(rows=[(pos.id.value, 67.0)])
    strategy = make_strategy_stub()
    strategy._pg = pg

    calls = []

    def _positions_open_no_kwarg(*args, **kwargs):
        if "strategy_id" in kwargs:
            calls.append("kwarg")
            raise TypeError("positions_open() got unexpected keyword 'strategy_id'")
        calls.append("noarg")
        return [pos]

    strategy.cache.positions_open = _positions_open_no_kwarg  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        result = entry_drift_warn.warn_on_currently_open_drift(strategy)

    assert calls == ["kwarg", "noarg"]
    assert result == 1
