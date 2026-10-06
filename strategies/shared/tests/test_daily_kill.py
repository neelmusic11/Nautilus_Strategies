"""Tests for strategies.shared.daily_kill (Phase 1.3 of SLBT Gate-3
Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.4).

16 tests covering the L2 ``get_strategy_realized_pnl_today`` helper:
  - PG primary path returns the queried sum
  - PG outage (exception) falls back to cache + warns
  - PG disconnected (connected=False) falls back silently
  - pg=None falls back to cache
  - Cache fallback sums today's positions + excludes yesterday's
  - Cache fallback skips positions with None realized_pnl
  - Helper defaults `pg` arg to strategy._pg
  - _utc_today_start_ns rolls at midnight UTC
  - Strategy-id filter on cache fallback

§4.4 PG-primary contract: live_trades.pnl_abs sum where strategy_id matches
and exit_ts_ns >= 00:00 UTC today and status='closed'.

§4.4 fallback contract: cache.positions_closed(strategy_id=...) where
position.ts_closed >= today_start_ns; sum position.realized_pnl.as_double().
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from nautilus_trader.model.enums import PositionSide

from strategies.shared import daily_kill
from strategies.shared.tests._fixtures import (
    _PgRecorder,
    make_cache_stub,
    make_position_stub,
    make_strategy_stub,
)


# -----------------------------------------------------------------------------
# Helper for tests: cleanly inject a "now" so today-boundary computations are
# deterministic regardless of when the test runs.
# -----------------------------------------------------------------------------

_FIXED_NOW = datetime(2026, 5, 16, 14, 30, 0, tzinfo=timezone.utc)
_TODAY_START_NS = int(datetime(2026, 5, 16, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9)
_YESTERDAY_NOON_NS = int(datetime(2026, 5, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9)
_TODAY_NOON_NS = int(datetime(2026, 5, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9)


# -----------------------------------------------------------------------------
# _utc_today_start_ns
# -----------------------------------------------------------------------------

def test_utc_today_start_ns_returns_midnight_utc_of_now():
    """Returns nanoseconds since epoch for 00:00 UTC of the given datetime's date."""
    ns = daily_kill._utc_today_start_ns(_FIXED_NOW)
    assert ns == _TODAY_START_NS


def test_utc_today_start_ns_rolls_at_midnight_utc():
    """00:00:01 UTC the next day yields a different start_ns than 23:59:59 UTC the day before."""
    just_before = datetime(2026, 5, 16, 23, 59, 59, tzinfo=timezone.utc)
    just_after = datetime(2026, 5, 17, 0, 0, 1, tzinfo=timezone.utc)
    assert daily_kill._utc_today_start_ns(just_before) != daily_kill._utc_today_start_ns(just_after)
    # And the after-midnight value is exactly today (May 17) at 00:00.
    expected_after = int(datetime(2026, 5, 17, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9)
    assert daily_kill._utc_today_start_ns(just_after) == expected_after


def test_utc_today_start_ns_uses_utcnow_when_arg_is_none(monkeypatch):
    """Default arg path: uses ``_now_utc()`` (which wraps
    ``datetime.now(timezone.utc)``).

    Phase-1-closeout hardening: previously the fake returned 2026-05-16
    08:00 UTC which floored to ``_TODAY_START_NS``. If today's real UTC
    date happened to be 2026-05-16, a refactor that bypassed ``_now_utc``
    would still pass. Two protections:
      (a) fake returns a year well in the future (2030) so the result
          is *guaranteed* to differ from any real datetime.now() output,
      (b) explicit call_count assertion pins the indirection.
    """
    fake_now = datetime(2030, 7, 4, 8, 0, 0, tzinfo=timezone.utc)
    fake_calls = {"n": 0}

    def fake_now_utc():
        fake_calls["n"] += 1
        return fake_now

    monkeypatch.setattr(daily_kill, "_now_utc", fake_now_utc)

    ns = daily_kill._utc_today_start_ns(None)

    expected_2030_midnight = int(
        datetime(2030, 7, 4, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1e9
    )
    assert ns == expected_2030_midnight, (
        f"floor-to-midnight of fake 2030-07-04 08:00 UTC should equal "
        f"2030-07-04 00:00 UTC ({expected_2030_midnight}); got {ns}"
    )
    assert fake_calls["n"] >= 1, (
        "_now_utc indirection bypassed — the helper called "
        "datetime.now(timezone.utc) directly. Refactor regression."
    )


# -----------------------------------------------------------------------------
# PG primary path
# -----------------------------------------------------------------------------

def test_get_strategy_realized_pnl_today_pg_primary_returns_query_value(monkeypatch):
    """PG primary path: helper calls _query_pg_realized_pnl_since and returns
    its result without touching the cache."""
    pg = _PgRecorder(connected=True)
    captured_args: list = []

    def fake_query(pg_, strategy_id, since_ns):
        captured_args.append((pg_, strategy_id, since_ns))
        return 17.50

    monkeypatch.setattr(daily_kill, "_query_pg_realized_pnl_since", fake_query)
    strategy = make_strategy_stub(pg=pg)

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, pg=pg, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(17.50)
    assert captured_args[0][0] is pg
    assert captured_args[0][1] == str(strategy.id)
    assert captured_args[0][2] == _TODAY_START_NS


def test_get_strategy_realized_pnl_today_pg_exception_falls_back_to_cache_with_warning(
    monkeypatch, caplog
):
    """PG primary raises -> log warning + fall back to cache sum."""
    pg = _PgRecorder(connected=True)

    def fake_query_raises(pg_, strategy_id, since_ns):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(daily_kill, "_query_pg_realized_pnl_since", fake_query_raises)

    today_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=2.50,
        ts_closed=_TODAY_NOON_NS,
    )
    strategy = make_strategy_stub(
        pg=pg,
        cache=make_cache_stub(closed=[today_pos]),
    )

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        pnl = daily_kill.get_strategy_realized_pnl_today(strategy, pg=pg, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(2.50)
    assert any("PG primary failed" in rec.message for rec in caplog.records)


def test_get_strategy_realized_pnl_today_missing_verified_function_does_not_use_cache(
    monkeypatch,
):
    """Missing canonical DB function is a deployment fault, not a cache fallback."""
    pg = _PgRecorder(connected=True)

    class MissingFunctionError(Exception):
        pgcode = "42883"

    def fake_query_raises(pg_, strategy_id, since_ns):
        raise MissingFunctionError("function verified_realized_pnl does not exist")

    monkeypatch.setattr(daily_kill, "_query_pg_realized_pnl_since", fake_query_raises)
    today_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=2.50,
        ts_closed=_TODAY_NOON_NS,
    )
    strategy = make_strategy_stub(pg=pg, cache=make_cache_stub(closed=[today_pos]))

    with pytest.raises(MissingFunctionError):
        daily_kill.get_strategy_realized_pnl_today(strategy, pg=pg, now_utc=_FIXED_NOW)


def test_get_strategy_realized_pnl_today_pg_disconnected_uses_cache_silently(
    monkeypatch, caplog
):
    """PG connected=False -> use cache without warning (this is the expected
    state during PG maintenance windows, not a failure)."""
    pg = _PgRecorder(connected=False)
    # _query_pg_realized_pnl_since should NEVER be called when pg is not connected.
    monkeypatch.setattr(
        daily_kill,
        "_query_pg_realized_pnl_since",
        lambda *a, **kw: pytest.fail("PG query should not run when disconnected"),
    )

    today_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=3.00,
        ts_closed=_TODAY_NOON_NS,
    )
    strategy = make_strategy_stub(
        pg=pg,
        cache=make_cache_stub(closed=[today_pos]),
    )

    with caplog.at_level(logging.WARNING, logger="strategy_stub"):
        pnl = daily_kill.get_strategy_realized_pnl_today(strategy, pg=pg, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(3.00)
    # No warning for the "expected disconnected" case.
    assert not any("PG primary failed" in rec.message for rec in caplog.records)


def test_get_strategy_realized_pnl_today_pg_none_uses_cache():
    """pg=None -> use cache (no PG configured for this strategy)."""
    today_pos = make_position_stub(
        side=PositionSide.SHORT,
        post_fill_qty=0.0,
        realized_pnl_usdt=-1.25,
        ts_closed=_TODAY_NOON_NS,
    )
    strategy = make_strategy_stub(
        pg=None,
        cache=make_cache_stub(closed=[today_pos]),
    )

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, pg=None, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(-1.25)


# -----------------------------------------------------------------------------
# Cache fallback semantics
# -----------------------------------------------------------------------------

def test_cache_fallback_sums_only_positions_closed_today():
    """Cache fallback includes today's closed positions, excludes yesterday's
    (ts_closed < today_start_ns)."""
    today_pos1 = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=1.00,
        ts_closed=_TODAY_NOON_NS,
    )
    today_pos2 = make_position_stub(
        side=PositionSide.SHORT,
        post_fill_qty=0.0,
        realized_pnl_usdt=2.50,
        ts_closed=_TODAY_NOON_NS + 100,  # later today
    )
    yesterday_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=99.0,  # large value so test fails noisily if included
        ts_closed=_YESTERDAY_NOON_NS,
    )
    strategy = make_strategy_stub(
        pg=None,
        cache=make_cache_stub(closed=[today_pos1, today_pos2, yesterday_pos]),
    )

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    # Today only: 1.00 + 2.50 = 3.50; yesterday's 99 excluded.
    assert pnl == pytest.approx(3.50)


def test_cache_fallback_skips_positions_with_none_realized_pnl():
    """Some positions in cache may have realized_pnl=None (pre-FLAT-close
    state). Cache fallback must skip them without crashing."""
    today_real = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=4.00,
        ts_closed=_TODAY_NOON_NS,
    )
    today_no_pnl = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=None,  # not yet stamped
        ts_closed=_TODAY_NOON_NS,
    )
    strategy = make_strategy_stub(
        pg=None,
        cache=make_cache_stub(closed=[today_real, today_no_pnl]),
    )

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(4.00)


def test_cache_fallback_handles_empty_closed_list():
    """Strategy with no closed positions today returns 0.0 (not None / not crash)."""
    strategy = make_strategy_stub(pg=None, cache=make_cache_stub(closed=[]))

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == 0.0


# -----------------------------------------------------------------------------
# Default-arg behavior
# -----------------------------------------------------------------------------

def test_get_strategy_realized_pnl_today_defaults_pg_to_strategy_pg(monkeypatch):
    """If pg arg is omitted (None), the helper falls back to strategy._pg.

    Audit-driven hardening: capture the args passed to the monkeypatched
    query function so we verify the query actually ran (and was given
    strategy._pg as the pg arg), not that the test happened to return 7.0
    from some other path."""
    pg = _PgRecorder(connected=True)
    captured: list = []

    def fake_query(pg_, strategy_id, since_ns):
        captured.append((pg_, strategy_id, since_ns))
        return 7.0

    monkeypatch.setattr(daily_kill, "_query_pg_realized_pnl_since", fake_query)
    strategy = make_strategy_stub(pg=pg)

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(7.0)
    assert len(captured) == 1, "_query_pg_realized_pnl_since must be called once"
    assert captured[0][0] is pg, "default-arg path must pass strategy._pg as pg"


# -----------------------------------------------------------------------------
# Audit-driven additions (Lens B CRITICAL schema-pinning + Lens C HIGH gaps)
# -----------------------------------------------------------------------------

def test_query_sql_uses_canonical_column_and_status_names():
    """Lens B CRITICAL mitigation: schema-pinning test that asserts the SQL
    string uses live_trades schema-correct column names AND the canonical
    status filter, without needing Testcontainers PG.

    Pins:
      - canonical `verified_realized_pnl(...)` DB function;
        NOT local explicit-only `COALESCE(pnl_usdt_num, pnl_usdt::numeric)`.
      - status `IN ('closed', 'reconciled_closed')` per the canonical
        pattern at nui/manager/pg_trades.py:534 + nui/sdk/client.py:494.
        Omitting `reconciled_closed` silently misses bridge-healed PnL
        (nui_bridge_actor.py:2085).
      - `exit_ts_ns` filter for today-cutoff.
    """
    import inspect
    src = inspect.getsource(daily_kill._query_pg_realized_pnl_since)
    # Narrow to the SQL literal only — the docstring mentions pnl_abs as an
    # explanation, so a naive 'pnl_abs' not in src check would false-positive.
    sql_start = src.find("SELECT")
    sql_end = src.find('""",', sql_start)
    assert sql_start >= 0 and sql_end > sql_start, "could not locate SQL literal"
    sql = src[sql_start:sql_end]

    assert "verified_realized_pnl(" in sql, (
        "must use the canonical DB function so daily kill matches NUI "
        "verified realized PnL, including derivable rows"
    )
    assert "COALESCE(pnl_usdt_num, pnl_usdt::numeric)" not in sql
    assert "SUM(pnl_abs)" not in sql, (
        "must NOT SUM(pnl_abs) — there is no pnl_abs column in the "
        "live_trades schema; pnl_abs is only a PgTradeWriter parameter name"
    )
    assert "'closed'" in sql and "'reconciled_closed'" in sql, (
        "must include both 'closed' AND 'reconciled_closed' status values per "
        "the canonical pattern at nui/manager/pg_trades.py:534 + "
        "nui/sdk/client.py:494"
    )
    assert "exit_ts_ns" in sql, (
        "must filter on exit_ts_ns for the today-cutoff comparison"
    )


def test_cache_fallback_skips_positions_with_ts_closed_zero():
    """Lens C HIGH: ts_closed=0 (default sentinel for not-yet-closed
    positions) is falsy and must be skipped by the `if p.ts_closed` guard,
    not summed."""
    not_yet_closed = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=99.0,  # large sentinel; fail loudly if summed
        ts_closed=0,
    )
    strategy = make_strategy_stub(pg=None, cache=make_cache_stub(closed=[not_yet_closed]))

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == 0.0, "ts_closed=0 (falsy) must be skipped; got 99.0 if summed"


def test_cache_fallback_excludes_other_strategy_positions():
    """Lens C MEDIUM: positions belonging to a DIFFERENT strategy_id must
    not be summed. Verifies the cache.positions_closed(strategy_id=...)
    filter actually filters."""
    from nautilus_trader.model.identifiers import StrategyId
    from strategies.shared.tests._fixtures import DEFAULT_STRATEGY_ID

    own_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=5.00,
        ts_closed=_TODAY_NOON_NS,
        strategy_id=DEFAULT_STRATEGY_ID,
    )
    other_pos = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=999.0,  # large sentinel; fail loudly if summed
        ts_closed=_TODAY_NOON_NS,
        strategy_id=StrategyId("OTHER-001"),
    )
    strategy = make_strategy_stub(
        pg=None,
        cache=make_cache_stub(closed=[own_pos, other_pos]),
    )

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(5.00), (
        f"only own-strategy positions must be summed; got {pnl} "
        f"(expected 5.00; if 1004.0 then the strategy_id filter is broken)"
    )


def test_cache_fallback_dedicated_yesterday_exclusion():
    """Lens C HIGH: dedicated test for ts_closed < since_ts_ns (yesterday
    exclusion). Uses no in-test sentinel arithmetic — just one yesterday
    position alone, verify sum is 0."""
    yesterday_only = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=42.0,
        ts_closed=_YESTERDAY_NOON_NS,
    )
    strategy = make_strategy_stub(pg=None, cache=make_cache_stub(closed=[yesterday_only]))

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == 0.0, "yesterday-only position must produce 0.0 today-sum"


def test_cache_fallback_includes_position_closed_exactly_at_midnight():
    """Lens A nice-to-have: position closed AT 00:00:00.000 UTC today should
    be included (`>= since_ts_ns` is inclusive). Pins the cutoff semantic."""
    at_midnight = make_position_stub(
        side=PositionSide.LONG,
        post_fill_qty=0.0,
        realized_pnl_usdt=3.33,
        ts_closed=_TODAY_START_NS,  # exactly 00:00:00.000 UTC today
    )
    strategy = make_strategy_stub(pg=None, cache=make_cache_stub(closed=[at_midnight]))

    pnl = daily_kill.get_strategy_realized_pnl_today(strategy, now_utc=_FIXED_NOW)

    assert pnl == pytest.approx(3.33), (
        "position closed at exactly today_start_ns must be included "
        "(>= is inclusive)"
    )


# -----------------------------------------------------------------------------
# Idle-in-transaction release regression — Lens C audit finding 2026-05-17
# -----------------------------------------------------------------------------
# Mirrors the canonical pattern at tests/test_log_truth_helpers.py:192-257
# (incident 2026-05-16: 8.5d-old idle-in-tx sessions from fetch_log_truth_keys
# silently starved the Phase 2 NEW-1 migration for 4h).
#
# daily_kill._query_pg_realized_pnl_since fires on EVERY 30m bar via
# SL-11's _daily_kill_equity (Phase 3a PG-8, ElliotV5HO_30m_NT.py:393-435),
# so the accumulation rate is FAR higher than log_truth's once-per-startup
# leak — making this regression more consequential than the original.


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def execute(self, sql, params):
        pass

    def fetchone(self):
        return self._row


class _FakeConn:
    """Tracks tx-lifecycle calls so tests can assert the conn is not left
    in `idle in transaction` after a read. PgTradeWriter sets
    ``autocommit=False`` at nui/sdk/pg_trade_writer.py:113, so any SELECT
    implicitly opens a transaction that MUST be released."""

    def __init__(self, row):
        self._row = row
        self.commit_calls = 0
        self.rollback_calls = 0

    def cursor(self):
        return _FakeCursor(self._row)

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1


class _FakePg:
    def __init__(self, row, connected=True):
        self.connected = connected
        self._conn = _FakeConn(row)


def test_query_pg_realized_pnl_releases_tx_on_success_path():
    """REGRESSION (incident 2026-05-16 — pattern detected by Lens C audit
    on 2026-05-17): _query_pg_realized_pnl_since must release the
    connection's implicit transaction (commit or rollback) on the success
    path. Without this, psycopg2 leaves the conn in `idle in transaction`
    state, accumulating AccessShareLocks on live_trades and silently
    starving future DDL.

    Production fingerprint (log_truth incident): two s1_vd strategy
    containers held tx open for 8.5 days, blocking the Phase 2 NEW-1
    migration for 4h with manager healthz failing every 5s on
    lock-timeout.

    Why this regression matters MORE than the log_truth case: daily_kill
    fires on EVERY 30m bar (48× per pair per day) via SL-11's
    _daily_kill_equity (PG-8, b6d813d/3e32657). With the SLBT fleet
    wave (SL-08/SL-05/SL-06/SL-16 retrofits to follow), accumulation
    rate would be hundreds of leaked tx/day vs log_truth's
    once-per-startup."""
    pg = _FakePg(row=(123.45,))

    result = daily_kill._query_pg_realized_pnl_since(
        pg, "s5_elliotv5ho_30m_binance_nt", _TODAY_START_NS,
    )

    assert result == pytest.approx(123.45), (
        "function must continue to return the correct sum"
    )
    conn = pg._conn
    total_releases = conn.commit_calls + conn.rollback_calls
    assert total_releases >= 1, (
        "After _query_pg_realized_pnl_since returns, the conn's implicit "
        "tx MUST be released (commit or rollback). Either is acceptable "
        "for a read-only query. Got commit_calls=%d rollback_calls=%d "
        "— missing release is the same class of bug as the 2026-05-16 "
        "8.5d-idle-in-tx incident on fetch_log_truth_keys."
        % (conn.commit_calls, conn.rollback_calls)
    )


def test_query_pg_realized_pnl_returns_negative_infinity_when_unknown_rows_exist():
    """Unknown closed PnL must fail closed for daily-kill equity checks."""
    pg = _FakePg(row=(0.0, 1))

    result = daily_kill._query_pg_realized_pnl_since(
        pg, "s5_elliotv5ho_30m_binance_nt", _TODAY_START_NS,
    )

    assert result == float("-inf")


def test_query_pg_realized_pnl_releases_tx_on_exception_path():
    """Same release guarantee on the failure path. If the SELECT raises
    (e.g., live_trades schema drift, table lock conflict), the wrapper
    must STILL release the tx — otherwise a partially-opened tx leaks
    forever."""
    class _RaisingCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, sql, params):
            raise RuntimeError("simulated query-time failure")

        def fetchone(self):
            return None

    class _RaisingConn:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0

        def cursor(self):
            return _RaisingCursor()

        def commit(self):
            self.commit_calls += 1

        def rollback(self):
            self.rollback_calls += 1

    conn = _RaisingConn()
    pg = SimpleNamespace(connected=True, _conn=conn)

    with pytest.raises(RuntimeError):
        daily_kill._query_pg_realized_pnl_since(
            pg, "s5_elliotv5ho_30m_binance_nt", _TODAY_START_NS,
        )

    total_releases = conn.commit_calls + conn.rollback_calls
    assert total_releases >= 1, (
        "Exception path must also release the tx so the conn isn't left "
        "idle-in-transaction. Got commit_calls=%d rollback_calls=%d."
        % (conn.commit_calls, conn.rollback_calls)
    )
