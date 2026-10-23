"""Strict unit tests for the S8 BTC 6-hour regime tracker."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

import numpy as np
import pandas as pd
import pytest

from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_tracker import (
    REGIME_LEVERAGE,
    RegimeSnapshot,
    S8RegimeTracker,
    expected_completed_open,
    load_btc_6h_candles,
)


UTC = timezone.utc
INTERVAL = timedelta(hours=6)
BOUNDARY = datetime(2026, 1, 2, 6, tzinfo=UTC)
EXPECTED = datetime(2026, 1, 2, 0, tzinfo=UTC)


def _frame(
    *,
    count: int = 500,
    latest: datetime = EXPECTED,
) -> pd.DataFrame:
    timestamps = [latest - INTERVAL * i for i in reversed(range(count))]
    closes = np.linspace(100.0, 200.0, count)
    return pd.DataFrame(
        {
            "ts": timestamps,
            "open": closes - 0.25,
            "high": closes + 1.0,
            "low": closes - 1.0,
            "close": closes + 0.25,
        }
    )


def _tracker(
    loader,
    *,
    classifier=lambda frame, *, logger: ("A", 1.0, 1.0),
    now: datetime = BOUNDARY + timedelta(seconds=30),
    stale_grace_s: int = 300,
) -> S8RegimeTracker:
    return S8RegimeTracker(
        "postgresql://unused",
        loader=loader,
        classifier=classifier,
        clock=lambda: now,
        stale_grace_s=stale_grace_s,
    )


@pytest.mark.parametrize(
    ("state", "leverage"),
    [("A", 3), ("B", 3), ("C", 2), ("D", 1)],
)
def test_healthy_snapshot_maps_classifier_state_to_exact_leverage(state, leverage):
    seen: dict[str, object] = {}

    def classifier(frame, *, logger):
        seen["frame"] = frame
        seen["logger"] = logger
        return state, 9.0, 9.0

    tracker = _tracker(lambda dsn, cutoff: _frame(), classifier=classifier)

    snapshot = tracker.refresh()

    assert snapshot == RegimeSnapshot(
        state=state,
        target_leverage=leverage,
        source_open_ts=EXPECTED,
        calculated_at=BOUNDARY + timedelta(seconds=30),
        data_status="healthy",
        detail="BTC 6h regime calculated from 500 completed candles",
    )
    assert list(seen["frame"].columns) == ["ts", "open", "high", "low", "close"]
    assert seen["logger"] is tracker.logger
    assert tracker.snapshot is snapshot
    assert tracker.is_current_for_expected_interval()


def test_leverage_mapping_and_snapshot_are_immutable():
    assert isinstance(REGIME_LEVERAGE, MappingProxyType)
    assert dict(REGIME_LEVERAGE) == {"A": 3, "B": 3, "C": 2, "D": 1}
    with pytest.raises(TypeError):
        REGIME_LEVERAGE["A"] = 99

    snapshot = RegimeSnapshot("D", 1, None, EXPECTED, "missing", "no data")
    with pytest.raises(FrozenInstanceError):
        snapshot.state = "A"


@pytest.mark.parametrize("grace", [59, 3601])
def test_stale_grace_bounds_are_enforced(grace):
    with pytest.raises(ValueError, match="stale_grace_s"):
        _tracker(lambda dsn, cutoff: _frame(), stale_grace_s=grace)


@pytest.mark.parametrize("grace", [60, 3600])
def test_stale_grace_bounds_are_inclusive(grace):
    assert (
        _tracker(lambda dsn, cutoff: _frame(), stale_grace_s=grace).stale_grace_s
        == grace
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 1, 2, 0, 0, tzinfo=UTC), datetime(2026, 1, 1, 18, tzinfo=UTC)),
        (datetime(2026, 1, 2, 5, 59, tzinfo=UTC), datetime(2026, 1, 1, 18, tzinfo=UTC)),
        (datetime(2026, 1, 2, 6, 0, tzinfo=UTC), datetime(2026, 1, 2, 0, tzinfo=UTC)),
        (datetime(2026, 1, 2, 11, 59, tzinfo=UTC), datetime(2026, 1, 2, 0, tzinfo=UTC)),
        (datetime(2026, 1, 2, 12, 0, tzinfo=UTC), datetime(2026, 1, 2, 6, tzinfo=UTC)),
        (datetime(2026, 1, 2, 17, 59, tzinfo=UTC), datetime(2026, 1, 2, 6, tzinfo=UTC)),
        (datetime(2026, 1, 2, 18, 0, tzinfo=UTC), datetime(2026, 1, 2, 12, tzinfo=UTC)),
        (
            datetime(2026, 1, 2, 23, 59, tzinfo=UTC),
            datetime(2026, 1, 2, 12, tzinfo=UTC),
        ),
    ],
)
def test_expected_completed_open_covers_all_utc_boundaries(now, expected):
    assert expected_completed_open(now) == expected


def test_expected_completed_open_rejects_naive_and_normalizes_aware_offset():
    with pytest.raises(ValueError, match="timezone-aware"):
        expected_completed_open(datetime(2026, 1, 2, 6))

    dubai = timezone(timedelta(hours=4))
    assert expected_completed_open(datetime(2026, 1, 2, 10, tzinfo=dubai)) == EXPECTED


def test_refresh_propagates_expected_cutoff_to_loader():
    calls = []

    def loader(dsn, cutoff):
        calls.append((dsn, cutoff))
        return _frame()

    snapshot = _tracker(loader).refresh()

    assert snapshot.data_status == "healthy"
    assert calls == [("postgresql://unused", EXPECTED)]


@pytest.mark.parametrize("count", [499, 501])
def test_invalid_count_fails_safe(count):
    snapshot = _tracker(lambda dsn, cutoff: _frame(count=count)).refresh()

    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == (
        "D",
        1,
        "invalid",
    )
    assert f"exactly 500 candles, got {count}" in snapshot.detail


@pytest.mark.parametrize("problem", ["duplicate", "descending", "gap"])
def test_duplicate_order_and_gap_are_invalid(problem):
    frame = _frame()
    if problem == "duplicate":
        frame.loc[200, "ts"] = frame.loc[199, "ts"]
    elif problem == "descending":
        frame.loc[[199, 200], "ts"] = frame.loc[[200, 199], "ts"].to_numpy()
    else:
        frame.loc[200:, "ts"] += INTERVAL

    snapshot = _tracker(lambda dsn, cutoff: frame).refresh()

    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == (
        "D",
        1,
        "invalid",
    )
    assert any(word in snapshot.detail for word in ("strictly increasing", "6 hours"))


def test_naive_or_non_utc_row_timestamps_are_invalid():
    naive = _frame()
    naive["ts"] = naive["ts"].dt.tz_localize(None)
    assert _tracker(lambda dsn, cutoff: naive).refresh().data_status == "invalid"

    non_utc = _frame()
    non_utc["ts"] = non_utc["ts"].map(
        lambda ts: ts.to_pydatetime().astimezone(timezone(timedelta(hours=1)))
    )
    snapshot = _tracker(lambda dsn, cutoff: non_utc).refresh()
    assert snapshot.data_status == "invalid"
    assert "UTC" in snapshot.detail


def test_future_or_incomplete_row_is_not_silently_filtered():
    snapshot = _tracker(
        lambda dsn, cutoff: _frame(latest=EXPECTED + INTERVAL)
    ).refresh()

    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == (
        "D",
        1,
        "invalid",
    )
    assert "later than expected completed candle" in snapshot.detail


@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf, 0.0, -1.0])
@pytest.mark.parametrize("column", ["open", "high", "low", "close"])
def test_nonfinite_and_nonpositive_ohlc_are_invalid(column, value):
    frame = _frame()
    frame.loc[20, column] = value

    snapshot = _tracker(lambda dsn, cutoff: frame).refresh()

    assert snapshot.data_status == "invalid"
    assert "finite and strictly positive" in snapshot.detail


@pytest.mark.parametrize(
    ("column", "value", "detail"),
    [
        ("high", 50.0, "high must be >= low"),
        ("open", 50.0, "open must be within"),
        ("open", 250.0, "open must be within"),
        ("close", 50.0, "close must be within"),
        ("close", 250.0, "close must be within"),
    ],
)
def test_inverted_or_out_of_range_ohlc_are_invalid(column, value, detail):
    frame = _frame()
    frame.loc[20, column] = value

    snapshot = _tracker(lambda dsn, cutoff: frame).refresh()

    assert snapshot.data_status == "invalid"
    assert detail in snapshot.detail


def test_one_interval_behind_during_grace_retains_last_healthy_snapshot():
    times = iter([BOUNDARY - timedelta(seconds=1), BOUNDARY + timedelta(seconds=30)])
    load_count = 0

    def loader(dsn, cutoff):
        nonlocal load_count
        load_count += 1
        latest = cutoff if load_count == 1 else cutoff - INTERVAL
        return _frame(latest=latest)

    tracker = S8RegimeTracker(
        "postgresql://unused",
        loader=loader,
        classifier=lambda frame, *, logger: ("B", 0, 0),
        clock=lambda: next(times),
    )
    healthy = tracker.refresh()

    grace = tracker.refresh()

    assert healthy.data_status == "healthy"
    assert grace == RegimeSnapshot(
        state="B",
        target_leverage=3,
        source_open_ts=EXPECTED - INTERVAL,
        calculated_at=BOUNDARY + timedelta(seconds=30),
        data_status="grace",
        detail="latest BTC 6h candle is one interval behind during ingestion grace; retaining last healthy regime",
    )
    assert not tracker.is_current_for_expected_interval(
        BOUNDARY + timedelta(seconds=30)
    )


def test_grace_does_not_reuse_healthy_snapshot_older_than_latest_loaded_candle():
    old_boundary = BOUNDARY - 4 * INTERVAL
    times = iter(
        [old_boundary + timedelta(seconds=30), BOUNDARY + timedelta(seconds=30)]
    )
    load_count = 0

    def loader(dsn, cutoff):
        nonlocal load_count
        load_count += 1
        latest = cutoff if load_count == 1 else cutoff - INTERVAL
        return _frame(latest=latest)

    tracker = S8RegimeTracker(
        "postgresql://unused",
        loader=loader,
        classifier=lambda frame, *, logger: ("A", 0, 0),
        clock=lambda: next(times),
    )
    assert tracker.refresh().data_status == "healthy"

    grace = tracker.refresh()

    assert grace.state == "D"
    assert grace.target_leverage == 1
    assert grace.source_open_ts == EXPECTED - INTERVAL
    assert grace.data_status == "grace"
    assert "no healthy regime cached" in grace.detail


def test_one_interval_behind_during_grace_without_history_uses_d_one_x():
    tracker = _tracker(lambda dsn, cutoff: _frame(latest=EXPECTED - INTERVAL))

    snapshot = tracker.refresh()

    assert snapshot == RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=EXPECTED - INTERVAL,
        calculated_at=BOUNDARY + timedelta(seconds=30),
        data_status="grace",
        detail="latest BTC 6h candle is one interval behind during ingestion grace; no healthy regime cached",
    )


def test_one_interval_behind_after_grace_is_stale():
    now = BOUNDARY + timedelta(seconds=301)
    snapshot = _tracker(
        lambda dsn, cutoff: _frame(latest=EXPECTED - INTERVAL),
        now=now,
    ).refresh()

    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == (
        "D",
        1,
        "stale",
    )
    assert snapshot.source_open_ts == EXPECTED - INTERVAL


def test_more_than_one_interval_behind_is_immediately_stale_even_in_grace():
    snapshot = _tracker(
        lambda dsn, cutoff: _frame(latest=EXPECTED - 2 * INTERVAL)
    ).refresh()

    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == (
        "D",
        1,
        "stale",
    )


def test_missing_loader_result_and_loader_exception_fail_safe():
    missing = _tracker(lambda dsn, cutoff: None).refresh()

    def broken(dsn, cutoff):
        raise OSError("database unavailable")

    failed = _tracker(broken).refresh()

    assert (missing.state, missing.target_leverage, missing.data_status) == (
        "D",
        1,
        "missing",
    )
    assert "no candle data" in missing.detail
    assert (failed.state, failed.target_leverage, failed.data_status) == (
        "D",
        1,
        "missing",
    )
    assert "database unavailable" in failed.detail


def test_classifier_exception_and_invalid_output_fail_safe():
    def broken(frame, *, logger):
        raise RuntimeError("classifier exploded")

    exception = _tracker(lambda dsn, cutoff: _frame(), classifier=broken).refresh()
    invalid = _tracker(
        lambda dsn, cutoff: _frame(),
        classifier=lambda frame, *, logger: ("Z", 0, 0),
    ).refresh()

    assert (exception.state, exception.target_leverage, exception.data_status) == (
        "D",
        1,
        "invalid",
    )
    assert "classifier exploded" in exception.detail
    assert (invalid.state, invalid.target_leverage, invalid.data_status) == (
        "D",
        1,
        "invalid",
    )
    assert "invalid state" in invalid.detail


class _FakeCursor:
    def __init__(self, rows, *, error: Exception | None = None):
        self.rows = rows
        self.error = error
        self.executions: list[tuple[str, object]] = []
        self.closed = False

    def execute(self, query, params=None):
        self.executions.append((query, params))
        if self.error is not None and "SELECT" in query:
            raise self.error

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rollback_calls = 0
        self.closed = False

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


def _db_rows(*, latest: datetime = EXPECTED):
    return list(_frame(latest=latest).itertuples(index=False, name=None))


def _monotonic(*values):
    readings = iter(values)
    return lambda: next(readings)


def test_pg_loader_uses_canonical_query_ascending_result_and_remaining_deadline():
    cursor = _FakeCursor(_db_rows())
    connection = _FakeConnection(cursor)
    connect_calls = []

    def connect(dsn, **kwargs):
        connect_calls.append((dsn, kwargs))
        return connection

    result = load_btc_6h_candles(
        "postgresql://marketdata",
        EXPECTED,
        connect=connect,
        monotonic=_monotonic(10.0, 10.4, 10.45, 11.9),
    )

    assert connect_calls == [("postgresql://marketdata", {"connect_timeout": 1})]
    timeout_sql, timeout_params = cursor.executions[0]
    assert timeout_sql == "SET LOCAL statement_timeout = %s"
    assert 1 <= timeout_params[0] <= 1500
    # 0.40s connect + 0.05s SET + the server-enforced query budget leaves
    # capacity inside the one absolute 2s deadline for cleanup.
    assert 0.40 + 0.05 + timeout_params[0] / 1000 <= 2.0
    query, params = cursor.executions[1]
    compact = " ".join(query.split())
    assert "SELECT ts, open, high, low, close" in compact
    assert "FROM candles" in compact
    assert "venue = %s" in compact
    assert "symbol = %s" in compact
    assert "timeframe = %s" in compact
    assert "ts <= %s" in compact
    assert "ORDER BY ts DESC" in compact
    assert "LIMIT 500" in compact
    assert compact.endswith("ORDER BY ts ASC")
    # Canonical candles store bare base symbols (matching existing BTC
    # consumers in this repository), not instrument-style BTCUSDT identifiers.
    assert params == ("BINANCE", "BTC", "6h", EXPECTED)
    assert len(cursor.executions) == 2
    assert list(result.columns) == ["ts", "open", "high", "low", "close"]
    assert result.iloc[0]["ts"] < result.iloc[-1]["ts"] == EXPECTED
    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed


def test_pg_loader_rejects_row_later_than_cutoff_and_cleans_up():
    cursor = _FakeCursor(_db_rows(latest=EXPECTED + INTERVAL))
    connection = _FakeConnection(cursor)

    with pytest.raises(ValueError, match="later than expected cutoff"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(0.0, 0.1, 0.15, 0.2),
        )

    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed


def test_pg_loader_uses_one_absolute_deadline_across_connect_and_query():
    cursor = _FakeCursor(_db_rows())
    connection = _FakeConnection(cursor)

    with pytest.raises(TimeoutError, match="2-second deadline"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(20.0, 21.5, 21.55, 22.01),
        )

    assert cursor.executions[0][0] == "SET LOCAL statement_timeout = %s"
    assert 1 <= cursor.executions[0][1][0] <= 400
    assert "SELECT ts, open, high, low, close" in cursor.executions[1][0]
    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed


def test_pg_loader_treats_exact_deadline_as_exhausted():
    cursor = _FakeCursor(_db_rows())
    connection = _FakeConnection(cursor)

    with pytest.raises(TimeoutError, match="2-second deadline"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(20.0, 21.5, 21.55, 22.0),
        )

    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed


def test_pg_loader_stops_before_select_when_set_exceeds_reserved_allowance():
    cursor = _FakeCursor(_db_rows())
    connection = _FakeConnection(cursor)

    with pytest.raises(TimeoutError, match="2-second deadline"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(10.0, 11.0, 11.11),
        )

    assert len(cursor.executions) == 1
    assert cursor.executions[0][0] == "SET LOCAL statement_timeout = %s"
    assert 1 <= cursor.executions[0][1][0] <= 900
    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed


def test_pg_loader_stops_when_connect_exhausts_deadline_and_cleans_up():
    cursor = _FakeCursor(_db_rows())
    connection = _FakeConnection(cursor)

    with pytest.raises(TimeoutError, match="2-second deadline"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(1.0, 3.0),
        )

    assert cursor.executions == []
    assert connection.rollback_calls == 1
    assert connection.closed


def test_pg_loader_rolls_back_and_closes_after_query_error():
    cursor = _FakeCursor([], error=RuntimeError("query failed"))
    connection = _FakeConnection(cursor)

    with pytest.raises(RuntimeError, match="query failed"):
        load_btc_6h_candles(
            "dsn",
            EXPECTED,
            connect=lambda dsn, **kwargs: connection,
            monotonic=_monotonic(0.0, 0.1, 0.15),
        )

    assert connection.rollback_calls == 1
    assert connection.closed and cursor.closed
