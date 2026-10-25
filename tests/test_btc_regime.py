"""Characterization and parity tests for the shared BTC regime classifier."""

from __future__ import annotations

import inspect
import logging

import numpy as np
import pandas as pd
import pytest

from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance import AdaptiveTrendV11_NT as s6
from strategies.shared import btc_regime as shared


def _regime_frame(*, trend_up: bool, stable: bool, bars: int = 240) -> pd.DataFrame:
    closes = np.linspace(100.0, 200.0, bars)
    if not trend_up:
        closes = closes[::-1]
    spreads = np.linspace(20.0, 2.0, bars)
    if not stable:
        spreads = spreads[::-1]
    return pd.DataFrame(
        {
            "high": closes + spreads / 2.0,
            "low": closes - spreads / 2.0,
            "close": closes,
        }
    )


@pytest.mark.parametrize(
    ("trend_up", "stable", "expected"),
    [
        (True, True, ("A", 1.0, 1.0)),
        (True, False, ("B", 0.7, 0.7)),
        (False, True, ("C", 0.5, 1.0)),
        (False, False, ("D", 0.0, 0.5)),
    ],
)
def test_s6_classifier_characterizes_all_four_states(trend_up, stable, expected):
    assert s6.compute_regime_state(_regime_frame(trend_up=trend_up, stable=stable)) == expected


def test_s6_compute_atr_characterizes_wilder_smoothing_exactly():
    frame = pd.DataFrame(
        {
            "high": [11.0, 13.0, 12.0, 15.0],
            "low": [9.0, 10.0, 8.0, 12.0],
            "close": [10.0, 12.0, 9.0, 14.0],
        }
    )

    result = s6.compute_atr(frame, window=3)

    expected = pd.Series([2.0, 2.333333333333333, 2.8888888888888884, 3.9259259259259256])
    pd.testing.assert_series_equal(result, expected)


def test_s6_classifier_falls_back_below_minimum_bar_count():
    frame = _regime_frame(trend_up=True, stable=True, bars=s6._REGIME_MIN_BARS - 1)

    assert s6.compute_regime_state(frame) == ("A", 1.0, 1.0)


def test_s6_classifier_falls_back_when_fewer_than_20_atr_values_are_reachable():
    frame = pd.DataFrame(
        {
            "high": [np.nan] * s6._REGIME_MIN_BARS,
            "low": [np.nan] * s6._REGIME_MIN_BARS,
            "close": [np.nan] * s6._REGIME_MIN_BARS,
        }
    )

    assert s6.compute_regime_state(frame) == ("A", 1.0, 1.0)


def test_s6_classifier_treats_close_equal_to_sma_as_bear():
    closes = np.full(s6._REGIME_MIN_BARS, 100.0)
    frame = pd.DataFrame({"high": closes + 1.0, "low": closes - 1.0, "close": closes})

    assert s6.compute_regime_state(frame) == ("C", 0.5, 1.0)


def test_s6_classifier_treats_atr_rank_equal_to_threshold_as_chaotic():
    bars = s6._REGIME_MIN_BARS
    closes = np.full(bars, 100.0)
    highs = np.full(bars, np.nan)
    lows = np.full(bars, np.nan)
    # These true ranges produce 20 ATR values: eight at 9.0, eleven at
    # 10.05, and the final value at 10.0. The strict rank is therefore 8/20.
    true_ranges = np.array([9.0] * 8 + [23.7] + [10.05] * 10 + [9.35])
    highs[-20:] = 100.0 + true_ranges / 2.0
    lows[-20:] = 100.0 - true_ranges / 2.0
    frame = pd.DataFrame({"high": highs, "low": lows, "close": closes})

    atr_tail = s6.compute_atr(frame).dropna().tail(s6.REGIME_ATR_BARS)
    assert float((atr_tail < atr_tail.iloc[-1]).mean()) == s6.REGIME_VOL_THRESHOLD
    assert s6.compute_regime_state(frame) == ("D", 0.0, 0.5)


@pytest.mark.parametrize(
    ("missing_column", "expected_args"),
    [
        ("close", ("close",)),
        ("high", ("['high'] not in index",)),
        ("low", ("['low'] not in index",)),
    ],
)
def test_s6_classifier_preserves_malformed_frame_key_errors(missing_column, expected_args):
    frame = _regime_frame(trend_up=True, stable=True).drop(columns=missing_column)

    with pytest.raises(KeyError) as exc_info:
        s6.compute_regime_state(frame)

    assert exc_info.value.args == expected_args


def test_s6_classifier_logs_through_module_logger_with_exact_records():
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture()
    old_level = s6.log.level
    s6.log.setLevel(logging.INFO)
    s6.log.addHandler(handler)
    try:
        result = s6.compute_regime_state(_regime_frame(trend_up=False, stable=False))
    finally:
        s6.log.removeHandler(handler)
        s6.log.setLevel(old_level)

    assert result == ("D", 0.0, 0.5)
    assert [(record.name, record.levelname, record.getMessage()) for record in records] == [
        (s6.log.name, "INFO", "[REGIME] Computing from 240 BTC bars ..."),
        (
            s6.log.name,
            "INFO",
            "[REGIME] Trend signal: BTC=100  SMA200=142  gap=-29.39%  -> BEAR (below SMA)",
        ),
        (
            s6.log.name,
            "INFO",
            "[REGIME] Vol signal:   ATR=19.0209  ATR_mean(42d)=12.7326  "
            "ATR_rank=0.99 (vs 0.40)  -> CHAOTIC (high vol)",
        ),
        (
            s6.log.name,
            "INFO",
            "[REGIME] == STATE D: Bear + Chaotic  -> NO NEW LONGS / CAUTIOUS SHORTS ==  "
            "long x0.00  short x0.50",
        ),
        (
            s6.log.name,
            "INFO",
            "[REGIME] State D -- all new LONG entries BLOCKED.  "
            "SHORT entries at 50% weight (regime_dhybrid).",
        ),
    ]


def test_s6_exports_original_regime_constants():
    assert s6.ATR_WINDOW == 14
    assert s6.REGIME_SMA_BARS == 200
    assert s6.REGIME_ATR_BARS == 168
    assert s6.REGIME_VOL_THRESHOLD == 0.40
    assert s6.REGIME_D_SHORT_MULT == 0.50
    assert s6._REGIME_MIN_BARS == 219


def test_s6_regime_computation_remains_monthly_not_per_bar():
    setup_source = inspect.getsource(s6.AdaptiveTrendV11.setup_month_plan)
    on_start_source = inspect.getsource(s6.AdaptiveTrendV11_NTStrategy.on_start)
    on_bar_source = inspect.getsource(s6.AdaptiveTrendV11_NTStrategy.on_bar)

    assert setup_source.count("compute_regime_state(") == 1
    assert on_start_source.count("self._calibrate(now)") == 1
    assert on_bar_source.count("self._calibrate(bar_ts)") == 1
    assert "sym == \"BTC\"" in on_bar_source
    assert "compute_regime_state(" not in on_bar_source


def test_shared_module_exports_the_s6_classifier_contract():
    assert shared.ATR_WINDOW == s6.ATR_WINDOW
    assert shared.REGIME_SMA_BARS == s6.REGIME_SMA_BARS
    assert shared.REGIME_ATR_BARS == s6.REGIME_ATR_BARS
    assert shared.REGIME_VOL_THRESHOLD == s6.REGIME_VOL_THRESHOLD
    assert shared.REGIME_D_SHORT_MULT == s6.REGIME_D_SHORT_MULT
    assert shared._REGIME_MIN_BARS == s6._REGIME_MIN_BARS
    assert s6.compute_atr is shared.compute_atr


@pytest.mark.parametrize(
    ("trend_up", "stable"),
    [(True, True), (True, False), (False, True), (False, False)],
)
def test_shared_classifier_matches_s6_for_every_state(trend_up, stable):
    frame = _regime_frame(trend_up=trend_up, stable=stable)

    assert shared.compute_regime_state(frame, logger=s6.log) == s6.compute_regime_state(frame)
