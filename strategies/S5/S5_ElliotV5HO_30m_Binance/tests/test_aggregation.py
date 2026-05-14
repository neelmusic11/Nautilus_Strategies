"""Tests for the 5m -> 30m aggregator (SL-11)."""
import pytest


def test_first_push_records_open_high_low_close_volume():
    """A single bar fed in starts the OHLCV window."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30

    agg = Agg5to30()
    complete = agg.push(o=100.0, h=101.0, l=99.5, c=100.5, v=1000.0)
    assert complete is False
    assert agg.count == 1
    assert agg.open == 100.0
    assert agg.high == 101.0
    assert agg.low == 99.5
    assert agg.close == 100.5
    assert agg.volume == 1000.0


def test_six_bars_complete_with_aggregated_ohlcv():
    """Six 5m bars combine into one 30m bar:
    open = first.open, high = max(highs), low = min(lows),
    close = last.close, volume = sum(volumes)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30

    agg = Agg5to30()
    bars = [
        (100.0, 101.0,  99.5, 100.5,  1000.0),
        (100.5, 102.0, 100.2, 101.8,  1200.0),
        (101.8, 101.9, 100.0, 100.2,   900.0),
        (100.2, 100.7,  99.8, 100.4,   800.0),
        (100.4, 100.8, 100.1, 100.6,  1100.0),
        (100.6, 100.9,  99.7, 100.3,  1300.0),   # completes
    ]
    results = [agg.push(*b) for b in bars]
    assert results == [False, False, False, False, False, True]
    assert agg.count == 6
    assert agg.open == 100.0       # first bar's open
    assert agg.high == 102.0       # max across all 6 highs
    assert agg.low == 99.5         # min across all 6 lows
    assert agg.close == 100.3      # last bar's close
    assert agg.volume == pytest.approx(6300.0)


def test_reset_after_completion_clears_count_and_volume_only():
    """SLBT semantic (ElliotV5HO_30m_NT.py:198-200): reset clears `count`
    and `volume` so the next push can start a new window, but leaves
    open/high/low/close in place. The next push's `count == 0` branch will
    overwrite them with the new first bar."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30

    agg = Agg5to30()
    for b in [(100, 101, 99, 100, 1000)] * 6:
        agg.push(*b)
    assert agg.count == 6
    agg.reset()
    assert agg.count == 0
    assert agg.volume == 0.0
    # OHLC fields untouched; next push reinitialises them.
    agg.push(o=200.0, h=201.0, l=199.0, c=200.5, v=500.0)
    assert agg.open == 200.0
    assert agg.high == 201.0
    assert agg.low == 199.0
    assert agg.close == 200.5


def test_to_dict_from_dict_round_trip_preserves_mid_window_state():
    """For Redis persistence across container restart: a mid-window aggregator
    must survive serialisation."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30

    a1 = Agg5to30()
    # 3 bars into a 30m window
    a1.push(100.0, 101.0,  99.0, 100.5,  1000.0)
    a1.push(100.5, 102.0, 100.0, 101.8,  1200.0)
    a1.push(101.8, 101.9, 100.2, 100.7,   900.0)
    snapshot = a1.to_dict()

    a2 = Agg5to30()
    a2.from_dict(snapshot)
    assert a2.count == a1.count
    assert a2.open == a1.open
    assert a2.high == a1.high
    assert a2.low == a1.low
    assert a2.close == a1.close
    assert a2.volume == a1.volume

    # Subsequent pushes on the restored aggregator behave identically.
    a1.push(100.7, 100.9, 100.3, 100.5, 800.0)
    a2.push(100.7, 100.9, 100.3, 100.5, 800.0)
    assert (a2.count, a2.high, a2.low, a2.close, a2.volume) == (
        a1.count, a1.high, a1.low, a1.close, a1.volume,
    )


def test_high_low_propagate_across_all_six_bars():
    """High/low must take the extremes across the entire 30m window, not just
    the most recent bar."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30

    agg = Agg5to30()
    # Big high in bar 1, big low in bar 6. Neither should be overwritten.
    agg.push(100, 110, 99, 100, 1000)   # high=110
    for _ in range(4):
        agg.push(100, 101, 99.5, 100, 1000)
    agg.push(100, 100.5, 90, 100, 1000)   # low=90, completes
    assert agg.high == 110
    assert agg.low == 90
