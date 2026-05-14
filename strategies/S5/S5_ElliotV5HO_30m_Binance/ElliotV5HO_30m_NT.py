"""ElliotV5HO_30m_NT — NautilusTrader port of SL-11 for slot S5.

Inheritance order matters (MRO is left-to-right):
  PositionMetadataMixin -> SLGateMixin -> DailyPnLKillMixin -> Strategy

Phase C1 status: T3 strategy class shell. on_bar logic + indicator wiring
arrive in T4/T6; cold-start preload + health gate in T7.
"""
import logging

from nautilus_trader.trading.strategy import Strategy

from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
    S5EntryMetadata,
)

log = logging.getLogger(__name__)


class ElliotV5HO_30m_NTStrategy(
    PositionMetadataMixin,
    SLGateMixin,
    DailyPnLKillMixin,
    Strategy,
):
    """SL-11 ElliotV5HO 30m strategy (long-only, futures HEDGING)."""

    _STATE_SCHEMA_VERSION: int = 1

    def _metadata_class(self) -> type:
        return S5EntryMetadata

    def __init__(self, config: ElliotV5HO_30m_NTConfig) -> None:
        super().__init__(config)
        self._cfg = config
        log.info(
            "[SL-11] init: %d symbols, startup=%d bars(30m), stop=%.1f%%, "
            "ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d daily_kill=%.1f%%",
            len(config.universe),
            config.startup_bars,
            config.stoploss * 100,
            config.ewo_high,
            config.ewo_low,
            config.rsi_buy,
            config.daily_kill_threshold * 100,
        )

    # Lifecycle stubs — implemented in T4/T6/T7.
    def on_start(self) -> None:
        super().on_start()

    def on_stop(self) -> None:
        super().on_stop()
