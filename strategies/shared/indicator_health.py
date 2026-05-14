"""Indicator health gate — Phase C0.3.

Plugs Round 2 D-BLK-1: every registered indicator must be `.initialized=True`
and have met its declared min_bar_count after `on_start()` completes. If any
fails, raise IndicatorHealthError -> fail-fast (no degraded trading).
"""
from dataclasses import dataclass
from typing import Any


class IndicatorHealthError(Exception):
    """Raised when one or more registered indicators fail the health gate."""


@dataclass
class _Entry:
    name: str
    indicator: Any
    min_bar_count: int | None = None


class IndicatorRegistry:
    """Per-symbol, per-name registry of indicators that the strategy expects
    to be ready before trading. Used by `verify_all_initialized` and by
    `cold_start_preload` to drive bar replay.
    """

    def __init__(self):
        self._inds: dict[str, dict[str, _Entry]] = {}

    def add(
        self,
        symbol: str,
        name: str,
        indicator: Any,
        min_bar_count: int | None = None,
    ) -> None:
        self._inds.setdefault(symbol, {})[name] = _Entry(name, indicator, min_bar_count)

    def items(self):
        """Yield (symbol, name, entry) for every registered indicator."""
        for sym, m in self._inds.items():
            for name, entry in m.items():
                yield sym, name, entry

    def __contains__(self, sym: str) -> bool:
        return sym in self._inds

    def __len__(self) -> int:
        return sum(len(m) for m in self._inds.values())


def verify_all_initialized(registry: IndicatorRegistry) -> None:
    """Verify every registered indicator is initialized and meets min_bar_count.

    Collects ALL failures (not just the first) so operators see the full
    picture and can fix once instead of fix-rerun-fix-rerun.

    Raises:
        IndicatorHealthError with a message listing every failing
        symbol/name pair and the reason.
    """
    failures: list[str] = []
    for sym, name, entry in registry.items():
        ind = entry.indicator
        if not getattr(ind, "initialized", False):
            failures.append(f"{sym}/{name}: .initialized=False")
            continue
        if entry.min_bar_count is not None:
            count = getattr(ind, "count", None)
            if count is not None and count < entry.min_bar_count:
                failures.append(
                    f"{sym}/{name}: count={count} < min={entry.min_bar_count}"
                )
    if failures:
        # Cap at 10 enumerated failures in the message to keep logs sane;
        # the total count tells operators the rest exist.
        head = "; ".join(failures[:10])
        suffix = f"; +{len(failures) - 10} more" if len(failures) > 10 else ""
        raise IndicatorHealthError(
            f"Indicator health gate FAILED ({len(failures)} indicators): "
            f"{head}{suffix}"
        )
