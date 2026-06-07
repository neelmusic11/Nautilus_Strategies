"""SL-08 RalliV1 indicator factory.

Per pair (5m bars):
  5 EMAs: buy (default 14), sell (default 24), 50, 100, 200
  HMA(50), SMA(9)
  3 RSIs (Wilder): 14, 4, 20  — RSI(4) is the rsi_fast filter, RSI(20) rsi_slow
  EWO(50, 200, divisor='prev_low')  — P7-F (2026-06-07) aligns LIVE with
    the canonical strategy_league NT-V3 backtest at research_NTC/
    strategy_league/strategies/RalliV1_NT.py:362 which computes
    ``(ema50 - ema200) / st.prev_low * 100`` using the PREVIOUS bar's low.
    Pre-P7-F LIVE used the current bar's low (single-bar lag divergence).

SLBT note: per-pair 1h is declared but unused (docstring line 6). BTC 1h is
consumed by SLGateMixin only (G1, S13/S14), no per-strategy informative
EMAs needed at port.
"""
from nautilus_trader.indicators.averages import (
    ExponentialMovingAverage,
    HullMovingAverage,
    MovingAverageType,
    SimpleMovingAverage,
)
from nautilus_trader.indicators.momentum import RelativeStrengthIndex

from strategies.shared.custom_indicators import EWO
from strategies.shared.indicator_health import IndicatorRegistry

from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig


def build_pair_indicators(cfg: RalliV1_NTConfig) -> dict:
    return {
        "ema_buy_5m": ExponentialMovingAverage(cfg.base_nb_candles_buy),
        "ema_sell_5m": ExponentialMovingAverage(cfg.base_nb_candles_sell),
        "ema_50_5m": ExponentialMovingAverage(50),
        "ema_100_5m": ExponentialMovingAverage(100),
        "ema_200_5m": ExponentialMovingAverage(200),
        "hma_50_5m": HullMovingAverage(50),
        "sma_9_5m": SimpleMovingAverage(9),
        "rsi_14_5m": RelativeStrengthIndex(14, ma_type=MovingAverageType.WILDER),
        "rsi_4_5m": RelativeStrengthIndex(4, ma_type=MovingAverageType.WILDER),
        "rsi_20_5m": RelativeStrengthIndex(20, ma_type=MovingAverageType.WILDER),
        "ewo_5m": EWO(short_period=50, long_period=200, divisor="prev_low"),
    }


def register_pair_with_registry(
    registry: IndicatorRegistry,
    symbol: str,
    cfg: RalliV1_NTConfig,
) -> dict:
    inds = build_pair_indicators(cfg)
    for name, ind in inds.items():
        registry.add(symbol=symbol, name=name, indicator=ind)
    return inds
