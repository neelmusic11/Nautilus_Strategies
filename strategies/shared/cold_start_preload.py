"""SQLite-backed candle replay for indicator warmup at on_start().

Phase C0.4 — plugs Round 2 F-BLK-1/3: cold-start indicator state.

Design choice (deviating from the plan's auto-routing heuristic): this module
is a pure data-replay tool. The caller supplies a `bar_callback(sym, tf, bar)`
that decides which indicators to update for each bar. This avoids the fragile
"match indicator name to timeframe" guesswork the plan template used, and
makes the helper trivially testable without coupling to the registry.

Callers typically pair this with `indicator_health.verify_all_initialized()`
after preload completes.
"""
import logging
import os
import sqlite3
import time
from typing import Callable

log = logging.getLogger(__name__)

BarCallback = Callable[[str, str, dict], None]
ProgressCallback = Callable[[str, str, int, int], None]


def preload_indicators_from_sqlite(
    db_path: str,
    bar_specs: dict[tuple[str, str], int],
    bar_callback: BarCallback,
    *,
    end_ts_ns: int | None = None,
    timeout_sec: float = 600,
    progress_cb: ProgressCallback | None = None,
) -> dict[tuple[str, str], int]:
    """Replay the most-recent N bars for each (symbol, timeframe) pair in
    ascending time order, invoking `bar_callback(symbol, timeframe, bar_dict)`
    per bar. Returns dict of (sym, tf) -> bars actually replayed (may be less
    than requested if the DB has fewer rows).

    Args:
        db_path:      Path to SQLite candle DB. Schema:
                      candles(symbol, timeframe, ts_ns, open, high, low,
                              close, volume).
        bar_specs:    {(symbol, timeframe): n_bars_requested}.
        bar_callback: Invoked per replayed bar. `bar_dict` has keys symbol,
                      timeframe, ts_ns, open, high, low, close, volume.
        end_ts_ns:    Optional cutoff; only bars with ts_ns < end_ts_ns are
                      emitted. For backtest replay simulation.
        timeout_sec:  Wall-clock budget. Raises TimeoutError when exceeded.
        progress_cb:  Optional (sym, tf, idx, total) per 100 bars.

    Raises:
        FileNotFoundError if db_path missing.
        ValueError       if candle table is empty.
        TimeoutError     if wall-clock exceeds timeout_sec.
    """
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)

    started = time.monotonic()
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    counts: dict[tuple[str, str], int] = {}
    try:
        max_ts_row = con.execute("SELECT MAX(ts_ns) FROM candles").fetchone()
        if max_ts_row is None or max_ts_row[0] is None:
            raise ValueError(f"candle DB {db_path} is empty")

        max_ts_ns = max_ts_row[0]
        wall_ns = time.time_ns()
        if end_ts_ns is None and (wall_ns - max_ts_ns) > 3_600_000_000_000:
            log.warning(
                "candle DB last bar is %.1fh stale; preload may be stale",
                (wall_ns - max_ts_ns) / 3.6e12,
            )

        for (sym, tf), n_bars in bar_specs.items():
            q = (
                "SELECT symbol, timeframe, ts_ns, open, high, low, close, volume "
                "FROM candles WHERE symbol = ? AND timeframe = ?"
            )
            args: list = [sym, tf]
            if end_ts_ns is not None:
                q += " AND ts_ns < ?"
                args.append(end_ts_ns)
            q += " ORDER BY ts_ns DESC LIMIT ?"
            args.append(n_bars)

            rows = list(con.execute(q, args).fetchall())
            rows.reverse()   # ascending time for replay

            n = len(rows)
            counts[(sym, tf)] = n

            for idx, row in enumerate(rows):
                if time.monotonic() - started > timeout_sec:
                    raise TimeoutError(
                        f"preload exceeded {timeout_sec}s budget at "
                        f"{sym}/{tf} bar {idx}/{n}"
                    )
                bar = dict(row)
                bar_callback(sym, tf, bar)
                if progress_cb is not None and (idx + 1) % 100 == 0:
                    progress_cb(sym, tf, idx + 1, n)
            # End-of-spec progress signal so callers see the final count.
            if progress_cb is not None and n > 0:
                progress_cb(sym, tf, n, n)
    finally:
        con.close()

    log.info(
        "preload completed in %.1fs across %d (sym, tf) pairs",
        time.monotonic() - started, len(bar_specs),
    )
    return counts
