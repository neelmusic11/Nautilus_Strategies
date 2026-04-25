from __future__ import annotations

import math
import statistics
from collections.abc import Iterable
from typing import Any

try:
    from nautilus_trader.analysis.statistic import PortfolioStatistic
except Exception:  # pragma: no cover - fallback for local unit tests without NT runtime
    class PortfolioStatistic:  # type: ignore[override]
        def calculate_from_returns(self, returns):  # noqa: D401
            return None

        def calculate_from_realized_pnls(self, realized_pnls):  # noqa: D401
            return None


def normalize_regime_bucket(raw_state: str | None) -> str:
    state = str(raw_state or "").strip().upper()
    if not state:
        return "unknown"
    if state.startswith(("A", "B")) or "BULL" in state:
        return "bull"
    if state.startswith(("C", "D")) or "BEAR" in state:
        return "bear"
    if "RANGE" in state or "SIDEWAYS" in state:
        return "range"
    return "unknown"


def _coerce_numeric_series(values: Any) -> list[float]:
    if values is None:
        return []
    if hasattr(values, "tolist"):
        seq = values.tolist()
    elif isinstance(values, dict):
        seq = list(values.values())
    elif isinstance(values, Iterable) and not isinstance(values, (str, bytes)):
        seq = list(values)
    else:
        return []

    out: list[float] = []
    for value in seq:
        if value is None:
            continue
        try:
            out.append(float(value))
        except (TypeError, ValueError):
            continue
    return out


def _sharpe(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    stdev = statistics.stdev(values)
    if stdev <= 0:
        return None
    mean = statistics.fmean(values)
    return (mean / stdev) * math.sqrt(len(values))


class FundingAdjustedSharpe(PortfolioStatistic):
    """Sharpe-like statistic adjusted by aggregated funding PnL."""

    def __init__(self) -> None:
        self._total_funding_pnl = 0.0

    def set_total_funding_pnl(self, total_funding_pnl: float | int | None) -> None:
        try:
            self._total_funding_pnl = float(total_funding_pnl or 0.0)
        except (TypeError, ValueError):
            self._total_funding_pnl = 0.0

    def calculate_from_realized_pnls(self, realized_pnls: Any) -> float | None:
        pnls = _coerce_numeric_series(realized_pnls)
        if len(pnls) < 2:
            return None
        per_trade_funding = self._total_funding_pnl / len(pnls)
        adjusted = [pnl + per_trade_funding for pnl in pnls]
        return _sharpe(adjusted)


class RegimeConditionalSharpe(PortfolioStatistic):
    """Regime-bucketed Sharpe-like statistic with per-regime breakdown."""

    def __init__(self) -> None:
        self._regime_pnls: dict[str, list[float]] = {}
        self._last_regime_sharpes: dict[str, float] = {}

    def set_regime_pnls(self, regime_pnls: dict[str, list[float]] | None) -> None:
        cleaned: dict[str, list[float]] = {}
        for state, values in (regime_pnls or {}).items():
            bucket = normalize_regime_bucket(state)
            coerced = _coerce_numeric_series(values)
            if coerced:
                cleaned.setdefault(bucket, []).extend(coerced)
        self._regime_pnls = cleaned

    def regime_sharpes(self) -> dict[str, float]:
        return dict(self._last_regime_sharpes)

    def calculate_from_realized_pnls(self, realized_pnls: Any) -> float | None:  # noqa: ARG002
        sharpes: dict[str, float] = {}
        for bucket, values in self._regime_pnls.items():
            value = _sharpe(values)
            if value is not None:
                sharpes[bucket] = float(value)
        self._last_regime_sharpes = sharpes
        if not sharpes:
            return None
        return float(statistics.fmean(sharpes.values()))
