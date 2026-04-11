from __future__ import annotations

from dataclasses import dataclass
from typing import Any


try:
    import pyarrow as pa
except Exception:  # pragma: no cover
    pa = None  # type: ignore[assignment]


def _require_pyarrow() -> None:
    if pa is None:
        raise RuntimeError("pyarrow is required for normalization/QA (install pyarrow)")


def trade_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("ts_event_ns", pa.int64()),
            ("time_ms", pa.int64()),
            ("coin", pa.string()),
            ("side", pa.string()),
            ("px", pa.float64()),
            ("sz", pa.float64()),
            ("hash", pa.string()),
            ("tid", pa.int64()),
            ("buyer", pa.string()),
            ("seller", pa.string()),
        ]
    )


def l2_book_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("ts_event_ns", pa.int64()),
            ("time_ms", pa.int64()),
            ("coin", pa.string()),
            ("bids_px", pa.list_(pa.float64())),
            ("bids_sz", pa.list_(pa.float64())),
            ("asks_px", pa.list_(pa.float64())),
            ("asks_sz", pa.list_(pa.float64())),
            ("best_bid_px", pa.float64()),
            ("best_bid_sz", pa.float64()),
            ("best_ask_px", pa.float64()),
            ("best_ask_sz", pa.float64()),
        ]
    )


def candle_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("ts_event_ns", pa.int64()),
            ("t_open_ms", pa.int64()),
            ("t_close_ms", pa.int64()),
            ("coin", pa.string()),
            ("interval", pa.string()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.float64()),
            ("n_trades", pa.int64()),
        ]
    )


def all_mids_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("coin", pa.string()),
            ("mid", pa.float64()),
        ]
    )


def funding_history_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("ts_event_ns", pa.int64()),
            ("time_ms", pa.int64()),
            ("coin", pa.string()),
            ("funding_rate", pa.float64()),
            ("premium", pa.float64()),
        ]
    )


def asset_ctxs_schema():
    _require_pyarrow()
    return pa.schema(
        [
            ("ts_recv_ns", pa.int64()),
            ("coin", pa.string()),
            ("funding", pa.float64()),
            ("open_interest", pa.float64()),
            ("prev_day_px", pa.float64()),
            ("day_ntl_vlm", pa.float64()),
            ("premium", pa.float64()),
            ("oracle_px", pa.float64()),
            ("mark_px", pa.float64()),
            ("mid_px", pa.float64()),
            ("impact_pxs", pa.list_(pa.float64())),
            ("day_base_vlm", pa.float64()),
        ]
    )


@dataclass(frozen=True)
class QAFinding:
    check: str
    ok: bool
    details: dict[str, Any]
