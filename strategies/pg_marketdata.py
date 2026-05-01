"""
Compatibility shim for strategy modules.

Strategies historically imported `pg_marketdata` as a top-level module.
The canonical implementation now lives in `sdk.pg_marketdata` (baked into
the shared `nautilus-runner:latest` image at `/app/sdk`).

This shim keeps strategy code unchanged while ensuring the import resolves
in-container via the runner's `/app/strategies` mount.
"""

try:
    from sdk.pg_marketdata import (  # type: ignore  # noqa: F401
        load_candles_for_calibration,
        load_candles_s1,
        load_candles_s1_per_symbol,
        load_first_bar_per_symbol_s1,
        load_funding_rates_s1,
        load_candles_warmup,
        load_candles_s11_btc_1h,
        load_candles_s11_1h_pair,
        load_candles_s11_5m_pair,
        has_5m_candles,
    )
except ModuleNotFoundError:  # local/dev execution (not in-container)
    from nautilus_ui.sdk.pg_marketdata import (  # type: ignore  # noqa: F401
        load_candles_for_calibration,
        load_candles_s1,
        load_candles_s1_per_symbol,
        load_first_bar_per_symbol_s1,
        load_funding_rates_s1,
        load_candles_warmup,
        load_candles_s11_btc_1h,
        load_candles_s11_1h_pair,
        load_candles_s11_5m_pair,
        has_5m_candles,
    )

__all__ = [
    "load_candles_for_calibration",
    "load_candles_s1",
    "load_candles_s1_per_symbol",
    "load_first_bar_per_symbol_s1",
    "load_funding_rates_s1",
    "load_candles_warmup",
    "load_candles_s11_btc_1h",
    "load_candles_s11_1h_pair",
    "load_candles_s11_5m_pair",
    "has_5m_candles",
]
