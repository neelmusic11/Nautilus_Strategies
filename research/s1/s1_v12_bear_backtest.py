#!/usr/bin/env python3
"""
s1_v12_bear_backtest.py — Backtest VisionDonchian V1.2 (short leg) across bear periods.

Runs:
  1. 2022 full year (primary bear validation — BTC $47k → $16k)
  2. Full period 2021-2026 (regression: longs must match V1C baseline)
  3. Per-regime isolation (C-only, D-only windows)

Outputs per-trade CSV + deep analysis: per-symbol P&L, regime breakdown,
long vs short comparison, altcoin short profitability ranking.

Usage:
  cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration
  python Development/research/s1/s1_v12_bear_backtest.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pandas as pd
import numpy as np

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parents[2]
STRATEGY_DIR = REPO_ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance"
CATALOG_PATH = STRATEGY_DIR / "catalog"
DB_PATH = REPO_ROOT / "user_data" / "db" / "binance_master_data.sqlite"
OUTPUT_DIR = THIS_DIR / "v12_bear_results"

# Add paths for imports — strategy dir MUST be first so the runner can find
# VisionDonchianV1_NT for BLACKLIST / _FUTURES_SYMBOL_MAP constants.
sys.path.insert(0, str(STRATEGY_DIR))
sys.path.insert(0, str(THIS_DIR))

# The runner's _get_s1_constants() imports "VisionDonchianV1_NT".
# Provide a minimal shim with the constants it needs.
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
    _normalize_universe,
    discover_all_db_symbols,
    build_requested_bar_types,
    filter_symbols_by_catalog,
    build_catalog_for_symbols,
    build_backtest_strategy_config,
    run_backtest_engine,
    _to_utc_ns,
    filter_symbols_by_history,
)


def run_single_window(
    config_path: Path,
    label: str,
    start: str,
    end: str,
    universe: list[str],
    fixed_regime_state: str = "",
    fixed_regime_leverage: float = 0.0,
) -> dict:
    """Run a single backtest window and collect per-trade data."""
    raw_cfg = load_strategy_yaml(config_path)
    preload_end_ts_ns = _to_utc_ns(start)

    bar_types = build_requested_bar_types(universe)
    # Filter to only symbols in catalog
    available_bar_types = []
    bar_dir = CATALOG_PATH / "data" / "bar"
    available_dirs = {e.name for e in bar_dir.iterdir() if e.is_dir()} if bar_dir.exists() else set()
    for bt in bar_types:
        if bt in available_dirs:
            available_bar_types.append(bt)

    # Build strategy config
    strategy_config = build_backtest_strategy_config(
        raw_cfg=raw_cfg,
        universe=universe,
        preload_end_ts_ns=preload_end_ts_ns,
        fixed_regime_state=fixed_regime_state,
        fixed_regime_leverage=fixed_regime_leverage,
        db_path_override=DB_PATH,
        funding_db_path_override=DB_PATH,
        g9_mode="rolling",
    )

    positions_out: list[dict] = []
    t0 = time.time()
    print(f"\n{'='*70}")
    print(f"  {label}: {start} → {end}")
    print(f"  Universe: {len(universe)} syms | Regime: {fixed_regime_state or 'dynamic'}")
    print(f"{'='*70}")

    result = run_backtest_engine(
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
    print(f"  Completed in {elapsed:.1f}s | {len(positions_out)} trades")

    return {
        "label": label,
        "start": start,
        "end": end,
        "regime": fixed_regime_state or "dynamic",
        "universe_size": len(universe),
        "positions": positions_out,
        "result": result,
        "elapsed": elapsed,
    }


def analyze_trades(positions: list[dict], label: str) -> dict:
    """Deep analysis of trade results."""
    if not positions:
        return {"label": label, "total_trades": 0}

    df = pd.DataFrame(positions)

    # Detect direction from position side
    # In NT, SELL entries = short, BUY entries = long
    # We can infer from realized_return: if entry < exit and positive → long
    # But more reliably: check the symbol in realized_pnl context
    # For V1.2: shorts have entry > exit when profitable
    df["direction"] = df.apply(
        lambda r: "short" if (r["entry_price"] > r["exit_price"] and r["realized_pnl"] > 0) or
                             (r["entry_price"] < r["exit_price"] and r["realized_pnl"] < 0)
        else "long", axis=1
    )

    # Clean symbol names
    df["clean_symbol"] = df["symbol"].str.replace("USDT-PERP", "")

    # Basic stats
    total_pnl = df["realized_pnl"].sum()
    win_mask = df["realized_pnl"] > 0
    win_rate = win_mask.mean() * 100

    longs = df[df["direction"] == "long"]
    shorts = df[df["direction"] == "short"]

    stats = {
        "label": label,
        "total_trades": len(df),
        "total_pnl_usdt": round(total_pnl, 2),
        "win_rate_pct": round(win_rate, 1),
        "avg_pnl_per_trade": round(df["realized_pnl"].mean(), 2),
        "avg_return_pct": round(df["realized_return_pct"].mean(), 2),
        "avg_duration_h": round(df["duration_h"].mean(), 1),
        # Long breakdown
        "long_trades": len(longs),
        "long_pnl": round(longs["realized_pnl"].sum(), 2) if len(longs) else 0,
        "long_win_rate": round((longs["realized_pnl"] > 0).mean() * 100, 1) if len(longs) else 0,
        "long_avg_pnl": round(longs["realized_pnl"].mean(), 2) if len(longs) else 0,
        "long_avg_return_pct": round(longs["realized_return_pct"].mean(), 2) if len(longs) else 0,
        # Short breakdown
        "short_trades": len(shorts),
        "short_pnl": round(shorts["realized_pnl"].sum(), 2) if len(shorts) else 0,
        "short_win_rate": round((shorts["realized_pnl"] > 0).mean() * 100, 1) if len(shorts) else 0,
        "short_avg_pnl": round(shorts["realized_pnl"].mean(), 2) if len(shorts) else 0,
        "short_avg_return_pct": round(shorts["realized_return_pct"].mean(), 2) if len(shorts) else 0,
    }

    # Per-symbol short P&L ranking (altcoin deep dive)
    if len(shorts) > 0:
        sym_short = shorts.groupby("clean_symbol").agg(
            trades=("realized_pnl", "count"),
            total_pnl=("realized_pnl", "sum"),
            avg_pnl=("realized_pnl", "mean"),
            win_rate=("realized_pnl", lambda x: (x > 0).mean() * 100),
            avg_return_pct=("realized_return_pct", "mean"),
            avg_duration_h=("duration_h", "mean"),
        ).sort_values("total_pnl", ascending=False).round(2)
        stats["short_by_symbol"] = sym_short.to_dict("index")
    else:
        stats["short_by_symbol"] = {}

    # Per-symbol long P&L ranking
    if len(longs) > 0:
        sym_long = longs.groupby("clean_symbol").agg(
            trades=("realized_pnl", "count"),
            total_pnl=("realized_pnl", "sum"),
            avg_pnl=("realized_pnl", "mean"),
            win_rate=("realized_pnl", lambda x: (x > 0).mean() * 100),
            avg_return_pct=("realized_return_pct", "mean"),
        ).sort_values("total_pnl", ascending=False).round(2)
        stats["long_by_symbol"] = sym_long.head(20).to_dict("index")
    else:
        stats["long_by_symbol"] = {}

    return stats


def print_analysis(stats: dict) -> None:
    """Pretty-print analysis results."""
    label = stats["label"]
    print(f"\n{'━'*70}")
    print(f"  ANALYSIS: {label}")
    print(f"{'━'*70}")

    if stats["total_trades"] == 0:
        print("  No trades executed.")
        return

    print(f"  Total trades: {stats['total_trades']} | PnL: ${stats['total_pnl_usdt']:+,.2f}")
    print(f"  Win rate: {stats['win_rate_pct']:.1f}% | Avg return: {stats['avg_return_pct']:+.2f}%")
    print(f"  Avg duration: {stats['avg_duration_h']:.0f}h")

    print(f"\n  ┌── LONGS {'─'*50}")
    print(f"  │ Trades: {stats['long_trades']} | PnL: ${stats['long_pnl']:+,.2f}")
    print(f"  │ Win rate: {stats['long_win_rate']:.1f}% | Avg return: {stats['long_avg_return_pct']:+.2f}%")

    print(f"  ├── SHORTS {'─'*48}")
    print(f"  │ Trades: {stats['short_trades']} | PnL: ${stats['short_pnl']:+,.2f}")
    print(f"  │ Win rate: {stats['short_win_rate']:.1f}% | Avg return: {stats['short_avg_return_pct']:+.2f}%")

    if stats.get("short_by_symbol"):
        print(f"  ├── TOP SHORT SYMBOLS {'─'*37}")
        sym_data = stats["short_by_symbol"]
        sorted_syms = sorted(sym_data.items(), key=lambda x: x[1]["total_pnl"], reverse=True)
        for i, (sym, d) in enumerate(sorted_syms[:15]):
            pnl_str = f"${d['total_pnl']:+,.2f}"
            print(f"  │ {i+1:2d}. {sym:<12s} {d['trades']:3d} trades | {pnl_str:>12s} | WR {d['win_rate']:5.1f}% | avg {d['avg_return_pct']:+.2f}%")

        # Bottom 5 (worst shorts)
        if len(sorted_syms) > 5:
            print(f"  │ {'─'*55}")
            print(f"  │ WORST SHORT SYMBOLS:")
            for sym, d in sorted_syms[-5:]:
                pnl_str = f"${d['total_pnl']:+,.2f}"
                print(f"  │   {sym:<12s} {d['trades']:3d} trades | {pnl_str:>12s} | WR {d['win_rate']:5.1f}%")

    print(f"  └{'─'*60}")


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    config_path = STRATEGY_DIR / "s1_vd_v12_config.yaml"

    # Discover universe from DB
    print("Discovering universe from DB...")
    all_symbols = discover_all_db_symbols(DB_PATH)
    catalog_symbols = filter_symbols_by_catalog(CATALOG_PATH, all_symbols)
    print(f"  DB: {len(all_symbols)} | Catalog: {len(catalog_symbols)} symbols")

    # RC1: history filter (12 months before earliest test start)
    catalog_symbols_rc1 = filter_symbols_by_history(
        symbols=catalog_symbols,
        db_path=DB_PATH,
        reference_date="2022-01-01",
        min_history_months=12,
    )
    print(f"  RC1 (12m before 2022-01): {len(catalog_symbols_rc1)} symbols")

    # ═══════════════════════════════════════════════════════════════════
    # RUN 1: 2022 Full Year (primary bear validation)
    # Dynamic regime — strategy will detect C/D and open shorts
    # ═══════════════════════════════════════════════════════════════════
    run1 = run_single_window(
        config_path=config_path,
        label="2022_BEAR_FULL",
        start="2022-01-01",
        end="2022-12-31",
        universe=catalog_symbols_rc1,
    )

    # ═══════════════════════════════════════════════════════════════════
    # RUN 2: 2022 Regime C only (Bear+Stable — steady downtrends)
    # ═══════════════════════════════════════════════════════════════════
    run2 = run_single_window(
        config_path=config_path,
        label="2022_REGIME_C",
        start="2022-01-01",
        end="2022-12-31",
        universe=catalog_symbols_rc1,
        fixed_regime_state="C",
        fixed_regime_leverage=3.0,
    )

    # ═══════════════════════════════════════════════════════════════════
    # RUN 3: 2022 Regime D only (Bear+Chaotic — crash events)
    # ═══════════════════════════════════════════════════════════════════
    run3 = run_single_window(
        config_path=config_path,
        label="2022_REGIME_D",
        start="2022-01-01",
        end="2022-12-31",
        universe=catalog_symbols_rc1,
        fixed_regime_state="D",
        fixed_regime_leverage=1.0,
    )

    # ═══════════════════════════════════════════════════════════════════
    # RUN 4: Full period 2021-2026 (regression gate)
    # Must show total PnL > V1C long-only baseline
    # ═══════════════════════════════════════════════════════════════════
    catalog_symbols_full = filter_symbols_by_history(
        symbols=catalog_symbols,
        db_path=DB_PATH,
        reference_date="2021-01-01",
        min_history_months=12,
    )
    run4 = run_single_window(
        config_path=config_path,
        label="FULL_2021_2026",
        start="2021-01-01",
        end="2026-03-31",
        universe=catalog_symbols_full,
    )

    # ═══════════════════════════════════════════════════════════════════
    # ANALYSIS
    # ═══════════════════════════════════════════════════════════════════
    all_runs = [run1, run2, run3, run4]
    all_stats = []

    for run in all_runs:
        stats = analyze_trades(run["positions"], run["label"])
        all_stats.append(stats)
        print_analysis(stats)

        # Save per-trade CSV
        if run["positions"]:
            trades_df = pd.DataFrame(run["positions"])
            csv_path = OUTPUT_DIR / f"{run['label']}_trades.csv"
            trades_df.to_csv(csv_path, index=False)
            print(f"  Saved: {csv_path}")

    # ═══════════════════════════════════════════════════════════════════
    # SUMMARY COMPARISON TABLE
    # ═══════════════════════════════════════════════════════════════════
    print(f"\n{'═'*80}")
    print("  SUMMARY COMPARISON")
    print(f"{'═'*80}")
    print(f"  {'Window':<20s} {'Trades':>7s} {'PnL':>12s} {'WR%':>6s} {'Longs':>7s} {'L-PnL':>12s} {'Shorts':>7s} {'S-PnL':>12s}")
    print(f"  {'─'*20} {'─'*7} {'─'*12} {'─'*6} {'─'*7} {'─'*12} {'─'*7} {'─'*12}")
    for s in all_stats:
        print(
            f"  {s['label']:<20s} {s['total_trades']:>7d} ${s['total_pnl_usdt']:>+10,.2f} "
            f"{s['win_rate_pct']:>5.1f}% {s['long_trades']:>7d} ${s['long_pnl']:>+10,.2f} "
            f"{s['short_trades']:>7d} ${s['short_pnl']:>+10,.2f}"
        )

    # ═══════════════════════════════════════════════════════════════════
    # ALTCOIN SHORT PROFITABILITY RANKING (2022 bear — primary data)
    # ═══════════════════════════════════════════════════════════════════
    bear_stats = all_stats[0]  # 2022_BEAR_FULL
    if bear_stats.get("short_by_symbol"):
        print(f"\n{'═'*80}")
        print("  ALTCOIN SHORT PROFITABILITY RANKING — 2022 Bear Market")
        print(f"{'═'*80}")
        sym_data = bear_stats["short_by_symbol"]
        sorted_syms = sorted(sym_data.items(), key=lambda x: x[1]["total_pnl"], reverse=True)

        # Categorize
        profitable = [(s, d) for s, d in sorted_syms if d["total_pnl"] > 0]
        breakeven = [(s, d) for s, d in sorted_syms if d["total_pnl"] == 0]
        losing = [(s, d) for s, d in sorted_syms if d["total_pnl"] < 0]

        print(f"\n  PROFITABLE shorts: {len(profitable)}/{len(sorted_syms)}")
        for sym, d in profitable:
            print(f"    {sym:<12s} {d['trades']:3d}T | ${d['total_pnl']:>+8,.2f} | WR {d['win_rate']:5.1f}% | avg {d['avg_return_pct']:+.2f}% | {d['avg_duration_h']:.0f}h")

        print(f"\n  LOSING shorts: {len(losing)}/{len(sorted_syms)}")
        for sym, d in losing:
            print(f"    {sym:<12s} {d['trades']:3d}T | ${d['total_pnl']:>+8,.2f} | WR {d['win_rate']:5.1f}% | avg {d['avg_return_pct']:+.2f}%")

        # Summary stats
        total_short_pnl = sum(d["total_pnl"] for _, d in sorted_syms)
        avg_short_pnl = total_short_pnl / len(sorted_syms) if sorted_syms else 0
        print(f"\n  Short leg summary:")
        print(f"    Total symbols shorted: {len(sorted_syms)}")
        print(f"    Profitable: {len(profitable)} ({len(profitable)/max(len(sorted_syms),1)*100:.0f}%)")
        print(f"    Total short PnL: ${total_short_pnl:+,.2f}")
        print(f"    Avg PnL/symbol: ${avg_short_pnl:+,.2f}")

    # Save full analysis JSON
    json_path = OUTPUT_DIR / "v12_bear_analysis.json"
    # Convert non-serializable types
    for s in all_stats:
        for k, v in s.items():
            if isinstance(v, (np.integer, np.floating)):
                s[k] = float(v)
    json_path.write_text(json.dumps(all_stats, indent=2, default=str))
    print(f"\n  Full analysis saved: {json_path}")
    print(f"\n{'═'*80}")
    print("  BACKTEST COMPLETE")
    print(f"{'═'*80}")


if __name__ == "__main__":
    main()
