"""RR-W1-006 / NT-B7: Halt detection gate for strategy startup.

Checks if the NT RiskEngine is in HALTED state before the strategy
begins bar processing. If halted, the strategy should log a warning
and skip new entries until the state is resolved.

Usage in strategy on_start()::

    from strategies.shared.halt_detection_gate import check_halt_on_start

    def on_start(self):
        super().on_start()
        halted = check_halt_on_start(self)
        if halted:
            self.log.warning("Starting in HALTED state — entries blocked")

The gate also provides a subscription helper so strategies can react
to TradingStateChanged events in real time::

    from strategies.shared.halt_detection_gate import subscribe_trading_state

    def on_start(self):
        subscribe_trading_state(self, self._on_trading_state_changed)

    def _on_trading_state_changed(self, event):
        self.log.warning(f"Trading state changed: {event}")

NT core refs:
  - TradingStateChanged:   common/messages.pyx
  - events.risk topic:     risk/engine.pyx:258
  - RiskEngine states:     ACTIVE, REDUCING, HALTED
"""
from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger(__name__)


def check_halt_on_start(strategy: Any) -> bool:
    """Check if the RiskEngine is HALTED at strategy startup.

    Queries the circuit_breaker module (which holds the engine binding).
    Falls back to False if not bound (dry-run, tests).

    Parameters
    ----------
    strategy : Strategy
        The strategy instance (used for logging context).

    Returns
    -------
    bool
        True if trading is currently HALTED.
    """
    from strategies.shared.circuit_breaker import is_halted, is_reducing

    if is_halted():
        log.critical(
            "[halt_gate] %s starting with RiskEngine HALTED — "
            "all new orders will be denied until resumed",
            type(strategy).__name__,
        )
        return True

    if is_reducing():
        log.warning(
            "[halt_gate] %s starting with RiskEngine REDUCING — "
            "only position-reducing orders allowed",
            type(strategy).__name__,
        )
        return False  # Not fully halted, but warn

    return False


def subscribe_trading_state(
    strategy: Any,
    handler: Callable,
) -> None:
    """Subscribe a strategy to TradingStateChanged events on the msgbus.

    The handler will fire whenever the RiskEngine trading state changes
    (ACTIVE -> REDUCING -> HALTED or any transition).

    Parameters
    ----------
    strategy : Strategy
        The strategy instance (has ._msgbus attribute from NT).
    handler : Callable
        Callback receiving a TradingStateChanged event.
    """
    try:
        msgbus = getattr(strategy, "_msgbus", None) or getattr(strategy, "msgbus", None)
        if msgbus is None:
            log.warning(
                "[halt_gate] cannot subscribe %s — no msgbus available",
                type(strategy).__name__,
            )
            return
        msgbus.subscribe(topic="events.risk", handler=handler)
        log.info(
            "[halt_gate] %s subscribed to events.risk (TradingStateChanged)",
            type(strategy).__name__,
        )
    except Exception as exc:
        log.warning("[halt_gate] subscribe failed: %s", exc)
