"""Regression coverage for ``shared/trade_logging.record_open()``.

The wrapper is a thin shim but the two contracts it enforces (qty XOR
size_usdt, pg=None = no-op) are what stop dry-run paths from passing
qty=0.0 into the SDK and what lets strategy code drop its
``if self._pg:`` guards. Lock both down.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared.trade_logging import record_open  # noqa: E402


class _RecordingPg:
    """Stub PgDualWriter that captures the kwargs it was called with."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def log_trade_open(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


# ── happy paths ─────────────────────────────────────────────────────────────


def test_live_path_passes_qty_through_unchanged() -> None:
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=1_700_000_000_000_000_000,
        strategy_version="1.0.0",
        dry_run=False,
    )
    assert len(pg.calls) == 1
    call = pg.calls[0]
    assert call["qty"] == 0.1
    assert call["entry_price"] == 50_000.0
    assert call["dry_run"] is False


def test_dry_run_path_computes_qty_from_size_usdt() -> None:
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="ETH",
        direction="short",
        entry_price=2_000.0,
        size_usdt=400.0,
        entry_time_ns=1_700_000_000_000_000_000,
        strategy_version="1.0.0",
        dry_run=True,
    )
    assert pg.calls[0]["qty"] == pytest.approx(0.2)
    assert pg.calls[0]["dry_run"] is True


def test_optional_kwargs_only_forwarded_when_supplied() -> None:
    """Omitted optionals must NOT land in the SDK call (preserves S6's
    ``pg_nt_position_id_enabled`` gate which only appends the kwarg
    when the flag is on)."""
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=0,
        strategy_version="1.0.0",
        dry_run=False,
    )
    assert "nt_position_id" not in pg.calls[0]
    assert "stop_at_entry" not in pg.calls[0]


def test_nt_position_id_forwarded_when_provided() -> None:
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=0,
        strategy_version="1.0.0",
        dry_run=False,
        nt_position_id="ATV11-BTC-42-LONG",
    )
    assert pg.calls[0]["nt_position_id"] == "ATV11-BTC-42-LONG"


def test_complete_identity_tuple_forwarded_intact() -> None:
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=1_700_000_000_000_000_000,
        strategy_version="1.0.0",
        dry_run=False,
        nt_position_id="ATV11-BTC-42-LONG",
        opening_order_id="AT-20261012-000042",
        account_id="BINANCE-001",
        declared_position_mode="HEDGING",
        position_mode_source="runner_config",
        instrument_id="BTCUSDT-PERP.BINANCE",
        nt_strategy_id="AdaptiveTrendV11_NTStrategy-AT",
    )

    assert pg.calls[0] == {
        "symbol": "BTC",
        "direction": "long",
        "entry_price": 50_000.0,
        "qty": 0.1,
        "entry_time_ns": 1_700_000_000_000_000_000,
        "strategy_version": "1.0.0",
        "month_key": "",
        "theta": 0.0,
        "alpha": 0.0,
        "l_val": 0.0,
        "is_sharpe": 0.0,
        "weight": 0.0,
        "dry_run": False,
        "nt_position_id": "ATV11-BTC-42-LONG",
        "opening_order_id": "AT-20261012-000042",
        "account_id": "BINANCE-001",
        "declared_position_mode": "HEDGING",
        "position_mode_source": "runner_config",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "nt_strategy_id": "AdaptiveTrendV11_NTStrategy-AT",
    }


def test_rich_metadata_forwarded_intact() -> None:
    pg = _RecordingPg()
    record_open(
        pg,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=0,
        strategy_version="1.0.0",
        dry_run=False,
        month_key="2026-04",
        theta=0.25,
        alpha=0.01,
        l_val=2.0,
        is_sharpe=1.8,
        weight=0.05,
    )
    call = pg.calls[0]
    assert call["month_key"] == "2026-04"
    assert call["theta"] == 0.25
    assert call["alpha"] == 0.01
    assert call["l_val"] == 2.0
    assert call["is_sharpe"] == 1.8
    assert call["weight"] == 0.05


# ── no-op path ──────────────────────────────────────────────────────────────


def test_pg_none_is_silent_noop() -> None:
    """Strategy code should be able to drop the ``if self._pg:`` guard."""
    record_open(
        None,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        qty=0.1,
        entry_time_ns=0,
        strategy_version="1.0.0",
        dry_run=False,
    )


def test_pg_none_does_not_validate_args() -> None:
    """Short-circuit on pg=None — skipping validation is fine because
    the caller has nothing to break."""
    record_open(
        None,
        symbol="BTC",
        direction="long",
        entry_price=50_000.0,
        entry_time_ns=0,
        strategy_version="1.0.0",
        dry_run=False,
    )


# ── error paths ─────────────────────────────────────────────────────────────


def test_both_qty_and_size_usdt_raises() -> None:
    pg = _RecordingPg()
    with pytest.raises(ValueError, match="not both"):
        record_open(
            pg,
            symbol="BTC",
            direction="long",
            entry_price=50_000.0,
            qty=0.1,
            size_usdt=5_000.0,
            entry_time_ns=0,
            strategy_version="1.0.0",
            dry_run=False,
        )
    assert pg.calls == []


def test_neither_qty_nor_size_usdt_raises() -> None:
    pg = _RecordingPg()
    with pytest.raises(ValueError, match="must pass qty"):
        record_open(
            pg,
            symbol="BTC",
            direction="long",
            entry_price=50_000.0,
            entry_time_ns=0,
            strategy_version="1.0.0",
            dry_run=False,
        )
    assert pg.calls == []


def test_size_usdt_with_zero_entry_price_raises() -> None:
    pg = _RecordingPg()
    with pytest.raises(ValueError, match="entry_price > 0"):
        record_open(
            pg,
            symbol="BTC",
            direction="long",
            entry_price=0.0,
            size_usdt=500.0,
            entry_time_ns=0,
            strategy_version="1.0.0",
            dry_run=True,
        )
    assert pg.calls == []


def test_size_usdt_with_negative_entry_price_raises() -> None:
    pg = _RecordingPg()
    with pytest.raises(ValueError, match="entry_price > 0"):
        record_open(
            pg,
            symbol="BTC",
            direction="long",
            entry_price=-1.0,
            size_usdt=500.0,
            entry_time_ns=0,
            strategy_version="1.0.0",
            dry_run=True,
        )
    assert pg.calls == []
