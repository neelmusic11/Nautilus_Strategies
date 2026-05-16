"""strategies/shared/pg_cold_start_preload.py — PG-backed indicator warmup.

Phase 1.5 of SLBT Gate-3 Remediation
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.6).

Drop-in replacement for ``strategies/shared/cold_start_preload``'s
``preload_indicators_from_sqlite`` (the legacy SQLite warmup path). Strategies
swap their on_start warmup call from::

    preload_indicators_from_sqlite(db_path=cfg.db_path, bar_specs=..., bar_callback=...)

to::

    preload_indicators_from_pg(dsn=cfg.pg_marketdata_dsn, bar_specs=..., bar_callback=...)

…and the rest of the on_start flow (indicator buffers, EMA init, etc.) is
unchanged because the callback contract is identical (``(symbol, timeframe,
bar_dict)`` with the same OHLCV keys).

Reuses ``sdk.pg_marketdata.load_candles_warmup`` (verified at
``nui/sdk/pg_marketdata.py:58``) which already handles the PG SQL + venue
filter + ts ordering. This wrapper iterates per ``(symbol, timeframe)``
pair (one SDK call each) — single-symbol calls keep the per-symbol
max_bars trim semantics simple without a per-symbol post-trim step.

Each bar passes through ``bar_callback`` in ascending ts order — required
for indicator warmup correctness (EMAs etc. assume chronological feed).
"""
from __future__ import annotations

import time
from typing import Callable, Mapping, Optional

# ``sdk`` is bind-mounted into the strategy container at /app/sdk per
# NT-V3/strategies.d/*.yml.example — not pip-installed and not importable
# on the host where tests run. Conditional import lets tests monkeypatch
# ``load_candles_warmup`` via module-level setattr without an import-time
# crash.
try:
    from sdk.pg_marketdata import load_candles_warmup  # type: ignore[import-not-found]
except ImportError:
    load_candles_warmup = None  # type: ignore[assignment]


BarCallback = Callable[[str, str, dict], None]
ProgressCallback = Callable[[str, str, int, int], None]


def preload_indicators_from_pg(
    dsn: str,
    bar_specs: Mapping,
    bar_callback: BarCallback,
    *,
    venue: str = "BINANCE",
    end_ts_ns: Optional[int] = None,
    timeout_sec: float = 600.0,
    progress_cb: Optional[ProgressCallback] = None,
) -> dict:
    """PG-backed drop-in replacement for ``preload_indicators_from_sqlite``.

    Parity with the SQLite variant
    (`cold_start_preload.preload_indicators_from_sqlite`) is intentional —
    strategies migrating from SQLite swap only the DSN/path argument and
    the function name. Bar-dict shape, callback signature, progress
    callback, and timeout enforcement all match.

    Parameters
    ----------
    dsn : str
        PostgreSQL DSN. Typically passed as ``cfg.pg_marketdata_dsn``
        (sourced from the ``POSTGRES_DSN_FILE`` secret or ``POSTGRES_DSN``
        env per ``sdk.client.NautilusUIClient`` DSN-resolution priority
        at ``nui/sdk/client.py:105-127``).
    bar_specs : Mapping[(symbol, timeframe), max_bars]
        Per-pair count to preload. The most-recent ``max_bars`` rows per
        pair are replayed in ascending ts order.
    bar_callback : Callable[(symbol, timeframe, bar), None]
        Invoked once per bar in ascending ts order. ``bar`` is a dict with
        the same 8 keys as the SQLite variant::

            {
                "symbol":    str,        # mirrors the positional sym arg
                "timeframe": str,        # mirrors the positional tf arg
                "ts_ns":     int,        # unix nanoseconds
                "open":      float,
                "high":      float,
                "low":       float,
                "close":     float,
                "volume":    float,
            }

        Strategies typically pass a lambda that updates an indicator
        (``ema.update_raw(bar["close"])``) or appends to a bar buffer.
    venue : str
        Defaults to ``"BINANCE"`` — the only venue in the current SLBT
        fleet. Override for future ports on other venues. Note the SDK
        upper-cases the venue at ``pg_marketdata.py:92`` so any case
        works, but tests verify the canonical uppercase form.
    end_ts_ns : Optional[int]
        Point-in-time replay cutoff. **Raises ValueError** when supplied —
        ``sdk.pg_marketdata.load_candles_warmup`` does not support a ts
        cutoff parameter today, and a silent ignore would let backtest
        callers proceed with the wrong (most-recent-N) bars while
        thinking they had point-in-time semantics. Use the SQLite variant
        (``preload_indicators_from_sqlite``) for backtest replay until
        the SDK gains the feature.
    timeout_sec : float
        Wall-clock budget. Checked per-bar inside the iteration loop
        (matches SQLite variant at ``cold_start_preload.py:96-100``).
        Raises ``TimeoutError`` if exceeded mid-replay. Defaults to 600s.
    progress_cb : Optional[Callable[(symbol, timeframe, idx, total), None]]
        Invoked every 100 bars and once at the end of each pair. Matches
        the SQLite variant. Useful for on_start progress logging.

    Returns
    -------
    dict[(symbol, timeframe), int]
        Number of bars actually replayed per pair. May be less than
        requested if PG holds fewer rows for that pair. Pairs with zero
        rows in PG are present in the returned dict with value 0 — never
        silently omitted (the caller's warmup-completeness check relies
        on the dict being a complete mirror of ``bar_specs``).

        Note: if the SDK raises mid-iteration, the exception propagates
        and the caller does not get a partial dict — on_start fails fast.
        Partial warmup is worse than no warmup; fix the PG issue and
        retry.

    Raises
    ------
    RuntimeError
        ``sdk.pg_marketdata`` not importable (container missing
        ``/app/sdk`` bind mount).
    ValueError
        ``end_ts_ns`` was supplied (currently unsupported by the SDK).
    TimeoutError
        Wall-clock exceeded ``timeout_sec`` mid-replay.
    """
    if load_candles_warmup is None:
        raise RuntimeError(
            "sdk.pg_marketdata not available — preload_indicators_from_pg "
            "must be called from within a strategy container where /app/sdk "
            "is bind-mounted (see NT-V3/strategies.d/*.yml.example)."
        )

    if end_ts_ns is not None:
        raise ValueError(
            "end_ts_ns point-in-time replay is not supported by "
            "sdk.pg_marketdata.load_candles_warmup. Use "
            "strategies.shared.cold_start_preload.preload_indicators_from_sqlite "
            "for backtest replay with a ts cutoff."
        )

    started = time.monotonic()
    counts: dict = {}

    for (sym, tf), max_bars in bar_specs.items():
        result = load_candles_warmup(
            dsn=dsn,
            symbols=[sym],
            venue=venue,
            timeframe=tf,
            max_bars=max_bars,
        )
        df = result.get(sym)
        if df is None or len(df) == 0:
            counts[(sym, tf)] = 0
            continue

        n = int(len(df))
        counts[(sym, tf)] = n

        # df arrives ts-ascending per the SDK's "ORDER BY ts ASC" final
        # outer query (pg_marketdata.py:90). Iterate directly — the wrapper
        # TRUSTS the SDK contract and does not re-sort. If a future SDK
        # change violates ascending order, tests/test_pg_cold_start_preload
        # .py:test_preload_invokes_callback_in_ascending_ts_order catches it.
        for idx, (_, row) in enumerate(df.iterrows()):
            if time.monotonic() - started > timeout_sec:
                raise TimeoutError(
                    f"preload_indicators_from_pg exceeded {timeout_sec}s "
                    f"budget at {sym}/{tf} bar {idx}/{n}"
                )
            bar = {
                "symbol":    sym,
                "timeframe": tf,
                "ts_ns":     int(row["ts_ns"]),
                "open":      float(row["open"]),
                "high":      float(row["high"]),
                "low":       float(row["low"]),
                "close":     float(row["close"]),
                "volume":    float(row["volume"]),
            }
            bar_callback(sym, tf, bar)
            if progress_cb is not None and (idx + 1) % 100 == 0:
                progress_cb(sym, tf, idx + 1, n)

        # End-of-pair progress signal so callers see the final count.
        if progress_cb is not None and n > 0:
            progress_cb(sym, tf, n, n)

    return counts
