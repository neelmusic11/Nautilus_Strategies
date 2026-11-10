"""Shared shadow comparison and gated fixed-capital entry authorization.

Off mode preserves the Phase-3 observational behavior exactly. Observe records
and evaluates the immutable request without changing its quantity. Enforce is
the only mode allowed to reserve, acquire a symbol lease, activate SUBMITTING,
or emit the exact Task-4.3 adapter envelope.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from uuid import UUID

from strategies.shared.capital_policy import CapitalPolicy


@dataclass(frozen=True, slots=True)
class StrategyCapitalRuntime:
    accounting_mode: str = "off"
    reservation_mode: str = "off"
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


@dataclass(frozen=True, slots=True)
class FixedCapitalAuthority:
    """Exact read-only revision-016 authority used before an entry decision."""

    pool_key: str
    epoch_id: str
    epoch_state: str
    pool_eligibility: str
    allocation_version: int
    allocation_config_hash: str
    activation_state: str
    frozen_allocated_budget: Decimal
    allocation_basis: str
    capital_adjustment_version: int
    capital_adjustment_hash: str
    realized_wallet: Decimal
    held_quantity: Decimal
    committed_quantity: Decimal
    physical_headroom: Decimal
    max_deployable: Decimal
    source_fresh_at: datetime


@dataclass(frozen=True, slots=True)
class FixedCapitalEntryPreparation:
    """One mode-aware entry decision with opaque authority kept read-only."""

    mode: str
    submitted_quantity: Any
    authority: FixedCapitalAuthority | None = None
    observation: dict[str, Any] | None = None
    authorization: dict[str, Any] | None = None
    approved_reservation_requirement: Decimal | None = None
    reservation_id: str | None = None
    claim_id: str | None = None
    native_side: str | None = None
    request_id: str | None = None
    instrument_id: str | None = None
    position_side: str | None = None
    desired_leverage: Decimal | None = None
    desired_margin_type: str | None = None


@dataclass(frozen=True, slots=True)
class FixedCapitalRouteAuthorization:
    """Exact adapter params created only after lease proof and activation."""

    submitted_quantity: Decimal
    params: dict[str, dict[str, Any]]


class FixedCapitalAuthorizationDenied(RuntimeError):
    """Raised before route when enforce evidence is absent or contradictory."""


_runtime = StrategyCapitalRuntime()


def configure_strategy_capital_runtime(
    *,
    accounting_mode: str,
    runtime_mode: str,
    policy: CapitalPolicy | None,
    reservation_mode: str = "off",
) -> StrategyCapitalRuntime:
    """Install the runner-validated policy for this one-strategy process."""
    global _runtime
    normalized_accounting = str(accounting_mode).strip().lower()
    normalized_reservation = str(reservation_mode).strip().lower()
    normalized_runtime = str(runtime_mode).strip().lower()
    if normalized_accounting not in {"off", "shadow", "display"}:
        raise ValueError("accounting_mode must be off, shadow, or display")
    if normalized_reservation not in {"off", "observe", "enforce"}:
        raise ValueError("reservation_mode must be off, observe, or enforce")
    if (normalized_accounting != "off" or normalized_reservation != "off") and policy is None:
        raise ValueError("capital policy is required outside off mode")
    _runtime = StrategyCapitalRuntime(
        accounting_mode=normalized_accounting,
        reservation_mode=normalized_reservation,
        runtime_mode=normalized_runtime,
        policy=policy,
    )
    return _runtime


def read_fixed_capital_authority(
    strategy: Any,
    *,
    now: datetime | None = None,
) -> FixedCapitalAuthority | None:
    """Read and validate one fresh fixed-capital snapshot without inference."""
    mode = _runtime.reservation_mode
    policy = _runtime.policy
    if (
        mode == "off"
        or _runtime.runtime_mode not in {"demo", "live"}
        or policy is None
    ):
        return None
    client = getattr(strategy, "_nui_client", None)
    if client is None or not hasattr(client, "read_strategy_capital_snapshot"):
        _safe_log(strategy, "warning", "[ACCOUNTING] fixed capital authority client unavailable")
        return None
    try:
        raw = client.read_strategy_capital_snapshot(pool=policy.pool)
        if not isinstance(raw, dict):
            raise TypeError("fixed capital authority must be one mapping")
        pool_key = _canonical_text(raw.get("pool_key"), "pool_key")
        if pool_key.lower() != policy.pool.lower():
            raise ValueError("fixed capital authority belongs to another pool")
        epoch_state = _canonical_text(raw.get("epoch_state"), "epoch_state")
        eligibility = _canonical_text(raw.get("pool_eligibility"), "pool_eligibility")
        activation = _canonical_text(raw.get("activation_state"), "activation_state")
        if epoch_state != "ACTIVE" or eligibility != "ELIGIBLE":
            raise ValueError("fixed capital authority is not ACTIVE and ELIGIBLE")
        if activation not in {"ACTIVE", "SHADOW"}:
            raise ValueError("fixed capital allocation is not active")
        if mode == "enforce" and activation != "ACTIVE":
            raise ValueError("enforce requires ACTIVE fixed capital allocation")
        if raw.get("allocation_basis") != "FIXED_AMOUNT":
            raise ValueError("fixed capital allocation basis is missing")
        if raw.get("block_reason") is not None:
            raise ValueError("fixed capital authority is blocked")
        source_fresh_at = _aware_datetime(raw.get("source_fresh_at"), "source_fresh_at")
        current = now or datetime.now(timezone.utc)
        current = _aware_datetime(current, "now")
        age = current - source_fresh_at
        if age > timedelta(seconds=30) or age < -timedelta(seconds=1):
            raise ValueError("fixed capital authority is stale")

        return FixedCapitalAuthority(
            pool_key=pool_key,
            epoch_id=_canonical_text(raw.get("epoch_id"), "epoch_id"),
            epoch_state=epoch_state,
            pool_eligibility=eligibility,
            allocation_version=_nonnegative_int(
                raw.get("allocation_version"), "allocation_version"
            ),
            allocation_config_hash=_canonical_text(
                raw.get("allocation_config_hash"), "allocation_config_hash"
            ),
            activation_state=activation,
            frozen_allocated_budget=_nonnegative_authoritative_decimal(
                raw.get("frozen_allocated_budget"), "frozen_allocated_budget"
            ),
            allocation_basis="FIXED_AMOUNT",
            capital_adjustment_version=_nonnegative_int(
                raw.get("capital_adjustment_version"), "capital_adjustment_version"
            ),
            capital_adjustment_hash=_canonical_text(
                raw.get("capital_adjustment_hash"), "capital_adjustment_hash"
            ),
            realized_wallet=_authoritative_decimal(
                raw.get("realized_wallet"), "realized_wallet"
            ),
            held_quantity=_nonnegative_authoritative_decimal(
                raw.get("held_quantity"), "held_quantity"
            ),
            committed_quantity=_nonnegative_authoritative_decimal(
                raw.get("committed_quantity"), "committed_quantity"
            ),
            physical_headroom=_nonnegative_authoritative_decimal(
                raw.get("physical_headroom"), "physical_headroom"
            ),
            max_deployable=_nonnegative_authoritative_decimal(
                raw.get("max_deployable"), "max_deployable"
            ),
            source_fresh_at=source_fresh_at,
        )
    except Exception as exc:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] fixed capital authority unavailable "
            f"({type(exc).__name__})",
        )
        return None


def prepare_fixed_capital_entry(
    strategy: Any,
    *,
    client_order_id: str,
    instrument_id: str,
    side: str,
    position_side: str,
    desired_quantity: Any,
    desired_capital: Decimal,
    price_evidence: Decimal,
    price_evidence_source: str,
    leverage: Decimal | None,
    margin_mode: str | None,
    expires_at: datetime,
    order_class: str = "ENTRY_INCREASE",
    price_evidence_at: datetime | None = None,
) -> FixedCapitalEntryPreparation:
    """Persist immutable intent, then evaluate or reserve through one SDK path."""
    mode = _runtime.reservation_mode
    if (
        mode == "off"
        or _runtime.runtime_mode not in {"demo", "live"}
        or _runtime.policy is None
    ):
        return FixedCapitalEntryPreparation(
            mode="off",
            submitted_quantity=desired_quantity,
        )

    try:
        quantity = _authoritative_decimal(desired_quantity, "desired_quantity")
        capital = _authoritative_decimal(desired_capital, "desired_capital")
        price = _authoritative_decimal(price_evidence, "price_evidence")
    except (TypeError, ValueError) as exc:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                "fixed capital input is not exact Decimal evidence"
            ) from exc
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] observe fixed capital input is malformed",
        )
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=desired_quantity,
        )
    authority = read_fixed_capital_authority(strategy)
    if authority is None:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied("fixed capital authority is unavailable")
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
        )

    client = getattr(strategy, "_nui_client", None)
    if client is None or not hasattr(client, "record_strategy_entry_intent"):
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied("ENTRY_INTENT client is unavailable")
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            authority=authority,
        )
    try:
        request_id = _canonical_text(client_order_id, "client_order_id")
        normalized_side = _canonical_text(side, "side").upper()
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("entry side must be BUY or SELL")
        normalized_position_side = _canonical_text(
            position_side, "position_side"
        ).upper()
        pool = _runtime.policy.pool
        if pool == "binance_spot":
            normalized_leverage: Decimal | None = Decimal("1")
            normalized_margin_mode: str | None = "SPOT"
        elif leverage is not None and str(margin_mode or "").strip():
            normalized_leverage = _authoritative_decimal(leverage, "leverage")
            normalized_margin_mode = str(margin_mode).strip().upper()
        else:
            normalized_leverage = None
            normalized_margin_mode = None
    except (TypeError, ValueError) as exc:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                "fixed capital entry identity is invalid"
            ) from exc
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] observe fixed capital entry identity is malformed",
        )
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            authority=authority,
        )

    try:
        recorded = client.record_strategy_entry_intent(
            request_id=request_id,
            pool=pool,
            client_order_id=request_id,
            instrument_id=_canonical_text(instrument_id, "instrument_id"),
            side=normalized_side,
            position_side=normalized_position_side,
            desired_capital=capital,
            desired_quantity=quantity,
            desired_notional=quantity * price,
            leverage=normalized_leverage,
            margin_mode=normalized_margin_mode,
            intent_config_hash=_runtime.policy.policy_hash,
            price_evidence=price,
            price_evidence_source=_canonical_text(
                price_evidence_source, "price_evidence_source"
            ),
            price_evidence_at=price_evidence_at,
            trader_id=str(getattr(strategy, "id", "") or "") or None,
            order_type="MARKET",
        )
        if recorded is not True:
            raise FixedCapitalAuthorizationDenied("immutable ENTRY_INTENT was not persisted")
        if not hasattr(client, "prepare_strategy_capital_reservation"):
            raise FixedCapitalAuthorizationDenied("reservation client is unavailable")
        prepared = client.prepare_strategy_capital_reservation(
            pool=pool,
            request_id=request_id,
            instrument_id=_canonical_text(instrument_id, "instrument_id"),
            position_side=normalized_position_side,
            order_class=_canonical_text(order_class, "order_class").upper(),
            side=normalized_side,
            desired_quantity=quantity,
            expires_at=_aware_datetime(expires_at, "expires_at"),
        )
        if getattr(prepared, "mode", None) != mode:
            raise FixedCapitalAuthorizationDenied("reservation mode evidence is contradictory")
        submitted = getattr(prepared, "submitted_quantity", None)
        if not isinstance(submitted, Decimal) or not submitted.is_finite() or submitted <= 0:
            raise FixedCapitalAuthorizationDenied("reservation quantity evidence is invalid")
        if mode == "observe":
            if submitted != quantity:
                raise FixedCapitalAuthorizationDenied("observe changed the submitted quantity")
            return FixedCapitalEntryPreparation(
                mode="observe",
                submitted_quantity=quantity,
                authority=authority,
                observation=getattr(prepared, "observation", None),
                native_side=getattr(prepared, "native_side", None),
                request_id=request_id,
                instrument_id=_canonical_text(instrument_id, "instrument_id"),
                position_side=normalized_position_side,
                desired_leverage=normalized_leverage,
                desired_margin_type=normalized_margin_mode,
            )
        authorization = getattr(prepared, "authorization", None)
        reservation_id = getattr(prepared, "reservation_id", None)
        claim_id = getattr(prepared, "claim_id", None)
        native_side = getattr(prepared, "native_side", None)
        if (
            not isinstance(authorization, dict)
            or submitted != quantity
            or not _is_canonical_text(reservation_id)
            or not _is_canonical_text(claim_id)
            or native_side != normalized_side
            or authorization.get("reservation_id") != reservation_id
            or authorization.get("claim_id") != claim_id
            or authorization.get("native_side") != native_side
        ):
            raise FixedCapitalAuthorizationDenied("enforce authorization is incomplete")
        requirement = getattr(prepared, "approved_reservation_requirement", None)
        requirement = _nonnegative_authoritative_decimal(
            requirement, "approved_reservation_requirement"
        )
        if (
            requirement <= 0
            or authorization.get("eligible") is not True
            or authorization.get("block_reason") is not None
            or authorization.get("state") != "HELD"
            or authorization.get("approved_order_quantity") != submitted
            or authorization.get("approved_reservation_requirement") != requirement
            or authorization.get("capital_policy_hash") != _runtime.policy.policy_hash
            or authorization.get("epoch_id") != authority.epoch_id
        ):
            raise FixedCapitalAuthorizationDenied("enforce authorization is incomplete")
        return FixedCapitalEntryPreparation(
            mode="enforce",
            submitted_quantity=submitted,
            authority=authority,
            authorization=authorization,
            approved_reservation_requirement=requirement,
            reservation_id=reservation_id,
            claim_id=claim_id,
            native_side=native_side,
            request_id=request_id,
            instrument_id=_canonical_text(instrument_id, "instrument_id"),
            position_side=normalized_position_side,
            desired_leverage=normalized_leverage,
            desired_margin_type=normalized_margin_mode,
        )
    except FixedCapitalAuthorizationDenied:
        if mode == "enforce":
            raise
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            authority=authority,
        )
    except Exception as exc:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                f"fixed capital preparation failed ({type(exc).__name__})"
            ) from exc
        _safe_log(
            strategy,
            "warning",
            f"[ACCOUNTING] observe reservation failed ({type(exc).__name__})",
        )
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            authority=authority,
        )


def authorize_fixed_capital_route(
    strategy: Any,
    *,
    prepared: FixedCapitalEntryPreparation,
    client_order_id: str,
    instrument_id: str,
    position_side: str,
    owner_instance_id: str,
    lease_expires_at: datetime,
    prove_risk_configuration: Callable[[dict[str, Any]], dict[str, Any]],
    now: datetime | None = None,
) -> FixedCapitalRouteAuthorization:
    """Acquire the lease, prove signed configuration, activate, then envelope."""
    if prepared.mode != "enforce" or prepared.authorization is None:
        raise FixedCapitalAuthorizationDenied("route authorization requires enforce preparation")
    request_id = _adapter_identity(client_order_id, "client_order_id")
    normalized_instrument = _adapter_identity(instrument_id, "instrument_id")
    normalized_position = _adapter_identity(position_side, "position_side").upper()
    owner_instance = _adapter_identity(owner_instance_id, "owner_instance_id")
    reservation_id = _adapter_identity(
        prepared.reservation_id,
        "reservation_id",
        uuid_required=True,
    )
    claim_id = _adapter_identity(
        prepared.claim_id,
        "claim_id",
        uuid_required=True,
    )
    if (
        request_id != prepared.request_id
        or normalized_instrument != prepared.instrument_id
        or normalized_position != prepared.position_side
        or prepared.native_side not in {"BUY", "SELL"}
    ):
        raise FixedCapitalAuthorizationDenied("prepared route identity is contradictory")
    _ensure_fixed_route_slot(strategy, request_id, reservation_id)
    client = getattr(strategy, "_nui_client", None)
    if client is None or not hasattr(client, "authorize_symbol_risk_configuration"):
        raise FixedCapitalAuthorizationDenied("symbol risk lease client is unavailable")
    lease = client.authorize_symbol_risk_configuration(
        reservation_id=reservation_id,
        pool=prepared.authority.pool_key if prepared.authority else "",
        instrument_id=normalized_instrument,
        owner_instance_id=owner_instance,
        expires_at=_aware_datetime(lease_expires_at, "lease_expires_at"),
    )
    if not isinstance(lease, dict):
        raise FixedCapitalAuthorizationDenied("symbol risk lease evidence is missing")
    lease_id = lease.get("lease_id")
    lease_generation = lease.get("fencing_generation")
    if (
        lease.get("reservation_id") != reservation_id
        or isinstance(lease_generation, bool)
        or not isinstance(lease_generation, int)
        or not 1 <= lease_generation <= (1 << 63) - 1
        or lease.get("state") != "HELD"
    ):
        raise FixedCapitalAuthorizationDenied("symbol risk lease evidence is contradictory")
    lease_id = _adapter_identity(lease_id, "lease_id", uuid_required=True)

    try:
        risk = prove_risk_configuration(dict(lease))
    except Exception as exc:
        raise FixedCapitalAuthorizationDenied("signed risk proof failed") from exc
    if not isinstance(risk, dict):
        raise FixedCapitalAuthorizationDenied("signed risk proof is missing")
    current = _aware_datetime(now or datetime.now(timezone.utc), "now")
    try:
        readback_at = _aware_datetime(
            risk.get("signed_readback_at"),
            "signed_readback_at",
        )
    except ValueError as exc:
        raise FixedCapitalAuthorizationDenied("signed risk proof is invalid") from exc
    age = current - readback_at
    if (
        risk.get("lease_id") != lease_id
        or isinstance(risk.get("lease_generation"), bool)
        or not isinstance(risk.get("lease_generation"), int)
        or risk.get("lease_generation") != lease_generation
        or risk.get("owner_instance_id") != owner_instance
        or risk.get("instrument_id") != normalized_instrument
        or risk.get("recovery_required") is not False
        or age > timedelta(seconds=30)
        or age < -timedelta(seconds=1)
    ):
        raise FixedCapitalAuthorizationDenied("signed risk proof is cross-identity or stale")

    pool = prepared.authority.pool_key if prepared.authority else ""
    futures = pool != "binance_spot"
    required_risk_fields = {
        "lease_id",
        "lease_generation",
        "owner_instance_id",
        "instrument_id",
        "recovery_required",
        "signed_readback_at",
    }
    if futures:
        required_risk_fields.update({"desired_leverage", "desired_margin_type"})
    if len(risk) != len(required_risk_fields) or any(
        field not in risk for field in required_risk_fields
    ):
        raise FixedCapitalAuthorizationDenied("signed risk proof shape is invalid")
    if futures:
        leverage = prepared.desired_leverage
        margin = prepared.desired_margin_type
        if (
            leverage is None
            or leverage != leverage.to_integral_value()
            or leverage < 1
            or risk.get("desired_leverage") != int(leverage)
            or risk.get("desired_margin_type") != _adapter_margin_mode(margin)
        ):
            raise FixedCapitalAuthorizationDenied("signed risk proof differs from intent")
    elif "desired_leverage" in risk or "desired_margin_type" in risk:
        raise FixedCapitalAuthorizationDenied("Spot risk proof contains Futures fields")

    submitted = _authoritative_decimal(
        prepared.submitted_quantity,
        "submitted_quantity",
    )
    requirement = _authoritative_decimal(
        prepared.approved_reservation_requirement,
        "approved_reservation_requirement",
    )
    accounting: dict[str, Any] = {
        "classification": "ENTRY_INCREASE",
        "request_id": request_id,
        "reservation_id": reservation_id,
        "approved_order_quantity": _canonical_fixed_point(submitted),
        "approved_reservation_requirement": _canonical_fixed_point(requirement),
        "owner_strategy_id": _adapter_identity(
            str(getattr(strategy, "id", "")),
            "strategy_id",
        ),
        "owner_instance_id": owner_instance,
        "symbol": _binance_symbol(normalized_instrument),
        "position_side": normalized_position,
        "native_side": prepared.native_side,
        "claim_id": claim_id,
        "lease_id": lease_id,
        "lease_generation": lease_generation,
        "recovery_required": False,
    }
    if futures:
        accounting["desired_leverage"] = int(prepared.desired_leverage)
        accounting["desired_margin_type"] = _adapter_margin_mode(
            prepared.desired_margin_type
        )
    if not hasattr(client, "activate_strategy_instrument_claim"):
        raise FixedCapitalAuthorizationDenied("claim activation client is unavailable")
    activation = client.activate_strategy_instrument_claim(
        reservation_id,
        request_id,
    )
    if (
        not isinstance(activation, dict)
        or activation.get("reservation_id") != reservation_id
        or activation.get("claim_id") != claim_id
        or activation.get("state") != "SUBMITTING"
        or activation.get("claim_state") != "ACTIVE"
    ):
        raise FixedCapitalAuthorizationDenied("claim activation evidence is contradictory")
    _register_fixed_capital_route_binding(strategy, request_id, accounting)
    return FixedCapitalRouteAuthorization(
        submitted_quantity=submitted,
        params={"accounting": dict(accounting)},
    )


def fixed_capital_route_binding(strategy: Any, client_order_id: str) -> dict[str, Any] | None:
    request_id = _canonical_text(client_order_id, "client_order_id")
    bindings = getattr(strategy, "_fixed_capital_route_bindings", None)
    if not isinstance(bindings, dict):
        return None
    result = bindings.get(request_id)
    return dict(result) if isinstance(result, dict) else None


def clear_fixed_capital_route_binding(
    strategy: Any,
    *,
    client_order_id: str,
    reservation_id: str,
) -> bool:
    request_id = _canonical_text(client_order_id, "client_order_id")
    expected_reservation = _canonical_text(reservation_id, "reservation_id")
    bindings = getattr(strategy, "_fixed_capital_route_bindings", None)
    if not isinstance(bindings, dict) or request_id not in bindings:
        return False
    current = bindings[request_id]
    if current.get("reservation_id") != expected_reservation:
        raise FixedCapitalAuthorizationDenied("terminal route identity is contradictory")
    del bindings[request_id]
    return True


def _register_fixed_capital_route_binding(
    strategy: Any,
    request_id: str,
    accounting: dict[str, Any],
) -> None:
    bindings = getattr(strategy, "_fixed_capital_route_bindings", None)
    if bindings is None:
        bindings = {}
        setattr(strategy, "_fixed_capital_route_bindings", bindings)
    if not isinstance(bindings, dict):
        raise FixedCapitalAuthorizationDenied("route binding registry is invalid")
    existing = bindings.get(request_id)
    if existing is not None and existing != accounting:
        raise FixedCapitalAuthorizationDenied("nonterminal route identity is contradictory")
    if existing is None and len(bindings) >= 1024:
        raise FixedCapitalAuthorizationDenied("route binding registry is full")
    bindings[request_id] = dict(accounting)


def _ensure_fixed_route_slot(
    strategy: Any,
    request_id: str,
    reservation_id: str,
) -> None:
    bindings = getattr(strategy, "_fixed_capital_route_bindings", None)
    if bindings is None:
        return
    if not isinstance(bindings, dict):
        raise FixedCapitalAuthorizationDenied("route binding registry is invalid")
    existing = bindings.get(request_id)
    if existing is not None and existing.get("reservation_id") != reservation_id:
        raise FixedCapitalAuthorizationDenied("nonterminal route identity is contradictory")
    if existing is None and len(bindings) >= 1024:
        raise FixedCapitalAuthorizationDenied("route binding registry is full")


def configured_fixed_fraction() -> Decimal | None:
    """Return the runner-validated fixed fraction without re-deriving it."""
    policy = _runtime.policy
    if policy is None or policy.slicing.mode != "fixed_fraction":
        return None
    return policy.slicing.fraction


def configured_capital_reservation_mode() -> str:
    """Return the runner-validated immutable reservation mode."""
    return _runtime.reservation_mode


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


def _nonnegative_authoritative_decimal(value: Any, field: str) -> Decimal:
    result = _authoritative_decimal(value, field)
    if result < 0:
        raise ValueError(f"{field} must be nonnegative")
    return result


def _nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def _is_canonical_text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and value == value.strip()
    )


def _canonical_text(value: Any, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if not _is_canonical_text(value):
        raise ValueError(f"{field} must be canonical text")
    return value


def _adapter_identity(
    value: Any,
    field: str,
    *,
    uuid_required: bool = False,
) -> str:
    normalized = _canonical_text(value, field)
    try:
        encoded = normalized.encode("utf-8")
    except UnicodeError as exc:
        raise FixedCapitalAuthorizationDenied(
            f"{field} is not canonical UTF-8"
        ) from exc
    if len(encoded) > 128:
        raise FixedCapitalAuthorizationDenied(f"{field} exceeds adapter bounds")
    if uuid_required:
        try:
            parsed = UUID(normalized)
        except (ValueError, AttributeError) as exc:
            raise FixedCapitalAuthorizationDenied(f"{field} must be UUID") from exc
        if str(parsed) != normalized:
            raise FixedCapitalAuthorizationDenied(f"{field} must be canonical UUID")
    return normalized


def _aware_datetime(value: Any, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{field} must be timezone-aware")
    return value


def _canonical_fixed_point(value: Decimal) -> str:
    normalized = _authoritative_decimal(value, "fixed_point")
    if normalized <= 0:
        raise FixedCapitalAuthorizationDenied("fixed-point evidence must be positive")
    exponent = normalized.as_tuple().exponent
    if normalized.adjusted() >= 20 or exponent < -18:
        raise FixedCapitalAuthorizationDenied("fixed-point evidence exceeds NUMERIC(38,18)")
    rendered = format(normalized, "f")
    integral, dot, fractional = rendered.partition(".")
    if (
        rendered.startswith("-")
        or len(integral) > 20
        or (dot and len(fractional) > 18)
    ):
        raise FixedCapitalAuthorizationDenied("fixed-point evidence exceeds NUMERIC(38,18)")
    return rendered


def _adapter_margin_mode(value: str | None) -> str:
    normalized = str(value or "").strip().upper()
    if normalized in {"CROSS", "CROSSED"}:
        return "CROSSED"
    if normalized == "ISOLATED":
        return normalized
    raise FixedCapitalAuthorizationDenied("margin mode is not canonical")


def _binance_symbol(instrument_id: str) -> str:
    symbol = instrument_id.split(".", 1)[0]
    if symbol.endswith("-PERP"):
        symbol = symbol[:-5]
    if not symbol or not symbol.isascii() or not symbol.isalnum() or symbol != symbol.upper():
        raise FixedCapitalAuthorizationDenied("instrument has no canonical Binance symbol")
    return symbol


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
