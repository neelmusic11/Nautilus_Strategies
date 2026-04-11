#!/usr/bin/env python3
"""
s1_v12_short_filter_sweep.py — Sequential filter sweep for V1.2 short leg.

Runs each filter step from V12_SHORT_LEG_DEVELOPMENT_PLAN.md:
  S0: Baseline (current V1.2, 5d persist, C=1.5x, D=1.0x)
  S1: F1_PAIR_SMA — per-pair SMA-200d gate
  S2: F2_BTC_MOMENTUM — BTC 7-day momentum direction
  S3: F3_FUNDING_CONFIRM — funding rate confirmation
  S4: F4_G7_INVERT — G7 volume sort inverted for shorts
  S5: F5_MAX_HOLD — max 7-day hold for shorts
  S6a/b/c: F6_PERSIST — bear persistence sweep (7/10/14 days)
  S7: F7_C_ONLY — shorts restricted to Regime C only (D leverage=0)

Each step:
  1. Runs WF W1-W6 (OOS only) + full-period 2021-2026
  2. Computes Sharpe, MDD, long/short PnL breakdown
  3. Saves all results to SQLite (v12_filter_sweep.sqlite)
  4. Exports per-trade CSV per step
  5. Compares vs prior step → KEEP/REJECT decision

Usage:
  cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration
  python3 Development/research/s1/s1_v12_short_filter_sweep.py --step S0
  python3 Development/research/s1/s1_v12_short_filter_sweep.py --step S1
  python3 Development/research/s1/s1_v12_short_filter_sweep.py --step all
  python3 Development/research/s1/s1_v12_short_filter_sweep.py --report
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

# ── Paths ────────────────────────────────────────────────────────────────
THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parents[2]
STRATEGY_DIR = REPO_ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance"
CATALOG_PATH = STRATEGY_DIR / "catalog"
DB_PATH = REPO_ROOT / "user_data" / "db" / "binance_master_data.sqlite"
RESULTS_DIR = THIS_DIR / "v12_filter_sweep_results"
RESULTS_DB = RESULTS_DIR / "v12_filter_sweep.sqlite"
CONFIG_PATH = STRATEGY_DIR / "s1_vd_v12_config.yaml"

# ── Module shim (same as s1_v12_bear_backtest.py) ────────────────────────
sys.path.insert(0, str(STRATEGY_DIR))
sys.path.insert(0, str(THIS_DIR))

import types as _types
if "VisionDonchianV1_NT" not in sys.modules:
    _shim = _types.ModuleType("VisionDonchianV1_NT")
    _shim.__dict__["__name__"] = "VisionDonchianV1_NT"
    _shim.BLACKLIST = frozenset(["LUNA", "LUNC", "USTC", "BNB"])
    _shim._FUTURES_SYMBOL_MAP = {
        "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
        "FLOKI": "1000FLOKI", "SATS": "1000SATS", "LUNC": "1000LUNC",
        "XEC": "1000XEC", "RATS": "1000RATS", "CAT": "1000CAT",
        "CHEEMS": "1000CHEEMS", "WHY": "1000WHY", "X": "1000X",
    }
    sys.modules["VisionDonchianV1_NT"] = _shim

from s1_backtest_run import (
    load_strategy_yaml,
    discover_all_db_symbols,
    build_requested_bar_types,
    filter_symbols_by_catalog,
    filter_symbols_by_history,
    build_backtest_strategy_config,
    run_backtest_engine,
    _to_utc_ns,
)

# ── WF Windows (from wf_backtest.py:92-99) ──────────────────────────────
# (label, is_start, is_end, oos_start, oos_end)
WF_WINDOWS = [
    ("W1", "2020-06-01", "2021-11-30", "2021-12-01", "2022-05-31"),
    ("W2", "2020-12-01", "2022-05-31", "2022-06-01", "2022-11-30"),
    ("W3", "2021-06-01", "2022-11-30", "2022-12-01", "2023-05-31"),
    ("W4", "2021-12-01", "2023-05-31", "2023-06-01", "2023-11-30"),
    ("W5", "2022-06-01", "2023-11-30", "2023-12-01", "2024-05-31"),
    ("W6", "2022-12-01", "2024-05-31", "2024-06-01", "2024-11-30"),
]

FULL_PERIOD = ("FULL", "2021-01-01", "2026-03-31")
HOLDOUT = ("HOLDOUT", "2024-12-01", "2026-03-24")


# ═══════════════════════════════════════════════════════════════════════════
# DB Schema
# ═══════════════════════════════════════════════════════════════════════════

SCHEMA = """
CREATE TABLE IF NOT EXISTS sweep_runs (
    step_id               TEXT PRIMARY KEY,
    filter_id             TEXT NOT NULL,
    description           TEXT NOT NULL,
    filters_active        TEXT NOT NULL,
    wf_n_windows          INTEGER,
    wf_n_tradeable        INTEGER,
    wf_mean_oos_sharpe    REAL,
    wf_sharpe_std         REAL,
    wf_win_rate           REAL,
    wf_worst_sharpe       REAL,
    wf_best_sharpe        REAL,
    wf_mean_oos_mdd       REAL,
    wf_sum_oos_return     REAL,
    wf_total_trades       INTEGER,
    full_total_pnl        REAL,
    full_long_pnl         REAL,
    full_short_pnl        REAL,
    full_long_trades      INTEGER,
    full_short_trades     INTEGER,
    full_long_win_rate    REAL,
    full_short_win_rate   REAL,
    decision              TEXT,
    delta_short_pnl       REAL,
    delta_sharpe          REAL,
    run_timestamp         TEXT,
    run_duration_s        REAL,
    config_snapshot       TEXT
);

CREATE TABLE IF NOT EXISTS sweep_window_results (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id               TEXT NOT NULL,
    window_label          TEXT NOT NULL,
    oos_start             TEXT,
    oos_end               TEXT,
    oos_sharpe            REAL,
    oos_mdd               REAL,
    oos_return_pct        REAL,
    oos_trades            INTEGER,
    long_trades           INTEGER,
    long_pnl              REAL,
    long_win_rate         REAL,
    short_trades          INTEGER,
    short_pnl             REAL,
    short_win_rate        REAL,
    FOREIGN KEY (step_id) REFERENCES sweep_runs(step_id)
);

CREATE TABLE IF NOT EXISTS sweep_trades (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id               TEXT NOT NULL,
    window_label          TEXT NOT NULL,
    symbol                TEXT NOT NULL,
    direction             TEXT NOT NULL,
    ts_opened             TEXT NOT NULL,
    ts_closed             TEXT NOT NULL,
    entry_price           REAL NOT NULL,
    exit_price            REAL NOT NULL,
    realized_pnl          REAL NOT NULL,
    realized_return_pct   REAL NOT NULL,
    duration_h            REAL NOT NULL,
    FOREIGN KEY (step_id) REFERENCES sweep_runs(step_id)
);

CREATE INDEX IF NOT EXISTS idx_sweep_trades_step ON sweep_trades(step_id);
CREATE INDEX IF NOT EXISTS idx_sweep_trades_dir ON sweep_trades(direction);
CREATE INDEX IF NOT EXISTS idx_sweep_trades_sym ON sweep_trades(symbol);
CREATE INDEX IF NOT EXISTS idx_sweep_window_step ON sweep_window_results(step_id);
"""


def init_db() -> sqlite3.Connection:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(RESULTS_DB))
    con.executescript(SCHEMA)
    con.commit()
    return con


def step_already_done(con: sqlite3.Connection, step_id: str) -> bool:
    row = con.execute("SELECT 1 FROM sweep_runs WHERE step_id = ?", (step_id,)).fetchone()
    return row is not None


# ═══════════════════════════════════════════════════════════════════════════
# Trade Analysis
# ═══════════════════════════════════════════════════════════════════════════

def detect_direction(row: dict) -> str:
    """Infer trade direction from price movement and PnL sign."""
    ep, xp, pnl = row["entry_price"], row["exit_price"], row["realized_pnl"]
    if ep is None or xp is None or pnl is None:
        return "unknown"
    if (ep > xp and pnl > 0) or (ep < xp and pnl < 0):
        return "short"
    return "long"


def compute_equity_metrics(positions: list[dict], initial_equity: float = 4000.0) -> dict:
    """Compute Sharpe and MDD from trade sequence."""
    if not positions:
        return {"sharpe": 0.0, "mdd": 0.0, "return_pct": 0.0}

    df = pd.DataFrame(positions)
    df["ts_closed"] = pd.to_datetime(df["ts_closed"], utc=True)
    df = df.sort_values("ts_closed")

    # Build equity curve from sequential PnL
    equity = initial_equity
    peak = initial_equity
    max_dd = 0.0
    equities = [initial_equity]

    for pnl in df["realized_pnl"]:
        if pnl is None:
            continue
        equity += pnl
        equities.append(equity)
        if equity > peak:
            peak = equity
        dd = (equity - peak) / peak if peak > 0 else 0
        if dd < max_dd:
            max_dd = dd

    final_equity = equities[-1]
    total_return_pct = (final_equity / initial_equity - 1.0) * 100.0

    # Sharpe: annualized from per-trade returns
    returns = df["realized_return_pct"].dropna() / 100.0
    if len(returns) > 1 and returns.std() > 0:
        # Approximate annualization: assume avg trade duration
        avg_dur_h = df["duration_h"].mean()
        trades_per_year = 8760.0 / max(avg_dur_h, 1.0)
        sharpe = (returns.mean() / returns.std()) * np.sqrt(trades_per_year)
    else:
        sharpe = 0.0

    return {
        "sharpe": round(float(sharpe), 4),
        "mdd": round(float(max_dd) * 100.0, 2),  # as negative percent
        "return_pct": round(total_return_pct, 2),
    }


def analyze_long_short(positions: list[dict]) -> dict:
    """Split trades into long/short and compute per-direction metrics."""
    if not positions:
        return {
            "total_trades": 0, "total_pnl": 0,
            "long_trades": 0, "long_pnl": 0, "long_win_rate": 0,
            "short_trades": 0, "short_pnl": 0, "short_win_rate": 0,
        }

    df = pd.DataFrame(positions)
    df["direction"] = df.apply(detect_direction, axis=1)

    longs = df[df["direction"] == "long"]
    shorts = df[df["direction"] == "short"]

    return {
        "total_trades": len(df),
        "total_pnl": round(df["realized_pnl"].sum(), 2),
        "long_trades": len(longs),
        "long_pnl": round(longs["realized_pnl"].sum(), 2) if len(longs) else 0.0,
        "long_win_rate": round((longs["realized_pnl"] > 0).mean() * 100, 1) if len(longs) else 0.0,
        "short_trades": len(shorts),
        "short_pnl": round(shorts["realized_pnl"].sum(), 2) if len(shorts) else 0.0,
        "short_win_rate": round((shorts["realized_pnl"] > 0).mean() * 100, 1) if len(shorts) else 0.0,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Backtest Runner
# ═══════════════════════════════════════════════════════════════════════════

def run_window(
    config_path: Path,
    label: str,
    start: str,
    end: str,
    universe: list[str],
    config_overrides: dict[str, Any] | None = None,
) -> dict:
    """Run a single backtest window. Returns {label, positions, elapsed, ...}."""
    raw_cfg = load_strategy_yaml(config_path)
    preload_end_ts_ns = _to_utc_ns(start)

    bar_types = build_requested_bar_types(universe)
    bar_dir = CATALOG_PATH / "data" / "bar"
    available_dirs = {e.name for e in bar_dir.iterdir() if e.is_dir()} if bar_dir.exists() else set()
    available_bar_types = [bt for bt in bar_types if bt in available_dirs]

    strategy_config = build_backtest_strategy_config(
        raw_cfg=raw_cfg,
        universe=universe,
        preload_end_ts_ns=preload_end_ts_ns,
        db_path_override=DB_PATH,
        funding_db_path_override=DB_PATH,
        g9_mode="rolling",
    )

    # Apply per-step config overrides (filter toggles, leverage, etc.)
    if config_overrides:
        strategy_config.update(config_overrides)

    positions_out: list[dict] = []
    t0 = time.time()
    print(f"  [{label}] {start} → {end} | {len(universe)} syms ...", end="", flush=True)

    run_backtest_engine(
        strategy_path=raw_cfg["strategy_path"],
        config_class_path=raw_cfg["config_path"],
        strategy_config=strategy_config,
        bar_types=available_bar_types,
        catalog_path=CATALOG_PATH,
        start=start,
        end=end,
        log_level="WARNING",
        positions_out=positions_out,
    )

    elapsed = time.time() - t0
    print(f" {len(positions_out)} trades ({elapsed:.0f}s)")

    return {
        "label": label,
        "start": start,
        "end": end,
        "positions": positions_out,
        "elapsed": elapsed,
    }


def build_universe(reference_date: str) -> list[str]:
    """Discover universe filtered by catalog availability and RC1 history."""
    all_symbols = discover_all_db_symbols(DB_PATH)
    catalog_symbols = filter_symbols_by_catalog(CATALOG_PATH, all_symbols)
    universe = filter_symbols_by_history(
        symbols=catalog_symbols,
        db_path=DB_PATH,
        reference_date=reference_date,
        min_history_months=12,
    )
    return universe


# ═══════════════════════════════════════════════════════════════════════════
# Step Executor
# ═══════════════════════════════════════════════════════════════════════════

def run_step(
    step_id: str,
    filter_id: str,
    description: str,
    filters_active: str,
    con: sqlite3.Connection,
    config_overrides: dict[str, Any] | None = None,
) -> dict:
    """Execute a full sweep step: WF W1-W6 OOS + full period."""
    t0_total = time.time()
    print(f"\n{'═'*70}")
    print(f"  STEP {step_id}: {filter_id} — {description}")
    print(f"  Active filters: {filters_active}")
    if config_overrides:
        print(f"  Config overrides: {config_overrides}")
    print(f"{'═'*70}")

    # ── WF Windows (OOS only) ────────────────────────────────────────
    wf_results = []
    for label, is_start, is_end, oos_start, oos_end in WF_WINDOWS:
        universe = build_universe(reference_date=oos_start)
        result = run_window(CONFIG_PATH, label, oos_start, oos_end, universe, config_overrides)
        metrics = compute_equity_metrics(result["positions"])
        ls = analyze_long_short(result["positions"])
        wf_results.append({
            "label": label,
            "oos_start": oos_start,
            "oos_end": oos_end,
            **metrics,
            **ls,
            "positions": result["positions"],
            "elapsed": result["elapsed"],
        })

    # ── Full period ──────────────────────────────────────────────────
    full_universe = build_universe(reference_date="2021-01-01")
    full_result = run_window(CONFIG_PATH, "FULL", FULL_PERIOD[1], FULL_PERIOD[2], full_universe, config_overrides)
    full_metrics = compute_equity_metrics(full_result["positions"])
    full_ls = analyze_long_short(full_result["positions"])

    # ── Compute WF aggregates ────────────────────────────────────────
    tradeable = [w for w in wf_results if w["total_trades"] > 0]
    sharpes = [w["sharpe"] for w in tradeable]

    wf_agg = {
        "wf_n_windows": len(wf_results),
        "wf_n_tradeable": len(tradeable),
        "wf_mean_oos_sharpe": round(np.mean(sharpes), 4) if sharpes else 0.0,
        "wf_sharpe_std": round(np.std(sharpes), 4) if sharpes else 0.0,
        "wf_win_rate": round(sum(1 for s in sharpes if s > 0) / max(len(sharpes), 1), 3),
        "wf_worst_sharpe": round(min(sharpes), 4) if sharpes else 0.0,
        "wf_best_sharpe": round(max(sharpes), 4) if sharpes else 0.0,
        "wf_mean_oos_mdd": round(np.mean([w["mdd"] for w in tradeable]), 2) if tradeable else 0.0,
        "wf_sum_oos_return": round(sum(w["return_pct"] for w in tradeable), 2),
        "wf_total_trades": sum(w["total_trades"] for w in wf_results),
    }

    # ── Compare vs prior step ────────────────────────────────────────
    prior = con.execute(
        "SELECT full_short_pnl, wf_mean_oos_sharpe FROM sweep_runs "
        "ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    delta_short = (full_ls["short_pnl"] - prior[0]) if prior else 0.0
    delta_sharpe = (wf_agg["wf_mean_oos_sharpe"] - prior[1]) if prior else 0.0

    total_elapsed = time.time() - t0_total

    # ── Read current config for snapshot ─────────────────────────────
    raw_cfg = load_strategy_yaml(CONFIG_PATH)
    config_snapshot = json.dumps(raw_cfg.get("strategy", {}), indent=2, default=str)

    # ── Save to DB ───────────────────────────────────────────────────
    con.execute(
        "INSERT OR REPLACE INTO sweep_runs VALUES ("
        "?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            step_id, filter_id, description, filters_active,
            wf_agg["wf_n_windows"], wf_agg["wf_n_tradeable"],
            wf_agg["wf_mean_oos_sharpe"], wf_agg["wf_sharpe_std"],
            wf_agg["wf_win_rate"], wf_agg["wf_worst_sharpe"],
            wf_agg["wf_best_sharpe"], wf_agg["wf_mean_oos_mdd"],
            wf_agg["wf_sum_oos_return"], wf_agg["wf_total_trades"],
            full_ls["total_pnl"], full_ls["long_pnl"], full_ls["short_pnl"],
            full_ls["long_trades"], full_ls["short_trades"],
            full_ls["long_win_rate"], full_ls["short_win_rate"],
            "",  # decision — filled later
            round(delta_short, 2), round(delta_sharpe, 4),
            datetime.now(timezone.utc).isoformat(),
            round(total_elapsed, 1),
            config_snapshot,
        ),
    )

    # Save per-window results
    for w in wf_results:
        con.execute(
            "INSERT INTO sweep_window_results "
            "(step_id, window_label, oos_start, oos_end, oos_sharpe, oos_mdd, "
            " oos_return_pct, oos_trades, long_trades, long_pnl, long_win_rate, "
            " short_trades, short_pnl, short_win_rate) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                step_id, w["label"], w["oos_start"], w["oos_end"],
                w["sharpe"], w["mdd"], w["return_pct"], w["total_trades"],
                w["long_trades"], w["long_pnl"], w["long_win_rate"],
                w["short_trades"], w["short_pnl"], w["short_win_rate"],
            ),
        )

    # Save full-period window result too
    con.execute(
        "INSERT INTO sweep_window_results "
        "(step_id, window_label, oos_start, oos_end, oos_sharpe, oos_mdd, "
        " oos_return_pct, oos_trades, long_trades, long_pnl, long_win_rate, "
        " short_trades, short_pnl, short_win_rate) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            step_id, "FULL", FULL_PERIOD[1], FULL_PERIOD[2],
            full_metrics["sharpe"], full_metrics["mdd"], full_metrics["return_pct"],
            full_ls["total_trades"],
            full_ls["long_trades"], full_ls["long_pnl"], full_ls["long_win_rate"],
            full_ls["short_trades"], full_ls["short_pnl"], full_ls["short_win_rate"],
        ),
    )

    # Save all trades (WF + full)
    all_positions = []
    for w in wf_results:
        for p in w["positions"]:
            p["_window"] = w["label"]
        all_positions.extend(w["positions"])
    for p in full_result["positions"]:
        p["_window"] = "FULL"
    all_positions.extend(full_result["positions"])

    for p in all_positions:
        direction = detect_direction(p)
        con.execute(
            "INSERT INTO sweep_trades "
            "(step_id, window_label, symbol, direction, ts_opened, ts_closed, "
            " entry_price, exit_price, realized_pnl, realized_return_pct, duration_h) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                step_id, p.get("_window", "UNKNOWN"),
                p.get("symbol", ""), direction,
                str(p.get("ts_opened", "")), str(p.get("ts_closed", "")),
                p.get("entry_price", 0), p.get("exit_price", 0),
                p.get("realized_pnl", 0), p.get("realized_return_pct", 0),
                p.get("duration_h", 0),
            ),
        )

    con.commit()

    # ── Export per-trade CSV ─────────────────────────────────────────
    step_dir = RESULTS_DIR / step_id
    step_dir.mkdir(parents=True, exist_ok=True)
    if full_result["positions"]:
        pd.DataFrame(full_result["positions"]).to_csv(
            step_dir / f"{step_id}_FULL_trades.csv", index=False,
        )
    for w in wf_results:
        if w["positions"]:
            pd.DataFrame(w["positions"]).to_csv(
                step_dir / f"{step_id}_{w['label']}_trades.csv", index=False,
            )

    # ── Print summary ────────────────────────────────────────────────
    print(f"\n{'━'*70}")
    print(f"  STEP {step_id} RESULTS")
    print(f"{'━'*70}")
    print(f"  WF Mean OOS Sharpe: {wf_agg['wf_mean_oos_sharpe']:.4f}")
    print(f"  WF Win Rate: {wf_agg['wf_win_rate']:.0%}")
    print(f"  WF Mean MDD: {wf_agg['wf_mean_oos_mdd']:.2f}%")
    print(f"  WF Total Trades: {wf_agg['wf_total_trades']}")
    print(f"  Full Period: PnL=${full_ls['total_pnl']:+,.2f} "
          f"(L=${full_ls['long_pnl']:+,.2f} S=${full_ls['short_pnl']:+,.2f})")
    print(f"  Full Trades: {full_ls['total_trades']} "
          f"({full_ls['long_trades']}L + {full_ls['short_trades']}S)")
    print(f"  Delta vs prior: short_pnl={delta_short:+,.2f} sharpe={delta_sharpe:+.4f}")
    print(f"  Duration: {total_elapsed:.0f}s")

    # Per-window table
    print(f"\n  {'Window':<8s} {'Sh':>8s} {'MDD':>7s} {'Ret%':>7s} "
          f"{'Trades':>7s} {'L-PnL':>10s} {'S-PnL':>10s}")
    print(f"  {'─'*8} {'─'*8} {'─'*7} {'─'*7} {'─'*7} {'─'*10} {'─'*10}")
    for w in wf_results:
        print(f"  {w['label']:<8s} {w['sharpe']:>8.3f} {w['mdd']:>6.1f}% "
              f"{w['return_pct']:>6.1f}% {w['total_trades']:>7d} "
              f"${w['long_pnl']:>+8,.0f} ${w['short_pnl']:>+8,.0f}")
    print(f"  {'FULL':<8s} {full_metrics['sharpe']:>8.3f} {full_metrics['mdd']:>6.1f}% "
          f"{full_metrics['return_pct']:>6.1f}% {full_ls['total_trades']:>7d} "
          f"${full_ls['long_pnl']:>+8,.0f} ${full_ls['short_pnl']:>+8,.0f}")

    return {
        "step_id": step_id,
        "wf": wf_agg,
        "full": full_ls,
        "full_metrics": full_metrics,
        "delta_short": delta_short,
        "delta_sharpe": delta_sharpe,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Step Definitions
# ═══════════════════════════════════════════════════════════════════════════

STEPS = {
    "S0": {
        "filter_id": "BASELINE",
        "description": "V1.2 current: 5d persist, C=3.0x, D=1.0x, no additional filters",
        "filters_active": "bear_persist_5d",
        "config_overrides": {"short_pair_sma_gate": False, "btc_momentum_gate": False},
    },
    "S1": {
        "filter_id": "F1_PAIR_SMA",
        "description": "Per-pair EMA-200d: only short if pair close < pair EMA(4800h)",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": False},
    },
    "S2": {
        "filter_id": "F2_BTC_MOMENTUM",
        "description": "BTC 7d momentum: only short if btc_close < btc_close[168 bars ago]",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True},
    },
    "S3": {
        "filter_id": "F3_FUNDING_CONFIRM",
        "description": "Funding confirmation: only short when funding > 70th pctl",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA,F2_BTC_MOMENTUM,F3_FUNDING_CONFIRM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True},
    },
    "S4": {
        "filter_id": "F4_G7_INVERT",
        "description": "G7 for shorts: sort by volume ASC (quiet breakdowns first)",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA,F2_BTC_MOMENTUM,F3_FUNDING_CONFIRM,F4_G7_INVERT",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True},
    },
    "S5": {
        "filter_id": "F5_MAX_HOLD",
        "description": "Max hold 168h (7 days) for shorts",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA,F2_BTC_MOMENTUM,F3_FUNDING_CONFIRM,F4_G7_INVERT,F5_MAX_HOLD",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "short_max_hold_gate": True},
    },
    # ── S6: Bear persistence sweep (builds on S2 = F1+F2) ────────────
    "S6a": {
        "filter_id": "F6_PERSIST_7D",
        "description": "Bear persist 7d (vs 5d baseline) + F1+F2",
        "filters_active": "bear_persist_7d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "bear_persist_days": 7},
    },
    "S6b": {
        "filter_id": "F6_PERSIST_10D",
        "description": "Bear persist 10d (blocks Sep 2021 11-day bear) + F1+F2",
        "filters_active": "bear_persist_10d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "bear_persist_days": 10},
    },
    "S6c": {
        "filter_id": "F6_PERSIST_14D",
        "description": "Bear persist 14d (blocks all sub-2-week bears) + F1+F2",
        "filters_active": "bear_persist_14d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "bear_persist_days": 14},
    },
    # ── S6d/S6e: Extended persistence (overfitting check) ──────────
    "S6d": {
        "filter_id": "F6_PERSIST_21D",
        "description": "Bear persist 21d (overfitting check — does improvement continue?) + F1+F2",
        "filters_active": "bear_persist_21d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "bear_persist_days": 21},
    },
    "S6e": {
        "filter_id": "F6_PERSIST_28D",
        "description": "Bear persist 28d (overfitting check — plateau or degradation?) + F1+F2",
        "filters_active": "bear_persist_28d,F1_PAIR_SMA,F2_BTC_MOMENTUM",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "bear_persist_days": 28},
    },
    # ── S7: Regime C only (no D shorts) ──────────────────────────────
    "S7": {
        "filter_id": "F7_C_ONLY",
        "description": "Shorts only in Regime C (stable bear) — D leverage=0",
        "filters_active": "bear_persist_5d,F1_PAIR_SMA,F2_BTC_MOMENTUM,C_ONLY",
        "config_overrides": {"short_pair_sma_gate": True, "btc_momentum_gate": True, "short_leverage_d": 0.0},
    },
    # ── S7b: Best combo — persist 10d + C-only ───────────────────────
    "S7b": {
        "filter_id": "F7b_10D_C_ONLY",
        "description": "Bear persist 10d + Regime C only (D leverage=0) + F1+F2",
        "filters_active": "bear_persist_10d,F1_PAIR_SMA,F2_BTC_MOMENTUM,C_ONLY",
        "config_overrides": {
            "short_pair_sma_gate": True, "btc_momentum_gate": True,
            "bear_persist_days": 10, "short_leverage_d": 0.0,
        },
    },
}


def print_report(con: sqlite3.Connection) -> None:
    """Print comparison table across all completed steps."""
    rows = con.execute(
        "SELECT step_id, filter_id, wf_mean_oos_sharpe, wf_win_rate, "
        "       wf_mean_oos_mdd, full_total_pnl, full_long_pnl, full_short_pnl, "
        "       full_long_trades, full_short_trades, delta_short_pnl, delta_sharpe, "
        "       decision "
        "FROM sweep_runs ORDER BY rowid"
    ).fetchall()

    if not rows:
        print("No results yet.")
        return

    print(f"\n{'═'*100}")
    print("  V1.2 SHORT LEG FILTER SWEEP — COMPARISON REPORT")
    print(f"{'═'*100}")
    print(f"  {'Step':<6s} {'Filter':<20s} {'WF Sh':>7s} {'WR':>5s} "
          f"{'MDD':>6s} {'Total$':>10s} {'Long$':>10s} {'Short$':>10s} "
          f"{'ΔShort$':>9s} {'ΔSh':>7s} {'Dec':>7s}")
    print(f"  {'─'*6} {'─'*20} {'─'*7} {'─'*5} {'─'*6} {'─'*10} {'─'*10} "
          f"{'─'*10} {'─'*9} {'─'*7} {'─'*7}")

    for r in rows:
        step, filt, sh, wr, mdd, tot, lpnl, spnl, lt, st, ds, dsh, dec = r
        print(f"  {step:<6s} {filt:<20s} {sh:>7.3f} {wr:>4.0%} "
              f"{mdd:>5.1f}% ${tot:>+8,.0f} ${lpnl:>+8,.0f} ${spnl:>+8,.0f} "
              f"${ds:>+7,.0f} {dsh:>+6.3f} {dec or '':>7s}")

    print(f"\n  Results DB: {RESULTS_DB}")
    print(f"  Trade CSVs: {RESULTS_DIR}/S*/")


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="V1.2 Short Filter Sweep")
    parser.add_argument("--step", type=str, default="",
                        help="Step to run: S0, S1, ..., S7, all, or report")
    parser.add_argument("--report", action="store_true", help="Print comparison report")
    parser.add_argument("--force", action="store_true", help="Re-run even if step already done")
    args = parser.parse_args()

    con = init_db()

    if args.report or args.step == "report":
        print_report(con)
        con.close()
        return

    if not args.step:
        print("Usage: python3 s1_v12_short_filter_sweep.py --step S0")
        print("       python3 s1_v12_short_filter_sweep.py --step all")
        print("       python3 s1_v12_short_filter_sweep.py --report")
        con.close()
        return

    if args.step == "all":
        steps_to_run = list(STEPS.keys())
    else:
        steps_to_run = [args.step]

    for step_id in steps_to_run:
        if step_id not in STEPS:
            print(f"Unknown step: {step_id}. Valid: {list(STEPS.keys())}")
            continue

        if step_already_done(con, step_id) and not args.force:
            print(f"Step {step_id} already done. Use --force to re-run.")
            continue

        if args.force:
            con.execute("DELETE FROM sweep_trades WHERE step_id = ?", (step_id,))
            con.execute("DELETE FROM sweep_window_results WHERE step_id = ?", (step_id,))
            con.execute("DELETE FROM sweep_runs WHERE step_id = ?", (step_id,))
            con.commit()

        step_def = STEPS[step_id]
        run_step(
            step_id=step_id,
            filter_id=step_def["filter_id"],
            description=step_def["description"],
            filters_active=step_def["filters_active"],
            con=con,
            config_overrides=step_def.get("config_overrides"),
        )

    # Always print report at end
    print_report(con)
    con.close()


if __name__ == "__main__":
    main()
