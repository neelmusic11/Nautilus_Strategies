"""RalliV1_NT — NautilusTrader port of SL-08 for slot S4.

Inheritance order (MRO left-to-right):
  PositionMetadataMixin -> SLGateMixin -> DailyPnLKillMixin -> Strategy

Phase C2 status: T3 strategy class shell. on_bar logic + indicator wiring
arrive in T4/T6; cold-start preload + health gate in T7.
"""
import logging

from nautilus_trader.trading.strategy import Strategy

from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin

from strategies.S4.S4_RalliV1_Binance.core.config import (
    RalliV1_NTConfig,
    S4EntryMetadata,
)

log = logging.getLogger(__name__)


class RalliV1_NTStrategy(
    PositionMetadataMixin,
    SLGateMixin,
    DailyPnLKillMixin,
    Strategy,
):
    """SL-08 RalliV1 strategy (long-only 5m, futures HEDGING)."""

    _STATE_SCHEMA_VERSION: int = 1

    def _metadata_class(self) -> type:
        return S4EntryMetadata

    def __init__(self, config: RalliV1_NTConfig) -> None:
        super().__init__(config)
        self.cfg = config
        log.info(
            "[SL-08] init: %d symbols, startup=%d bars(5m), stop=%.1f%%, "
            "ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d daily_kill=%.1f%%",
            len(config.universe),
            config.startup_bars,
            config.stoploss * 100,
            config.ewo_high,
            config.ewo_low,
            config.rsi_buy,
            config.daily_kill_threshold * 100,
        )

    def on_start(self) -> None:
        super().on_start()

    def on_stop(self) -> None:
        super().on_stop()
