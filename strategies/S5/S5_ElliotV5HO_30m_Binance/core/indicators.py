"""SL-11 indicator factory.

Builds the per-pair and BTC indicator stacks and registers them with the
shared IndicatorRegistry (C0.3) so the health gate + cold-start preload can
manage them uniformly. Returned dicts let the strategy keep direct refs for
fast read paths inside on_bar.
"""
from nautilus_trader.indicators.averages import (
    ExponentialMovingAverage,
    MovingAverageType,
)
from nautilus_trader.indicators.momentum import RelativeStrengthIndex
from nautilus_trader.indicators.volatility import AverageTrueRange

from strategies.shared.custom_indicators import EWO
from strategies.shared.indicator_health import IndicatorRegistry

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
)


def build_pair_indicators(cfg: ElliotV5HO_30m_NTConfig) -> dict:
    """Per pair: 4 EMAs (buy/sell/50/200) + RSI(14, Wilder) + ATR(14, Wilder)
    on 30m bars, plus EMA(50) + EMA(200) on 1h bars (informative trend
    filter), plus our custom EWO(50, 200, close)."""
    return {
        "ema_buy_30m": ExponentialMovingAverage(cfg.base_nb_candles_buy),
        "ema_sell_30m": ExponentialMovingAverage(cfg.base_nb_candles_sell),
        "ema_50_30m": ExponentialMovingAverage(50),
        "ema_200_30m": ExponentialMovingAverage(200),
        "rsi_30m": RelativeStrengthIndex(14, ma_type=MovingAverageType.WILDER),
        "atr_30m": AverageTrueRange(14, ma_type=MovingAverageType.WILDER),
        "ema_50_1h": ExponentialMovingAverage(50),
        "ema_200_1h": ExponentialMovingAverage(200),
        "ewo_30m": EWO(short_period=50, long_period=200, divisor="close"),
    }


def build_btc_indicators(cfg: ElliotV5HO_30m_NTConfig) -> dict:
    """BTC 1h informative — used by Entry 2 (close < EMA(17)*dyn AND ewo < -17.457
    AND ema50_1h>ema200_1h AND btc_ema50_1h>btc_ema200_1h)."""
    return {
        "ema_50_1h_btc": ExponentialMovingAverage(50),
        "ema_200_1h_btc": ExponentialMovingAverage(200),
    }


def register_pair_with_registry(
    registry: IndicatorRegistry,
    symbol: str,
    cfg: ElliotV5HO_30m_NTConfig,
) -> dict:
    """Build pair indicators and register them all under `symbol`. Calling
    twice is idempotent (registry.add overwrites the same key)."""
    inds = build_pair_indicators(cfg)
    for name, ind in inds.items():
        registry.add(symbol=symbol, name=name, indicator=ind)
    return inds


def register_btc_with_registry(
    registry: IndicatorRegistry,
    cfg: ElliotV5HO_30m_NTConfig,
) -> dict:
    """Register the BTC informative stack under symbol 'BTC'."""
    inds = build_btc_indicators(cfg)
    for name, ind in inds.items():
        registry.add(symbol="BTC", name=name, indicator=ind)
    return inds
