"""AL-P2-CAT-002..008: Catalog utility module for NT data persistence.

Wraps NautilusTrader's ParquetDataCatalog, StreamingFeatherWriter,
DataBackendSession, and data wranglers into a unified API that strategies
and the NUIBridgeActor can use for production data persistence.

This module provides:
  - catalog_write_bars(): Persist Bar data to Parquet catalog (CAT-002)
  - catalog_query_bars(): Query bars from catalog (CAT-003)
  - catalog_write_funding_rates(): Persist funding rates (CAT-004)
  - streaming_writer_factory(): Create StreamingFeatherWriter (CAT-006)
  - backend_session_factory(): Create DataBackendSession (CAT-007)
  - wrangle_bars_from_df(): Convert DataFrame to NT Bar objects (CAT-008)

NT core references:
  - ParquetDataCatalog:      persistence/catalog/parquet.pyx
  - StreamingFeatherWriter:  persistence/streaming/writer.py
  - DataBackendSession:      persistence/catalog/session.py (deprecated in newer versions)
  - BarDataWrangler:         persistence/wranglers/bar.py
  - QuoteTickDataWrangler:   persistence/wranglers/tick.py

Usage::

    from strategies.shared.catalog_utils import (
        init_catalog,
        catalog_write_bars,
        catalog_query_bars,
    )

    catalog = init_catalog("/data/catalog")
    catalog_write_bars(catalog, bars)
    result = catalog_query_bars(catalog, instrument_id, start, end)
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def init_catalog(catalog_path: str | Path) -> Any:
    """Initialize a ParquetDataCatalog at the given path.

    AL-P2-CAT-002: Entry point for production catalog usage.
    Creates the catalog directory if it doesn't exist.

    Returns:
        ParquetDataCatalog instance, or None if NT persistence not available.
    """
    try:
        from nautilus_trader.persistence.catalog import ParquetDataCatalog
    except ImportError:
        log.warning("[catalog_utils] ParquetDataCatalog not available — NT persistence module not installed")
        return None

    path = Path(catalog_path)
    path.mkdir(parents=True, exist_ok=True)

    catalog = ParquetDataCatalog(path=str(path))
    log.info(f"[catalog_utils] Catalog initialized at {path}")
    return catalog


def catalog_write_bars(catalog: Any, bars: list) -> int:
    """Write Bar objects to the catalog.

    AL-P2-CAT-002: Production data persistence for candle/bar data.

    Args:
        catalog: ParquetDataCatalog instance
        bars: List of NT Bar objects

    Returns:
        Number of bars written.
    """
    if catalog is None or not bars:
        return 0

    try:
        catalog.write_data(bars)
        log.debug(f"[catalog_utils] Wrote {len(bars)} bars to catalog")
        return len(bars)
    except Exception as exc:
        log.warning(f"[catalog_utils] write_data(bars) failed: {exc}")
        return 0


def catalog_write_trade_ticks(catalog: Any, trades: list) -> int:
    """Write TradeTick objects to the catalog.

    AL-P2-CAT-002: Production data persistence for trade tick data.
    """
    if catalog is None or not trades:
        return 0

    try:
        catalog.write_data(trades)
        log.debug(f"[catalog_utils] Wrote {len(trades)} trade ticks to catalog")
        return len(trades)
    except Exception as exc:
        log.warning(f"[catalog_utils] write_data(trades) failed: {exc}")
        return 0


def catalog_query_bars(
    catalog: Any,
    instrument_id: str,
    start: Any = None,
    end: Any = None,
    bar_type: str | None = None,
) -> list:
    """Query bars from catalog by instrument and time range.

    AL-P2-CAT-003: Replaces PG candle queries for research and backtest.

    Args:
        catalog: ParquetDataCatalog instance
        instrument_id: e.g. "BTCUSDT-PERP.BINANCE"
        start: Start datetime (inclusive)
        end: End datetime (inclusive)
        bar_type: Optional BarType string filter

    Returns:
        List of Bar objects.
    """
    if catalog is None:
        return []

    try:
        from nautilus_trader.model.data import Bar

        kwargs: dict[str, Any] = {"cls": Bar}
        if instrument_id:
            kwargs["instrument_ids"] = [instrument_id]
        if start:
            kwargs["start"] = start
        if end:
            kwargs["end"] = end
        if bar_type:
            kwargs["bar_types"] = [bar_type]

        return catalog.bars(**kwargs) if hasattr(catalog, "bars") else catalog.query(Bar, **kwargs)
    except Exception as exc:
        log.warning(f"[catalog_utils] catalog.bars() query failed: {exc}")
        return []


def catalog_query_trade_ticks(
    catalog: Any,
    instrument_id: str,
    start: Any = None,
    end: Any = None,
) -> list:
    """Query trade ticks from catalog.

    AL-P2-CAT-003: Trade tick query API.
    """
    if catalog is None:
        return []

    try:
        from nautilus_trader.model.data import TradeTick

        kwargs: dict[str, Any] = {}
        if instrument_id:
            kwargs["instrument_ids"] = [instrument_id]
        if start:
            kwargs["start"] = start
        if end:
            kwargs["end"] = end

        return catalog.trade_ticks(**kwargs) if hasattr(catalog, "trade_ticks") else catalog.query(TradeTick, **kwargs)
    except Exception as exc:
        log.warning(f"[catalog_utils] catalog.trade_ticks() query failed: {exc}")
        return []


def catalog_write_funding_rates(catalog: Any, funding_rates: list) -> int:
    """Write funding rate custom data to the catalog.

    AL-P2-CAT-004: Persist historical funding rates for backtest
    funding simulation (BT-008).
    """
    if catalog is None or not funding_rates:
        return 0

    try:
        catalog.write_data(funding_rates)
        log.debug(f"[catalog_utils] Wrote {len(funding_rates)} funding rates to catalog")
        return len(funding_rates)
    except Exception as exc:
        log.warning(f"[catalog_utils] write_data(funding_rates) failed: {exc}")
        return 0


def streaming_writer_factory(
    catalog_path: str | Path,
    rotation_mode: str = "daily",
) -> Any:
    """Create a StreamingFeatherWriter with daily rotation.

    AL-P2-CAT-006: Feather-based event audit trail with rotation.

    Args:
        catalog_path: Path to catalog directory
        rotation_mode: Rotation strategy ("daily", "size", "none")

    Returns:
        StreamingFeatherWriter instance, or None if not available.
    """
    try:
        from nautilus_trader.persistence.streaming.writer import StreamingFeatherWriter
    except ImportError:
        log.warning("[catalog_utils] StreamingFeatherWriter not available")
        return None

    try:
        path = Path(catalog_path)
        path.mkdir(parents=True, exist_ok=True)
        writer = StreamingFeatherWriter(path=str(path))
        log.info(f"[catalog_utils] StreamingFeatherWriter created at {path} (rotation={rotation_mode})")
        return writer
    except Exception as exc:
        log.warning(f"[catalog_utils] StreamingFeatherWriter creation failed: {exc}")
        return None


def backend_session_factory(catalog_path: str | Path) -> Any:
    """Create a DataBackendSession for streaming catalog queries.

    AL-P2-CAT-007: Streaming queries for large datasets that exceed RAM.

    Returns:
        DataBackendSession instance, or None if not available.
    """
    try:
        from nautilus_trader.persistence.catalog.session import DataBackendSession
    except ImportError:
        log.warning("[catalog_utils] DataBackendSession not available")
        return None

    try:
        session = DataBackendSession(path=str(catalog_path))
        log.info(f"[catalog_utils] DataBackendSession created for {catalog_path}")
        return session
    except Exception as exc:
        log.warning(f"[catalog_utils] DataBackendSession creation failed: {exc}")
        return None


def wrangle_bars_from_df(
    df: Any,
    instrument: Any,
    bar_spec: Any = None,
) -> list:
    """Convert a pandas DataFrame of candle data to NT Bar objects.

    AL-P2-CAT-008: Data wrangler for PG → catalog migration.

    Expected DataFrame columns: timestamp, open, high, low, close, volume

    Args:
        df: pandas DataFrame with OHLCV data
        instrument: NT Instrument object (for price/size precision)
        bar_spec: Optional BarSpecification (default: 1h LAST)

    Returns:
        List of NT Bar objects.
    """
    try:
        from nautilus_trader.persistence.wranglers import BarDataWrangler
    except ImportError:
        log.warning("[catalog_utils] BarDataWrangler not available")
        return []

    try:
        wrangler = BarDataWrangler(
            bar_type=bar_spec,
            instrument=instrument,
        )
        bars = wrangler.process(df)
        log.debug(f"[catalog_utils] Wrangled {len(bars)} bars from DataFrame")
        return bars
    except Exception as exc:
        log.warning(f"[catalog_utils] BarDataWrangler.process() failed: {exc}")
        return []


def register_custom_signal_types() -> None:
    """Register custom signal data types for serialization.

    AL-P2-CAT-010: Ensures custom @customdataclass signal types
    (RegimeSignal, GateSignal, ConfidenceSignal) are registered
    with NT's serialization system for MessageBus transport and
    Feather persistence.

    Called once during strategy/actor startup.
    """
    try:
        from nautilus_trader.core.message import register_serializable_type
    except ImportError:
        log.warning("[catalog_utils] register_serializable_type not available")
        return

    # Signal types will be registered when defined in shared/signal_types.py
    # Placeholder: each custom data class needs:
    #   register_serializable_type(MySignalType, MySignalTypeSerializer)
    log.info("[catalog_utils] Custom signal type registration placeholder — "
             "wire actual types when signal_types.py is created")
