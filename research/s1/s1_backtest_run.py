#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import yaml


THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parents[3]
LIVE_ROOT = REPO_ROOT  # integration branch is self-contained


DEFAULT_CONFIG_PATH = THIS_DIR / "s1_vd_nt_config.yaml"
# VBT_ROOT is no longer used — all backtesting runs through NautilusTrader BacktestEngine.
# Kept as placeholder for legacy reference.
VBT_ROOT = Path("/dev/null")
BAR_SUFFIX = "-1-HOUR-LAST-EXTERNAL"
RANDOM_SEED = 7
_S1_MODULE = None
_VBT_MODULES: tuple[Any, Any] | None = None


def _get_s1_constants():
    global _S1_MODULE
    if _S1_MODULE is None:
        if str(THIS_DIR) not in sys.path:
            sys.path.insert(0, str(THIS_DIR))
        _S1_MODULE = importlib.import_module("VisionDonchianV1_NT")
    return _S1_MODULE.BLACKLIST, _S1_MODULE._FUTURES_SYMBOL_MAP


def load_strategy_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Config file did not contain a mapping: {path}")
    return data


def _to_utc_ns(value: str | int) -> int:
    if isinstance(value, int):
        return value
    return int(pd.Timestamp(value, tz="UTC").value)


def _normalize_universe(symbols: list[str]) -> list[str]:
    blacklist, futures_symbol_map = _get_s1_constants()
    # Reverse map: 1000SHIB → SHIB, 1000PEPE → PEPE, etc.
    # The VBT DB stores raw Binance names (1000SHIB); the strategy uses canonical names.
    futures_reverse = {v: k for k, v in futures_symbol_map.items()}
    ordered: list[str] = []
    seen: set[str] = set()
    for symbol in symbols:
        normalized = str(symbol).upper()
        # Canonicalize: 1000SHIB → SHIB so buffers and _sym_from_bar agree on key names
        normalized = futures_reverse.get(normalized, normalized)
        if normalized in blacklist or normalized in seen:
            continue
        ordered.append(normalized)
        seen.add(normalized)
    if "BTC" in ordered:
        ordered.remove("BTC")
        ordered.insert(0, "BTC")
    return ordered


def _db_has_venue_column(con: sqlite3.Connection) -> bool:
    cols = {row[1] for row in con.execute("PRAGMA table_info(candles)").fetchall()}
    return "venue" in cols


def discover_backtest_universe(db_path: Path, preload_end_ts_ns: int) -> list[str]:
    if not db_path.exists():
        raise FileNotFoundError(f"S1 DB path not found: {db_path}")

    con = sqlite3.connect(db_path)
    try:
        if _db_has_venue_column(con):
            rows = con.execute(
                """
                SELECT DISTINCT symbol FROM candles
                WHERE venue = 'BINANCE' AND timeframe = '1h' AND ts_ns < ?
                ORDER BY symbol
                """,
                (preload_end_ts_ns,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT DISTINCT symbol FROM candles WHERE ts_ns < ? ORDER BY symbol",
                (preload_end_ts_ns,),
            ).fetchall()
    finally:
        con.close()

    return _normalize_universe([row[0] for row in rows])


def discover_all_db_symbols(db_path: Path) -> list[str]:
    """Return all distinct symbols in the DB, without any time filter.

    Used to build the full catalog and as the subscription universe for every
    backtest window — G9 volume gate filters dynamically per bar.
    """
    if not db_path.exists():
        raise FileNotFoundError(f"S1 DB path not found: {db_path}")

    con = sqlite3.connect(db_path)
    try:
        if _db_has_venue_column(con):
            rows = con.execute(
                "SELECT DISTINCT symbol FROM candles "
                "WHERE venue = 'BINANCE' AND timeframe = '1h' ORDER BY symbol"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT DISTINCT symbol FROM candles ORDER BY symbol"
            ).fetchall()
    finally:
        con.close()

    return _normalize_universe([row[0] for row in rows])


def compute_g9_monthly_universes(
    db_path: Path,
    lookback_days: int = 30,
    min_daily_notional: float = 1_000_000.0,
) -> dict[str, list[str]]:
    """
    Precompute monthly G9 universes from the VBT DB.

    For each calendar month M, uses the 30 days of data immediately before M
    to decide which symbols pass the avg-daily-notional threshold.  Returns a
    dict mapping "YYYY-MM" → [canonical symbol names].

    The logic mirrors make_gate_g9_monthly() in gates.py so NT and VBT monthly
    modes use identical universe membership for each month.
    """
    if not db_path.exists():
        raise FileNotFoundError(f"DB not found: {db_path}")

    _, futures_symbol_map = _get_s1_constants()
    blacklist, _ = _get_s1_constants()
    # Reverse map: DB symbol → canonical (1000SHIB → SHIB)
    futures_reverse = {v: k for k, v in futures_symbol_map.items()}

    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        if has_venue:
            df = pd.read_sql(
                "SELECT symbol, ts_ns, close, volume FROM candles "
                "WHERE venue = 'BINANCE' AND timeframe = '1h' ORDER BY ts_ns",
                con,
            )
        else:
            df = pd.read_sql(
                "SELECT symbol, ts_ns, close, volume FROM candles ORDER BY ts_ns",
                con,
            )
    finally:
        con.close()

    if df.empty:
        return {}

    df["ts"] = pd.to_datetime(df["ts_ns"], unit="ns", utc=True)
    df["notional"] = df["close"] * df["volume"]

    close_pivot = df.pivot(index="ts", columns="symbol", values="close")
    notional_pivot = df.pivot(index="ts", columns="symbol", values="notional")

    # Calendar month-starts covering the full dataset
    all_months = pd.date_range(
        start=close_pivot.index[0].normalize(),
        end=close_pivot.index[-1].normalize() + pd.offsets.MonthBegin(1),
        freq="MS",
        tz="UTC",
    )

    BLACKLIST_DB = {"LUNA", "LUNC", "USTC", "1000LUNC"}
    result: dict[str, list[str]] = {}

    for ms in all_months:
        lb_start = ms - pd.Timedelta(days=lookback_days)
        window = notional_pivot.loc[lb_start:ms]
        if len(window) < 24:
            continue
        avg_daily = window.mean() * 24
        passing_db = avg_daily[avg_daily >= min_daily_notional].index.tolist()
        # Map DB names → canonical, apply blacklist
        canonical = []
        for db_sym in passing_db:
            if db_sym in BLACKLIST_DB:
                continue
            canon = futures_reverse.get(db_sym, db_sym)
            if canon not in blacklist:
                canonical.append(canon)
        result[ms.strftime("%Y-%m")] = sorted(set(canonical))

    return result


def filter_symbols_by_catalog(catalog_path: Path, symbols: list[str]) -> list[str]:
    """Return the subset of symbols that have bar data in the catalog."""
    bar_dir = catalog_path / "data" / "bar"
    if not bar_dir.exists():
        return []
    available = {entry.name for entry in bar_dir.iterdir() if entry.is_dir()}
    _, futures_symbol_map = _get_s1_constants()
    result = []
    for sym in symbols:
        db_sym = futures_symbol_map.get(sym, sym)
        bar_type = f"{db_sym}USDT-PERP.BINANCE{BAR_SUFFIX}"
        if bar_type in available:
            result.append(sym)
    return result


def filter_symbols_by_history(
    symbols: list[str],
    db_path: Path,
    reference_date: str,
    min_history_months: int,
) -> list[str]:
    """Keep only symbols whose first bar is at least min_history_months before reference_date.

    RC1 fix: excludes new/recently-listed symbols that lack sufficient in-sample history.
    Symbols with no data in DB are dropped (treated as having insufficient history).
    """
    if min_history_months <= 0:
        return symbols
    cutoff = pd.Timestamp(reference_date, tz="UTC") - pd.DateOffset(months=min_history_months)
    _, futures_symbol_map = _get_s1_constants()
    con = sqlite3.connect(db_path)
    try:
        has_venue = _db_has_venue_column(con)
        if has_venue:
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue = 'BINANCE' AND timeframe = '1h' GROUP BY symbol"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles GROUP BY symbol"
            ).fetchall()
    finally:
        con.close()
    first_bar: dict[str, pd.Timestamp] = {
        row[0]: pd.Timestamp(row[1], unit="ns", tz="UTC") for row in rows
    }
    kept = []
    for sym in symbols:
        db_sym = futures_symbol_map.get(sym, sym)
        first = first_bar.get(db_sym)
        if first is not None and first <= cutoff:
            kept.append(sym)
    return kept


def build_requested_bar_types(universe: list[str]) -> list[str]:
    _, futures_symbol_map = _get_s1_constants()
    return [
        f"{futures_symbol_map.get(symbol, symbol)}USDT-PERP.BINANCE{BAR_SUFFIX}"
        for symbol in universe
    ]


def require_catalog_bar_types(catalog_path: Path, requested_bar_types: list[str]) -> list[str]:
    bar_dir = catalog_path / "data" / "bar"
    if not bar_dir.exists():
        raise FileNotFoundError(f"Catalog bar directory not found: {bar_dir}")

    available = {entry.name for entry in bar_dir.iterdir() if entry.is_dir()}
    missing = [bar_type for bar_type in requested_bar_types if bar_type not in available]
    if missing:
        raise ValueError(
            "Catalog missing required S1 bar types: "
            + ", ".join(missing[:10])
            + ("..." if len(missing) > 10 else "")
        )
    return requested_bar_types


def build_funding_gate_contract(
    close_df: pd.DataFrame,
    funding_db_path: Path,
    universe: list[str],
    is_start: str,
    is_end: str,
    funding_pct: float,
    funding_tight_pct: float,
) -> dict[str, dict[str, float]]:
    if not funding_db_path.exists():
        raise FileNotFoundError(f"S1 funding DB path not found: {funding_db_path}")

    con = sqlite3.connect(funding_db_path)
    try:
        rows = pd.read_sql(
            "SELECT symbol, ts_ns, rate FROM funding_rates ORDER BY symbol, ts_ns",
            con,
        )
    finally:
        con.close()

    if rows.empty:
        return {}

    rows["ts"] = pd.to_datetime(rows["ts_ns"], unit="ns", utc=True)
    fr_pivot = rows.pivot(index="ts", columns="symbol", values="rate")
    fr_pivot.columns.name = None
    # Rename DB names (1000SHIB) → canonical names (SHIB) to match universe keys
    _, futures_symbol_map = _get_s1_constants()
    futures_reverse = {v: k for k, v in futures_symbol_map.items()}
    fr_pivot.rename(columns=futures_reverse, inplace=True)
    fr_1h = fr_pivot.reindex(close_df.index, method="ffill").reindex(columns=universe)
    fr_is = fr_1h.loc[is_start:is_end]

    contract: dict[str, dict[str, float]] = {}
    for sym in universe:
        if sym not in fr_is.columns:
            continue
        series = fr_is[sym].dropna()
        if series.empty:
            continue
        contract[sym] = {
            "pct99": float(series.quantile(funding_pct)),
            "pct95": float(series.quantile(funding_tight_pct)),
            "is_median": float(series.median()),
        }
    return contract


def _get_vbt_modules() -> tuple[Any, Any]:
    global _VBT_MODULES
    if _VBT_MODULES is None:
        if str(VBT_ROOT) not in sys.path:
            sys.path.insert(0, str(VBT_ROOT))
        wf_backtest = importlib.import_module("wf_backtest")
        s1_production = importlib.import_module("s1_production")
        _VBT_MODULES = (wf_backtest, s1_production)
    return _VBT_MODULES


def load_vbt_reference_data(db_path: Path):
    wf_backtest, _ = _get_vbt_modules()
    return wf_backtest.load_ohlcv(db_path)


def resolve_host_path(value: str) -> Path:
    candidate = Path(value)
    if candidate.exists():
        return candidate

    app_prefixes = {
        "/app/db/": LIVE_ROOT / "user_data" / "db",
        "/app/trades/": REPO_ROOT / "user_data" / "trades",
        "/app/nui_db/": LIVE_ROOT / "nautilus_ui" / "db",
    }
    for prefix, base in app_prefixes.items():
        if value.startswith(prefix):
            mapped = base / Path(value).name
            if mapped.exists() or prefix != "/app/db/":
                return mapped
    return candidate


def stage_sqlite_source(source_path: Path, staged_name: str | None = None) -> Path:
    staged_path = Path("/tmp") / (staged_name or source_path.name)
    if staged_path.exists():
        src_stat = source_path.stat()
        staged_stat = staged_path.stat()
        if (
            staged_stat.st_size == src_stat.st_size
            and staged_stat.st_mtime >= src_stat.st_mtime
        ):
            return staged_path
    shutil.copy2(source_path, staged_path)
    return staged_path


def build_methodology_windows(include_holdout: bool = False) -> list[tuple[str, str, str, str, str]]:
    wf_backtest, s1_production = _get_vbt_modules()
    windows = list(s1_production.ALL_WINDOWS)
    if include_holdout:
        windows.append(
            (
                "HOLDOUT",
                wf_backtest.WF_WINDOWS[-1][1],
                wf_backtest.WF_WINDOWS[-1][2],
                wf_backtest.HOLDOUT[0],
                wf_backtest.HOLDOUT[1],
            ),
        )
    return windows


def build_window_contract(
    raw_cfg: dict[str, Any],
    close_df: pd.DataFrame,
    high_df: pd.DataFrame,
    low_df: pd.DataFrame,
    volume_df: pd.DataFrame,
    funding_db_path: Path,
    label: str,
    is_start: str,
    is_end: str,
    oos_start: str,
    oos_end: str,
) -> dict[str, Any]:
    _, s1_production = _get_vbt_modules()
    strategy_cfg = dict(raw_cfg.get("strategy") or {})

    universe = _normalize_universe(
        s1_production.build_window_universe(
            close_df,
            volume_df,
            is_start,
            is_end,
            ns4dca_filter=True,   # match VBT validated universe (ns4dca-filtered set)
            vol_filter=True,
        ),
    )
    if not universe:
        raise ValueError(f"{label} methodology universe resolved to zero symbols")

    regime_state, _, _ = s1_production.compute_regime_at(
        close_df,
        high_df,
        low_df,
        oos_start,
    )
    fixed_regime_leverage = float(
        min(
            s1_production.REGIME_LEVERAGE[regime_state],
            float(strategy_cfg.get("max_leverage", s1_production.MAX_LEVERAGE)),
        ),
    )

    funding_gate_contract = build_funding_gate_contract(
        close_df=close_df,
        funding_db_path=funding_db_path,
        universe=universe,
        is_start=is_start,
        is_end=is_end,
        funding_pct=float(strategy_cfg.get("funding_pct", s1_production.FUNDING_PCT)),
        funding_tight_pct=float(strategy_cfg.get("funding_tight_pct", s1_production.FUNDING_TIGHT_PCT)),
    )

    return {
        "label": label,
        "is_start": is_start,
        "is_end": is_end,
        "oos_start": oos_start,
        "oos_end": oos_end,
        "universe": universe,
        "fixed_regime_state": regime_state,
        "fixed_regime_leverage": fixed_regime_leverage,
        "funding_gate_contract": funding_gate_contract,
    }


def prepare_methodology_runs(
    config_path: Path,
    include_holdout: bool = False,
    window_labels: list[str] | None = None,
) -> list[dict[str, Any]]:
    raw_cfg = load_strategy_yaml(config_path)
    strategy_cfg = dict(raw_cfg.get("strategy") or {})
    wf_backtest, _ = _get_vbt_modules()
    db_path = Path(str(wf_backtest.DB_PATH))
    open_df, high_df, low_df, close_df, volume_df = load_vbt_reference_data(db_path)
    funding_db_path = resolve_host_path(str(strategy_cfg["funding_db_path"]))

    requested_labels = set(window_labels or [])
    window_specs = build_methodology_windows(include_holdout=include_holdout)
    runs: list[dict[str, Any]] = []
    for label, is_start, is_end, oos_start, oos_end in window_specs:
        if requested_labels and label not in requested_labels:
            continue
        contract = build_window_contract(
            raw_cfg=raw_cfg,
            close_df=close_df,
            high_df=high_df,
            low_df=low_df,
            volume_df=volume_df,
            funding_db_path=funding_db_path,
            label=label,
            is_start=is_start,
            is_end=is_end,
            oos_start=oos_start,
            oos_end=oos_end,
        )
        runs.append(contract)
    return runs


def _count_decimals(value: float) -> int:
    text = f"{value:.10f}".rstrip("0")
    return len(text.split(".")[-1]) if "." in text else 0


def _infer_precision(series: pd.Series, quantile: float, fallback: int) -> int:
    sample = series.dropna().head(500)
    if sample.empty:
        return fallback
    precision = int(sample.apply(_count_decimals).quantile(quantile))
    return min(max(precision, fallback), 8)


def create_catalog_instrument(symbol: str, price_precision: int, size_precision: int):
    from decimal import Decimal

    from nautilus_trader.model.currencies import Currency
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.model.identifiers import Symbol
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    _, futures_symbol_map = _get_s1_constants()
    futures_base = futures_symbol_map.get(symbol, symbol)
    raw_symbol = f"{futures_base}USDT-PERP"

    try:
        base_currency = Currency.from_str(futures_base)
    except Exception:
        base_currency = Currency(
            code=futures_base[:8],
            precision=8,
            iso4217=0,
            name=futures_base,
            currency_type=2,
        )

    tick_size = 10 ** (-price_precision)
    lot_size = 10 ** (-size_precision)
    return CryptoPerpetual(
        instrument_id=InstrumentId(Symbol(raw_symbol), Venue("BINANCE")),
        raw_symbol=Symbol(raw_symbol),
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


def _instrument_dir(catalog_path: Path, symbol: str) -> Path:
    _, futures_symbol_map = _get_s1_constants()
    futures_base = futures_symbol_map.get(symbol, symbol)
    return catalog_path / "data" / "crypto_perpetual" / f"{futures_base}USDT-PERP.BINANCE"


def build_catalog_for_symbols(
    db_path: Path,
    catalog_path: Path,
    symbols: list[str],
) -> dict[str, Any]:
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    from nautilus_trader.persistence.wranglers_v2 import BarDataWranglerV2

    catalog_path.mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(str(catalog_path))
    summary = {"symbols": 0, "bars": 0, "skipped": 0}
    _, futures_symbol_map = _get_s1_constants()

    con = sqlite3.connect(db_path)
    has_venue = _db_has_venue_column(con)
    try:
        for symbol in symbols:
            # Map canonical name to DB name: SHIB→1000SHIB, PEPE→1000PEPE, etc.
            db_sym = futures_symbol_map.get(symbol, symbol)
            bar_type = build_requested_bar_types([symbol])[0]
            bar_dir = catalog_path / "data" / "bar" / bar_type
            inst_dir = _instrument_dir(catalog_path, symbol)
            bars_exist = bar_dir.exists() and any(bar_dir.glob("*.parquet"))
            inst_exists = inst_dir.exists() and any(inst_dir.glob("*.parquet"))

            if bars_exist and inst_exists:
                summary["skipped"] += 1
                continue

            if has_venue:
                df = pd.read_sql(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol = ? AND venue = 'BINANCE' AND timeframe = '1h' ORDER BY ts_ns",
                    con,
                    params=[db_sym],
                )
            else:
                df = pd.read_sql(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol = ? ORDER BY ts_ns",
                    con,
                    params=[db_sym],
                )
            if df.empty:
                continue

            price_precision = _infer_precision(df["close"], quantile=0.9, fallback=1)
            size_precision = _infer_precision(df["volume"], quantile=0.5, fallback=0)
            instrument = create_catalog_instrument(
                symbol=symbol,
                price_precision=price_precision,
                size_precision=size_precision,
            )

            if not bars_exist:
                wrangler = BarDataWranglerV2(
                    bar_type=bar_type,
                    price_precision=price_precision,
                    size_precision=size_precision,
                )
                bars = wrangler.from_pandas(
                    df.assign(ts_event=pd.to_datetime(df["ts_ns"], unit="ns", utc=True))[
                        ["ts_event", "open", "high", "low", "close", "volume"]
                    ],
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


def build_backtest_strategy_config(
    raw_cfg: dict[str, Any],
    universe: list[str],
    preload_end_ts_ns: int,
    fixed_regime_state: str = "",
    fixed_regime_leverage: float = 0.0,
    funding_gate_contract: dict[str, dict[str, float]] | None = None,
    db_path_override: Path | None = None,
    funding_db_path_override: Path | None = None,
    g9_mode: str = "rolling",
    g9_monthly_universes: dict | None = None,
    g7_volume_sort: bool = False,
) -> dict[str, Any]:
    strategy_cfg = dict(raw_cfg.get("strategy") or {})
    nt_cfg = dict(raw_cfg.get("nt") or {})
    nui_cfg = dict(raw_cfg.get("nui") or {})
    oms_type = str(nt_cfg.get("oms_type", "") or "").upper()
    if not oms_type:
        raise ValueError("S1 backtest requires nt.oms_type in YAML")

    strategy_cfg["dry_run"] = False
    strategy_cfg["universe"] = list(universe)
    strategy_cfg["preload_end_ts_ns"] = preload_end_ts_ns
    strategy_cfg["g9_mode"] = g9_mode
    strategy_cfg["g9_monthly_universes"] = dict(g9_monthly_universes or {})
    strategy_cfg["g7_volume_sort"] = g7_volume_sort
    strategy_cfg["fixed_regime_state"] = fixed_regime_state
    strategy_cfg["fixed_regime_leverage"] = fixed_regime_leverage
    strategy_cfg["funding_gate_contract"] = dict(funding_gate_contract or {})
    if db_path_override is not None:
        strategy_cfg["db_path"] = str(db_path_override)
    if funding_db_path_override is not None:
        strategy_cfg["funding_db_path"] = str(funding_db_path_override)
    strategy_cfg["oms_type"] = oms_type
    strategy_cfg["nui_db_path"] = ""
    strategy_cfg["nui_strategy_id"] = "s1_vd_backtest_nt"
    strategy_cfg["nui_display_name"] = str(nui_cfg.get("display_name", "VisionDonchian V1 (NT)"))
    strategy_cfg["nui_version"] = str(nui_cfg.get("version", "1.0.0"))
    strategy_cfg["nui_mode"] = "backtest"
    strategy_cfg["nui_heartbeat_interval_m"] = int(nui_cfg.get("heartbeat_interval_m", 3))
    return strategy_cfg


def run_backtest_engine(
    strategy_path: str,
    config_class_path: str,
    strategy_config: dict[str, Any],
    bar_types: list[str],
    catalog_path: Path,
    start: str,
    end: str,
    log_level: str = "INFO",
    positions_out: list | None = None,
) -> Any:
    """
    Run a single backtest window using BacktestEngine directly.

    Correct ordering per NT docs:
      add_venue → add_instrument (each) → add_data → add_strategy → run → get_result
    """
    from decimal import Decimal

    from nautilus_trader.backtest.engine import BacktestEngine
    from nautilus_trader.backtest.models import FillModel
    from nautilus_trader.backtest.models import LatencyModel
    from nautilus_trader.backtest.models import MakerTakerFeeModel
    from nautilus_trader.config import BacktestEngineConfig
    from nautilus_trader.config import ImportableStrategyConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType
    from nautilus_trader.model.enums import OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Money
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    from nautilus_trader.trading.config import StrategyFactory

    initial_equity = float(strategy_config["initial_equity"])
    max_leverage = float(strategy_config["max_leverage"])

    engine_config = BacktestEngineConfig(
        logging=LoggingConfig(log_level=log_level, bypass_logging=False),
    )
    engine = BacktestEngine(config=engine_config)

    # Step 1: add venue
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(initial_equity, USDT)],
        default_leverage=Decimal(str(max_leverage)),
        fill_model=FillModel(
            prob_fill_on_limit=1.0,
            prob_slippage=0.0,
            random_seed=RANDOM_SEED,
        ),
        latency_model=LatencyModel(
            base_latency_nanos=0,
            insert_latency_nanos=0,
            update_latency_nanos=0,
            cancel_latency_nanos=0,
        ),
        fee_model=MakerTakerFeeModel(),
    )

    # Step 2: add instruments (BEFORE data — instruments must be in cache)
    catalog = ParquetDataCatalog(str(catalog_path))
    instruments = catalog.instruments(instrument_type=CryptoPerpetual)
    for instrument in instruments:
        engine.add_instrument(instrument)

    # Step 3: add bar data for the OOS window
    bars = catalog.bars(bar_types=bar_types, start=start, end=end)
    if bars:
        engine.add_data(bars)

    # Step 4: instantiate and add strategy
    importable_cfg = ImportableStrategyConfig(
        strategy_path=strategy_path,
        config_path=config_class_path,
        config=strategy_config,
    )
    strategy = StrategyFactory.create(importable_cfg)
    engine.add_strategy(strategy)

    # Step 5: run, extract positions, return result
    engine.run()

    # Extract closed positions before dispose() if caller requested it.
    # engine.cache.positions_closed() is only valid before dispose().
    if positions_out is not None:
        for pos in engine.cache.positions_closed():
            # Strip venue suffix: "BTCUSDT-PERP.BINANCE" → "BTCUSDT-PERP"
            raw_sym = pos.instrument_id.symbol.value  # e.g. "BTCUSDT-PERP"
            positions_out.append({
                "symbol":               raw_sym,
                "ts_opened":            pd.Timestamp(pos.ts_opened, unit="ns", tz="UTC"),
                "ts_closed":            pd.Timestamp(pos.ts_closed, unit="ns", tz="UTC"),
                "entry_price":          float(pos.avg_px_open),
                "exit_price":           float(pos.avg_px_close) if pos.avg_px_close else None,
                "realized_pnl":         float(pos.realized_pnl) if pos.realized_pnl is not None else None,
                "realized_return_pct":  float(pos.realized_return) * 100.0 if pos.realized_return is not None else None,
                "duration_h":           pos.duration_ns / 1e9 / 3600.0,
            })

    result = engine.get_result()
    engine.dispose()
    return result


def summarize_backtest_result(
    result: Any,
    start: str,
    end: str,
    universe: list[str],
    bar_types: list[str],
) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "universe_size": len(universe),
        "bar_types": bar_types,
        "elapsed_time": result.elapsed_time,
        "iterations": result.iterations,
        "total_events": result.total_events,
        "total_orders": result.total_orders,
        "total_positions": result.total_positions,
        "stats_pnls": result.stats_pnls,
        "stats_returns": result.stats_returns,
    }


def run_backtest(
    config_path: Path,
    catalog_path: Path,
    start: str,
    end: str,
    universe: list[str] | None = None,
    fixed_regime_state: str = "",
    fixed_regime_leverage: float = 0.0,
    funding_gate_contract: dict[str, dict[str, float]] | None = None,
    db_path_override: Path | None = None,
    funding_db_path_override: Path | None = None,
    output_json: Path | None = None,
    g9_mode: str = "rolling",
    g9_monthly_universes: dict | None = None,
    positions_out: list | None = None,
    g7_volume_sort: bool = False,
    min_history_months: int = 0,
) -> dict[str, Any]:

    raw_cfg = load_strategy_yaml(config_path)
    strategy_path = str(raw_cfg["strategy_path"])
    config_class_path = str(raw_cfg["config_path"])
    preload_end_ts_ns = _to_utc_ns(start)

    resolved_universe = list(universe or [])
    configured_universe = list((raw_cfg.get("strategy") or {}).get("universe") or [])
    if resolved_universe:
        resolved_universe = _normalize_universe(resolved_universe)
    elif configured_universe:
        resolved_universe = _normalize_universe(configured_universe)
    else:
        db_path = Path(str((raw_cfg.get("strategy") or {})["db_path"]))
        resolved_universe = discover_backtest_universe(db_path, preload_end_ts_ns)
    if not resolved_universe:
        raise ValueError("S1 backtest universe resolved to zero symbols")

    # RC1: minimum history age filter
    _min_months = min_history_months or int((raw_cfg.get("strategy") or {}).get("min_history_months", 0))
    if _min_months > 0:
        _db_path_for_filter = (
            db_path_override
            if db_path_override is not None
            else resolve_host_path(str((raw_cfg.get("strategy") or {})["db_path"]))
        )
        before_count = len(resolved_universe)
        resolved_universe = filter_symbols_by_history(
            symbols=resolved_universe,
            db_path=_db_path_for_filter,
            reference_date=start,
            min_history_months=_min_months,
        )
        print(f"[RC1] history filter ({_min_months}m): {before_count} → {len(resolved_universe)} symbols")
        if not resolved_universe:
            raise ValueError("S1 backtest universe resolved to zero symbols after history filter")

    requested_bar_types = build_requested_bar_types(resolved_universe)
    bar_types = require_catalog_bar_types(catalog_path, requested_bar_types)
    strategy_config = build_backtest_strategy_config(
        raw_cfg,
        resolved_universe,
        preload_end_ts_ns,
        fixed_regime_state=fixed_regime_state,
        fixed_regime_leverage=fixed_regime_leverage,
        funding_gate_contract=funding_gate_contract,
        db_path_override=db_path_override,
        funding_db_path_override=funding_db_path_override,
        g9_mode=g9_mode,
        g9_monthly_universes=g9_monthly_universes,
        g7_volume_sort=g7_volume_sort,
    )
    result = run_backtest_engine(
        strategy_path=strategy_path,
        config_class_path=config_class_path,
        strategy_config=strategy_config,
        bar_types=bar_types,
        catalog_path=catalog_path,
        start=start,
        end=end,
        positions_out=positions_out,
    )

    summary = summarize_backtest_result(result, start, end, resolved_universe, bar_types)
    if output_json is not None:
        output_json.parent.mkdir(parents=True, exist_ok=True)
        output_json.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary


def collect_methodology_symbols(runs: list[dict[str, Any]]) -> list[str]:
    symbols = sorted({symbol for run in runs for symbol in run["universe"]})
    return _normalize_universe(symbols)


def run_methodology_backtests(
    config_path: Path,
    catalog_path: Path,
    include_holdout: bool = False,
    window_labels: list[str] | None = None,
    output_dir: Path | None = None,
    g9_mode: str = "rolling",
) -> dict[str, Any]:
    raw_cfg = load_strategy_yaml(config_path)
    strategy_cfg = dict(raw_cfg.get("strategy") or {})
    wf_backtest, _ = _get_vbt_modules()
    db_path_override = Path(str(wf_backtest.DB_PATH))
    funding_db_path_override = resolve_host_path(str(strategy_cfg["funding_db_path"]))
    runs = prepare_methodology_runs(
        config_path=config_path,
        include_holdout=include_holdout,
        window_labels=window_labels,
    )

    # Dynamic universe: all symbols currently in the DB, not an IS-filtered subset.
    # G9 volume gate filters per-bar inside the strategy from rolling buffers.
    # Incremental catalog build: symbols already in catalog are skipped automatically.
    all_db_symbols = discover_all_db_symbols(db_path_override)
    build_catalog_for_symbols(
        db_path=db_path_override,
        catalog_path=catalog_path,
        symbols=all_db_symbols,
    )
    # Only subscribe to symbols that actually got imported into the catalog.
    catalog_symbols = filter_symbols_by_catalog(catalog_path, all_db_symbols)

    # For monthly mode: precompute once and reuse across all windows.
    g9_monthly_universes: dict | None = None
    if g9_mode == "monthly":
        print("[run_methodology_backtests] precomputing G9 monthly universes …")
        g9_monthly_universes = compute_g9_monthly_universes(db_path_override)
        print(f"[run_methodology_backtests] G9 monthly universes: {len(g9_monthly_universes)} months")

    min_history_months = int(strategy_cfg.get("min_history_months", 0))

    results: list[dict[str, Any]] = []
    for run in runs:
        label = str(run["label"])
        window_output = None
        if output_dir is not None:
            window_output = output_dir / f"{label.lower()}_nt.json"
        summary = run_backtest(
            config_path=config_path,
            catalog_path=catalog_path,
            start=str(run["oos_start"]),
            end=str(run["oos_end"]),
            universe=catalog_symbols,
            fixed_regime_state=str(run["fixed_regime_state"]),
            fixed_regime_leverage=float(run["fixed_regime_leverage"]),
            funding_gate_contract=dict(run["funding_gate_contract"]),
            db_path_override=db_path_override,
            funding_db_path_override=funding_db_path_override,
            output_json=window_output,
            g9_mode=g9_mode,
            g9_monthly_universes=g9_monthly_universes,
            min_history_months=min_history_months,
        )
        results.append({**run, "nt_summary": summary})

    payload = {
        "catalog_symbols": collect_methodology_symbols(runs),
        "windows": results,
    }
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "methodology_nt_summary.json").write_text(
            json.dumps(payload, indent=2, default=str),
            encoding="utf-8",
        )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the S1 NT-native backtest")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--catalog-path", required=True)
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--methodology", action="store_true")
    parser.add_argument("--include-holdout", action="store_true")
    parser.add_argument("--build-catalog", action="store_true")
    parser.add_argument("--window-label", action="append", dest="window_labels")
    parser.add_argument("--output-dir")
    parser.add_argument("--output-json")
    parser.add_argument(
        "--g9-mode",
        choices=["rolling", "monthly", "none"],
        default="rolling",
        help="G9 universe gate mode: rolling (per-bar 720-bar avg, default), "
             "monthly (reselect each calendar month), none (no G9 filter).",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    catalog_path = Path(args.catalog_path)
    output_dir = Path(args.output_dir) if args.output_dir else None
    g9_mode: str = args.g9_mode

    if args.methodology:
        runs = prepare_methodology_runs(
            config_path=config_path,
            include_holdout=args.include_holdout,
            window_labels=args.window_labels,
        )
        if args.build_catalog:
            wf_backtest, _ = _get_vbt_modules()
            db_path = Path(str(wf_backtest.DB_PATH))
            # Build from all DB symbols so the catalog reflects the full universe,
            # not just the IS-filtered windows. G9 filters dynamically per bar.
            all_db_symbols = discover_all_db_symbols(db_path)
            catalog_summary = build_catalog_for_symbols(
                db_path=db_path,
                catalog_path=catalog_path,
                symbols=all_db_symbols,
            )
            if output_dir is not None:
                output_dir.mkdir(parents=True, exist_ok=True)
                (output_dir / "catalog_build_summary.json").write_text(
                    json.dumps(catalog_summary, indent=2, default=str),
                    encoding="utf-8",
                )

        summary = run_methodology_backtests(
            config_path=config_path,
            catalog_path=catalog_path,
            include_holdout=args.include_holdout,
            window_labels=args.window_labels,
            output_dir=output_dir,
            g9_mode=g9_mode,
        )
    else:
        if not args.start or not args.end:
            raise ValueError("Single-window mode requires --start and --end")
        summary = run_backtest(
            config_path=config_path,
            catalog_path=catalog_path,
            start=args.start,
            end=args.end,
            output_json=Path(args.output_json) if args.output_json else None,
            g9_mode=g9_mode,
        )

    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
