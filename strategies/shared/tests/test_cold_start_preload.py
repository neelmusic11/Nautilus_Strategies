"""Tests for strategies.shared.cold_start_preload."""
import sqlite3

import pytest


def _make_candle_db(tmp_path, rows):
    """Helper: create a SQLite candles table with the given rows.
    rows = list of (symbol, timeframe, ts_ns, open, high, low, close, volume)."""
    db = tmp_path / "bars.sqlite"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE candles ("
        "  symbol TEXT, timeframe TEXT, ts_ns INTEGER,"
        "  open REAL, high REAL, low REAL, close REAL, volume REAL"
        ")"
    )
    con.executemany(
        "INSERT INTO candles VALUES (?,?,?,?,?,?,?,?)", rows,
    )
    con.commit()
    con.close()
    return str(db)


def _bars_for(symbol, timeframe, n, *, start_ts_ns=None, dt_ns=3_600_000_000_000):
    """Generate n synthetic OHLCV rows for (symbol, timeframe)."""
    import time
    start_ts_ns = start_ts_ns if start_ts_ns is not None else time.time_ns() - n * dt_ns
    rows = []
    for i in range(n):
        ts = start_ts_ns + i * dt_ns
        c = 100.0 + i * 0.1
        rows.append((symbol, timeframe, ts, c, c + 0.5, c - 0.5, c, 1000.0))
    return rows


def test_preload_replays_all_requested_bars_in_ascending_order(tmp_path):
    """Driver invokes bar_callback for each requested bar in time order."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    rows = _bars_for("BTCUSDT", "1h", 50)
    db = _make_candle_db(tmp_path, rows)

    seen_ts = []
    def cb(sym, tf, bar):
        assert sym == "BTCUSDT" and tf == "1h"
        seen_ts.append(bar["ts_ns"])

    counts = preload_indicators_from_sqlite(
        db_path=db, bar_specs={("BTCUSDT", "1h"): 30}, bar_callback=cb,
    )
    assert counts[("BTCUSDT", "1h")] == 30
    # Ascending order
    assert seen_ts == sorted(seen_ts)
    # Last 30 of the 50 bars (most-recent N)
    expected_ts = sorted(r[2] for r in rows)[-30:]
    assert seen_ts == expected_ts


def test_preload_warms_an_ema_to_initialized(tmp_path):
    """End-to-end: an EMA(20) driven through the preload callback ends up
    `.initialized=True`."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    db = _make_candle_db(tmp_path, _bars_for("BTCUSDT", "1h", 50))
    ema = ExponentialMovingAverage(20)
    preload_indicators_from_sqlite(
        db_path=db,
        bar_specs={("BTCUSDT", "1h"): 30},
        bar_callback=lambda sym, tf, bar: ema.update_raw(bar["close"]),
    )
    assert ema.initialized


def test_preload_supports_multiple_symbols_and_timeframes(tmp_path):
    """Multi-pair preload routes each (sym, tf) to its own bar stream."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    rows = []
    rows += _bars_for("BTCUSDT", "1h", 50, start_ts_ns=10**18)
    rows += _bars_for("BTCUSDT", "5m", 200, start_ts_ns=10**18, dt_ns=300_000_000_000)
    rows += _bars_for("ETHUSDT", "1h", 50, start_ts_ns=10**18)
    db = _make_candle_db(tmp_path, rows)

    seen: dict[tuple[str, str], int] = {}
    def cb(sym, tf, bar):
        seen[(sym, tf)] = seen.get((sym, tf), 0) + 1

    counts = preload_indicators_from_sqlite(
        db_path=db,
        bar_specs={
            ("BTCUSDT", "1h"): 30,
            ("BTCUSDT", "5m"): 100,
            ("ETHUSDT", "1h"): 25,
        },
        bar_callback=cb,
    )
    assert counts[("BTCUSDT", "1h")] == 30
    assert counts[("BTCUSDT", "5m")] == 100
    assert counts[("ETHUSDT", "1h")] == 25
    assert seen[("BTCUSDT", "1h")] == 30
    assert seen[("BTCUSDT", "5m")] == 100
    assert seen[("ETHUSDT", "1h")] == 25


def test_preload_filters_by_end_ts_ns(tmp_path):
    """For backtest replay simulation: only bars with ts_ns < end_ts_ns
    are emitted."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    rows = _bars_for("BTCUSDT", "1h", 100, start_ts_ns=10**18)
    db = _make_candle_db(tmp_path, rows)
    cutoff = 10**18 + 50 * 3_600_000_000_000  # 50 bars in

    seen = []
    def cb(sym, tf, bar):
        seen.append(bar["ts_ns"])

    preload_indicators_from_sqlite(
        db_path=db, bar_specs={("BTCUSDT", "1h"): 1000},
        bar_callback=cb, end_ts_ns=cutoff,
    )
    assert all(ts < cutoff for ts in seen)


def test_preload_raises_file_not_found_when_db_missing(tmp_path):
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    with pytest.raises(FileNotFoundError):
        preload_indicators_from_sqlite(
            db_path=str(tmp_path / "does_not_exist.sqlite"),
            bar_specs={("BTCUSDT", "1h"): 10},
            bar_callback=lambda *a, **k: None,
        )


def test_preload_raises_when_db_empty(tmp_path):
    """An empty candles table is a programmer error; surface it loudly."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    db = _make_candle_db(tmp_path, [])
    with pytest.raises(ValueError, match="empty"):
        preload_indicators_from_sqlite(
            db_path=db, bar_specs={("BTCUSDT", "1h"): 10},
            bar_callback=lambda *a, **k: None,
        )


def test_preload_returns_actual_bar_counts_when_fewer_available(tmp_path):
    """If only 20 bars exist for a (sym, tf) and the caller asks for 50, the
    returned dict reflects the 20 actually replayed (not the 50 requested)."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    db = _make_candle_db(tmp_path, _bars_for("BTCUSDT", "1h", 20))
    counts = preload_indicators_from_sqlite(
        db_path=db, bar_specs={("BTCUSDT", "1h"): 50},
        bar_callback=lambda *a, **k: None,
    )
    assert counts[("BTCUSDT", "1h")] == 20


def test_preload_progress_callback_fires_periodically(tmp_path):
    """Progress callback receives (sym, tf, idx, total) updates."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    db = _make_candle_db(tmp_path, _bars_for("BTCUSDT", "1h", 500))
    progress_calls = []
    preload_indicators_from_sqlite(
        db_path=db, bar_specs={("BTCUSDT", "1h"): 500},
        bar_callback=lambda *a, **k: None,
        progress_cb=lambda sym, tf, idx, total: progress_calls.append((idx, total)),
    )
    assert len(progress_calls) >= 5   # bars=500, default every 100 -> >=5 calls
    assert progress_calls[0][1] == 500


def test_preload_raises_timeout_when_budget_exceeded(tmp_path):
    """If wall-clock exceeds timeout_sec mid-replay, raise TimeoutError."""
    from strategies.shared.cold_start_preload import (
        preload_indicators_from_sqlite,
    )

    db = _make_candle_db(tmp_path, _bars_for("BTCUSDT", "1h", 200))
    import time
    def slow_cb(*a, **k):
        time.sleep(0.005)   # 5ms per bar -> 200 bars takes ~1s
    with pytest.raises(TimeoutError):
        preload_indicators_from_sqlite(
            db_path=db, bar_specs={("BTCUSDT", "1h"): 200},
            bar_callback=slow_cb, timeout_sec=0.2,
        )
