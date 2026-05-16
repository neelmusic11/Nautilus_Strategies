"""Tests for SL-11 Config + EntryMetadata dataclasses."""
import pytest


def test_config_imports_and_constructs_with_defaults():
    """The Config must be importable and constructible without args; every
    field has a sensible default."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    assert cfg.venue == "BINANCE"
    assert cfg.dry_run is True


def test_config_defaults_match_slbt_source():
    """Every SLBT-mapped param defaults to the value documented in
    ElliotV5HO_30m_NT.py:106-139 (and the docstring at lines 34-49). A
    regression here means the port has drifted from the validated backtest."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")

    # Core entry/exit params
    assert cfg.base_nb_candles_buy == 17
    assert cfg.base_nb_candles_sell == 39
    assert cfg.low_offset == 0.978
    assert cfg.vol_k == 0.02
    assert cfg.high_offset == 1.011
    assert cfg.ewo_high == 3.34
    assert cfg.ewo_low == -17.457
    assert cfg.rsi_buy == 60
    assert cfg.stoploss == 0.189
    assert cfg.startup_bars == 400

    # Trailing
    assert cfg.trailing_positive == 0.005
    assert cfg.trailing_offset == 0.03

    # ROI table
    assert cfg.roi_0 == 0.215
    assert cfg.roi_40 == 0.132
    assert cfg.roi_87 == 0.086
    assert cfg.roi_201 == 0.03

    # Time exit
    assert cfg.time_exit_bars == 24
    assert cfg.time_exit_profit == -0.01

    # Custom SL tighten
    assert cfg.custom_sl_bars == 5
    assert cfg.custom_sl_profit == 0.001
    assert cfg.custom_sl_value == 0.005

    # Health filters
    assert cfg.min_quote_vol_24h == 200_000.0
    assert cfg.max_atr_pct == 0.10
    assert cfg.max_candle_range_pct == 0.12


def test_config_carries_port_time_runtime_fields():
    """Port-time additions beyond SLBT Config: daily_kill, hard_floor,
    PositionId prefix for log_truth + nui_bridge.
    """
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    assert cfg.daily_kill_threshold == 0.08
    assert cfg.hard_floor_pct == 0.12
    assert cfg.position_id_prefix == "S5-E5HO30-"
    assert cfg.nui_strategy_id == "s5_elliotv5ho_30m_binance_nt"
    assert cfg.paper_mode is False


def test_config_carries_pg_sdk_bootstrap_fields():
    """Phase 3a PG-1 (SLBT_GATE3_REMEDIATION_2026-05-15.md §5.2 → §5.1):
    SDK bootstrap via L3 `init_nui_and_pg` requires these cfg fields
    on top of the already-present `nui_strategy_id`:

      - `pg_dsn`              — PgTradeWriter connection string
      - `pg_marketdata_dsn`   — pg_cold_start_preload connection string
      - `nui_display_name`    — operator-friendly label
      - `nui_version`         — schema version reported to NUI dashboard
      - `heartbeat_interval_secs` — heartbeat timer cadence (0 falls back
        to 180 per Phase 1.6 audit guarantee)

    All defaults are safe placeholders so existing tests/backtests that
    construct the config without supplying secrets continue to pass; the
    real values get injected by the strategy container's compose overlay
    (POSTGRES_DSN_FILE secret + NAUTILUS_UI_STRATEGY_ID env).
    """
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")

    # Already present (regression guard)
    assert cfg.nui_strategy_id == "s5_elliotv5ho_30m_binance_nt"

    # New for PG-1
    assert hasattr(cfg, "pg_dsn"), (
        "pg_dsn missing — required by PgTradeWriter / init_nui_and_pg"
    )
    assert cfg.pg_dsn == "", "pg_dsn default must be empty string"
    assert hasattr(cfg, "pg_marketdata_dsn"), (
        "pg_marketdata_dsn missing — required by preload_indicators_from_pg"
    )
    assert cfg.pg_marketdata_dsn == "", (
        "pg_marketdata_dsn default must be empty string"
    )
    assert cfg.nui_display_name == "S5 ElliotV5HO 30m", (
        "nui_display_name must be operator-friendly label"
    )
    assert cfg.nui_version == "1.0.0", "nui_version must be SemVer string"
    assert cfg.heartbeat_interval_secs == 180, (
        "heartbeat_interval_secs default must be 180s per Phase 1.6 contract"
    )


def test_config_is_frozen_pydantic_dataclass():
    """StrategyConfig with frozen=True forbids field reassignment after construction."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    with pytest.raises(Exception):
        cfg.ewo_high = 99.0   # type: ignore[misc]


def test_entry_metadata_round_trips_through_to_dict_from_dict():
    """Per-position metadata persists across container restart via NT
    on_save/on_load."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        S5EntryMetadata,
    )

    m1 = S5EntryMetadata(
        entry_tag="entry_1",
        peak_price=1.234,
        size_usdt=100.0,
        entry_bar_count=42,
    )
    snapshot = m1.to_dict()
    m2 = S5EntryMetadata.from_dict(snapshot)
    assert m2.entry_tag == m1.entry_tag
    assert m2.peak_price == m1.peak_price
    assert m2.size_usdt == m1.size_usdt
    assert m2.entry_bar_count == m1.entry_bar_count


def test_strategy_class_imports_and_inherits_required_mixins():
    """Class must inherit (PositionMetadataMixin, SLGateMixin,
    DailyPnLKillMixin, Strategy) in that MRO order so that:
      - PositionMetadataMixin's on_save/on_load run first
      - SLGateMixin entry-block layer above the strategy's signal logic
      - DailyPnLKillMixin daily-DD layer
      - Strategy is the NT base
    """
    from nautilus_trader.trading.strategy import Strategy

    from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
    from strategies.shared.position_metadata_mixin import PositionMetadataMixin
    from strategies.shared.sl_gate_mixin import SLGateMixin
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    assert issubclass(ElliotV5HO_30m_NTStrategy, PositionMetadataMixin)
    assert issubclass(ElliotV5HO_30m_NTStrategy, SLGateMixin)
    assert issubclass(ElliotV5HO_30m_NTStrategy, DailyPnLKillMixin)
    assert issubclass(ElliotV5HO_30m_NTStrategy, Strategy)


def test_strategy_metadata_class_returns_s5_entry_metadata():
    """PositionMetadataMixin uses _metadata_class() to know the dataclass
    type when reconstructing state."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        S5EntryMetadata,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    assert ElliotV5HO_30m_NTStrategy._metadata_class is not None
    # _metadata_class is a method but we can inspect its return via class-level
    # introspection: call it on a sentinel-built instance.
    # NT Strategy __init__ requires a real engine, so we sidestep by reading the
    # method's source/return via __get__ binding.
    bound = ElliotV5HO_30m_NTStrategy._metadata_class
    # Build a tiny throwaway instance: bypass __init__ since we just want the
    # method return value.
    inst = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    assert inst._metadata_class() is S5EntryMetadata
