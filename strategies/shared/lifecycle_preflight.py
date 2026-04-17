"""
lifecycle_preflight.py — Pre-start validation of strategy event handler coverage.

RR-W0-004: Every NautilusTrader strategy must implement critical lifecycle
handlers. Missing handlers cause silent position drift (on_order_canceled),
unhandled risk rejections (on_order_denied), or bypassed shutdown (sys.exit).

This module performs static source analysis (regex on .py file) at runner
boot time, before the strategy class is instantiated. It issues warnings
(not errors) to avoid blocking live strategies — the preflight is a safety
net, not a gatekeeper.

NT Core Reference:
  - on_order_filled:          strategy.pyx:723  (OrderFilled event)
  - on_order_canceled:        strategy.pyx:595  (OrderCanceled event)
  - on_order_cancel_rejected: strategy.pyx:691  (OrderCancelRejected event)
  - on_order_denied:          strategy.pyx:499  (OrderDenied event)

Two valid patterns are recognized:
  1. Dedicated handler: ``def on_order_canceled(self, event...)``
  2. on_event dispatch: ``isinstance(event, OrderCanceled)`` in on_event()

Usage (from run.py, after UPL-1 preflight)::

    from strategies.shared.lifecycle_preflight import assert_lifecycle_handlers

    assert_lifecycle_handlers(strategy_file)
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

# Required handlers and their detection patterns.
# Each entry: (handler_name, [regex patterns that confirm coverage])
# A strategy passes if ANY pattern in the list matches.
_REQUIRED_HANDLERS: list[tuple[str, list[re.Pattern]]] = [
    (
        "on_order_filled",
        [
            re.compile(r"\bdef\s+on_order_filled\s*\("),
            re.compile(r"isinstance\s*\(\s*\w+\s*,\s*[^)]*OrderFilled"),
        ],
    ),
    (
        "on_order_canceled",
        [
            re.compile(r"\bdef\s+on_order_canceled\s*\("),
            re.compile(r"isinstance\s*\(\s*\w+\s*,\s*[^)]*OrderCanceled"),
        ],
    ),
    (
        "on_order_denied",
        [
            re.compile(r"\bdef\s+on_order_denied\s*\("),
            re.compile(r"isinstance\s*\(\s*\w+\s*,\s*[^)]*OrderDenied"),
        ],
    ),
    (
        "on_order_cancel_rejected",
        [
            re.compile(r"\bdef\s+on_order_cancel_rejected\s*\("),
            re.compile(r"isinstance\s*\(\s*\w+\s*,\s*[^)]*OrderCancelRejected"),
        ],
    ),
]

# Anti-pattern: sys.exit() in strategy code bypasses NT graceful shutdown.
_SYS_EXIT_PATTERN = re.compile(r"\bsys\s*\.\s*exit\s*\(")


def assert_lifecycle_handlers(strategy_file: str | Path) -> list[str]:
    """Check strategy source for required lifecycle event handlers.

    Parameters
    ----------
    strategy_file : str | Path
        Absolute path to the strategy .py file.

    Returns
    -------
    list[str]
        List of warning messages (empty if all handlers found).
        Warnings are logged but do NOT raise — strategies are live.
    """
    path = Path(strategy_file)
    if not path.exists():
        msg = f"[lifecycle preflight] strategy file not found: {path}"
        log.warning(msg)
        return [msg]

    source = path.read_text(encoding="utf-8")
    warnings: list[str] = []

    # Check each required handler
    for handler_name, patterns in _REQUIRED_HANDLERS:
        found = any(p.search(source) for p in patterns)
        if found:
            log.debug("[lifecycle preflight] %s: %s found", path.name, handler_name)
        else:
            msg = (
                f"[lifecycle preflight] WARNING: {path.name} missing "
                f"{handler_name}() handler — NT events of this type will "
                f"be silently dropped. Add the handler or handle via on_event()."
            )
            log.warning(msg)
            warnings.append(msg)

    # Check for sys.exit() anti-pattern
    if _SYS_EXIT_PATTERN.search(source):
        msg = (
            f"[lifecycle preflight] WARNING: {path.name} contains sys.exit() "
            f"calls — this bypasses NT TradingNode graceful shutdown and can "
            f"corrupt persisted state. Use self.stop() or raise SystemExit instead."
        )
        log.warning(msg)
        warnings.append(msg)

    if not warnings:
        log.info(
            "[lifecycle preflight] ok: %s has all %d required handlers",
            path.name,
            len(_REQUIRED_HANDLERS),
        )

    return warnings
