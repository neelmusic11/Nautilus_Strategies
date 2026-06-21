from pathlib import Path
import inspect


ROOT = Path(__file__).resolve().parents[1]
STRATEGY = ROOT / "ElliotV5HO_5m_NT.py"
CONFIG = ROOT / "strategy_config.yaml"


def _source() -> str:
    return STRATEGY.read_text()


def test_s8_live_preload_is_pg_primary():
    src = _source()

    assert "preload_indicators_from_pg" in src
    assert "PG marketdata DSN required for live preload" in src
    assert "preload complete from PG" in src
    assert "if self.cfg.db_path:\n            self._preload_from_db()" not in src


def test_s8_sqlite_is_point_in_time_only():
    src = _source()

    assert "def _load_first_bar_ts_from_sqlite" in src
    assert "if self.cfg.preload_end_ts_ns and self.cfg.db_path:" in src
    assert "SQLite point-in-time preload" in src
    assert "[SL-04] preload failed" not in src


def test_s8_live_config_does_not_point_at_legacy_sqlite():
    text = CONFIG.read_text()

    assert 'db_path: ""' in text
    assert 'pg_marketdata_dsn: ""' in text
    assert "/mnt/data/master_data.sqlite" not in text


def test_s8_open_position_submits_with_hedging_position_id():
    from strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT import (
        ElliotV5HO_NT,
    )

    src = inspect.getsource(ElliotV5HO_NT._open_position)

    assert "build_hedging_position_id" in src
    assert "PositionSide.LONG" in src
    assert "position_id=pid" in src
