from __future__ import annotations

import warnings

import numpy as np

from strategies.S11.S11_ns4dca_Binance.core.indicators import cmf


def test_cmf_zero_range_bars_do_not_emit_runtime_warning() -> None:
    high = np.array([10.0, 10.0, 12.0, 12.0], dtype=np.float64)
    low = np.array([10.0, 9.0, 12.0, 10.0], dtype=np.float64)
    close = np.array([10.0, 9.5, 12.0, 11.5], dtype=np.float64)
    volume = np.array([100.0, 200.0, 300.0, 400.0], dtype=np.float64)

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = cmf(high, low, close, volume, period=2)

    assert np.isfinite(out).all()
    assert out[0] == 0.0
    assert out[2] == out[1] * (volume[1] / (volume[1] + volume[2]))


def test_cmf_non_finite_ranges_contribute_zero_money_flow() -> None:
    high = np.array([np.nan, 10.0, 12.0], dtype=np.float64)
    low = np.array([10.0, 9.0, 11.0], dtype=np.float64)
    close = np.array([10.0, 9.5, 11.5], dtype=np.float64)
    volume = np.array([100.0, 200.0, 300.0], dtype=np.float64)

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = cmf(high, low, close, volume, period=2)

    assert np.isfinite(out).all()
    assert out[0] == 0.0
