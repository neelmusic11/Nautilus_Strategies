"""Tests for SL-08 RalliV1 Config + EntryMetadata."""
import pytest


def test_config_imports_and_constructs_with_defaults():
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    assert cfg.venue == "BINANCE"
    assert cfg.dry_run is True


def test_config_defaults_match_slbt_source():
    """SLBT RalliV1_NT.py:100-152 verbatim."""
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    assert cfg.startup_bars == 200
    assert cfg.base_nb_candles_buy == 14
    assert cfg.base_nb_candles_sell == 24
    assert cfg.low_offset == 0.975
    assert cfg.low_offset_2 == 0.955
    assert cfg.high_offset == 0.991
    assert cfg.high_offset_2 == 0.997
    assert cfg.ewo_high == 2.327
    assert cfg.ewo_high_2 == -2.327
    assert cfg.ewo_low == -20.988
    assert cfg.rsi_buy == 60
    assert cfg.rsi_buy_2 == 45
    assert cfg.stoploss == 0.30


def test_config_roi_tiers_match_fix_sl08_a():
    """FIX-SL08-A in SLBT source (lines 326-346):
       {0: 0.04, 40: 0.032, 87: 0.018, 201: 0.0}
    Per 5m bars: 40 bars=200min, 87=435min, 201=1005min."""
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    assert cfg.roi_0 == 0.04
    assert cfg.roi_40 == 0.032
    assert cfg.roi_87 == 0.018
    assert cfg.roi_201 == 0.0


def test_config_custom_sl_matches_fix_sl08_b():
    """FIX-SL08-B (SLBT lines 309-313): tighten to -0.5% after 28 5m-bars
    (140min) if profit < 0.1%."""
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    assert cfg.custom_sl_bars == 28
    assert cfg.custom_sl_profit == 0.001
    assert cfg.custom_sl_value == 0.005


def test_config_carries_port_time_runtime_fields():
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    assert cfg.daily_kill_threshold == 0.08
    assert cfg.hard_floor_pct == 0.12
    assert cfg.position_id_prefix == "S4-RALLI-"
    assert cfg.nui_strategy_id == "s4_ralli_v1_binance_nt"
    assert cfg.paper_mode is False


def test_entry_metadata_round_trips_through_to_dict_from_dict():
    from strategies.S4.S4_RalliV1_Binance.core.config import S4EntryMetadata

    m1 = S4EntryMetadata(entry_tag="A1", entry_price=1.234,
                          size_usdt=100.0, entry_bar_count=42)
    snapshot = m1.to_dict()
    m2 = S4EntryMetadata.from_dict(snapshot)
    assert m2.entry_tag == m1.entry_tag
    assert m2.entry_price == m1.entry_price
    assert m2.size_usdt == m1.size_usdt
    assert m2.entry_bar_count == m1.entry_bar_count


def test_strategy_class_inherits_forwarders_not_mixins():
    """BP-004: S4 migrated off the v1 mixins (retired to /retired) to the
    service-binding forwarder mixins. It must inherit the forwarders + Strategy
    and declare the composed-service marker — and must NOT inherit any v1 mixin."""
    from nautilus_trader.trading.strategy import Strategy

    from strategies.shared.services.forwarders import (
        OrderEventLogForwarder,
        PositionMetadataForwarder,
        RiskGateForwarder,
    )
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy

    assert issubclass(RalliV1_NTStrategy, PositionMetadataForwarder)
    assert issubclass(RalliV1_NTStrategy, OrderEventLogForwarder)
    assert issubclass(RalliV1_NTStrategy, RiskGateForwarder)
    assert issubclass(RalliV1_NTStrategy, Strategy)
    assert getattr(RalliV1_NTStrategy, "_NTV3_COMPOSED_SERVICES", None)
    mro_names = {c.__name__ for c in RalliV1_NTStrategy.__mro__}
    assert not (mro_names & {
        "PositionMetadataMixin", "SLGateMixin", "DailyPnLKillMixin",
        "OrderLifecycleMixin",
    })
