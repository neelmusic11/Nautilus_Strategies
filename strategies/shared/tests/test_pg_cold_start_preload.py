"""Tests for strategies.shared.pg_cold_start_preload (Phase 1.5 of SLBT
Gate-3 Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.6).

Mirrors the contract of test_cold_start_preload (the SQLite variant) so
strategies migrating from preload_indicators_from_sqlite to
preload_indicators_from_pg get the same callback semantics.

Tests monkey-patch sdk.pg_marketdata.load_candles_warmup with a stub that
returns predetermined DataFrames — no real PG needed at unit test scope.
"""
from __future__ import annotations

import pandas as pd
import pytest

from strategies.shared import pg_cold_start_preload


def _make_df(start_ts_ns: int, n: int, *, dt_ns: int = 3_600_000_000_000) -> pd.DataFrame:
    """Build a synthetic OHLCV DataFrame matching the shape sdk.pg_marketdata
    .load_candles_warmup returns: columns [ts_ns, open, high, low, close, volume]
    in ascending ts order."""
    rows = []
    for i in range(n):
        ts = start_ts_ns + i * dt_ns
        c = 100.0 + i * 0.1
        rows.append({
            "ts_ns": ts, "open": c, "high": c + 0.5,
            "low": c - 0.5, "close": c, "volume": 1000.0,
        })
    return pd.DataFrame(rows)


class _LoadCallRecorder:
    """Stand-in for sdk.pg_marketdata.load_candles_warmup that records call
    kwargs and returns a configurable {symbol: DataFrame} payload."""

    def __init__(self, payloads: dict):
        # payloads keyed by (timeframe, symbol) → DataFrame; when load is called
        # with timeframe=tf + symbols=[sym], returns {sym: payloads[(tf, sym)]}.
        self.payloads = payloads
        self.calls: list[dict] = []

    def __call__(self, *, dsn, symbols, venue, timeframe, max_bars):
        self.calls.append({
            "dsn": dsn, "symbols": list(symbols), "venue": venue,
            "timeframe": timeframe, "max_bars": max_bars,
        })
        out: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            df = self.payloads.get((timeframe, sym))
            if df is not None and not df.empty:
                # Mirror SDK's per-symbol max_bars trim (load_candles_warmup
                # returns at most max_bars rows ordered ascending).
                out[sym] = df.tail(max_bars).reset_index(drop=True)
        return out


# -----------------------------------------------------------------------------
# preload_indicators_from_pg — drop-in replacement contract
# -----------------------------------------------------------------------------

def test_preload_invokes_callback_in_ascending_ts_order(monkeypatch):
    """Bars must be replayed in ascending ts_ns order for indicator warmup
    correctness (EMAs etc. assume chronological feed)."""
    df = _make_df(start_ts_ns=1_700_000_000_000_000_000, n=50)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    seen_ts: list[int] = []

    def cb(sym, tf, bar):
        assert sym == "BTCUSDT" and tf == "1h"
        seen_ts.append(bar["ts_ns"])

    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 30},
        bar_callback=cb,
    )

    assert counts[("BTCUSDT", "1h")] == 30
    assert len(seen_ts) == 30
    assert seen_ts == sorted(seen_ts), "bars must be replayed ascending"


def test_preload_uses_last_n_bars_when_more_available(monkeypatch):
    """When PG holds more bars than requested, the last (most-recent) N
    should be replayed — matches the SQLite variant's behavior."""
    # 50 bars in PG; request 30
    df = _make_df(start_ts_ns=1_700_000_000_000_000_000, n=50)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    seen_ts: list[int] = []
    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 30},
        bar_callback=lambda sym, tf, bar: seen_ts.append(bar["ts_ns"]),
    )

    expected_ts = list(df["ts_ns"].tail(30))
    assert seen_ts == expected_ts


def test_preload_returns_zero_count_for_pair_with_no_pg_rows(monkeypatch):
    """Symbol/timeframe that returns no rows from PG should be counted as 0,
    not silently omitted from the returned dict."""
    recorder = _LoadCallRecorder({})  # empty payloads → nothing returned
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    cb_calls = []
    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("UNKNOWN", "1h"): 30},
        bar_callback=lambda *a: cb_calls.append(a),
    )

    assert counts[("UNKNOWN", "1h")] == 0
    assert cb_calls == []  # no callback fired for missing data


def test_preload_returns_actual_count_when_fewer_bars_available(monkeypatch):
    """PG has fewer rows than requested → counts dict reflects what was
    actually replayed (no padding, no over-reporting)."""
    df = _make_df(start_ts_ns=1_700_000_000_000_000_000, n=10)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 30},
        bar_callback=lambda *a: None,
    )

    assert counts[("BTCUSDT", "1h")] == 10  # actual, not requested


def test_preload_handles_multiple_pairs(monkeypatch):
    """Multi-pair bar_specs: each pair loaded independently; counts dict
    populated for every pair (including empties)."""
    btc_1h = _make_df(1_700_000_000_000_000_000, 20)
    eth_5m = _make_df(1_700_000_000_000_000_000, 15, dt_ns=300_000_000_000)
    recorder = _LoadCallRecorder({
        ("1h", "BTCUSDT"): btc_1h,
        ("5m", "ETHUSDT"): eth_5m,
    })
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={
            ("BTCUSDT", "1h"): 20,
            ("ETHUSDT", "5m"): 15,
            ("MISSING", "1h"): 10,  # no payload → 0
        },
        bar_callback=lambda *a: None,
    )

    assert counts[("BTCUSDT", "1h")] == 20
    assert counts[("ETHUSDT", "5m")] == 15
    assert counts[("MISSING", "1h")] == 0


def test_preload_passes_default_venue_binance(monkeypatch):
    """Default venue is BINANCE (the SLBT fleet's only venue)."""
    df = _make_df(1_700_000_000_000_000_000, 5)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 5},
        bar_callback=lambda *a: None,
    )

    assert recorder.calls[0]["venue"] == "BINANCE"


def test_preload_passes_venue_override(monkeypatch):
    """Explicit venue override propagates to the SDK call."""
    df = _make_df(1_700_000_000_000_000_000, 5)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 5},
        bar_callback=lambda *a: None,
        venue="BYBIT",  # hypothetical future venue
    )

    assert recorder.calls[0]["venue"] == "BYBIT"


def test_preload_bar_dict_has_all_8_keys_matching_sqlite_variant(monkeypatch):
    """The bar dict has all 8 keys matching the SQLite variant's contract:
    symbol + timeframe + ts_ns + OHLCV. Strict drop-in parity so strategies
    swapping SQLite→PG don't have to rewrite callback logic."""
    df = _make_df(1_700_000_000_000_000_000, 3)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    seen: list[dict] = []
    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 3},
        bar_callback=lambda sym, tf, bar: seen.append(bar),
    )

    assert len(seen) == 3
    expected_keys = {"symbol", "timeframe", "ts_ns", "open", "high", "low", "close", "volume"}
    for bar in seen:
        assert set(bar.keys()) == expected_keys
        assert bar["symbol"] == "BTCUSDT"
        assert bar["timeframe"] == "1h"
        assert isinstance(bar["ts_ns"], int)
        assert isinstance(bar["open"], float)
        assert isinstance(bar["close"], float)
        assert isinstance(bar["volume"], float)


def test_preload_empty_bar_specs_returns_empty_dict_no_calls(monkeypatch):
    """Edge case: empty bar_specs → no SDK calls, empty counts dict."""
    recorder = _LoadCallRecorder({})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={},
        bar_callback=lambda *a: None,
    )

    assert counts == {}
    assert recorder.calls == []


def test_preload_raises_runtime_error_when_sdk_unavailable(monkeypatch):
    """If the SDK isn't bind-mounted (e.g., strategy mis-configured without
    /app/sdk volume), the module-level load_candles_warmup is None and
    calling preload must raise a descriptive RuntimeError — not silently
    return empty counts (which would let a strategy proceed with
    uninitialized indicators)."""
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", None)

    with pytest.raises(RuntimeError, match="sdk.pg_marketdata not available"):
        pg_cold_start_preload.preload_indicators_from_pg(
            dsn="postgresql://test",
            bar_specs={("BTCUSDT", "1h"): 5},
            bar_callback=lambda *a: None,
        )


def test_preload_warms_an_ema_to_initialized(monkeypatch):
    """End-to-end parity with the SQLite variant test: an EMA(20) driven
    through the preload callback should end up .initialized=True."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    df = _make_df(1_700_000_000_000_000_000, 50)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    ema = ExponentialMovingAverage(20)
    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 30},
        bar_callback=lambda sym, tf, bar: ema.update_raw(bar["close"]),
    )

    assert ema.initialized


# -----------------------------------------------------------------------------
# Audit-driven additions (Lens A CRITICAL parity gaps + Lens C HIGH coverage)
# -----------------------------------------------------------------------------

def test_preload_raises_value_error_when_end_ts_ns_supplied(monkeypatch):
    """Lens A CRITICAL: end_ts_ns is unsupported (SDK has no ts cutoff arg).
    Silent ignore would let backtest callers proceed with wrong (most-recent-N)
    bars while thinking they had point-in-time semantics. Raise loudly."""
    recorder = _LoadCallRecorder({})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    with pytest.raises(ValueError, match="end_ts_ns point-in-time replay"):
        pg_cold_start_preload.preload_indicators_from_pg(
            dsn="postgresql://test",
            bar_specs={("BTCUSDT", "1h"): 5},
            bar_callback=lambda *a: None,
            end_ts_ns=1_700_000_000_000_000_000,
        )
    # The SDK must NEVER be called when the contract is violated upfront.
    assert recorder.calls == []


def test_preload_raises_timeout_error_when_wall_clock_exceeded(monkeypatch):
    """Lens A CRITICAL: timeout_sec must be enforced via wall-clock check
    inside the iteration loop (matches SQLite variant at
    cold_start_preload.py:96-100). Pass timeout=0 and a slow callback
    to deterministically trigger the timeout."""
    df = _make_df(1_700_000_000_000_000_000, 10)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    # timeout_sec=0 means any monotonic-clock advance from `started` exceeds
    # the budget. Sleep-free way to trigger reliably: any positive elapsed time.
    import time as _time
    _time.sleep(0.001)  # ensure monotonic clock advances before the first bar

    with pytest.raises(TimeoutError, match="exceeded 0"):
        pg_cold_start_preload.preload_indicators_from_pg(
            dsn="postgresql://test",
            bar_specs={("BTCUSDT", "1h"): 10},
            bar_callback=lambda *a: None,
            timeout_sec=0.0,
        )


def test_preload_progress_cb_fires_at_100_bar_boundary_and_end(monkeypatch):
    """Lens A CRITICAL: progress_cb parameter must exist and fire every 100
    bars + once at the end of each pair (matches SQLite variant)."""
    df = _make_df(1_700_000_000_000_000_000, 250)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): df})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    progress_events: list[tuple] = []

    def progress_cb(sym, tf, idx, total):
        progress_events.append((sym, tf, idx, total))

    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 250},
        bar_callback=lambda *a: None,
        progress_cb=progress_cb,
    )

    # Should fire at idx=100, 200, AND a final (250, 250)
    indices = [e[2] for e in progress_events]
    assert 100 in indices
    assert 200 in indices
    assert progress_events[-1] == ("BTCUSDT", "1h", 250, 250), (
        "final progress event must signal completion at total count"
    )


def test_preload_distinguishes_missing_key_from_empty_dataframe(monkeypatch):
    """Lens C CRITICAL: the `df is None or len(df) == 0` branch handles both
    "SDK omits the symbol from result dict" AND "SDK returns key with empty
    DataFrame". Both must yield count=0 without crashing on len(None)."""
    import pandas as pd

    # Two pairs: one will get a missing key, one will get an empty DataFrame.
    empty_df = pd.DataFrame(columns=["ts_ns", "open", "high", "low", "close", "volume"])
    recorder = _LoadCallRecorder({
        ("1h", "EMPTY_DF"): empty_df,  # key present, df empty
        # "MISSING_KEY" intentionally not in payloads
    })
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    cb_calls: list = []
    counts = pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={
            ("EMPTY_DF", "1h"): 10,
            ("MISSING_KEY", "1h"): 10,
        },
        bar_callback=lambda *a: cb_calls.append(a),
    )

    assert counts[("EMPTY_DF", "1h")] == 0
    assert counts[("MISSING_KEY", "1h")] == 0
    assert cb_calls == []  # neither path fires the callback


def test_preload_descending_sdk_output_yields_descending_callback_order(monkeypatch):
    """Lens C HIGH: pin the wrapper's "trust SDK ascending" contract. The
    wrapper does NOT re-sort the DataFrame. If a future SDK change ever
    returns descending or mixed order, this test catches it because the
    callback order matches the input order verbatim. Documents the trust
    boundary so a wrapper re-sort would be intentional, not silent."""
    # Build an ascending df then reverse it to simulate a hypothetical
    # broken SDK that returned descending order.
    ascending = _make_df(1_700_000_000_000_000_000, 5)
    descending = ascending.iloc[::-1].reset_index(drop=True)
    recorder = _LoadCallRecorder({("1h", "BTCUSDT"): descending})
    monkeypatch.setattr(pg_cold_start_preload, "load_candles_warmup", recorder)

    seen_ts: list[int] = []
    pg_cold_start_preload.preload_indicators_from_pg(
        dsn="postgresql://test",
        bar_specs={("BTCUSDT", "1h"): 5},
        bar_callback=lambda sym, tf, bar: seen_ts.append(bar["ts_ns"]),
    )

    # Verify the wrapper preserved input order (descending in this synthetic
    # scenario). If the wrapper had hidden re-sorting logic, seen_ts would
    # be ascending and this assertion would fail.
    assert seen_ts == list(descending["ts_ns"]), (
        "wrapper must preserve SDK row order verbatim (the SDK guarantees "
        "ascending at pg_marketdata.py:90; this test pins the trust boundary)"
    )
