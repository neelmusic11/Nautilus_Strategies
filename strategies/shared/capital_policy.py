"""Phase 3 strategy-capital policy parsing and metadata contracts.

This module deliberately contains policy only.  It neither reads Binance nor
submits, resizes, reserves, or rejects orders.  The universal runner is the
single live/demo publisher of the parsed policy.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


ACCOUNTING_MODES = frozenset({"off", "shadow", "display"})
CAPITAL_RESERVATION_MODES = frozenset({"off", "observe", "enforce"})
SLICING_MODES = frozenset({
    "equal_max_open_trade_fraction",
    "signal_weighted",
    "fixed_fraction",
})
_CAPITAL_FIELDS = frozenset({
    "pool",
    "allocation_pct",
    "compounding",
    "compounding_enabled",
    "safety_buffer_pct",
    "sizing_basis",
    "slicing",
})
_SLICING_FIELDS = frozenset({"mode", "fraction"})


@dataclass(frozen=True, slots=True)
class CapitalSlicingPolicy:
    mode: str
    fraction: Decimal | None


@dataclass(frozen=True, slots=True)
class CapitalPolicy:
    pool: str
    allocation_pct: Decimal | None
    compounding: str
    compounding_enabled: bool
    safety_buffer_pct: Decimal
    sizing_basis: str
    slicing: CapitalSlicingPolicy

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "pool": self.pool,
            "allocation_pct": _decimal_text(self.allocation_pct),
            "compounding": self.compounding,
            "compounding_enabled": self.compounding_enabled,
            "safety_buffer_pct": _decimal_text(self.safety_buffer_pct),
            "sizing_basis": self.sizing_basis,
            "slicing": {
                "mode": self.slicing.mode,
                "fraction": _decimal_text(self.slicing.fraction),
            },
        }

    @property
    def policy_hash(self) -> str:
        payload = json.dumps(
            self.canonical_dict(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _parse_decimal(value: Any, field: str, *, nullable: bool) -> Decimal | None:
    if value is None:
        if nullable:
            return None
        raise ValueError(f"{field} cannot be null")
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int)):
        raise TypeError(f"{field} must be a decimal string or Decimal")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite decimal")
    return parsed


def _require_exact_fields(raw: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    unknown = set(raw) - expected
    if unknown:
        raise ValueError(f"unknown {label} field(s): {', '.join(sorted(unknown))}")
    missing = expected - set(raw)
    if missing:
        raise ValueError(f"missing {label} field(s): {', '.join(sorted(missing))}")


def parse_capital_policy(raw: Mapping[str, Any]) -> CapitalPolicy:
    """Parse the one canonical capital block without float conversion."""
    if not isinstance(raw, Mapping):
        raise TypeError("capital must be a mapping")
    _require_exact_fields(raw, _CAPITAL_FIELDS, "capital")

    pool = raw["pool"]
    if not isinstance(pool, str) or not pool.strip():
        raise ValueError("capital.pool must be a non-empty string")
    if pool not in {"binance_usdtm_futures", "binance_spot"}:
        raise ValueError("capital.pool must name an approved Binance pool")

    allocation_pct = _parse_decimal(raw["allocation_pct"], "allocation_pct", nullable=True)
    if allocation_pct is not None and not Decimal("0") <= allocation_pct <= Decimal("100"):
        raise ValueError("allocation_pct must be between 0 and 100")

    if raw["compounding"] != "realized_only":
        raise ValueError("compounding must be realized_only")
    if raw["compounding_enabled"] is not False:
        raise ValueError("compounding_enabled must remain false in Phase 3")
    if raw["sizing_basis"] != "realized_wallet":
        raise ValueError("sizing_basis must be realized_wallet")

    safety_buffer_pct = _parse_decimal(
        raw["safety_buffer_pct"], "safety_buffer_pct", nullable=False
    )
    assert safety_buffer_pct is not None
    if not Decimal("0") <= safety_buffer_pct <= Decimal("100"):
        raise ValueError("safety_buffer_pct must be between 0 and 100")

    slicing_raw = raw["slicing"]
    if not isinstance(slicing_raw, Mapping):
        raise TypeError("capital.slicing must be a mapping")
    _require_exact_fields(slicing_raw, _SLICING_FIELDS, "slicing")
    slicing_mode = slicing_raw["mode"]
    if slicing_mode not in SLICING_MODES:
        raise ValueError(f"unknown slicing mode: {slicing_mode!r}")
    fraction = _parse_decimal(slicing_raw["fraction"], "fraction", nullable=True)
    if slicing_mode == "fixed_fraction":
        if fraction is None or not Decimal("0") < fraction <= Decimal("1"):
            raise ValueError("fixed_fraction fraction must be greater than 0 and at most 1")
    elif fraction is not None:
        raise ValueError(f"fraction must be null for {slicing_mode}")

    return CapitalPolicy(
        pool=pool,
        allocation_pct=allocation_pct,
        compounding="realized_only",
        compounding_enabled=False,
        safety_buffer_pct=safety_buffer_pct,
        sizing_basis="realized_wallet",
        slicing=CapitalSlicingPolicy(mode=slicing_mode, fraction=fraction),
    )


def _load_nt_get_settings():
    """Load NT's immutable Settings through the runner container topology."""
    try:
        from sdk.settings import get_settings  # type: ignore[import-not-found]
    except ImportError:
        try:
            from nui.sdk.settings import get_settings  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "NT immutable Settings unavailable; runner requires the /app/sdk mount "
                "with PYTHONPATH=/app"
            ) from exc
    return get_settings


def resolve_strategy_accounting_mode() -> str:
    """Resolve Phase 3 mode only through NT's cached immutable Settings."""
    mode = str(_load_nt_get_settings()().strategy_accounting_mode).strip().lower()
    if mode not in ACCOUNTING_MODES:
        raise ValueError("STRATEGY_ACCOUNTING_MODE must be one of off, shadow, display")
    return mode


def resolve_capital_reservation_mode() -> str:
    """Resolve Phase 4 mode only through NT's cached immutable Settings.

    Task 4.1 establishes configuration validation only.  All three accepted
    values remain behaviorally inert until the later reservation contract and
    compiled submit-boundary tasks are implemented.
    """
    mode = str(_load_nt_get_settings()().capital_reservation_mode).strip().lower()
    if mode not in CAPITAL_RESERVATION_MODES:
        raise ValueError(
            "CAPITAL_RESERVATION_MODE must be one of off, observe, enforce"
        )
    return mode


def validate_pool_allocation_totals(
    policies: Mapping[str, CapitalPolicy],
    *,
    require_complete: bool = False,
) -> dict[str, Decimal]:
    """Validate fleet percentages without inventing missing allocations."""
    totals: dict[str, Decimal] = {}
    for strategy_id, policy in policies.items():
        if policy.allocation_pct is None:
            if require_complete:
                raise ValueError(f"allocation_pct missing for {strategy_id}")
            continue
        total = totals.get(policy.pool, Decimal("0")) + policy.allocation_pct
        if total > Decimal("100"):
            raise ValueError(f"allocation total for {policy.pool} exceeds 100")
        totals[policy.pool] = total
    return totals


def legacy_initial_equity_metadata(cfg: Any, *, mode: str | None = None) -> dict[str, Any]:
    """Keep legacy capital labels only while Phase 3 accounting is off."""
    resolved = resolve_strategy_accounting_mode() if mode is None else mode
    if resolved == "off":
        return {"initial_equity": float(getattr(cfg, "initial_equity", 0.0) or 0.0)}
    return {}


def legacy_initial_equity_client_kwargs(cfg: Any, *, mode: str | None = None) -> dict[str, Any]:
    """Preserve SDK constructor behavior only in default-off legacy mode."""
    resolved = resolve_strategy_accounting_mode() if mode is None else mode
    if resolved == "off":
        return {"initial_equity": float(getattr(cfg, "initial_equity", 0.0) or 0.0)}
    return {}
