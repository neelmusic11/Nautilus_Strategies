from __future__ import annotations

import importlib.util
import sqlite3
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
S1_PY = ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "VisionDonchianV1_NT.py"
S1_BACKTEST_PY = ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "s1_backtest_run.py"


def _load_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _sqlite_candles_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(
            """
            CREATE TABLE candles (
                symbol TEXT,
                venue TEXT,
                timeframe TEXT,
                ts_ns INTEGER,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume REAL
            )
            """
        )
        rows = [
            ("BTC", "BINANCE", "1h", 10, 100.0, 101.0, 99.0, 100.0, 10.0),
            ("BTC", "BINANCE", "1h", 20, 101.0, 102.0, 100.0, 101.0, 11.0),
            ("BTC", "BINANCE", "1h", 30, 102.0, 103.0, 101.0, 102.0, 12.0),
            ("BTC", "BINANCE", "1h", 40, 103.0, 104.0, 102.0, 103.0, 13.0),
            ("ETH", "BINANCE", "1h", 50, 200.0, 201.0, 199.0, 200.0, 20.0),
        ]
        con.executemany("INSERT INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        con.commit()
    finally:
        con.close()


def _sqlite_funding_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(
            """
            CREATE TABLE funding_rates (
                symbol TEXT,
                ts_ns INTEGER,
                rate REAL
            )
            """
        )
        rows = [
            ("BTC", 10, 0.0010),
            ("BTC", 20, 0.0020),
            ("BTC", 30, 0.0030),
            ("BTC", 40, 0.0040),
        ]
        con.executemany("INSERT INTO funding_rates VALUES (?, ?, ?)", rows)
        con.commit()
    finally:
        con.close()


def _strategy_stub(module, db_path: Path, funding_db_path: Path, preload_end_ts_ns: int):
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(
        db_path=str(db_path),
        funding_db_path=str(funding_db_path),
        funding_rolling_win=2,
        preload_end_ts_ns=preload_end_ts_ns,
        regime_atr_hist_bars=2,
        regime_atr_bars=1,
        atr_len=2,
    )
    strategy._bar_types = {"BTC": object()}
    strategy._close_buffers = {"BTC": deque()}
    strategy._high_buffers = {"BTC": deque()}
    strategy._low_buffers = {"BTC": deque()}
    strategy._volume_buffers = {"BTC": deque()}
    strategy._ts_buffers = {"BTC": deque()}
    strategy._atr_state = {"BTC": float("nan")}
    strategy._atr_count = {"BTC": 0}
    strategy._funding_states = {}
    strategy._funding_loaded = False
    strategy._update_wilder_atr = (
        lambda sym, tr: module.VisionDonchianV1_NTStrategy._update_wilder_atr(strategy, sym, tr)
    )
    strategy._advance_funding_state = (
        lambda fs, bar_ts_ns: module.VisionDonchianV1_NTStrategy._advance_funding_state(
            strategy, fs, bar_ts_ns,
        )
    )
    return strategy


def test_s1_g9_rolling_volume_gate_uses_buffer():
    """_passes_volume_gate() uses rolling buffer regardless of g9_mode (mode dispatch is in on_bar)."""
    module = _load_module("s1_backtest_fixed_window_universe", S1_PY)
    strategy = SimpleNamespace()
    # Each bar: close=50_000, volume=1000 → hourly notional=50M → daily=1.2B → passes 1M threshold
    high_notional = 50_000.0 * 1_000.0 * 24  # 1.2B daily avg
    strategy._cfg = SimpleNamespace(
        g9_mode="rolling",
        universe=("BTC", "ETH"),
        volume_lookback_days=30,
        min_daily_notional_usdt=1_000_000.0,
    )
    # 145 bars (>= min_periods=144) of high-notional data — should pass
    strategy._volume_buffers = {"ETH": deque([1_000.0] * 145)}
    strategy._close_buffers = {"ETH": deque([50_000.0] * 145)}
    assert module.VisionDonchianV1_NTStrategy._passes_volume_gate(strategy, "ETH", 50_000.0) is True

    # Only 1 bar in buffer — below min_periods=144 → should fail
    strategy._volume_buffers = {"SOL": deque([1_000.0])}
    strategy._close_buffers = {"SOL": deque([50_000.0])}
    assert module.VisionDonchianV1_NTStrategy._passes_volume_gate(strategy, "SOL", 50_000.0) is False

    # Symbol with no buffer at all → should fail
    strategy._volume_buffers = {}
    strategy._close_buffers = {}
    assert module.VisionDonchianV1_NTStrategy._passes_volume_gate(strategy, "DOGE", 1.0) is False


def test_s1_fixed_window_regime_keeps_leverage_pinned():
    module = _load_module("s1_backtest_fixed_window_regime", S1_PY)
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(
        fixed_regime_state="A",
        fixed_regime_leverage=3.0,
        regime_sma_bars=2,
        regime_atr_hist_bars=2,
        regime_atr_bars=1,
        regime_vol_threshold=0.40,
        leverage_a=3.0,
        leverage_b=2.0,
        leverage_c=1.5,
        leverage_d=1.0,
        max_leverage=3.0,
    )
    strategy._close_buffers = {"BTC": deque([10.0, 9.0, 8.0])}
    strategy._high_buffers = {"BTC": deque([10.5, 9.5, 8.5])}
    strategy._low_buffers = {"BTC": deque([9.5, 8.5, 7.5])}
    strategy._regime_state = "D"
    strategy._regime_leverage = 1.0
    strategy._btc_is_bull = False

    module.VisionDonchianV1_NTStrategy._compute_regime(strategy)

    assert strategy._regime_state == "A"
    assert strategy._regime_leverage == 3.0


def test_s1_funding_gate_uses_is_calibrated_thresholds_when_provided():
    module = _load_module("s1_backtest_fixed_funding_thresholds", S1_PY)
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(
        funding_pct=0.99,
        funding_tight_pct=0.95,
        funding_persist=6,
    )
    strategy._funding_loaded = True
    strategy._funding_states = {
        "ETH": module.FundingState(
            rates=deque([0.0010, 0.0020, 0.0030]),
            persist_counter=0,
            pct99=0.0100,
            pct95=0.0090,
            is_median=0.0010,
        ),
    }

    blocked = module.VisionDonchianV1_NTStrategy._is_funding_crowded(strategy, "ETH")

    assert blocked is False


def test_s1_historical_warmup_respects_preload_end_ts_ns(tmp_path: Path):
    module = _load_module("s1_backtest_cutoff_history", S1_PY)
    db_path = tmp_path / "candles.sqlite"
    _sqlite_candles_db(db_path)
    strategy = _strategy_stub(module, db_path=db_path, funding_db_path=db_path, preload_end_ts_ns=35)

    module.VisionDonchianV1_NTStrategy._load_historical_data(strategy)

    loaded_ts = [int(ts.value) for ts in strategy._ts_buffers["BTC"]]
    assert loaded_ts == [10, 20, 30]
    assert list(strategy._close_buffers["BTC"]) == [100.0, 101.0, 102.0]


def test_s1_funding_preload_respects_preload_end_ts_ns_and_advances_with_bar_time(tmp_path: Path):
    module = _load_module("s1_backtest_cutoff_funding", S1_PY)
    db_path = tmp_path / "candles.sqlite"
    funding_db_path = tmp_path / "funding.sqlite"
    _sqlite_candles_db(db_path)
    _sqlite_funding_db(funding_db_path)
    strategy = _strategy_stub(module, db_path=db_path, funding_db_path=funding_db_path, preload_end_ts_ns=25)

    module.VisionDonchianV1_NTStrategy._load_funding_rates(strategy)

    state = strategy._funding_states["BTC"]
    assert list(state.rates) == [0.0010, 0.0020]
    assert state.future_ts_ns == [30, 40]
    assert state.future_rates == [0.0030, 0.0040]

    module.VisionDonchianV1_NTStrategy._is_funding_crowded(
        strategy,
        "BTC",
        pd.Timestamp(35, unit="ns", tz="UTC"),
    )
    assert list(state.rates) == [0.0020, 0.0030]

    module.VisionDonchianV1_NTStrategy._is_funding_crowded(
        strategy,
        "BTC",
        pd.Timestamp(45, unit="ns", tz="UTC"),
    )
    assert list(state.rates) == [0.0030, 0.0040]


def test_s1_backtest_runner_builds_strategy_config_contract(tmp_path: Path):
    """build_backtest_strategy_config produces the keys expected by run_backtest_engine."""
    module = _load_module("s1_backtest_runner_contract", S1_BACKTEST_PY)

    cfg = module.build_backtest_strategy_config(
        raw_cfg={
            "strategy": {
                "initial_equity": 4000.0,
                "max_leverage": 3.0,
                "fee": 0.0005,
                "timeframe": "1h",
                "venue": "binance",
            },
            "nt": {"oms_type": "HEDGING"},
            "nui": {
                "display_name": "VisionDonchian V1 (NT)",
                "version": "1.0.0",
                "heartbeat_interval_m": 3,
            },
        },
        universe=["BTC", "ETH"],
        preload_end_ts_ns=123456789,
        g9_mode="rolling",
    )

    # Execution-engine contract: these keys must be present and correct
    assert cfg["dry_run"] is False
    assert cfg["universe"] == ["BTC", "ETH"]
    assert cfg["preload_end_ts_ns"] == 123456789
    assert cfg["initial_equity"] == 4000.0
    assert cfg["max_leverage"] == 3.0
    assert cfg["g9_mode"] == "rolling"
    assert cfg["oms_type"] == "HEDGING"
    assert cfg["nui_mode"] == "backtest"


def test_s1_backtest_runner_builds_strategy_config_with_explicit_universe_and_cutoff():
    module = _load_module("s1_backtest_runner_strategy_cfg", S1_BACKTEST_PY)

    cfg = module.build_backtest_strategy_config(
        raw_cfg={
            "strategy": {
                "initial_equity": 4000.0,
                "max_leverage": 3.0,
                "fee": 0.0005,
                "timeframe": "1h",
                "venue": "binance",
            },
            "nt": {"oms_type": "HEDGING"},
            "nui": {
                "display_name": "VisionDonchian V1 (NT)",
                "version": "1.0.0",
                "heartbeat_interval_m": 3,
            },
        },
        universe=["BTC", "ETH"],
        preload_end_ts_ns=987654321,
    )

    assert cfg["dry_run"] is False
    assert cfg["universe"] == ["BTC", "ETH"]
    assert cfg["preload_end_ts_ns"] == 987654321
    assert cfg["nui_mode"] == "backtest"
    assert cfg["oms_type"] == "HEDGING"


def test_s1_backtest_runner_builds_strategy_config_with_fixed_window_contract():
    module = _load_module("s1_backtest_runner_fixed_window_cfg", S1_BACKTEST_PY)

    cfg = module.build_backtest_strategy_config(
        raw_cfg={
            "strategy": {
                "initial_equity": 4000.0,
                "max_leverage": 3.0,
                "fee": 0.0005,
                "timeframe": "1h",
                "venue": "binance",
            },
            "nt": {"oms_type": "HEDGING"},
            "nui": {
                "display_name": "VisionDonchian V1 (NT)",
                "version": "1.0.0",
                "heartbeat_interval_m": 3,
            },
        },
        universe=["BTC", "ETH"],
        preload_end_ts_ns=987654321,
        fixed_regime_state="B",
        fixed_regime_leverage=2.0,
        funding_gate_contract={
            "ETH": {"pct99": 0.01, "pct95": 0.009, "is_median": 0.001},
        },
    )

    assert cfg["g9_mode"] == "rolling"
    assert cfg["fixed_regime_state"] == "B"
    assert cfg["fixed_regime_leverage"] == 2.0
    assert cfg["funding_gate_contract"] == {
        "ETH": {"pct99": 0.01, "pct95": 0.009, "is_median": 0.001},
    }


def test_s1_backtest_runner_builds_is_calibrated_funding_contract(tmp_path: Path):
    module = _load_module("s1_backtest_runner_funding_contract", S1_BACKTEST_PY)
    funding_db_path = tmp_path / "funding.sqlite"
    _sqlite_funding_db(funding_db_path)

    close_index = pd.to_datetime([10, 20, 30, 40], unit="ns", utc=True)
    close_df = pd.DataFrame({"BTC": [100.0, 101.0, 102.0, 103.0]}, index=close_index)

    contract = module.build_funding_gate_contract(
        close_df=close_df,
        funding_db_path=funding_db_path,
        universe=["BTC", "ETH"],
        is_start="1970-01-01 00:00:00.000000010+00:00",
        is_end="1970-01-01 00:00:00.000000030+00:00",
        funding_pct=0.99,
        funding_tight_pct=0.95,
    )

    assert "BTC" in contract
    assert "ETH" not in contract
    assert contract["BTC"]["is_median"] == 0.0020
    assert contract["BTC"]["pct99"] > contract["BTC"]["pct95"]
