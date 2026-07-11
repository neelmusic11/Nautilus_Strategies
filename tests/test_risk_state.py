"""Regression coverage for strategies/shared/risk_state.py (PG-backed peak/halted store).

NOTE (2026-07-10, T-P2-04): this file was rewritten. The prior version tested a Redis
implementation (``_set_client_for_test`` / ``risk:<sid>:peak`` keys) that no longer
exists — risk_state.py became PG-backed (``_UPSERT_PEAK_SQL`` / psycopg2 /
``_set_conn_for_test``) in an earlier refactor and the test was never updated, so it had
been fully RED (20 failed + 20 errors). This rewrite matches the current PG implementation
and adds T-P2-04 coverage: peak_equity is now NUMERIC(20,8), so the writer binds a Decimal
at the boundary (not a raw float) and refuses non-finite values (NUMERIC rejects Infinity).

Harness: a fake psycopg2 connection captures the exact SQL + params the writer emits and
serves canned fetch rows — mirroring NT-V3 tests/test_p2_03_live_trades_numeric.py. No live
DB, no Redis.
"""
from __future__ import annotations

import math
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── fake psycopg2 connection: capture SQL+params, serve canned rows ─────────────
class _RecordingCursor:
    def __init__(self, log: list, fetch_row) -> None:
        self.log = log
        self._fetch_row = fetch_row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.log.append((sql, params))

    def fetchone(self):
        return self._fetch_row


class _RecordingConn:
    """Stands in for a psycopg2 connection. ``fetch_row`` is what fetchone() returns."""

    def __init__(self, fetch_row=None, raise_on_execute: bool = False) -> None:
        self.executed: list = []
        self._fetch_row = fetch_row
        self._raise = raise_on_execute

    def cursor(self):
        if self._raise:
            raise RuntimeError("simulated PG failure")
        return _RecordingCursor(self.executed, self._fetch_row)


@pytest.fixture
def risk_state(monkeypatch):
    """Reimport the module with a clean module-level connection cache."""
    import importlib
    import strategies.shared.risk_state as mod
    importlib.reload(mod)
    yield mod
    mod._set_conn_for_test(None)


def _params_of(conn: _RecordingConn, verb: str):
    return [p for s, p in conn.executed if s.strip().lower().startswith(verb)]


# ── save_peak: Decimal-at-boundary (T-P2-04) ────────────────────────────────────
def test_save_peak_binds_decimal_not_float(risk_state):
    conn = _RecordingConn()
    risk_state._set_conn_for_test(conn)

    assert risk_state.save_peak("s6", 12_345.67) is True
    inserts = _params_of(conn, "insert")
    assert inserts, "save_peak must emit the UPSERT"
    sid, value = inserts[0]
    assert sid == "s6"
    assert isinstance(value, Decimal), f"peak must be bound as Decimal, got {type(value)}"
    assert value == Decimal("12345.67")


def test_save_peak_binds_str_repr_of_float(risk_state):
    conn = _RecordingConn()
    risk_state._set_conn_for_test(conn)
    value = 12_345.678_901_234_5
    risk_state.save_peak("s6", value)
    _, bound = _params_of(conn, "insert")[0]
    # White-box: the BOUND param is Decimal(str(float)) — the shortest round-trip repr.
    # NOTE: this is the value handed to psycopg2, NOT the value the DB keeps —
    # numeric(20,8) rounds to scale 8 on INSERT (immaterial at equity magnitudes ~1e4).
    assert bound == Decimal(str(value))


def test_save_peak_never_raises_on_none_or_non_numeric(risk_state):
    """save_peak's contract is 'never raises'. A None / non-numeric peak (e.g. a caller
    bug) must fail closed (return False) without touching the DB, not raise out."""
    conn = _RecordingConn()
    risk_state._set_conn_for_test(conn)
    for bad in (None, "not-a-number", object()):
        assert risk_state.save_peak("s6", bad) is False
    assert conn.executed == [], "bad peak must NOT reach the DB"


# ── save_peak: non-finite guard (NUMERIC rejects Infinity; NaN is meaningless) ──
@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_save_peak_refuses_non_finite(risk_state, bad):
    conn = _RecordingConn()
    risk_state._set_conn_for_test(conn)
    assert risk_state.save_peak("s6", bad) is False
    assert conn.executed == [], "non-finite peak must NOT reach the DB"
    assert not math.isfinite(bad)  # sanity


# ── load_peak: coerces the NUMERIC (Decimal) row back to float ──────────────────
def test_load_peak_returns_float_from_decimal_row(risk_state):
    conn = _RecordingConn(fetch_row=(Decimal("9500.25000000"),))
    risk_state._set_conn_for_test(conn)
    got = risk_state.load_peak("s6", fallback=10_000.0)
    assert isinstance(got, float) and got == 9500.25


def test_load_peak_fallback_on_missing_row(risk_state):
    conn = _RecordingConn(fetch_row=None)
    risk_state._set_conn_for_test(conn)
    assert risk_state.load_peak("s6", fallback=5_000.0) == 5_000.0


def test_load_peak_fallback_on_null_value(risk_state):
    conn = _RecordingConn(fetch_row=(None,))
    risk_state._set_conn_for_test(conn)
    assert risk_state.load_peak("s6", fallback=7_000.0) == 7_000.0


# ── no-connection fallbacks (PG unavailable) ────────────────────────────────────
def test_load_peak_fallback_when_no_conn(risk_state, monkeypatch):
    monkeypatch.setattr(risk_state, "_get_conn", lambda: None)
    assert risk_state.load_peak("s6", fallback=10_000.0) == 10_000.0


def test_save_peak_noop_when_no_conn(risk_state, monkeypatch):
    monkeypatch.setattr(risk_state, "_get_conn", lambda: None)
    assert risk_state.save_peak("s6", 12_345.67) is False


# ── error path invalidates the cached connection so the next call reconnects ────
def test_save_peak_returns_false_and_invalidates_on_error(risk_state):
    conn = _RecordingConn(raise_on_execute=True)
    risk_state._set_conn_for_test(conn)
    assert risk_state.save_peak("s6", 12_345.67) is False
    assert risk_state._conn is None


# ── input validation: empty strategy_id never touches the DB ────────────────────
def test_empty_strategy_id_rejected_without_touching_db(risk_state):
    conn = _RecordingConn()
    risk_state._set_conn_for_test(conn)
    assert risk_state.load_peak("", fallback=10_000.0) == 10_000.0
    assert risk_state.save_peak("", 12_345.67) is False
    assert conn.executed == []


# ── drawdown-gate scenario (the actual bug the peak-persistence fixes) ──────────
def test_drawdown_scenario_restart_preserves_peak(risk_state):
    """Session HWM survives a restart so the drawdown gate measures from the true peak."""
    save_conn = _RecordingConn()
    risk_state._set_conn_for_test(save_conn)
    assert risk_state.save_peak("s6", 12_500.0) is True

    # Simulate restart: a fresh SELECT returns the persisted (NUMERIC) peak.
    load_conn = _RecordingConn(fetch_row=(Decimal("12500.00000000"),))
    risk_state._set_conn_for_test(load_conn)
    restored = risk_state.load_peak("s6", fallback=10_000.0)
    assert restored == 12_500.0

    equity_now = 9_500.0
    drawdown = (equity_now - restored) / restored
    assert drawdown < -0.20, "drawdown from the true HWM must exceed the circuit-breaker"
