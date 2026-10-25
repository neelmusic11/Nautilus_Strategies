"""Strict BTC 6-hour regime tracking for S8.

This module deliberately owns only regime-state selection and its fixed leverage
target.  Position margin and venue leverage application belong elsewhere.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from types import MappingProxyType
from typing import Any, Literal

import pandas as pd

from strategies.shared.btc_regime import compute_regime_state


UTC = timezone.utc
BTC_INTERVAL = timedelta(hours=6)
REQUIRED_CANDLES = 500
LOAD_DEADLINE_S = 2.0
LOAD_STARTUP_STATEMENT_TIMEOUT_MS = 900
LOAD_CLEANUP_RESERVE_S = 0.05

REGIME_LEVERAGE = MappingProxyType({"A": 3, "B": 3, "C": 2, "D": 1})

DataStatus = Literal["healthy", "grace", "missing", "invalid", "stale"]


@dataclass(frozen=True)
class RegimeSnapshot:
    """Immutable result of one BTC regime refresh."""

    state: str
    target_leverage: int
    source_open_ts: datetime | None
    calculated_at: datetime
    data_status: DataStatus
    detail: str


class CandleDataError(ValueError):
    """Raised when a loader returns candle data that violates its cutoff."""


def _aware_utc(value: datetime, *, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def expected_completed_open(now: datetime) -> datetime:
    """Return the open timestamp of the latest completed UTC 6-hour candle."""

    now_utc = _aware_utc(now, name="now")
    boundary = now_utc.replace(
        hour=(now_utc.hour // 6) * 6,
        minute=0,
        second=0,
        microsecond=0,
    )
    return boundary - BTC_INTERVAL


def _default_connect(dsn: str, **kwargs: Any) -> Any:
    import psycopg2

    return psycopg2.connect(dsn, **kwargs)


def _cleanup_pg(connection: Any | None, cursor: Any | None) -> None:
    if cursor is not None:
        try:
            cursor.close()
        except Exception:
            pass
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass


def _deadline_timeout() -> TimeoutError:
    return TimeoutError("BTC candle load exceeded its 2-second deadline")


def _remaining_ms(deadline: float, now: float) -> int:
    return int((deadline - now - LOAD_CLEANUP_RESERVE_S) * 1000)


def load_btc_6h_candles(
    dsn: str,
    expected_cutoff: datetime,
    *,
    connect: Callable[..., Any] = _default_connect,
    monotonic: Callable[[], float] = time.monotonic,
) -> pd.DataFrame:
    """Load the 500 newest eligible Binance BTC 6h candles, oldest first.

    Connection establishment and query execution share one absolute two-second
    monotonic deadline.  The SQL cutoff is repeated as a defensive check on the
    returned rows so an adapter or query regression cannot leak an incomplete
    candle into classification.
    """

    cutoff = _aware_utc(expected_cutoff, name="expected_cutoff")
    deadline = monotonic() + LOAD_DEADLINE_S
    connection = None
    cursor = None
    try:
        connection = connect(
            dsn,
            connect_timeout=1,
            options=f"-c statement_timeout={LOAD_STARTUP_STATEMENT_TIMEOUT_MS}",
        )
        after_connect = monotonic()
        first_timeout_ms = min(
            LOAD_STARTUP_STATEMENT_TIMEOUT_MS,
            _remaining_ms(deadline, after_connect),
        )
        if first_timeout_ms <= 0:
            raise _deadline_timeout()

        cursor = connection.cursor()
        cursor.execute("SET LOCAL statement_timeout = %s", (first_timeout_ms,))

        after_first_set = monotonic()
        if after_first_set >= deadline:
            raise _deadline_timeout()

        # SET LOCAL below is bounded by first_timeout_ms.  Reserve that full
        # worst-case duration, plus cleanup, before assigning the SELECT's own
        # statement timeout so the layered calls cannot exceed the deadline.
        query_timeout_ms = _remaining_ms(deadline, after_first_set) - first_timeout_ms
        if query_timeout_ms <= 0:
            raise _deadline_timeout()
        cursor.execute("SET LOCAL statement_timeout = %s", (query_timeout_ms,))

        if monotonic() >= deadline:
            raise _deadline_timeout()
        cursor.execute(
            """
            SELECT ts, open, high, low, close
            FROM (
                SELECT ts, open, high, low, close
                FROM candles
                WHERE venue = %s
                  AND symbol = %s
                  AND timeframe = %s
                  AND ts <= %s
                ORDER BY ts DESC
                LIMIT 500
            ) AS newest
            ORDER BY ts ASC
            """,
            ("BINANCE", "BTC", "6h", cutoff),
        )
        if monotonic() >= deadline:
            raise _deadline_timeout()
        rows = cursor.fetchall()

        if monotonic() >= deadline:
            raise _deadline_timeout()

        for row in rows:
            if not row:
                raise CandleDataError(
                    "candle loader returned a row without a timestamp"
                )
            try:
                returned_ts = _aware_utc(row[0], name="returned candle timestamp")
            except ValueError as exc:
                raise CandleDataError(str(exc)) from exc
            if returned_ts > cutoff:
                raise CandleDataError(
                    f"candle loader returned {returned_ts.isoformat()} later than expected cutoff "
                    f"{cutoff.isoformat()}"
                )

        return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"])
    finally:
        _cleanup_pg(connection, cursor)


def _invalid_snapshot(
    now: datetime, detail: str, source: datetime | None = None
) -> RegimeSnapshot:
    return RegimeSnapshot("D", 1, source, now, "invalid", detail)


def _safe_exception_summary(context: str, exc: BaseException) -> str:
    """Summarize an untrusted exception without projecting its message."""

    exception_type = type(exc).__name__[:64]
    return f"{context} ({exception_type})"[:128]


def _validated_frame(data: Any, *, expected: datetime) -> tuple[pd.DataFrame, datetime]:
    if not isinstance(data, pd.DataFrame):
        raise CandleDataError("candle loader must return a pandas DataFrame")
    if len(data) != REQUIRED_CANDLES:
        raise CandleDataError(f"expected exactly 500 candles, got {len(data)}")

    required = ["ts", "open", "high", "low", "close"]
    missing = [column for column in required if column not in data.columns]
    if missing:
        raise CandleDataError(f"candle data missing columns: {', '.join(missing)}")

    frame = data.loc[:, required].copy()
    timestamps: list[datetime] = []
    for raw_ts in frame["ts"]:
        if isinstance(raw_ts, pd.Timestamp):
            raw_ts = raw_ts.to_pydatetime()
        if (
            not isinstance(raw_ts, datetime)
            or raw_ts.tzinfo is None
            or raw_ts.utcoffset() is None
        ):
            raise CandleDataError(
                "candle timestamps must be timezone-aware UTC datetimes"
            )
        if raw_ts.utcoffset() != timedelta(0):
            raise CandleDataError("candle timestamps must use UTC")
        timestamps.append(raw_ts.astimezone(UTC))

    for previous, current in zip(timestamps, timestamps[1:], strict=False):
        delta = current - previous
        if delta <= timedelta(0):
            raise CandleDataError(
                "candle timestamps must be strictly increasing and unique"
            )
        if delta != BTC_INTERVAL:
            raise CandleDataError(
                "every candle timestamp delta must be exactly 6 hours"
            )

    latest = timestamps[-1]
    if latest > expected:
        raise CandleDataError(
            f"latest candle {latest.isoformat()} is later than expected completed candle "
            f"{expected.isoformat()}"
        )

    frame["ts"] = timestamps
    numeric: dict[str, list[float]] = {}
    for column in ("open", "high", "low", "close"):
        values: list[float] = []
        for raw_value in frame[column]:
            try:
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise CandleDataError(
                    "OHLC values must be finite and strictly positive"
                ) from exc
            if not math.isfinite(value) or value <= 0:
                raise CandleDataError(
                    "OHLC values must be finite and strictly positive"
                )
            values.append(value)
        numeric[column] = values
        frame[column] = values

    for index, (open_, high, low, close) in enumerate(
        zip(
            numeric["open"],
            numeric["high"],
            numeric["low"],
            numeric["close"],
            strict=True,
        )
    ):
        if high < low:
            raise CandleDataError(f"candle {index} high must be >= low")
        if not low <= open_ <= high:
            raise CandleDataError(f"candle {index} open must be within [low, high]")
        if not low <= close <= high:
            raise CandleDataError(f"candle {index} close must be within [low, high]")

    return frame, latest


class S8RegimeTracker:
    """Refresh and cache S8's fail-safe BTC 6-hour regime snapshot."""

    def __init__(
        self,
        dsn: str,
        *,
        stale_grace_s: int = 300,
        loader: Callable[[str, datetime], Any] = load_btc_6h_candles,
        classifier: Callable[..., Any] = compute_regime_state,
        clock: Callable[[], datetime] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if not 60 <= stale_grace_s <= 3600:
            raise ValueError("stale_grace_s must be between 60 and 3600 seconds")
        self.dsn = dsn
        self.stale_grace_s = stale_grace_s
        self.loader = loader
        self.classifier = classifier
        self.clock = clock or (lambda: datetime.now(UTC))
        self.logger = logger or logging.getLogger(__name__)
        self._snapshot: RegimeSnapshot | None = None
        self._last_healthy: RegimeSnapshot | None = None

    @property
    def snapshot(self) -> RegimeSnapshot | None:
        """Return the most recently calculated snapshot, if refresh has run."""

        return self._snapshot

    def refresh(self, now: datetime | None = None) -> RegimeSnapshot:
        """Load, validate, and classify the latest completed BTC interval."""

        calculated_at = _aware_utc(now if now is not None else self.clock(), name="now")
        expected = expected_completed_open(calculated_at)
        try:
            data = self.loader(self.dsn, expected)
        except CandleDataError as exc:
            snapshot = _invalid_snapshot(
                calculated_at,
                _safe_exception_summary("invalid candle data", exc),
            )
            self._snapshot = snapshot
            return snapshot
        except Exception as exc:
            snapshot = RegimeSnapshot(
                "D",
                1,
                None,
                calculated_at,
                "missing",
                _safe_exception_summary("BTC candle load failed", exc),
            )
            self._snapshot = snapshot
            return snapshot

        if data is None or (isinstance(data, pd.DataFrame) and data.empty):
            snapshot = RegimeSnapshot(
                "D",
                1,
                None,
                calculated_at,
                "missing",
                "BTC candle loader returned no candle data",
            )
            self._snapshot = snapshot
            return snapshot

        try:
            frame, latest = _validated_frame(data, expected=expected)
        except CandleDataError as exc:
            snapshot = _invalid_snapshot(calculated_at, f"invalid candle data: {exc}")
            self._snapshot = snapshot
            return snapshot
        except Exception as exc:
            snapshot = _invalid_snapshot(
                calculated_at,
                _safe_exception_summary("invalid candle data", exc),
            )
            self._snapshot = snapshot
            return snapshot

        if latest < expected:
            boundary = expected + BTC_INTERVAL
            within_grace = calculated_at - boundary <= timedelta(
                seconds=self.stale_grace_s
            )
            if latest == expected - BTC_INTERVAL and within_grace:
                if (
                    self._last_healthy is not None
                    and self._last_healthy.source_open_ts == latest
                ):
                    snapshot = RegimeSnapshot(
                        self._last_healthy.state,
                        self._last_healthy.target_leverage,
                        self._last_healthy.source_open_ts,
                        calculated_at,
                        "grace",
                        "latest BTC 6h candle is one interval behind during ingestion grace; "
                        "retaining last healthy regime",
                    )
                else:
                    snapshot = RegimeSnapshot(
                        "D",
                        1,
                        latest,
                        calculated_at,
                        "grace",
                        "latest BTC 6h candle is one interval behind during ingestion grace; "
                        "no healthy regime cached",
                    )
                self._snapshot = snapshot
                return snapshot

            snapshot = RegimeSnapshot(
                "D",
                1,
                latest,
                calculated_at,
                "stale",
                f"latest BTC 6h candle {latest.isoformat()} is stale for expected "
                f"{expected.isoformat()}",
            )
            self._snapshot = snapshot
            return snapshot

        try:
            result = self.classifier(frame, logger=self.logger)
            state = result if isinstance(result, str) else result[0]
        except Exception as exc:
            snapshot = _invalid_snapshot(
                calculated_at,
                _safe_exception_summary("BTC regime classifier failed", exc),
                source=latest,
            )
            self._snapshot = snapshot
            return snapshot
        if state not in REGIME_LEVERAGE:
            snapshot = _invalid_snapshot(
                calculated_at,
                "BTC regime classifier returned invalid state",
                source=latest,
            )
            self._snapshot = snapshot
            return snapshot

        snapshot = RegimeSnapshot(
            state,
            REGIME_LEVERAGE[state],
            latest,
            calculated_at,
            "healthy",
            "BTC 6h regime calculated from 500 completed candles",
        )
        self._snapshot = snapshot
        self._last_healthy = snapshot
        return snapshot

    def is_current_for_expected_interval(self, now: datetime | None = None) -> bool:
        """Whether the cached healthy snapshot belongs to the expected interval."""

        snapshot = self._snapshot
        if snapshot is None or snapshot.data_status != "healthy":
            return False
        check_at = _aware_utc(now if now is not None else self.clock(), name="now")
        return snapshot.source_open_ts == expected_completed_open(check_at)


__all__ = [
    "CandleDataError",
    "REGIME_LEVERAGE",
    "RegimeSnapshot",
    "S8RegimeTracker",
    "expected_completed_open",
    "load_btc_6h_candles",
]
