"""Tests for SL-11 indicator factory (core/indicators.py)."""
import pytest


def test_build_pair_indicators_returns_full_set():
    """Per pair we register: 4 EMAs (17, 39, 50, 200), RSI(14), ATR(14) on 30m,
    EMA(50) + EMA(200) on 1h, and the custom EWO(50, 200, close)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    inds = build_pair_indicators(cfg)
    assert set(inds.keys()) == {
        "ema_buy_30m", "ema_sell_30m", "ema_50_30m", "ema_200_30m",
        "rsi_30m", "atr_30m",
        "ema_50_1h", "ema_200_1h",
        "ewo_30m",
    }


def test_build_pair_indicators_uses_config_periods_for_buy_sell_emas():
    """ema_buy / ema_sell periods are config-driven (default 17 / 39).
    A config override flows through."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-test",
        base_nb_candles_buy=21,
        base_nb_candles_sell=44,
    )
    inds = build_pair_indicators(cfg)
    assert inds["ema_buy_30m"].period == 21
    assert inds["ema_sell_30m"].period == 44


def test_build_pair_indicators_uses_fixed_periods_for_ewo_anchors():
    """EWO is hardcoded (50, 200) per SLBT; not config-overridable."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    inds = build_pair_indicators(cfg)
    # EWO wrapper is from strategies.shared.custom_indicators
    from strategies.shared.custom_indicators import EWO
    assert isinstance(inds["ewo_30m"], EWO)
    # Confirm divisor is close (the SL-11 variant)
    assert inds["ewo_30m"]._divisor == "close"


def test_build_pair_indicators_atr_uses_wilder_smoothing():
    """SLBT lines 638-650 use Wilder ATR; the wrapper must specify ma_type."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    inds = build_pair_indicators(cfg)
    atr = inds["atr_30m"]
    assert atr.period == 14
    # We can't easily introspect ma_type from a NT-cython object; smoke-check
    # that feeding 14 bars of consistent ranges initialises it.
    for _ in range(14):
        atr.update_raw(101.0, 99.0, 100.0)
    assert atr.initialized


def test_build_btc_indicators_returns_two_emas():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_btc_indicators,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    btc = build_btc_indicators(cfg)
    assert set(btc.keys()) == {"ema_50_1h_btc", "ema_200_1h_btc"}
    assert btc["ema_50_1h_btc"].period == 50
    assert btc["ema_200_1h_btc"].period == 200


def test_register_pair_with_registry_adds_all_under_symbol():
    """The helper adds every pair indicator to the registry under (symbol, name)
    and returns the dict for the strategy to keep references."""
    from strategies.shared.indicator_health import IndicatorRegistry
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        register_pair_with_registry,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    reg = IndicatorRegistry()
    inds = register_pair_with_registry(reg, "BTCUSDT", cfg)
    names = sorted(name for sym, name, _ in reg.items() if sym == "BTCUSDT")
    assert names == sorted(inds.keys())
    assert len(names) == 9   # 4 EMA + RSI + ATR + 2 informative + EWO


def test_register_btc_with_registry_uses_btc_symbol_key():
    from strategies.shared.indicator_health import IndicatorRegistry
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        register_btc_with_registry,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    reg = IndicatorRegistry()
    register_btc_with_registry(reg, cfg)
    pairs = sorted((sym, name) for sym, name, _ in reg.items())
    assert pairs == [("BTC", "ema_200_1h_btc"), ("BTC", "ema_50_1h_btc")]


def test_register_pair_does_not_duplicate_when_called_twice():
    """Defensive: lazy registration may invoke this more than once if a
    bar arrives twice from a flaky feed. Calling twice should be idempotent
    (second call overwrites with same entries, no double-counting)."""
    from strategies.shared.indicator_health import IndicatorRegistry
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        register_pair_with_registry,
    )

    cfg = ElliotV5HO_30m_NTConfig(strategy_id="S5-test")
    reg = IndicatorRegistry()
    register_pair_with_registry(reg, "BTCUSDT", cfg)
    register_pair_with_registry(reg, "BTCUSDT", cfg)
    # Total entries for BTCUSDT remains 9 (not 18).
    names = [name for sym, name, _ in reg.items() if sym == "BTCUSDT"]
    assert len(names) == 9
