"""Phase 3 shadow capital comparison and entry-intent helpers.

The module is deliberately observational.  It never changes an order quantity,
reserves capital, acquires a claim, or rejects an entry.  The existing strategy
formula remains the submitted formula while the frozen allocation is evaluated
through the same multiplier for parity evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from strategies.shared.capital_policy import CapitalPolicy


@dataclass(frozen=True, slots=True)
class StrategyCapitalRuntime:
    accounting_mode: str = "off"
    runtime_mode: str = "dry"
    policy: CapitalPolicy | None = None


@dataclass(frozen=True, slots=True)
class StrategyCapitalSnapshot:
    """One immutable comparison between current and Phase 3 shadow bases."""

    strategy_id: str
    pool: str | None
    accounting_mode: str
    current_basis: Decimal
    current_desired_capital: Decimal
    frozen_allocated_budget: Decimal | None
    shadow_desired_capital: Decimal | None
    delta: Decimal | None
    source: str


_runtime = StrategyCapitalRuntime()


def configure_strategy_capital_runtime(
    *,
    accounting_mode: str,
    runtime_mode: str,
    policy: CapitalPolicy | None,
) -> StrategyCapitalRuntime:
    """Install the runner-validated policy for this one-strategy process."""
    global _runtime
    normalized_accounting = str(accounting_mode).strip().lower()
    normalized_runtime = str(runtime_mode).strip().lower()
    if normalized_accounting not in {"off", "shadow", "display"}:
        raise ValueError("accounting_mode must be off, shadow, or display")
    if normalized_accounting != "off" and policy is None:
        raise ValueError("capital policy is required outside off mode")
    _runtime = StrategyCapitalRuntime(
        accounting_mode=normalized_accounting,
        runtime_mode=normalized_runtime,
        policy=policy,
    )
    return _runtime


def configured_fixed_fraction() -> Decimal | None:
    """Return the runner-validated fixed fraction without re-deriving it."""
    policy = _runtime.policy
    if policy is None or policy.slicing.mode != "fixed_fraction":
        return None
    return policy.slicing.fraction


def compare_strategy_capital_basis(
    strategy: Any,
    *,
    current_basis: Decimal,
    current_desired_capital: Decimal,
    shadow_multiplier: Decimal,
) -> StrategyCapitalSnapshot:
    """Compare a frozen allocation using the existing formula multiplier.

    ``current_desired_capital`` is returned unchanged and remains the only
    submitted sizing basis in Phase 3.  Missing allocation state is explicit;
    it never falls back to initial equity or another invented wallet.
    """
    basis = _decimal(current_basis, "current_basis")
    desired = _decimal(current_desired_capital, "current_desired_capital")
    multiplier = _decimal(shadow_multiplier, "shadow_multiplier")
    policy = _runtime.policy
    strategy_id = _strategy_id(strategy)

    if (
        _runtime.accounting_mode == "off"
        or _runtime.runtime_mode not in {"demo", "live"}
        or policy is None
    ):
        result = StrategyCapitalSnapshot(
            strategy_id=strategy_id,
            pool=policy.pool if policy is not None else None,
            accounting_mode=_runtime.accounting_mode,
            current_basis=basis,
            current_desired_capital=desired,
            frozen_allocated_budget=None,
            shadow_desired_capital=None,
            delta=None,
            source="legacy_or_simulation",
        )
        _publish_snapshot(strategy, result)
        return result

    client = getattr(strategy, "_nui_client", None)
    if client is None or not hasattr(client, "read_strategy_capital_snapshot"):
        _safe_log(strategy, "warning", "[ACCOUNTING] capital snapshot client unavailable")
        result = _missing_snapshot(strategy_id, policy, basis, desired, "client_unavailable")
        _publish_snapshot(strategy, result)
        return result

    try:
        raw = client.read_strategy_capital_snapshot(pool=policy.pool)
    except Exception as exc:
        _safe_log(
            strategy,
            "warning",
            f"[ACCOUNTING] capital snapshot read failed ({type(exc).__name__})",
        )
        result = _missing_snapshot(strategy_id, policy, basis, desired, "read_failed")
        _publish_snapshot(strategy, result)
        return result

    if not raw:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] frozen_allocated_budget unavailable; shadow comparison omitted",
        )
        result = _missing_snapshot(strategy_id, policy, basis, desired, "allocation_missing")
        _publish_snapshot(strategy, result)
        return result

    try:
        frozen_value = raw.get("frozen_allocated_budget")
        if frozen_value is None:
            _safe_log(
                strategy,
                "warning",
                "[ACCOUNTING] frozen_allocated_budget unavailable; shadow comparison omitted",
            )
            result = _missing_snapshot(
                strategy_id, policy, basis, desired, "allocation_missing"
            )
            _publish_snapshot(strategy, result)
            return result
        frozen = _authoritative_decimal(frozen_value, "frozen_allocated_budget")
    except Exception as exc:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] capital snapshot invalid "
            f"({type(exc).__name__}); shadow comparison omitted",
        )
        result = _missing_snapshot(strategy_id, policy, basis, desired, "snapshot_invalid")
        _publish_snapshot(strategy, result)
        return result

    shadow_desired = frozen * multiplier
    result = StrategyCapitalSnapshot(
        strategy_id=strategy_id,
        pool=policy.pool,
        accounting_mode=_runtime.accounting_mode,
        current_basis=basis,
        current_desired_capital=desired,
        frozen_allocated_budget=frozen,
        shadow_desired_capital=shadow_desired,
        delta=shadow_desired - desired,
        source="strategy_capital_pnl_summary",
    )
    _publish_snapshot(strategy, result)
    return result


def record_shadow_entry_intent(
    strategy: Any,
    *,
    client_order_id: str,
    instrument_id: str,
    side: str,
    position_side: str,
    desired_quantity: Decimal,
    price_evidence: Decimal,
    price_evidence_source: str,
    current_basis: Decimal,
    current_desired_capital: Decimal,
    shadow_multiplier: Decimal,
    leverage: Decimal | None,
    margin_mode: str | None,
    price_evidence_at: datetime | None = None,
) -> bool:
    """Record an observational entry intent, returning false on any gap.

    False is diagnostic only.  Callers must continue their existing pending
    registration and submission path with the original quantity.
    """
    policy = _runtime.policy
    if (
        _runtime.accounting_mode == "off"
        or _runtime.runtime_mode not in {"demo", "live"}
        or policy is None
    ):
        return False

    try:
        comparison = compare_strategy_capital_basis(
            strategy,
            current_basis=current_basis,
            current_desired_capital=current_desired_capital,
            shadow_multiplier=shadow_multiplier,
        )
        client = getattr(strategy, "_nui_client", None)
        if client is None or not hasattr(client, "record_strategy_entry_intent"):
            _safe_log(strategy, "warning", "[ACCOUNTING] entry intent client unavailable")
            return False

        quantity = _decimal(desired_quantity, "desired_quantity")
        price = _decimal(price_evidence, "price_evidence")
        desired = comparison.current_desired_capital
        if policy.pool == "binance_spot":
            normalized_leverage: Decimal | None = Decimal("1")
            normalized_margin_mode: str | None = "SPOT"
        elif leverage is None and margin_mode is None:
            normalized_leverage = None
            normalized_margin_mode = None
        elif leverage is not None and str(margin_mode or "").strip():
            normalized_leverage = _decimal(leverage, "leverage")
            normalized_margin_mode = str(margin_mode).strip().upper()
        else:
            _safe_log(
                strategy,
                "warning",
                "[ACCOUNTING] entry intent omitted: incomplete leverage/margin evidence",
            )
            return False
        coid = str(client_order_id).strip()
        if not coid:
            _safe_log(
                strategy,
                "warning",
                "[ACCOUNTING] entry intent omitted: client order ID missing",
            )
            return False

        recorded = client.record_strategy_entry_intent(
            request_id=coid,
            pool=policy.pool,
            client_order_id=coid,
            instrument_id=str(instrument_id),
            side=str(side).upper(),
            position_side=str(position_side).upper(),
            desired_capital=desired,
            desired_quantity=quantity,
            desired_notional=quantity * price,
            leverage=normalized_leverage,
            margin_mode=normalized_margin_mode,
            intent_config_hash=policy.policy_hash,
            price_evidence=price,
            price_evidence_source=str(price_evidence_source),
            price_evidence_at=price_evidence_at,
            trader_id=str(getattr(strategy, "id", "") or "") or None,
            order_type="MARKET",
        )

        if comparison.delta is not None:
            _safe_log(
                strategy,
                "info",
                "[ACCOUNTING] shadow capital comparison "
                f"current={comparison.current_desired_capital} "
                f"frozen={comparison.shadow_desired_capital} delta={comparison.delta}",
            )
        return bool(recorded)
    except Exception as exc:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] entry intent diagnostic failed "
            f"({type(exc).__name__}); submission unchanged",
        )
        return False


def _missing_snapshot(
    strategy_id: str,
    policy: CapitalPolicy,
    basis: Decimal,
    desired: Decimal,
    source: str,
) -> StrategyCapitalSnapshot:
    return StrategyCapitalSnapshot(
        strategy_id=strategy_id,
        pool=policy.pool,
        accounting_mode=_runtime.accounting_mode,
        current_basis=basis,
        current_desired_capital=desired,
        frozen_allocated_budget=None,
        shadow_desired_capital=None,
        delta=None,
        source=source,
    )


def _decimal(value: Any, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field} must be a finite Decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite Decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be a finite Decimal")
    return result


def _authoritative_decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must arrive from the SDK as Decimal")
    return _decimal(value, field)


def _strategy_id(strategy: Any) -> str:
    for config_name in ("cfg", "_cfg", "config"):
        config = getattr(strategy, config_name, None)
        value = getattr(config, "nui_strategy_id", None)
        if value:
            return str(value)
    return str(getattr(strategy, "id", "") or "")


def _publish_snapshot(strategy: Any, snapshot: StrategyCapitalSnapshot) -> None:
    try:
        setattr(strategy, "_strategy_capital_snapshot", snapshot)
    except Exception:
        pass


def _safe_log(strategy: Any, level: str, message: str) -> None:
    logger = getattr(strategy, "log", None)
    if logger is not None:
        callback = getattr(logger, level, None)
        if callable(callback):
            try:
                callback(message)
                return
            except Exception:
                pass
    client = getattr(strategy, "_nui_client", None)
    callback = getattr(client, "log", None)
    if callable(callback):
        try:
            callback(level.upper(), message)
        except Exception:
            pass
