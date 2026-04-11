#!/usr/bin/env python3
"""
sl_backtest_run.py — Strategy League NT BacktestEngine runner.

Run any of the 10 Strategy League strategies with any gate configuration
across the canonical walk-forward windows (W1–W9) + sealed Stage 4 holdout.

Usage:
  python sl_backtest_run.py --strategy SL-01 --config CFG-3 --window all
  python sl_backtest_run.py --strategy SL-05 --config CFG-2 --window W4
  python sl_backtest_run.py --strategy SL-01 --config CFG-0 --window holdout  # SEALED
  python sl_backtest_run.py --strategy SL-01 --list-configs
  python sl_backtest_run.py --strategy SL-01 --build-catalog --config CFG-0 --window W1

Gate configurations (--config):
  CFG-0   Baseline (no gates)
  CFG-1   G9 + RC1 quality floor
  CFG-2   G9 + RC1 + G1 (BTC trend + force-exit)
  CFG-3   G9 + RC1 + G1 + G2 (funding hard block)
  CFG-4   CFG-3 + REG-V11 (4-state regime)
  CFG-5   CFG-3 + G2-HO (carry size scaler)
  CFG-6   CFG-3 + VSCORE (realized vol scaler)
  CFG-7   G9 + RC1 + G2 + S13 (EMA200 level instead of G1)
  CFG-8   G9 + RC1 + G2 + S14 (EMA200 slope instead of G1)
  CFG-9   CFG-3 + G9-LIQ (intraday liquidity)
  CFG-10  CFG-4 + G2-HO
  CFG-11  Full stack (CFG-4 + G2-HO + G9-LIQ + VSCORE + GAMMA)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

# ── Paths ────────────────────────────────────────────────────────────────────

THIS_DIR = Path(__file__).resolve().parent
RESEARCH_ROOT = THIS_DIR.parent
REPO_ROOT = THIS_DIR.parents[3]

DB_PATH = REPO_ROOT / "user_data" / "db" / "binance_master_data.sqlite"
STRATEGIES_DIR = REPO_ROOT / "user_data" / "strategies"
SHARED_DIR = STRATEGIES_DIR / "shared"
RESULTS_DIR = RESEARCH_ROOT / "results"
CATALOG_BASE = RESEARCH_ROOT / "catalogs"

# Add shared to path
if str(SHARED_DIR.parent) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR.parent))
if str(STRATEGIES_DIR) not in sys.path:
    sys.path.insert(0, str(STRATEGIES_DIR))

RANDOM_SEED = 7

# ── Walk-Forward Windows ─────────────────────────────────────────────────────
# Anchored expanding IS, same boundaries as S1 VisionDonchian.

WF_WINDOWS: list[tuple[str, str, str, str, str]] = [
    # (label, is_start, is_end, oos_start, oos_end)
    ("W1", "2020-01-01", "2021-06-30", "2021-07-01", "2021-12-31"),
    ("W2", "2020-01-01", "2021-12-31", "2022-01-01", "2022-06-30"),
    ("W3", "2020-01-01", "2022-06-30", "2022-07-01", "2022-12-31"),
    ("W4", "2020-01-01", "2022-12-31", "2023-01-01", "2023-06-30"),
    ("W5", "2020-01-01", "2023-06-30", "2023-07-01", "2023-12-31"),
    ("W6", "2020-01-01", "2023-12-31", "2024-01-01", "2024-06-30"),
    ("W7", "2020-01-01", "2024-06-30", "2024-07-01", "2024-12-31"),
    ("W8", "2020-01-01", "2024-12-31", "2025-01-01", "2025-06-30"),
    ("W9", "2020-01-01", "2025-06-30", "2025-07-01", "2025-12-31"),
]
HOLDOUT = ("HOLDOUT", "2020-01-01", "2025-12-31", "2024-01-01", "2026-12-31")

# FULL — single continuous run across entire data range.
# IS = first 3 years (G2 calibration only), OOS = 2020-07-01 → 2026-04-30.
# Tests strategy over ALL regimes in one shot (no walk-forward splitting).
FULL_PERIOD = ("FULL", "2020-01-01", "2022-12-31", "2020-07-01", "2026-04-30")

# ── Strategy Registry ────────────────────────────────────────────────────────

STRATEGY_REGISTRY: dict[str, dict[str, Any]] = {
    "SL-01": {
        "name": "VigorTrendStrategy",
        "timeframe": "1d",
        "btc_tf": "1d",
        "btc_sma_bars": 200,
        "informative_tf": None,
        "source": "strategy_league/VigorTrendStrategy_NT.py",
        "strategy_class": "strategy_league.VigorTrendStrategy_NT:VigorTrendStrategy_NT",
        "config_class": "strategy_league.VigorTrendStrategy_NT:VigorTrendStrategyConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-1-DAY-LAST-EXTERNAL",
    },
    "SL-02": {
        "name": "PowerMACD",
        "timeframe": "1d",
        "btc_tf": "1d",
        "btc_sma_bars": 200,
        "informative_tf": None,
        "source": "strategy_league/PowerMACD_NT.py",
        "strategy_class": "strategy_league.PowerMACD_NT:PowerMACD_NT",
        "config_class": "strategy_league.PowerMACD_NT:PowerMACDConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-1-DAY-LAST-EXTERNAL",
    },
    "SL-03": {
        "name": "RollingWeekdaySharpe",
        "timeframe": "1d",
        "btc_tf": "1d",
        "btc_sma_bars": 200,
        "informative_tf": None,
        "source": "strategy_league/RollingWeekdaySharpe_NT.py",
        "strategy_class": "strategy_league.RollingWeekdaySharpe_NT:RollingWeekdaySharpe_NT",
        "config_class": "strategy_league.RollingWeekdaySharpe_NT:RollingWeekdaySharpeConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-1-DAY-LAST-EXTERNAL",
    },
    "SL-04": {
        "name": "ElliotV5HO",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": "1h",
        "source": "strategy_league/ElliotV5HO_NT.py",
        "strategy_class": "strategy_league.ElliotV5HO_NT:ElliotV5HO_NT",
        "config_class": "strategy_league.ElliotV5HO_NT:ElliotV5HOConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-05": {
        "name": "MacheteV8b",
        "timeframe": "15m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": "1h",
        "source": "strategy_league/MacheteV8b_NT.py",
        "strategy_class": "strategy_league.MacheteV8b_NT:MacheteV8b_NT",
        "config_class": "strategy_league.MacheteV8b_NT:MacheteV8bConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-15-MINUTE-LAST-EXTERNAL",
    },
    "SL-06": {
        "name": "x_zvwap06",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": None,
        "source": "strategy_league/ZvwapStrategy_NT.py",
        "strategy_class": "strategy_league.ZvwapStrategy_NT:ZvwapStrategy_NT",
        "config_class": "strategy_league.ZvwapStrategy_NT:ZvwapStrategyConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-07": {
        "name": "SMAOffsetProtectOptV1",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": "1h",
        "source": "strategy_league/SMAOffsetProtectOptV1_NT.py",
        "strategy_class": "strategy_league.SMAOffsetProtectOptV1_NT:SMAOffsetProtectOptV1_NT",
        "config_class": "strategy_league.SMAOffsetProtectOptV1_NT:SMAOffsetProtectOptV1Config",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-08": {
        "name": "RalliV1",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": None,
        "source": "strategy_league/RalliV1_NT.py",
        "strategy_class": "strategy_league.RalliV1_NT:RalliV1_NT",
        "config_class": "strategy_league.RalliV1_NT:RalliV1Config",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-09": {
        "name": "ElliotV8_ichiv3",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": None,
        "source": "strategy_league/ElliotV8Ichi_NT.py",
        "strategy_class": "strategy_league.ElliotV8Ichi_NT:ElliotV8Ichi_NT",
        "config_class": "strategy_league.ElliotV8Ichi_NT:ElliotV8IchiConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-10": {
        "name": "E0V1E",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": None,
        "source": "strategy_league/E0V1E_NT.py",
        "strategy_class": "strategy_league.E0V1E_NT:E0V1E_NT",
        "config_class": "strategy_league.E0V1E_NT:E0V1EConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
    "SL-11": {
        "name": "ElliotV5HO_30m",
        "timeframe": "5m",
        "btc_tf": "1h",
        "btc_sma_bars": 4800,
        "informative_tf": "1h",
        "source": "strategy_league/ElliotV5HO_30m_NT.py",
        "strategy_class": "strategy_league.ElliotV5HO_30m_NT:ElliotV5HO_30m_NT",
        "config_class": "strategy_league.ElliotV5HO_30m_NT:ElliotV5HO30mConfig",
        "max_open_trades": 10,
        "initial_equity": 10_000.0,
        "venue_suffix": "-5-MINUTE-LAST-EXTERNAL",
    },
}

# ── Gate Configuration Definitions ──────────────────────────────────────────

# Shorthand: all gates off
_OFF: dict[str, bool] = {
    "g1": False, "g2": False, "g9": False, "g9_liq": False,
    "rc1": False, "reg_v11": False, "g2_ho": False,
    "s13": False, "s14": False, "vscore": False, "gamma": False,
}

GATE_CONFIGS: dict[str, dict[str, bool]] = {
    # ── Baseline — no gates ───────────────────────────────────────────────────
    "CFG-0":    {**_OFF},

    # ── Isolation — one gate at a time (pure attribution) ────────────────────
    # Each ISO config answers: "what does THIS gate do by itself, with no other
    # filters?  The delta vs CFG-0 is the gate's raw, unconfounded contribution.
    "ISO-G1":   {**_OFF, "g1":      True},   # BTC SMA hard block + force-exit
    "ISO-G2":   {**_OFF, "g2":      True},   # Funding crowding hard block
    "ISO-G9":   {**_OFF, "g9":      True},   # Volume universe filter
    "ISO-RC1":  {**_OFF, "rc1":     True},   # Listing age filter
    "ISO-S13":  {**_OFF, "s13":     True},   # BTC EMA200 level (soft, no force-exit)
    "ISO-S14":  {**_OFF, "s14":     True},   # BTC EMA200 slope (soft, no force-exit)
    "ISO-REG":  {**_OFF, "reg_v11": True},   # V11 4-state regime scaler
    "ISO-LIQ":  {**_OFF, "g9_liq":  True},   # Per-entry intraday liquidity
    "ISO-VS":   {**_OFF, "vscore":  True},   # Realised vol scaler
    "ISO-HO":   {**_OFF, "g2_ho":   True},   # HO carry size scaler

    # ── Cumulative stack — quality floor → macro → funding → addons ──────────
    # CFG-N delta vs CFG-(N-1) shows each gate's MARGINAL contribution on top
    # of the preceding stack.
    "CFG-1":    {**_OFF, "g9": True, "rc1": True},
    "CFG-2":    {**_OFF, "g1": True, "g9": True, "rc1": True},
    "CFG-3":    {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True},
    "CFG-4":    {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "reg_v11": True},
    "CFG-5":    {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "g2_ho": True},
    "CFG-6":    {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "vscore": True},
    "CFG-7":    {**_OFF, "g2": True, "g9": True, "rc1": True,
                         "s13": True},           # S13 replaces G1
    "CFG-8":    {**_OFF, "g2": True, "g9": True, "rc1": True,
                         "s14": True},           # S14 replaces G1
    "CFG-9":    {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "g9_liq": True},
    "CFG-10":   {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "reg_v11": True, "g2_ho": True},
    "CFG-11":   {**_OFF, "g1": True, "g2": True, "g9": True, "rc1": True,
                         "reg_v11": True, "g2_ho": True,
                         "g9_liq": True, "vscore": True, "gamma": True},
}

# ── Results DB ───────────────────────────────────────────────────────────────

RESULTS_DB = RESEARCH_ROOT / "results" / "sl_results.db"


def _ensure_results_schema(con: sqlite3.Connection) -> None:
    con.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy    TEXT NOT NULL,
            config      TEXT NOT NULL,
            wf_window   TEXT NOT NULL,
            is_start    TEXT NOT NULL,
            is_end      TEXT NOT NULL,
            oos_start   TEXT NOT NULL,
            oos_end     TEXT NOT NULL,
            timeframe   TEXT NOT NULL,
            universe_sz INTEGER,
            n_trades    INTEGER,
            sharpe      REAL,
            mdd         REAL,
            cagr        REAL,
            total_pnl   REAL,
            elapsed_s   REAL,
            gates_active TEXT,       -- JSON array string
            timestamp   TEXT NOT NULL,
            UNIQUE (strategy, config, wf_window)  -- last run wins (INSERT OR REPLACE)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id      INTEGER NOT NULL REFERENCES runs(id),
            strategy    TEXT NOT NULL,
            config      TEXT NOT NULL,
            wf_window   TEXT NOT NULL,
            symbol      TEXT NOT NULL,
            ts_opened   TEXT,
            ts_closed   TEXT,
            entry_price REAL,
            exit_price  REAL,
            realized_pnl REAL,
            realized_return_pct REAL,
            duration_h  REAL
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_trades_run ON trades(run_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_runs_strategy ON runs(strategy, config)")
    con.commit()


def write_run_to_db(summary: dict[str, Any], positions: list[dict]) -> None:
    """Persist one completed run (summary + trades) to the results SQLite DB."""
    RESULTS_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(RESULTS_DB)
    try:
        _ensure_results_schema(con)
        cur = con.execute(
            """INSERT OR REPLACE INTO runs
               (strategy, config, wf_window, is_start, is_end, oos_start, oos_end,
                timeframe, universe_sz, n_trades, sharpe, mdd, cagr, total_pnl,
                elapsed_s, gates_active, timestamp)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                summary["strategy"], summary["config"], summary["wf_window"],
                summary["is_start"], summary["is_end"],
                summary["oos_start"], summary["oos_end"],
                summary["timeframe"], summary.get("universe_size"),
                summary.get("n_trades"), summary.get("sharpe"), summary.get("mdd"),
                summary.get("cagr"), summary.get("total_pnl"), summary.get("elapsed_s"),
                json.dumps(summary.get("gates_active", [])),
                summary["timestamp"],
            ),
        )
        run_id = cur.lastrowid
        if positions and run_id:
            con.executemany(
                """INSERT INTO trades
                   (run_id, strategy, config, wf_window, symbol, ts_opened, ts_closed,
                    entry_price, exit_price, realized_pnl, realized_return_pct, duration_h)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        run_id, summary["strategy"], summary["config"], summary["wf_window"],
                        p["symbol"], p.get("ts_opened"), p.get("ts_closed"),
                        p.get("entry_price"), p.get("exit_price"),
                        p.get("realized_pnl"), p.get("realized_return_pct"),
                        p.get("duration_h"),
                    )
                    for p in positions
                ],
            )
        con.commit()
    finally:
        con.close()


def report_results(
    strategy: str | None = None,
    config: str | None = None,
    sort_by: str = "sharpe",
) -> None:
    """
    Print analysis from sl_results.db.

    Columns shown:
      Mean Sharpe, Pass Rate (≥0.7), Mean MDD, Mean trades, N windows run.

    If --strategy given: show per-config summary for that strategy.
    If neither given:    show per-strategy × per-config mean Sharpe matrix.
    """
    if not RESULTS_DB.exists():
        print(f"No results DB yet: {RESULTS_DB}")
        return

    con = sqlite3.connect(RESULTS_DB)
    try:
        query = "SELECT strategy, config, wf_window, sharpe, mdd, cagr, n_trades FROM runs WHERE 1=1"
        params: list = []
        if strategy:
            query += " AND strategy=?"
            params.append(strategy)
        if config:
            query += " AND config=?"
            params.append(config)
        df = pd.read_sql(query, con, params=params)
    finally:
        con.close()

    if df.empty:
        print("No matching runs in results DB.")
        return

    agg = (
        df.groupby(["strategy", "config"])
        .agg(
            mean_sharpe=("sharpe", "mean"),
            pass_rate=("sharpe", lambda s: (s >= 0.7).mean()),
            mean_mdd=("mdd", "mean"),
            mean_trades=("n_trades", "mean"),
            n_windows=("wf_window", "count"),
        )
        .reset_index()
        .sort_values(sort_by if sort_by == "mean_sharpe" else "mean_sharpe", ascending=False)
    )

    # Distinguish ISO vs CFG rows
    agg["group"] = agg["config"].apply(
        lambda c: "ISOLATION" if c.startswith("ISO-") else "CUMULATIVE"
    )

    print(f"\n{'─'*80}")
    print(f"  Strategy League Results  —  DB: {RESULTS_DB.name}")
    if strategy:
        print(f"  Filter: strategy={strategy}" + (f"  config={config}" if config else ""))
    print(f"{'─'*80}")
    hdr = f"{'Strategy':<8} {'Config':<10} {'Group':<12} {'MnSharpe':>9} {'PassRate':>9} {'MnMDD':>8} {'MnTrades':>9} {'NWin':>5}"
    print(hdr)
    print("-" * len(hdr))
    for _, row in agg.iterrows():
        print(
            f"{row['strategy']:<8} {row['config']:<10} {row['group']:<12} "
            f"{row['mean_sharpe']:>9.3f} {row['pass_rate']:>9.1%} "
            f"{row['mean_mdd']:>8.3f} {row['mean_trades']:>9.1f} {row['n_windows']:>5.0f}"
        )

    # Best config per strategy
    if not strategy:
        print(f"\n── Best config per strategy (by mean OOS Sharpe) {'─'*30}")
        best = agg.loc[agg.groupby("strategy")["mean_sharpe"].idxmax()]
        for _, row in best.iterrows():
            flag = " ✓ PASS" if row["pass_rate"] >= 0.70 else ""
            print(f"  {row['strategy']}: {row['config']:<10} Sharpe={row['mean_sharpe']:.3f}  PassRate={row['pass_rate']:.0%}{flag}")


# ── Market data DB helpers ────────────────────────────────────────────────────

def _db_has_venue_column(con: sqlite3.Connection) -> bool:
    cols = {row[1] for row in con.execute("PRAGMA table_info(candles)").fetchall()}
    return "venue" in cols


def discover_universe(
    db_path: Path,
    timeframe: str,
    preload_end_ts_ns: int,
) -> list[str]:
    """Return all distinct symbols with data before preload_end_ts_ns for the given timeframe."""
    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        if has_venue:
            rows = con.execute(
                "SELECT DISTINCT symbol FROM candles "
                "WHERE venue='BINANCE' AND timeframe=? AND ts_ns < ? ORDER BY symbol",
                (timeframe, preload_end_ts_ns),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT DISTINCT symbol FROM candles WHERE timeframe=? AND ts_ns < ? ORDER BY symbol",
                (timeframe, preload_end_ts_ns),
            ).fetchall()
    finally:
        con.close()
    symbols = [r[0] for r in rows]
    # Always put BTC first; exclude LUNA/LUNC/USTC/BNB
    _BLACKLIST = {"LUNA", "LUNC", "USTC", "1000LUNC", "BNB"}
    symbols = [s for s in symbols if s.upper() not in _BLACKLIST]
    if "BTC" in symbols:
        symbols.remove("BTC")
        symbols.insert(0, "BTC")
    return symbols


def filter_symbols_by_history(
    symbols: list[str],
    db_path: Path,
    timeframe: str,
    reference_ts_ns: int,
    min_history_months: int,
) -> list[str]:
    """Keep only symbols with first bar at least min_history_months before reference_ts_ns."""
    if min_history_months <= 0:
        return symbols
    cutoff_ns = reference_ts_ns - int(min_history_months * 30.44 * 86400 * 1e9)
    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        if has_venue:
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles WHERE venue='BINANCE' AND timeframe=? GROUP BY symbol",
                (timeframe,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles WHERE timeframe=? GROUP BY symbol",
                (timeframe,),
            ).fetchall()
    finally:
        con.close()
    first_bar = {r[0]: r[1] for r in rows}
    return [s for s in symbols if first_bar.get(s, cutoff_ns + 1) <= cutoff_ns]


def prefilter_g9_notional(
    symbols: list[str],
    db_path: Path,
    timeframe: str,
    oos_start_ns: int,
    min_daily_notional: float = 1_000_000.0,
    lookback_days: int = 90,
) -> list[str]:
    """
    Pre-filter universe to symbols with avg daily notional >= min_daily_notional
    in the lookback_days before oos_start_ns.  Uses 1d candles for efficiency
    regardless of the strategy's primary timeframe.
    """
    cutoff_ns = oos_start_ns - int(lookback_days * 86400 * 1e9)
    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        if has_venue:
            rows = con.execute(
                "SELECT symbol, AVG(close * volume) AS avg_not "
                "FROM candles WHERE venue='BINANCE' AND timeframe='1d' "
                "AND ts_ns >= ? AND ts_ns < ? GROUP BY symbol "
                "HAVING avg_not >= ?",
                (cutoff_ns, oos_start_ns, min_daily_notional),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT symbol, AVG(close * volume) AS avg_not "
                "FROM candles WHERE timeframe='1d' "
                "AND ts_ns >= ? AND ts_ns < ? GROUP BY symbol "
                "HAVING avg_not >= ?",
                (cutoff_ns, oos_start_ns, min_daily_notional),
            ).fetchall()
    finally:
        con.close()
    passing = {r[0] for r in rows}
    # Always keep BTC (needed for G1 reference)
    passing.add("BTC")
    return [s for s in symbols if s in passing]


def calibrate_g2_funding(
    db_path: Path,
    symbols: list[str],
    is_start_ns: int,
    is_end_ns: int,
    pct: float = 0.99,
) -> dict[str, float]:
    """
    Compute per-symbol G2 threshold = pct-th percentile of IS-period funding rates.
    Returns {symbol: threshold_rate}.
    """
    con = sqlite3.connect(db_path)
    try:
        placeholders = ",".join("?" * len(symbols))
        rows = con.execute(
            f"SELECT symbol, rate FROM funding_rates "
            f"WHERE symbol IN ({placeholders}) AND ts_ns >= ? AND ts_ns <= ? "
            f"ORDER BY symbol, ts_ns",
            (*symbols, is_start_ns, is_end_ns),
        ).fetchall()
    finally:
        con.close()

    from collections import defaultdict
    rates_by_sym: dict[str, list[float]] = defaultdict(list)
    for sym, rate in rows:
        rates_by_sym[sym].append(float(rate))

    thresholds: dict[str, float] = {}
    for sym, rates in rates_by_sym.items():
        rates.sort()
        idx = min(int(len(rates) * pct), len(rates) - 1)
        thresholds[sym] = rates[idx]
    return thresholds


# ── Instrument/Bar-type helpers ───────────────────────────────────────────────

# Binance 1000-prefix mapping: SHIB → 1000SHIB on the exchange
_FUTURES_SYMBOL_MAP: dict[str, str] = {
    "SHIB": "1000SHIB",
    "PEPE": "1000PEPE",
    "FLOKI": "1000FLOKI",
    "LUNC": "1000LUNC",
    "XEC": "1000XEC",
    "BONK": "1000BONK",
    "RATS": "1000RATS",
    "SATS": "1000SATS",
    "TURBO": "1000TURBO",
    "CAT": "1000CAT",
    "NEIRO": "1000NEIRO",
}


def _db_sym_to_bar_type(db_sym: str, venue_suffix: str) -> str:
    """Map DB symbol name to NT bar-type string."""
    raw = _FUTURES_SYMBOL_MAP.get(db_sym, db_sym)
    return f"{raw}USDT-PERP.BINANCE{venue_suffix}"


def _count_decimals(value: float) -> int:
    text = f"{value:.10f}".rstrip("0")
    return len(text.split(".")[-1]) if "." in text else 0


def _infer_precision(series: pd.Series, quantile: float = 0.9, fallback: int = 1) -> int:
    sample = series.dropna().head(500)
    if sample.empty:
        return fallback
    precision = int(sample.apply(_count_decimals).quantile(quantile))
    return min(max(precision, fallback), 8)


# ── Catalog builder ───────────────────────────────────────────────────────────

def build_catalog_for_symbols(
    db_path: Path,
    catalog_path: Path,
    symbols: list[str],
    timeframe: str,
    venue_suffix: str,
) -> dict[str, Any]:
    """
    Build / update a ParquetDataCatalog for the given symbols + timeframe.
    Skips symbols already present in the catalog.
    Returns {"symbols": N, "bars": N, "skipped": N}.
    """
    from decimal import Decimal

    from nautilus_trader.model.currencies import Currency, USDT
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    from nautilus_trader.persistence.wranglers_v2 import BarDataWranglerV2

    catalog_path.mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(str(catalog_path))
    summary = {"symbols": 0, "bars": 0, "skipped": 0}

    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        for sym in symbols:
            bar_type = _db_sym_to_bar_type(sym, venue_suffix)
            bar_dir = catalog_path / "data" / "bar" / bar_type
            raw = _FUTURES_SYMBOL_MAP.get(sym, sym)
            inst_dir = catalog_path / "data" / "crypto_perpetual" / f"{raw}USDT-PERP.BINANCE"
            bars_exist = bar_dir.exists() and any(bar_dir.glob("*.parquet"))
            inst_exists = inst_dir.exists() and any(inst_dir.glob("*.parquet"))
            if bars_exist and inst_exists:
                summary["skipped"] += 1
                continue

            if has_venue:
                df = pd.read_sql(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe=? ORDER BY ts_ns",
                    con, params=[sym, timeframe],
                )
            else:
                df = pd.read_sql(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND timeframe=? ORDER BY ts_ns",
                    con, params=[sym, timeframe],
                )
            if df.empty:
                continue

            price_precision = _infer_precision(df["close"])
            size_precision = _infer_precision(df["volume"], quantile=0.5, fallback=0)

            # If instrument already exists (e.g. from a different timeframe in the same
            # catalog), use its precision to keep bars consistent with the instrument.
            if inst_exists:
                try:
                    existing = catalog.instruments(instrument_type=CryptoPerpetual)
                    target = f"{raw}USDT-PERP.BINANCE"
                    for ei in existing:
                        if str(ei.id) == target:
                            price_precision = ei.price_precision
                            size_precision  = ei.size_precision
                            break
                except Exception:
                    pass  # fall back to inferred precision

            # Cap size_precision so max_volume * 10^sp <= QUANTITY_RAW_MAX (3.4e29).
            import math
            _QMAX = 3.4e29
            max_vol = float(df["volume"].max())
            if max_vol > 0 and max_vol * (10 ** size_precision) > _QMAX:
                max_safe_sp = int(math.log10(_QMAX / max_vol))
                size_precision = max(max_safe_sp, 0)
                print(f"    [PRECISION CAP] {sym} {timeframe}: max_vol={max_vol:.2e}, sp capped to {size_precision}")

            try:
                base_currency = Currency.from_str(raw)
            except Exception:
                base_currency = Currency(
                    code=raw[:8], precision=8, iso4217=0,
                    name=raw, currency_type=2,
                )
            tick_size = 10 ** (-price_precision)
            lot_size = 10 ** (-size_precision)
            instrument = CryptoPerpetual(
                instrument_id=InstrumentId(Symbol(f"{raw}USDT-PERP"), Venue("BINANCE")),
                raw_symbol=Symbol(f"{raw}USDT-PERP"),
                base_currency=base_currency,
                quote_currency=USDT,
                settlement_currency=USDT,
                is_inverse=False,
                price_precision=price_precision,
                size_precision=size_precision,
                price_increment=Price(tick_size, price_precision),
                size_increment=Quantity(lot_size, size_precision),
                margin_init=Decimal("0.05"),
                margin_maint=Decimal("0.025"),
                maker_fee=Decimal("0.0002"),
                taker_fee=Decimal("0.0005"),
                ts_event=0,
                ts_init=0,
            )

            if not bars_exist:
                # Hard-clip volume to prevent QUANTITY_RAW_MAX overflow at any precision.
                # QUANTITY_RAW_MAX=3.4e29, max_precision=16 → safe cap = 3.4e29/1e16 = 3.4e13
                df["volume"] = df["volume"].clip(upper=3e13)

                wrangler = BarDataWranglerV2(
                    bar_type=bar_type,
                    price_precision=price_precision,
                    size_precision=size_precision,
                )
                bars = wrangler.from_pandas(
                    df.assign(
                        ts_event=pd.to_datetime(df["ts_ns"], unit="ns", utc=True)
                    )[["ts_event", "open", "high", "low", "close", "volume"]],
                )
                if not bars:
                    continue
                catalog.write_data(bars)
                summary["bars"] += len(bars)

            if not inst_exists:
                catalog.write_data([instrument])

            summary["symbols"] += 1
    finally:
        con.close()
    return summary


# ── BacktestEngine runner ─────────────────────────────────────────────────────

def run_backtest_engine(
    strategy_module_path: str,
    config_class_dotpath: str,
    strategy_config: dict[str, Any],
    bar_types: list[str],
    catalog_path: Path,
    start: str,
    end: str,
    initial_equity: float,
    max_leverage: float = 1.0,
    log_level: str = "ERROR",
    positions_out: list | None = None,
) -> Any:
    """
    Run one backtest window via BacktestEngine.
    NT ordering: add_venue → add_instrument (each) → add_data → add_strategy → run.
    """
    from decimal import Decimal

    from nautilus_trader.backtest.engine import BacktestEngine
    from nautilus_trader.backtest.models import FillModel, LatencyModel, MakerTakerFeeModel
    from nautilus_trader.config import BacktestEngineConfig, ImportableStrategyConfig, LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    from nautilus_trader.trading.config import StrategyFactory

    engine = BacktestEngine(config=BacktestEngineConfig(
        logging=LoggingConfig(log_level=log_level, bypass_logging=False),
    ))

    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(initial_equity, USDT)],
        default_leverage=Decimal(str(max_leverage)),
        fill_model=FillModel(
            prob_fill_on_limit=1.0, prob_slippage=0.0, random_seed=RANDOM_SEED,
        ),
        latency_model=LatencyModel(
            base_latency_nanos=0, insert_latency_nanos=0,
            update_latency_nanos=0, cancel_latency_nanos=0,
        ),
        fee_model=MakerTakerFeeModel(),
    )

    catalog = ParquetDataCatalog(str(catalog_path))
    for inst in catalog.instruments(instrument_type=CryptoPerpetual):
        engine.add_instrument(inst)

    bars = catalog.bars(bar_types=bar_types, start=start, end=end)
    if bars:
        engine.add_data(bars)

    importable_cfg = ImportableStrategyConfig(
        strategy_path=strategy_module_path,
        config_path=config_class_dotpath,
        config=strategy_config,
    )
    engine.add_strategy(StrategyFactory.create(importable_cfg))

    engine.run()

    if positions_out is not None:
        closed = engine.cache.positions_closed()
        total_c = engine.cache.positions_total_count()
        closed_c = engine.cache.positions_closed_count()
        open_c = engine.cache.positions_open_count()
        print(f"    Cache: total={total_c}  closed={closed_c}  open={open_c}  positions_closed()={len(closed)}", flush=True)
        if not closed:
            # Fallback: try all positions (open + closed)
            closed = engine.cache.positions()
            print(f"    Fallback positions()={len(closed)}", flush=True)
        for pos in closed:
            positions_out.append({
                "symbol":              pos.instrument_id.symbol.value,
                "ts_opened":           pd.Timestamp(pos.ts_opened, unit="ns", tz="UTC").isoformat(),
                "ts_closed":           pd.Timestamp(pos.ts_closed, unit="ns", tz="UTC").isoformat() if pos.ts_closed else None,
                "entry_price":         float(pos.avg_px_open),
                "exit_price":          float(pos.avg_px_close) if pos.avg_px_close else None,
                "realized_pnl":        float(pos.realized_pnl) if pos.realized_pnl is not None else None,
                "realized_return_pct": float(pos.realized_return) * 100.0 if pos.realized_return is not None else None,
                "duration_h":          pos.duration_ns / 1e9 / 3600.0 if pos.duration_ns else None,
            })

    result = engine.get_result()
    engine.dispose()
    return result


# ── Per-run result extraction ─────────────────────────────────────────────────

def _extract_stats(result: Any, positions_out: list | None = None) -> dict[str, Any]:
    """Pull Sharpe, MDD, CAGR from BacktestEngineResult. Computes from trades if NT stats are NaN."""
    import math
    stats_pnls = result.stats_pnls or {}
    stats_rets = result.stats_returns or {}
    usdt_pnls = stats_pnls.get("USDT", {})
    nan = float("nan")

    # Sharpe: try NT stats first
    sharpe = nan
    for key in ("Sharpe Ratio (252 days)", "Sharpe Ratio [1 Day]", "Sharpe Ratio"):
        if key in stats_rets:
            v = stats_rets[key]
            if v is not None and not (isinstance(v, float) and math.isnan(v)):
                sharpe = float(v)
                break

    # Total PnL
    total_pnl = nan
    for key in ("PnL (total)", "Total PnL"):
        if key in usdt_pnls:
            total_pnl = float(usdt_pnls[key])
            break

    # MDD: compute from trade-level equity curve if not in stats
    mdd = nan
    for key in ("Max Drawdown", "Max Drawdown %"):
        if key in usdt_pnls:
            v = usdt_pnls[key]
            if v is not None and not (isinstance(v, float) and math.isnan(v)):
                mdd = float(v)
                break

    # If NT didn't compute Sharpe/MDD, compute from positions
    if positions_out and (math.isnan(sharpe) or math.isnan(mdd)):
        returns = [p.get("realized_return_pct", 0) / 100.0 for p in positions_out
                   if p.get("realized_return_pct") is not None]
        if returns:
            import numpy as np
            arr = np.array(returns)
            mu = arr.mean()
            sigma = arr.std(ddof=1) if len(arr) > 1 else nan
            if math.isnan(sharpe) and sigma > 1e-10:
                # Annualize assuming ~252 trading days, avg ~N trades/day
                sharpe = (mu / sigma) * math.sqrt(len(arr))
            if math.isnan(mdd):
                cum = np.cumsum(arr)
                peak = np.maximum.accumulate(cum)
                dd = cum - peak
                mdd = float(dd.min()) if len(dd) > 0 else nan

    return {
        "sharpe":       sharpe,
        "mdd":          mdd,
        "cagr":         nan,
        "total_pnl":    total_pnl,
        "n_trades":     int(result.total_positions),
        "total_orders":  int(result.total_orders),
        "iterations":   int(result.iterations),
        "elapsed_s":    float(result.elapsed_time or 0),
    }


# ── Main backtest orchestration ───────────────────────────────────────────────

def run_strategy_window(
    strategy_id: str,
    config_id: str,
    window: tuple[str, str, str, str, str],
    db_path: Path = DB_PATH,
    log_level: str = "ERROR",
) -> dict[str, Any]:
    """
    Run one (strategy, config, window) triple.

    Returns result dict with stats, trade list, and gate params used.
    Saves per-trade CSV and summary JSON automatically.
    """
    label, is_start, is_end, oos_start, oos_end = window
    strategy_meta = STRATEGY_REGISTRY[strategy_id]
    gate_cfg = GATE_CONFIGS[config_id]

    print(f"  [{strategy_id}] {config_id} {label}: OOS {oos_start} → {oos_end}", flush=True)

    timeframe = strategy_meta["timeframe"]
    btc_sma_bars = strategy_meta["btc_sma_bars"]
    venue_suffix = strategy_meta["venue_suffix"]
    initial_equity = strategy_meta["initial_equity"]

    # ── Universe discovery ──
    oos_start_ns = int(pd.Timestamp(oos_start, tz="UTC").value)
    universe = discover_universe(db_path, timeframe, oos_start_ns)

    # ── G9 pre-filter: $1M daily notional (always applied to reduce universe) ──
    pre_count = len(universe)
    universe = prefilter_g9_notional(
        symbols=universe,
        db_path=db_path,
        timeframe=timeframe,
        oos_start_ns=oos_start_ns,
        min_daily_notional=1_000_000.0,
        lookback_days=90,
    )
    print(f"    G9 pre-filter: {pre_count} → {len(universe)} symbols", flush=True)

    # ── RC1: minimum history filter ──
    if gate_cfg["rc1"]:
        universe = filter_symbols_by_history(
            symbols=universe,
            db_path=db_path,
            timeframe=timeframe,
            reference_ts_ns=oos_start_ns,
            min_history_months=12,
        )

    if not universe:
        raise ValueError(f"{strategy_id}/{config_id}/{label}: universe empty after filters")

    # ── G2 IS calibration ──
    g2_thresholds: dict[str, float] = {}
    if gate_cfg["g2"]:
        is_start_ns = int(pd.Timestamp(is_start, tz="UTC").value)
        is_end_ns = int(pd.Timestamp(is_end, tz="UTC").value)
        g2_thresholds = calibrate_g2_funding(
            db_path=db_path,
            symbols=universe,
            is_start_ns=is_start_ns,
            is_end_ns=is_end_ns,
            pct=0.99,
        )

    # ── Catalog ──
    catalog_path = CATALOG_BASE / strategy_id / timeframe
    bar_types = [_db_sym_to_bar_type(s, venue_suffix) for s in universe]

    # Build catalog (incremental — skips existing)
    build_catalog_for_symbols(
        db_path=db_path,
        catalog_path=catalog_path,
        symbols=universe,
        timeframe=timeframe,
        venue_suffix=venue_suffix,
    )

    # ── Dual-TF catalog: build informative_tf bars into same catalog ──
    informative_tf = strategy_meta.get("informative_tf")
    if informative_tf:
        _INF_VENUE_MAP = {"1h": "-1-HOUR-LAST-EXTERNAL"}
        inf_venue_suffix = _INF_VENUE_MAP.get(informative_tf)
        if inf_venue_suffix:
            build_catalog_for_symbols(
                db_path=db_path,
                catalog_path=catalog_path,
                symbols=universe,
                timeframe=informative_tf,
                venue_suffix=inf_venue_suffix,
            )
            inf_bar_types = [_db_sym_to_bar_type(s, inf_venue_suffix) for s in universe]
            bar_types.extend(inf_bar_types)

    # Filter to only symbols that actually made it into the catalog
    bar_dir = catalog_path / "data" / "bar"
    if bar_dir.exists():
        available = {e.name for e in bar_dir.iterdir() if e.is_dir()}
        bar_types = [bt for bt in bar_types if bt in available]
        universe = [
            s for s in universe
            if _db_sym_to_bar_type(s, venue_suffix) in set(bar_types)
        ]

    if not bar_types:
        raise ValueError(f"{strategy_id}/{config_id}/{label}: no bar types in catalog")

    # ── Strategy config ──
    # NOTE: do NOT pass strategy_id/config_id here — strategy_id collides with
    # StrategyConfig.strategy_id (StrategyId | None) and causes TypeError.
    strategy_config: dict[str, Any] = {
        "dry_run":           False,
        "universe":          universe,
        "db_path":           str(db_path),
        "btc_sma_bars":      btc_sma_bars,
        "initial_equity":    initial_equity,
        "max_open_trades":   strategy_meta["max_open_trades"],
        "preload_end_ts_ns": oos_start_ns,
        # Gate enables — G9 always ON (constant pre-filter + per-bar)
        "g1_enabled":        gate_cfg["g1"],
        "g2_enabled":        gate_cfg["g2"],
        "g9_enabled":        True,
        "g9_liq_enabled":    gate_cfg["g9_liq"],
        "rc1_enabled":       gate_cfg["rc1"],
        "reg_v11_enabled":   gate_cfg["reg_v11"],
        "g2_ho_enabled":     gate_cfg["g2_ho"],
        "s13_enabled":       gate_cfg["s13"],
        "s14_enabled":       gate_cfg["s14"],
        "vscore_enabled":    gate_cfg["vscore"],
        "gamma_enabled":     gate_cfg["gamma"],
        # IS-calibrated G2 thresholds
        "g2_thresholds":     g2_thresholds,
        # NUI (disabled for backtest)
        "nui_db_path": "",
        "nui_strategy_id": f"{strategy_id.lower()}_bt",
        "nui_mode": "backtest",
    }

    # ── Run backtest ──
    positions_out: list[dict] = []
    t0 = time.time()
    result = run_backtest_engine(
        strategy_module_path=strategy_meta["strategy_class"],
        config_class_dotpath=strategy_meta["config_class"],
        strategy_config=strategy_config,
        bar_types=bar_types,
        catalog_path=catalog_path,
        start=oos_start,
        end=oos_end,
        initial_equity=initial_equity,
        log_level=log_level,
        positions_out=positions_out,
    )
    elapsed = time.time() - t0

    stats = _extract_stats(result, positions_out)
    stats["elapsed_s"] = elapsed

    # ── Export results ──
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_dir = RESULTS_DIR / strategy_id / config_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Per-trade CSV
    if positions_out:
        trades_df = pd.DataFrame(positions_out)
        csv_path = out_dir / f"trades_{label}_{ts}.csv"
        trades_df.to_csv(csv_path, index=False)

    # Summary JSON
    gates_active = [k.upper() for k, v in gate_cfg.items() if v]
    summary = {
        "strategy":      strategy_id,
        "strategy_name": strategy_meta["name"],
        "config":        config_id,
        "gates_active":  gates_active,
        "wf_window":     label,
        "is_start":      is_start,
        "is_end":        is_end,
        "oos_start":     oos_start,
        "oos_end":       oos_end,
        "timeframe":     timeframe,
        "universe_size": len(universe),
        "g2_symbols_calibrated": len(g2_thresholds),
        **stats,
        "timestamp":     datetime.now(timezone.utc).isoformat(),
    }
    json_path = out_dir / f"summary_{label}_{ts}.json"
    json_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    # Persist to results DB
    write_run_to_db(summary, positions_out)

    print(
        f"    → Sharpe={stats['sharpe']:.3f}  MDD={stats['mdd']:.3f}  "
        f"trades={stats['n_trades']}  ({elapsed:.1f}s)",
        flush=True,
    )
    return summary


def run_wf_windows(
    strategy_id: str,
    config_id: str,
    window_labels: list[str] | None = None,
    include_holdout: bool = False,
    include_full: bool = False,
    db_path: Path = DB_PATH,
    log_level: str = "ERROR",
) -> list[dict[str, Any]]:
    """Run one (strategy, config) pair across all requested WF windows."""
    windows = list(WF_WINDOWS)
    if include_holdout:
        windows.append(HOLDOUT)
    if include_full:
        windows.append(FULL_PERIOD)
    if window_labels:
        labels = set(window_labels)
        windows = [w for w in windows if w[0] in labels]
    results = []
    for window in windows:
        result = run_strategy_window(
            strategy_id=strategy_id,
            config_id=config_id,
            window=window,
            db_path=db_path,
            log_level=log_level,
        )
        results.append(result)
    return results


def run_strategy_all_configs(
    strategy_id: str,
    config_ids: list[str],
    window_labels: list[str],
    db_path: Path = DB_PATH,
    log_level: str = "ERROR",
    skip_existing: bool = True,
) -> list[dict[str, Any]]:
    """
    Optimised multi-config runner: iterates WINDOW-first so that the catalog
    is built once per (strategy, window) and reused across all configs.

    Order: for each window → for each config → run.
    This avoids rebuilding/re-reading the catalog 22× per window.
    """
    strategy_meta = STRATEGY_REGISTRY[strategy_id]

    # Resolve windows
    all_windows = list(WF_WINDOWS) + [FULL_PERIOD]
    windows = [w for w in all_windows if w[0] in set(window_labels)]

    # Check existing results to skip
    existing: set[tuple[str, str]] = set()
    if skip_existing and RESULTS_DB.exists():
        con = sqlite3.connect(RESULTS_DB)
        try:
            _ensure_results_schema(con)
            rows = con.execute(
                "SELECT config, wf_window FROM runs WHERE strategy=?",
                (strategy_id,),
            ).fetchall()
            existing = {(r[0], r[1]) for r in rows}
        finally:
            con.close()

    results = []
    for window in windows:
        label = window[0]

        # Check how many configs need this window
        configs_to_run = [
            cfg for cfg in config_ids
            if (cfg, label) not in existing
        ]
        if not configs_to_run:
            continue

        print(f"\n  ┌─ {strategy_id} {label}: {len(configs_to_run)} configs pending", flush=True)

        for cfg_id in configs_to_run:
            try:
                result = run_strategy_window(
                    strategy_id=strategy_id,
                    config_id=cfg_id,
                    window=window,
                    db_path=db_path,
                    log_level=log_level,
                )
                results.append(result)
            except Exception as e:
                print(f"    ⚠ {strategy_id}/{cfg_id}/{label}: {e}", flush=True)

        print(f"  └─ {strategy_id} {label}: done ({len(configs_to_run)} configs)", flush=True)

    return results


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Strategy League NT BacktestEngine runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--strategy",
        choices=sorted(STRATEGY_REGISTRY.keys()),
        help="Strategy ID (SL-01 through SL-11)",
    )
    parser.add_argument(
        "--config",
        choices=sorted(GATE_CONFIGS.keys()),
        help="Gate configuration ID",
    )
    parser.add_argument(
        "--window", default=["all"],
        help="Walk-forward window(s): W1..W9, 'all', or 'holdout'. "
             "Multiple: --window W4 W5",
        nargs="+", dest="windows",
    )
    parser.add_argument(
        "--include-holdout", action="store_true",
        help="Include Stage 4 sealed holdout (USE WITH CARE — one-shot inspection only)",
    )
    parser.add_argument(
        "--sweep", action="store_true",
        help="Run ALL configs for the given strategy (window-first ordering for catalog reuse). "
             "Skips (config, window) pairs already in sl_results.db.",
    )
    parser.add_argument(
        "--db", default=str(DB_PATH), help="Override SQLite DB path",
    )
    parser.add_argument(
        "--build-catalog", action="store_true",
        help="Build catalog only (no backtest)",
    )
    parser.add_argument(
        "--list-configs", action="store_true",
        help="Print gate configurations table and exit",
    )
    parser.add_argument(
        "--report", action="store_true",
        help="Print analysis from sl_results.db and exit",
    )
    parser.add_argument(
        "--sort-by", default="mean_sharpe",
        choices=["mean_sharpe", "pass_rate", "mean_mdd"],
        help="Sort column for --report (default: mean_sharpe)",
    )
    parser.add_argument(
        "--log-level", default="ERROR",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args()

    if args.list_configs:
        def _yn(flags: dict, k: str) -> str:
            return "✓" if flags[k] else "—"

        print("\n── Isolation configs (one gate, pure attribution) ───────────────")
        header = f"{'CFG':<10} {'G1':<4} {'G2':<4} {'G9':<4} {'LIQ':<5} {'RC1':<5} {'REG':<5} {'HO':<5} {'S13':<5} {'S14':<5} {'VS':<5} {'GA':<5}"
        print(header)
        print("-" * len(header))
        for cfg_id, flags in GATE_CONFIGS.items():
            if cfg_id.startswith("ISO-") or cfg_id == "CFG-0":
                print(
                    f"{cfg_id:<10} {_yn(flags,'g1'):<4} {_yn(flags,'g2'):<4} {_yn(flags,'g9'):<4} "
                    f"{_yn(flags,'g9_liq'):<5} {_yn(flags,'rc1'):<5} {_yn(flags,'reg_v11'):<5} "
                    f"{_yn(flags,'g2_ho'):<5} {_yn(flags,'s13'):<5} {_yn(flags,'s14'):<5} "
                    f"{_yn(flags,'vscore'):<5} {_yn(flags,'gamma'):<5}"
                )
        print("\n── Cumulative stack configs ─────────────────────────────────────")
        print(header)
        print("-" * len(header))
        for cfg_id, flags in GATE_CONFIGS.items():
            if cfg_id.startswith("CFG-") and cfg_id != "CFG-0":
                print(
                    f"{cfg_id:<10} {_yn(flags,'g1'):<4} {_yn(flags,'g2'):<4} {_yn(flags,'g9'):<4} "
                    f"{_yn(flags,'g9_liq'):<5} {_yn(flags,'rc1'):<5} {_yn(flags,'reg_v11'):<5} "
                    f"{_yn(flags,'g2_ho'):<5} {_yn(flags,'s13'):<5} {_yn(flags,'s14'):<5} "
                    f"{_yn(flags,'vscore'):<5} {_yn(flags,'gamma'):<5}"
                )
        return

    if args.report:
        report_results(
            strategy=args.strategy,
            config=args.config,
            sort_by=args.sort_by,
        )
        return

    if not args.strategy:
        if not args.sweep:
            parser.error("--strategy is required for backtest/catalog/sweep runs")
    if not args.config and not args.sweep:
        parser.error("--strategy and --config are required for backtest/catalog runs")

    db_path = Path(args.db)
    strategy_id = args.strategy
    config_id = args.config

    # Resolve window list
    requested = args.windows or ["all"]
    # Flatten in case user passed multiple --window flags
    if len(requested) == 1 and requested[0] == "all":
        window_labels = [w[0] for w in WF_WINDOWS]
    elif len(requested) == 1 and requested[0] == "all+full":
        window_labels = [w[0] for w in WF_WINDOWS] + ["FULL"]
    elif len(requested) == 1 and requested[0] == "holdout":
        window_labels = ["HOLDOUT"]
        args.include_holdout = True
    elif len(requested) == 1 and requested[0] == "full":
        window_labels = ["FULL"]
    else:
        window_labels = requested

    # ── Sweep mode: run all configs for this strategy, window-first ──
    if args.sweep:
        all_cfg_ids = sorted(GATE_CONFIGS.keys())
        print(f"\nStrategy League — SWEEP MODE")
        print(f"  Strategy : {strategy_id} ({STRATEGY_REGISTRY[strategy_id]['name']})")
        print(f"  Configs  : {len(all_cfg_ids)} ({all_cfg_ids[0]}..{all_cfg_ids[-1]})")
        print(f"  Windows  : {', '.join(window_labels)}")
        print(f"  DB       : {db_path}")
        print()

        results = run_strategy_all_configs(
            strategy_id=strategy_id,
            config_ids=all_cfg_ids,
            window_labels=window_labels,
            db_path=db_path,
            log_level=args.log_level,
            skip_existing=True,
        )

        # Print summary
        if results:
            print(f"\n── Sweep Summary for {strategy_id} ──")
            print(f"  Runs completed: {len(results)}")
            sharpes = [r["sharpe"] for r in results if r.get("sharpe") == r.get("sharpe")]
            if sharpes:
                print(f"  Mean Sharpe: {sum(sharpes)/len(sharpes):.3f}")
        return

    if args.build_catalog:
        meta = STRATEGY_REGISTRY[strategy_id]
        oos_start_ns = int(pd.Timestamp("2020-01-01", tz="UTC").value)
        universe = discover_universe(db_path, meta["timeframe"], oos_start_ns)
        catalog_path = CATALOG_BASE / strategy_id / meta["timeframe"]
        print(f"Building catalog for {strategy_id} ({meta['timeframe']}) — {len(universe)} symbols …")
        summary = build_catalog_for_symbols(
            db_path=db_path,
            catalog_path=catalog_path,
            symbols=universe,
            timeframe=meta["timeframe"],
            venue_suffix=meta["venue_suffix"],
        )
        print(json.dumps(summary, indent=2))
        return

    print(f"\nStrategy League Backtest")
    print(f"  Strategy : {strategy_id} ({STRATEGY_REGISTRY[strategy_id]['name']})")
    print(f"  Config   : {config_id}")
    gates_active = [k.upper() for k, v in GATE_CONFIGS[config_id].items() if v]
    print(f"  Gates    : {', '.join(gates_active) if gates_active else 'none (baseline)'}")
    print(f"  Windows  : {', '.join(window_labels)}")
    print(f"  DB       : {db_path}")
    print()

    include_full = "FULL" in window_labels
    results = run_wf_windows(
        strategy_id=strategy_id,
        config_id=config_id,
        window_labels=window_labels,
        include_holdout=args.include_holdout,
        include_full=include_full,
        db_path=db_path,
        log_level=args.log_level,
    )

    # Print WF summary table
    print("\n── Walk-Forward Summary ──────────────────────────────────────────")
    print(f"{'Window':<10} {'OOS Start':<12} {'OOS End':<12} {'Sharpe':>8} {'MDD':>8} {'Trades':>8}")
    print("-" * 62)
    for r in results:
        print(
            f"{r['wf_window']:<10} {r['oos_start']:<12} {r['oos_end']:<12} "
            f"{r['sharpe']:>8.3f} {r['mdd']:>8.3f} {r['n_trades']:>8}"
        )

    sharpes = [r["sharpe"] for r in results if not (r["sharpe"] != r["sharpe"])]  # drop NaN
    if sharpes:
        print(f"\nMean OOS Sharpe : {sum(sharpes)/len(sharpes):.3f}")
        pass_count = sum(1 for s in sharpes if s >= 0.7)
        print(f"Pass rate (≥0.7): {pass_count}/{len(sharpes)}")

    # Write aggregate JSON
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    agg_path = RESULTS_DIR / strategy_id / config_id / f"wf_summary_{ts}.json"
    agg_path.parent.mkdir(parents=True, exist_ok=True)
    agg_path.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"\nResults saved → {agg_path}")


if __name__ == "__main__":
    main()
