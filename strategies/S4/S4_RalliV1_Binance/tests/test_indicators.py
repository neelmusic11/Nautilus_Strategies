"""Tests for SL-08 indicator factory."""
import pytest


def test_build_pair_indicators_returns_full_set():
    """SL-08 per pair: 5 EMAs (buy/sell/50/100/200) + HMA(50) + SMA(9) +
    3 RSIs (14, 4, 20) + EWO(prev_low-divisor) = 10 NT-core + 1 custom.
    Divisor changed from "low" to "prev_low" per P7-F (2026-06-07)."""
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    inds = build_pair_indicators(cfg)
    assert set(inds.keys()) == {
        "ema_buy_5m", "ema_sell_5m", "ema_50_5m", "ema_100_5m", "ema_200_5m",
        "hma_50_5m", "sma_9_5m",
        "rsi_14_5m", "rsi_4_5m", "rsi_20_5m",
        "ewo_5m",
    }


def test_build_pair_indicators_uses_config_periods_for_ema_buy_sell():
    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = RalliV1_NTConfig(strategy_id="S4-test",
                            base_nb_candles_buy=21,
                            base_nb_candles_sell=44)
    inds = build_pair_indicators(cfg)
    assert inds["ema_buy_5m"].period == 21
    assert inds["ema_sell_5m"].period == 44


def test_build_pair_indicators_uses_prev_low_divisor_ewo():
    """SL-08 EWO MUST use divisor='prev_low' to match the canonical
    strategy_league NT-V3 backtest at research_NTC/strategy_league/
    strategies/RalliV1_NT.py:392 which computes
    ``(ema50 - ema200) / st.prev_low * 100`` using the PREVIOUS bar's low.

    P7-F (2026-06-07) changed this from divisor='low' (current bar's low).
    See fleet-audit-sweep handover §3.2 for the original divergence finding.
    """
    from strategies.shared.custom_indicators import EWO

    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        build_pair_indicators,
    )

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    inds = build_pair_indicators(cfg)
    assert isinstance(inds["ewo_5m"], EWO)
    assert inds["ewo_5m"]._divisor == "prev_low"


def test_register_pair_with_registry_adds_all_under_symbol():
    from strategies.shared.indicator_health import IndicatorRegistry

    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        register_pair_with_registry,
    )

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    reg = IndicatorRegistry()
    inds = register_pair_with_registry(reg, "BTCUSDT", cfg)
    names = sorted(name for sym, name, _ in reg.items() if sym == "BTCUSDT")
    assert names == sorted(inds.keys())
    assert len(names) == 11   # 5 EMA + HMA + SMA + 3 RSI + EWO


def test_register_pair_is_idempotent():
    from strategies.shared.indicator_health import IndicatorRegistry

    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        register_pair_with_registry,
    )

    cfg = RalliV1_NTConfig(strategy_id="S4-test")
    reg = IndicatorRegistry()
    register_pair_with_registry(reg, "BTCUSDT", cfg)
    register_pair_with_registry(reg, "BTCUSDT", cfg)
    names = [name for sym, name, _ in reg.items() if sym == "BTCUSDT"]
    assert len(names) == 11
