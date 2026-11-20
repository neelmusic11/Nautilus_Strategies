"""Shared shadow comparison and gated fixed-capital entry authorization.

Off mode preserves the Phase-3 observational behavior exactly. Observe records
and evaluates the immutable request without changing its quantity. Enforce is
the only mode allowed to reserve, acquire a symbol lease, activate SUBMITTING,
or emit the exact Task-4.3 adapter envelope.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Callable
from uuid import UUID

from strategies.shared.capital_policy import CapitalPolicy


@dataclass(frozen=True, slots=True)
class StrategyCapitalRuntime:
    accounting_mode: str = "off"
    reservation_mode: str = "off"
    runtime_mode: str = "dry"
    policy: CapitalPolicy | None = None
    entry_strategy: Any | None = None
    owner_instance_id: str | None = None
    futures_leverages: tuple[tuple[str, Decimal], ...] = ()
    futures_margin_types: tuple[tuple[str, str], ...] = ()
    futures_default_margin_type: str | None = None


@dataclass(frozen=True, slots=True)
class FixedCapitalFuturesRiskTarget:
    """One explicit runner target; absent fields require fresh venue evidence."""

    leverage: Decimal | None
    margin_mode: str | None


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
    capital_adjustment_hash: str | None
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


@dataclass(frozen=True, slots=True)
class FixedCapitalBootstrapClaim:
    """One exact durable ownership identity restored before reconciliation."""

    strategy_id: str
    pool_key: str
    claim_id: str
    reservation_id: str
    instrument_id: str
    position_side: str
    venue_position_id: str | None
    request_id: str
    client_order_id: str | None
    claim_lifecycle_state: str
    reservation_state: str


@dataclass(slots=True)
class _FixedCapitalLifecycleBinding:
    strategy_id: str
    pool_key: str
    claim_id: str
    reservation_id: str
    instrument_id: str
    position_side: str
    venue_position_id: str | None
    request_id: str
    client_order_id: str | None
    claim_lifecycle_state: str
    reservation_state: str
    venue_order_id: str | None
    held_quantity: Decimal
    committed_quantity: Decimal
    approved_order_quantity: Decimal | None = None
    route_strategy: Any | None = None
    released_local_denial: bool = False
    consumed_fill_ids: set[str] | None = None

    def __post_init__(self) -> None:
        if self.consumed_fill_ids is None:
            self.consumed_fill_ids = set()


class FixedCapitalAuthorizationDenied(RuntimeError):
    """Raised before route when enforce evidence is absent or contradictory."""


_FIXED_CAPITAL_AUTHORITY_UNSET = object()
_runtime = StrategyCapitalRuntime()
_MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY = 1024
_fixed_capital_bootstrapped_pools: set[tuple[str, str]] = set()
_fixed_capital_execution_ready: set[tuple[str, str]] = set()
_fixed_capital_lifecycle_bindings: dict[
    tuple[str, str],
    _FixedCapitalLifecycleBinding,
] = {}
_fixed_capital_lifecycle_clients: dict[str, Any] = {}


def _reset_fixed_capital_lifecycle_for_tests() -> None:
    """Clear process-local lifecycle state.  Tests only; never called at runtime."""
    _fixed_capital_bootstrapped_pools.clear()
    _fixed_capital_execution_ready.clear()
    _fixed_capital_lifecycle_bindings.clear()
    _fixed_capital_lifecycle_clients.clear()


def fixed_capital_execution_ready(strategy_id: str, pool: str) -> bool:
    """Return whether exact enforce bootstrap completed for this domain."""
    return (_canonical_text(strategy_id, "strategy_id"), pool.strip().lower()) in (
        _fixed_capital_execution_ready
    )


def bootstrap_fixed_capital_reservations(
    *,
    client: Any,
    pool: str,
    strategy_id: str,
    register_claim: Callable[[FixedCapitalBootstrapClaim], Any],
) -> tuple[FixedCapitalBootstrapClaim, ...]:
    """Read once, validate completely, then register exact durable claims.

    Validation is deliberately completed before the first core registration so
    a malformed later row cannot leave a partially-authoritative registry.
    """
    expected_pool = _canonical_text(pool, "pool")
    expected_strategy = _canonical_text(strategy_id, "strategy_id")
    domain = (expected_strategy, expected_pool.lower())
    if domain in _fixed_capital_bootstrapped_pools:
        raise RuntimeError("fixed capital pool was already bootstrapped")
    _fixed_capital_bootstrapped_pools.add(domain)

    try:
        raw_rows = client.read_strategy_reservation_bootstrap(pool=expected_pool)
        if not isinstance(raw_rows, (tuple, list)):
            raise RuntimeError("bootstrap result is not a finite row sequence")
        if len(raw_rows) > _MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY:
            raise RuntimeError("fixed capital lifecycle registry is full")
        claims: list[FixedCapitalBootstrapClaim] = []
        bindings: list[_FixedCapitalLifecycleBinding] = []
        reservation_ids: set[str] = set()
        client_order_ids: set[str] = set()
        claim_identities: dict[str, tuple[str, str, str, str | None]] = {}
        for raw in raw_rows:
            if not isinstance(raw, dict):
                raise RuntimeError("bootstrap row is malformed")
            row_pool = _canonical_text(raw.get("pool_key"), "pool_key")
            row_strategy = _canonical_text(raw.get("strategy_id"), "strategy_id")
            if row_strategy != expected_strategy:
                raise RuntimeError("bootstrap returned a cross-strategy row")
            if row_pool.lower() != expected_pool.lower():
                raise RuntimeError("bootstrap returned a cross-pool row")
            reservation_id = _uuid_text(raw.get("reservation_id"), "reservation_id")
            claim_id = _uuid_text(raw.get("claim_id"), "claim_id")
            if reservation_id in reservation_ids:
                raise RuntimeError("bootstrap returned a duplicate reservation")
            reservation_ids.add(reservation_id)
            instrument_id = _canonical_text(raw.get("instrument_id"), "instrument_id")
            position_side = _canonical_text(
                raw.get("position_side"), "position_side"
            ).upper()
            if position_side not in {"LONG", "SHORT", "BOTH"}:
                raise RuntimeError("bootstrap row position side is invalid")
            venue_position_id = raw.get("venue_position_id")
            if venue_position_id is not None:
                venue_position_id = _canonical_text(
                    venue_position_id, "venue_position_id"
                )
                if position_side not in {"LONG", "SHORT"} or venue_position_id != (
                    f"{instrument_id}-{position_side}"
                ):
                    raise RuntimeError("bootstrap row venue position is not exact")
            request_id = _canonical_text(raw.get("request_id"), "request_id")
            claim_identity = (
                row_pool.lower(),
                instrument_id,
                position_side,
                venue_position_id,
            )
            existing_claim_identity = claim_identities.get(claim_id)
            if (
                existing_claim_identity is not None
                and existing_claim_identity != claim_identity
            ):
                raise RuntimeError("bootstrap returned contradictory claim identity")
            claim_identities[claim_id] = claim_identity
            client_order_id = raw.get("client_order_id")
            if client_order_id is not None:
                client_order_id = _canonical_text(
                    client_order_id, "client_order_id"
                )
                if client_order_id in client_order_ids:
                    raise RuntimeError("bootstrap returned a duplicate client order")
                client_order_ids.add(client_order_id)
            claim_state = _canonical_text(
                raw.get("claim_lifecycle_state"), "claim_lifecycle_state"
            ).upper()
            if claim_state not in {
                "PROVISIONAL",
                "ACTIVE",
                "RELEASING",
                "RECOVERY_REQUIRED",
            }:
                raise RuntimeError("bootstrap claim lifecycle is invalid")
            reservation_state = _canonical_text(
                raw.get("reservation_state"), "reservation_state"
            ).upper()
            if reservation_state not in {
                "HELD",
                "SUBMITTING",
                "SUBMITTED",
                "PARTIALLY_FILLED",
                "FILLED",
                "RELEASE_PENDING",
                "EXPIRED_BLOCKED",
            }:
                raise RuntimeError("bootstrap reservation lifecycle is invalid")
            if reservation_state != "FILLED" and client_order_id is None:
                raise RuntimeError(
                    "bootstrap nonterminal reservation is missing client order"
                )
            held = _nonnegative_authoritative_decimal(
                raw.get("held_quantity"), "held_quantity"
            )
            committed = _nonnegative_authoritative_decimal(
                raw.get("committed_quantity"), "committed_quantity"
            )
            venue_order_id = raw.get("venue_order_id")
            if venue_order_id is not None:
                venue_order_id = _canonical_text(
                    venue_order_id, "venue_order_id"
                )
                if reservation_state in {"HELD", "SUBMITTING"}:
                    raise RuntimeError(
                        "bootstrap venue order contradicts reservation lifecycle"
                    )
            elif reservation_state in {
                "SUBMITTED",
                "PARTIALLY_FILLED",
                "FILLED",
                "RELEASE_PENDING",
            }:
                raise RuntimeError(
                    "bootstrap venue order is missing for routed reservation"
                )
            claim = FixedCapitalBootstrapClaim(
                strategy_id=row_strategy,
                pool_key=row_pool,
                claim_id=claim_id,
                reservation_id=reservation_id,
                instrument_id=instrument_id,
                position_side=position_side,
                venue_position_id=venue_position_id,
                request_id=request_id,
                client_order_id=client_order_id,
                claim_lifecycle_state=claim_state,
                reservation_state=reservation_state,
            )
            claims.append(claim)
            if reservation_state != "FILLED":
                bindings.append(
                    _FixedCapitalLifecycleBinding(
                        strategy_id=row_strategy,
                        pool_key=row_pool,
                        claim_id=claim_id,
                        reservation_id=reservation_id,
                        instrument_id=instrument_id,
                        position_side=position_side,
                        venue_position_id=venue_position_id,
                        request_id=request_id,
                        client_order_id=client_order_id,
                        claim_lifecycle_state=claim_state,
                        reservation_state=reservation_state,
                        venue_order_id=venue_order_id,
                        held_quantity=held,
                        committed_quantity=committed,
                    ),
                )
        new_binding_keys = {
            (binding.strategy_id, binding.client_order_id)
            for binding in bindings
            if binding.client_order_id is not None
        }
        if any(
            key in _fixed_capital_lifecycle_bindings
            for key in new_binding_keys
        ):
            raise RuntimeError("bootstrap lifecycle identity is already registered")
        existing_binding_count = sum(
            owner == expected_strategy
            for owner, _ in _fixed_capital_lifecycle_bindings
        )
        if (
            existing_binding_count + len(new_binding_keys)
            > _MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY
        ):
            raise RuntimeError("fixed capital lifecycle registry is full")
        existing_client = _fixed_capital_lifecycle_clients.get(expected_strategy)
        if existing_client is not None and existing_client is not client:
            raise RuntimeError("fixed capital lifecycle client identity is contradictory")
        # Multiple reservations may reuse one ACTIVE claim.  Register that
        # exact native-position identity once, never as an instrument wildcard.
        registered_claim_ids: set[str] = set()
        for claim in claims:
            if claim.claim_id in registered_claim_ids:
                continue
            register_claim(claim)
            registered_claim_ids.add(claim.claim_id)
        for binding in bindings:
            if binding.client_order_id is not None:
                _fixed_capital_lifecycle_bindings[
                    (binding.strategy_id, binding.client_order_id)
                ] = binding
        # One SDK client is shared by every ready pool domain for a strategy;
        # callers never select a client ambiguously by pool.
        _fixed_capital_lifecycle_clients[expected_strategy] = client
        _fixed_capital_execution_ready.add(domain)
        return tuple(claims)
    except Exception:
        _fixed_capital_execution_ready.discard(domain)
        for key, binding in tuple(_fixed_capital_lifecycle_bindings.items()):
            if (
                key[0] == expected_strategy
                and binding.pool_key.lower() == expected_pool.lower()
            ):
                del _fixed_capital_lifecycle_bindings[key]
        if not any(
            owner == expected_strategy
            for owner, _ in _fixed_capital_execution_ready
        ):
            _fixed_capital_lifecycle_clients.pop(expected_strategy, None)
        raise


def replay_fixed_capital_local_denials(
    *,
    strategy_id: str,
    client: Any,
    has_durable_local_denial: Callable[[_FixedCapitalLifecycleBinding], bool],
) -> int:
    """Replay only rows for which the bridge can prove durable local denial."""
    expected_strategy = _canonical_text(strategy_id, "strategy_id")
    released = 0
    for (owner, _), binding in tuple(_fixed_capital_lifecycle_bindings.items()):
        if owner != expected_strategy or binding.released_local_denial:
            continue
        if binding.venue_order_id is not None or binding.reservation_state != "SUBMITTING":
            continue
        if not has_durable_local_denial(binding):
            continue
        if _release_fixed_capital_local_denial(binding, client):
            released += 1
    return released


def process_fixed_capital_order_event(
    *,
    strategy_id: str,
    event: Any,
    event_type: str,
    durable_event_id: int | None,
    client: Any | None = None,
    order: Any | None = None,
) -> bool:
    """Advance one registered reservation only after its event is durable."""
    owner = _canonical_text(strategy_id, "strategy_id")
    client_order_id = _event_identity(event, "client_order_id")
    binding = _fixed_capital_lifecycle_bindings.get((owner, client_order_id))
    if binding is None:
        return True  # exits and pre-Phase-4 orders are intentionally unaffected
    if isinstance(durable_event_id, bool) or not isinstance(durable_event_id, int):
        return False
    if durable_event_id <= 0:
        return False
    lifecycle_client = client or _fixed_capital_lifecycle_clients.get(owner)
    if lifecycle_client is None:
        return False
    normalized_type = _canonical_text(event_type, "event_type").upper()
    venue_order_id = _optional_event_identity(event, "venue_order_id")

    if normalized_type == "DENIED":
        if venue_order_id is not None:
            return False
        return _release_fixed_capital_local_denial(binding, lifecycle_client)
    if normalized_type in {"REJECTED", "CANCELED", "CANCELLED", "EXPIRED"}:
        # Venue terminal evidence is not authority for strategy-role release;
        # the signed coordinator owns remainder finalization.  It is sufficient
        # to retire this process-local route identity so the bounded registry
        # cannot leak terminal entries.
        if venue_order_id is None or binding.venue_order_id not in {
            None,
            venue_order_id,
        }:
            return False
        binding.venue_order_id = venue_order_id
        _clear_terminal_lifecycle_binding(binding)
        return True
    if normalized_type == "ACCEPTED":
        if venue_order_id is None:
            return False
        if binding.reservation_state == "SUBMITTED" and binding.venue_order_id == venue_order_id:
            return True
        try:
            result = lifecycle_client.mark_strategy_reservation_submitted(
                binding.reservation_id,
                client_order_id,
                venue_order_id,
            )
        except Exception:
            return False
        if (
            not isinstance(result, dict)
            or result.get("reservation_id") != binding.reservation_id
            or result.get("state") != "SUBMITTED"
        ):
            return False
        binding.reservation_state = "SUBMITTED"
        binding.venue_order_id = venue_order_id
        return True
    if normalized_type == "FILLED":
        return _consume_fixed_capital_fill(
            binding=binding,
            event=event,
            order=order,
            client=lifecycle_client,
        )
    return True


def consume_fixed_capital_fill(strategy: Any, event: Any, *, order: Any) -> bool:
    """Idempotently consume one entry fill before legacy final-slice logic."""
    if _runtime.reservation_mode != "enforce":
        return True
    owner = _strategy_id(strategy)
    client_order_id = _event_identity(event, "client_order_id")
    binding = _fixed_capital_lifecycle_bindings.get((owner, client_order_id))
    if binding is None:
        return True
    venue_fill_id = _optional_event_identity(event, "trade_id")
    if (
        venue_fill_id is not None
        and binding.consumed_fill_ids is not None
        and venue_fill_id in binding.consumed_fill_ids
    ):
        return True
    # The bridge starts before strategies and owns durable order-event writes.
    # Never race it by calling the protected DB function without its row.
    return False


def fixed_capital_lifecycle_client(strategy_id: str) -> Any | None:
    """Return the bootstrap-owned SDK client for the in-process bridge."""
    return _fixed_capital_lifecycle_clients.get(
        _canonical_text(strategy_id, "strategy_id")
    )


def fixed_capital_lifecycle_reservation_id(
    *,
    strategy_id: str,
    client_order_id: str,
    instrument_id: str,
) -> str | None:
    """Return the exact bound reservation for the protected bridge writer."""
    owner = _canonical_text(strategy_id, "strategy_id")
    client_id = _canonical_text(client_order_id, "client_order_id")
    instrument = _canonical_text(instrument_id, "instrument_id")
    binding = _fixed_capital_lifecycle_bindings.get((owner, client_id))
    if binding is None:
        return None
    if binding.instrument_id != instrument:
        raise FixedCapitalAuthorizationDenied(
            "lifecycle writer identity is contradictory"
        )
    return binding.reservation_id


def _release_fixed_capital_local_denial(
    binding: _FixedCapitalLifecycleBinding,
    client: Any,
) -> bool:
    if binding.released_local_denial:
        return True
    if not _lifecycle_route_binding_is_exact(binding):
        return False
    try:
        result = client.release_proven_unsubmitted_strategy_reservation(
            binding.reservation_id,
        )
    except Exception:
        return False
    if (
        not isinstance(result, dict)
        or result.get("reservation_id") != binding.reservation_id
        or result.get("claim_id") != binding.claim_id
        or result.get("state") != "RELEASED"
    ):
        return False
    binding.released_local_denial = True
    binding.reservation_state = "RELEASED"
    binding.held_quantity = Decimal(0)
    _clear_terminal_lifecycle_binding(binding)
    return True


def _consume_fixed_capital_fill(
    *,
    binding: _FixedCapitalLifecycleBinding,
    event: Any,
    order: Any,
    client: Any,
) -> bool:
    venue_order_id = _optional_event_identity(event, "venue_order_id")
    venue_fill_id = _optional_event_identity(event, "trade_id")
    if venue_order_id is None or venue_fill_id is None or order is None:
        return False
    if binding.venue_order_id not in {None, venue_order_id}:
        return False
    assert binding.consumed_fill_ids is not None
    if venue_fill_id in binding.consumed_fill_ids:
        return True
    if not _lifecycle_route_binding_is_exact(binding):
        return False
    try:
        fill_quantity = _quantity_decimal(getattr(event, "last_qty", None), "last_qty")
        order_quantity = _quantity_decimal(
            getattr(order, "quantity", None),
            "order.quantity",
        )
        if fill_quantity <= 0 or order_quantity <= 0 or fill_quantity > order_quantity:
            return False
        total_requirement = binding.held_quantity + binding.committed_quantity
        if total_requirement <= 0:
            return False
        order_status = getattr(order, "status", None)
        order_status_name = getattr(order_status, "name", None)
        final_slice = str(order_status_name or order_status).upper() == "FILLED"
        if final_slice:
            transition_requirement = binding.held_quantity
            requirement = transition_requirement
        else:
            cumulative_fill_quantity = _quantity_decimal(
                getattr(order, "filled_qty", None),
                "order.filled_qty",
            )
            if (
                cumulative_fill_quantity < fill_quantity
                or cumulative_fill_quantity > order_quantity
            ):
                return False
            with localcontext() as context:
                context.prec = 80
                target_committed = (
                    total_requirement * cumulative_fill_quantity / order_quantity
                ).quantize(
                    Decimal("0.000000000000000001"),
                    rounding=ROUND_HALF_UP,
                )
                transition_requirement = (
                    target_committed - binding.committed_quantity
                )
                requirement = transition_requirement
                if requirement <= 0:
                    # The protected writer ignores this estimate on an exact
                    # replay, while the SDK still requires a positive Decimal.
                    requirement = Decimal("0.000000000000000001")
        if requirement <= 0:
            return False
        reflected_at = _timestamp_ns_datetime(getattr(event, "ts_event", None))
    except Exception:
        return False
    try:
        result = client.consume_strategy_reservation(
            binding.reservation_id,
            venue_order_id,
            venue_fill_id,
            requirement,
            reflected_at,
        )
    except Exception:
        return False
    if not isinstance(result, dict) or result.get("reservation_id") != binding.reservation_id:
        return False
    held = result.get("held_quantity")
    committed = result.get("committed_quantity")
    if (
        not isinstance(held, Decimal)
        or not isinstance(committed, Decimal)
        or not held.is_finite()
        or not committed.is_finite()
        or held < 0
        or committed < 0
        or held + committed != total_requirement
    ):
        return False
    expected_held = binding.held_quantity - transition_requirement
    expected_committed = binding.committed_quantity + transition_requirement
    expected_state = "FILLED" if final_slice else "PARTIALLY_FILLED"
    exact_transition = (
        transition_requirement > 0
        and result.get("state") == expected_state
        and held == expected_held
        and committed == expected_committed
        and (not final_slice or held == 0)
        and (final_slice or held > 0)
    )
    replayed = result.get("replayed") is True
    if replayed:
        exact_current = (
            binding.reservation_state == "PARTIALLY_FILLED"
            and result.get("state") == binding.reservation_state
            and held == binding.held_quantity
            and committed == binding.committed_quantity
        )
        if not exact_current and not exact_transition:
            return False
    elif not exact_transition:
        return False
    binding.reservation_state = result["state"]
    binding.venue_order_id = venue_order_id
    binding.held_quantity = held
    binding.committed_quantity = committed
    binding.consumed_fill_ids.add(venue_fill_id)
    if binding.reservation_state == "FILLED":
        _clear_terminal_lifecycle_binding(binding)
    return True


def _lifecycle_route_binding_is_exact(binding: _FixedCapitalLifecycleBinding) -> bool:
    strategy = binding.route_strategy
    if strategy is None:
        return True
    current = fixed_capital_route_binding(strategy, binding.client_order_id or "")
    return (
        current is not None
        and current.get("reservation_id") == binding.reservation_id
    )


def _clear_terminal_lifecycle_binding(binding: _FixedCapitalLifecycleBinding) -> None:
    strategy = binding.route_strategy
    if strategy is not None and binding.client_order_id is not None:
        clear_fixed_capital_route_binding(
            strategy,
            client_order_id=binding.client_order_id,
            reservation_id=binding.reservation_id,
        )
    key = (binding.strategy_id, binding.client_order_id or binding.request_id)
    if _fixed_capital_lifecycle_bindings.get(key) is binding:
        del _fixed_capital_lifecycle_bindings[key]


def _uuid_text(value: Any, name: str) -> str:
    text = _canonical_text(value, name)
    try:
        parsed = UUID(text)
    except (ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"bootstrap {name} is not a UUID") from exc
    if str(parsed) != text.lower():
        raise RuntimeError(f"bootstrap {name} is not canonical")
    return str(parsed)


def _event_identity(event: Any, name: str) -> str:
    value = getattr(event, name, None)
    raw = getattr(value, "value", value)
    return _canonical_text(raw, name)


def _optional_event_identity(event: Any, name: str) -> str | None:
    value = getattr(event, name, None)
    if value is None:
        return None
    raw = getattr(value, "value", value)
    rendered = str(raw).strip()
    if not rendered:
        return None
    if rendered != str(raw):
        return None
    return rendered


def _quantity_decimal(value: Any, name: str) -> Decimal:
    callback = getattr(value, "as_decimal", None)
    if not callable(callback):
        raise ValueError(f"{name} does not expose exact Decimal quantity")
    result = callback()
    if not isinstance(result, Decimal) or not result.is_finite():
        raise ValueError(f"{name} is not exact finite Decimal")
    return result


def _timestamp_ns_datetime(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("event timestamp is not positive nanoseconds")
    seconds, nanoseconds = divmod(value, 1_000_000_000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(
        microsecond=nanoseconds // 1000,
    )


def configure_strategy_capital_runtime(
    *,
    accounting_mode: str,
    runtime_mode: str,
    policy: CapitalPolicy | None,
    reservation_mode: str = "off",
) -> StrategyCapitalRuntime:
    """Install the runner-validated policy for this one-strategy process."""
    global _runtime
    if _runtime.entry_strategy is not None:
        raise RuntimeError("fixed capital entry authority is already bound")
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


def _reset_strategy_capital_runtime_for_tests() -> None:
    """Reset process-local capital runtime. Tests only; never called at runtime."""
    global _runtime
    _runtime = StrategyCapitalRuntime()


def bind_fixed_capital_entry_authority(
    *,
    strategy: Any,
    owner_instance_id: Any,
    futures_leverages: Any,
    futures_margin_types: Any,
    futures_default_margin_type: Any,
) -> StrategyCapitalRuntime | None:
    """Bind the built strategy to its node UUID and explicit runner targets.

    Off and observe remain exact no-ops. Enforce binds once per configured
    one-strategy process; identity and targets cannot be inferred later from a
    strategy, trader, hostname, or adapter default.
    """
    global _runtime
    if _runtime.reservation_mode != "enforce":
        return None
    if _runtime.entry_strategy is not None:
        raise RuntimeError("fixed capital entry authority is already bound")
    if strategy is None:
        raise ValueError("entry strategy is required")
    owner = _runner_owner_instance_id(owner_instance_id)
    leverage_targets = _runner_target_mapping(
        futures_leverages,
        value_normalizer=_runner_leverage,
        name="futures leverage",
    )
    margin_targets = _runner_target_mapping(
        futures_margin_types,
        value_normalizer=_runner_margin_mode,
        name="futures margin",
    )
    default_margin = (
        None
        if futures_default_margin_type is None
        or str(futures_default_margin_type).strip() == ""
        else _runner_margin_mode(futures_default_margin_type)
    )
    _runtime = replace(
        _runtime,
        entry_strategy=strategy,
        owner_instance_id=owner,
        futures_leverages=leverage_targets,
        futures_margin_types=margin_targets,
        futures_default_margin_type=default_margin,
    )
    return _runtime


def configured_fixed_capital_owner_instance_id(strategy: Any) -> str | None:
    """Return only the node UUID bound to this exact built strategy."""
    if _runtime.reservation_mode != "enforce":
        return None
    _require_bound_entry_strategy(strategy)
    return _runtime.owner_instance_id


def configured_futures_risk_target(
    strategy: Any,
    symbol: Any,
) -> FixedCapitalFuturesRiskTarget | None:
    """Return the exact explicit target, never a fabricated leverage default."""
    if _runtime.reservation_mode != "enforce":
        return None
    _require_bound_entry_strategy(strategy)
    normalized_symbol = _runner_symbol(symbol)
    leverage = dict(_runtime.futures_leverages).get(normalized_symbol)
    margin = dict(_runtime.futures_margin_types).get(
        normalized_symbol,
        _runtime.futures_default_margin_type,
    )
    if leverage is None and margin is None:
        return None
    return FixedCapitalFuturesRiskTarget(
        leverage=leverage,
        margin_mode=margin,
    )


def _require_bound_entry_strategy(strategy: Any) -> None:
    if _runtime.entry_strategy is None or _runtime.owner_instance_id is None:
        raise FixedCapitalAuthorizationDenied(
            "fixed capital entry strategy is not bound",
        )
    if strategy is not _runtime.entry_strategy:
        raise FixedCapitalAuthorizationDenied(
            "fixed capital entry strategy identity is contradictory",
        )


def _runner_owner_instance_id(value: Any) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError("owner instance id must be a canonical UUID")
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("owner instance id must be a canonical UUID") from exc
    if str(parsed) != value or parsed.version != 4:
        raise ValueError("owner instance id must be a canonical UUID4")
    return value


def _runner_target_mapping(
    value: Any,
    *,
    value_normalizer: Callable[[Any], Any],
    name: str,
) -> tuple[tuple[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise TypeError(f"{name} targets must be a mapping")
    normalized: dict[str, Any] = {}
    for raw_symbol, raw_target in value.items():
        if not isinstance(raw_symbol, str):
            raise TypeError(f"{name} target symbol must be a string")
        symbol = _runner_symbol(raw_symbol)
        if symbol in normalized:
            raise ValueError(f"{name} targets contain a duplicate symbol")
        normalized[symbol] = value_normalizer(raw_target)
    return tuple(sorted(normalized.items()))


def _runner_symbol(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("futures target symbol must be a string")
    normalized = value.strip().upper()
    if (
        not normalized
        or not normalized.isascii()
        or not normalized.isalnum()
    ):
        raise ValueError("futures target symbol must be ASCII alphanumeric")
    return normalized


def _runner_leverage(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise TypeError("futures leverage must be an exact integer")
    try:
        leverage = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("futures leverage must be an exact integer") from exc
    if (
        not leverage.is_finite()
        or leverage != leverage.to_integral_value()
        or leverage < 1
        or leverage > 125
    ):
        raise ValueError("futures leverage must be an integer in [1, 125]")
    return leverage


def _runner_margin_mode(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("futures margin mode must be canonical")
    normalized = value.strip().upper()
    if normalized in {"CROSS", "CROSSED"}:
        return "CROSSED"
    if normalized == "ISOLATED":
        return normalized
    raise ValueError("futures margin mode must be ISOLATED or CROSSED")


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

        capital_adjustment_version = _nonnegative_int(
            raw.get("capital_adjustment_version"), "capital_adjustment_version"
        )
        raw_capital_adjustment_hash = raw.get("capital_adjustment_hash")
        if capital_adjustment_version == 0:
            if raw_capital_adjustment_hash is not None:
                raise ValueError(
                    "capital_adjustment_hash must be absent at version zero"
                )
            capital_adjustment_hash = None
        else:
            capital_adjustment_hash = _canonical_text(
                raw_capital_adjustment_hash, "capital_adjustment_hash"
            )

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
            capital_adjustment_version=capital_adjustment_version,
            capital_adjustment_hash=capital_adjustment_hash,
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


def _persist_entry_intent(
    strategy: Any,
    *,
    client_order_id: Any,
    instrument_id: Any,
    side: Any,
    position_side: Any,
    desired_capital: Any,
    desired_quantity: Any,
    price_evidence: Any,
    price_evidence_source: Any,
    leverage: Any,
    margin_mode: Any,
    price_evidence_at: datetime | None,
    authority: FixedCapitalAuthority | None,
) -> bool:
    """Normalize and persist one immutable intent without authorizing a route."""
    policy = _runtime.policy
    client = getattr(strategy, "_nui_client", None)
    if (
        policy is None
        or client is None
        or not hasattr(client, "record_strategy_entry_intent")
    ):
        _safe_log(strategy, "warning", "[ACCOUNTING] entry intent client unavailable")
        return False

    try:
        request_id = _canonical_text(client_order_id, "client_order_id")
        normalized_instrument = _canonical_text(instrument_id, "instrument_id")
        normalized_side = _canonical_text(side, "side").upper()
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("entry side must be BUY or SELL")
        normalized_position_side = _canonical_text(
            position_side, "position_side"
        ).upper()
        capital = _decimal(desired_capital, "desired_capital")
        quantity = _decimal(desired_quantity, "desired_quantity")
        price = _decimal(price_evidence, "price_evidence")
        source = _canonical_text(price_evidence_source, "price_evidence_source")
        if price_evidence_at is not None:
            price_evidence_at = _aware_datetime(
                price_evidence_at, "price_evidence_at"
            )
        if policy.pool == "binance_spot":
            normalized_leverage: Decimal | None = Decimal("1")
            normalized_margin_mode: str | None = "SPOT"
        elif leverage is None and margin_mode is None:
            normalized_leverage = None
            normalized_margin_mode = None
        elif leverage is not None and str(margin_mode or "").strip():
            normalized_leverage = _decimal(leverage, "leverage")
            normalized_margin_mode = _canonical_text(
                margin_mode, "margin_mode"
            ).upper()
        else:
            raise ValueError("leverage and margin mode evidence must be paired")

        authority_values = {
            "authority_epoch_id": None,
            "authority_allocation_version": None,
            "authority_allocation_config_hash": None,
            "authority_capital_adjustment_version": None,
            "authority_capital_adjustment_hash": None,
            "authority_frozen_allocated_budget": None,
        }
        if authority is not None:
            authority_values = {
                "authority_epoch_id": authority.epoch_id,
                "authority_allocation_version": authority.allocation_version,
                "authority_allocation_config_hash": authority.allocation_config_hash,
                "authority_capital_adjustment_version": (
                    authority.capital_adjustment_version
                ),
                "authority_capital_adjustment_hash": (
                    authority.capital_adjustment_hash
                ),
                "authority_frozen_allocated_budget": (
                    authority.frozen_allocated_budget
                ),
            }
        recorded = client.record_strategy_entry_intent(
            request_id=request_id,
            pool=policy.pool,
            client_order_id=request_id,
            instrument_id=normalized_instrument,
            side=normalized_side,
            position_side=normalized_position_side,
            desired_capital=capital,
            desired_quantity=quantity,
            desired_notional=quantity * price,
            leverage=normalized_leverage,
            margin_mode=normalized_margin_mode,
            intent_config_hash=policy.policy_hash,
            price_evidence=price,
            price_evidence_source=source,
            price_evidence_at=price_evidence_at,
            trader_id=str(getattr(strategy, "id", "") or "") or None,
            order_type="MARKET",
            **authority_values,
        )
    except Exception as exc:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] entry intent diagnostic failed "
            f"({type(exc).__name__}); submission unchanged",
        )
        return False
    if recorded is not True:
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] immutable entry intent was not persisted; "
            "submission unchanged",
        )
        return False
    return True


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
    authority: FixedCapitalAuthority | None | object = _FIXED_CAPITAL_AUTHORITY_UNSET,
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
        request_id = _canonical_text(client_order_id, "client_order_id")
        normalized_instrument = _canonical_text(instrument_id, "instrument_id")
        normalized_side = _canonical_text(side, "side").upper()
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("entry side must be BUY or SELL")
        normalized_position_side = _canonical_text(
            position_side, "position_side"
        ).upper()
        normalized_price_source = _canonical_text(
            price_evidence_source, "price_evidence_source"
        )
        pool = _runtime.policy.pool
        if pool == "binance_spot":
            normalized_leverage: Decimal | None = Decimal("1")
            normalized_margin_mode: str | None = "SPOT"
        elif leverage is None and margin_mode is None:
            normalized_leverage = None
            normalized_margin_mode = None
        elif leverage is not None and str(margin_mode or "").strip():
            normalized_leverage = _authoritative_decimal(leverage, "leverage")
            normalized_margin_mode = _canonical_text(
                margin_mode, "margin_mode"
            ).upper()
        else:
            raise ValueError("leverage and margin mode evidence must be paired")
    except (TypeError, ValueError) as exc:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                "fixed capital entry evidence is invalid"
            ) from exc
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] observe fixed capital entry evidence is malformed",
        )
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=desired_quantity,
        )
    if authority is _FIXED_CAPITAL_AUTHORITY_UNSET:
        authority = read_fixed_capital_authority(strategy)
    elif authority is not None and not isinstance(authority, FixedCapitalAuthority):
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                "fixed capital authority evidence is invalid"
            )
        _safe_log(
            strategy,
            "warning",
            "[ACCOUNTING] observe fixed capital authority evidence is invalid",
        )
        authority = None
    if authority is None:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied("fixed capital authority is unavailable")
    recorded = _persist_entry_intent(
        strategy,
        client_order_id=request_id,
        instrument_id=normalized_instrument,
        side=normalized_side,
        position_side=normalized_position_side,
        desired_capital=capital,
        desired_quantity=quantity,
        price_evidence=price,
        price_evidence_source=normalized_price_source,
        leverage=normalized_leverage,
        margin_mode=normalized_margin_mode,
        price_evidence_at=price_evidence_at,
        authority=authority,
    )
    if not recorded:
        if mode == "enforce":
            raise FixedCapitalAuthorizationDenied(
                "immutable ENTRY_INTENT was not persisted"
            )
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            authority=authority,
        )
    if authority is None:
        return FixedCapitalEntryPreparation(
            mode="observe",
            submitted_quantity=quantity,
            request_id=request_id,
            instrument_id=normalized_instrument,
            position_side=normalized_position_side,
            desired_leverage=normalized_leverage,
            desired_margin_type=normalized_margin_mode,
        )

    client = getattr(strategy, "_nui_client", None)
    try:
        if not hasattr(client, "prepare_strategy_capital_reservation"):
            raise FixedCapitalAuthorizationDenied("reservation client is unavailable")
        prepared = client.prepare_strategy_capital_reservation(
            pool=pool,
            request_id=request_id,
            instrument_id=normalized_instrument,
            position_side=normalized_position_side,
            order_class=_canonical_text(order_class, "order_class").upper(),
            side=normalized_side,
            desired_quantity=quantity,
            expires_at=_aware_datetime(expires_at, "expires_at"),
            authority_epoch_id=authority.epoch_id,
            authority_allocation_version=authority.allocation_version,
            authority_allocation_config_hash=authority.allocation_config_hash,
            authority_capital_adjustment_version=authority.capital_adjustment_version,
            authority_capital_adjustment_hash=authority.capital_adjustment_hash,
            authority_frozen_allocated_budget=authority.frozen_allocated_budget,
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
                instrument_id=normalized_instrument,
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
            instrument_id=normalized_instrument,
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
    """Complete Futures risk fencing (or bypass it for Spot), then activate."""
    if prepared.mode != "enforce" or prepared.authorization is None:
        raise FixedCapitalAuthorizationDenied("route authorization requires enforce preparation")
    request_id = _adapter_identity(client_order_id, "client_order_id")
    normalized_instrument = _adapter_identity(instrument_id, "instrument_id")
    normalized_position = _adapter_identity(position_side, "position_side").upper()
    pool = prepared.authority.pool_key if prepared.authority else ""
    futures = pool != "binance_spot"
    owner_instance = (
        _adapter_identity(owner_instance_id, "owner_instance_id") if futures else None
    )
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
    if client is None:
        raise FixedCapitalAuthorizationDenied("claim activation client is unavailable")
    lease_id: str | None = None
    lease_generation: int | None = None
    readback_at: datetime | None = None
    if futures:
        if not hasattr(client, "authorize_symbol_risk_configuration"):
            raise FixedCapitalAuthorizationDenied("symbol risk lease client is unavailable")
        lease = client.authorize_symbol_risk_configuration(
            reservation_id=reservation_id,
            pool=pool,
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
            raise FixedCapitalAuthorizationDenied(
                "symbol risk lease evidence is contradictory"
            )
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
                risk.get("signed_readback_at"), "signed_readback_at",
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
            raise FixedCapitalAuthorizationDenied(
                "signed risk proof is cross-identity or stale"
            )
        required_risk_fields = {
            "lease_id", "lease_generation", "owner_instance_id", "instrument_id",
            "recovery_required", "signed_readback_at", "desired_leverage",
            "desired_margin_type",
        }
        if set(risk) != required_risk_fields:
            raise FixedCapitalAuthorizationDenied("signed risk proof shape is invalid")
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
        completion_method = getattr(
            client, "complete_symbol_risk_configuration", None,
        )
        if not callable(completion_method):
            raise FixedCapitalAuthorizationDenied(
                "symbol risk completion client is unavailable"
            )
        completion = completion_method(
            lease_id=lease_id,
            lease_generation=lease_generation,
            owner_instance_id=owner_instance,
            instrument_id=normalized_instrument,
            observed_leverage=leverage,
            observed_margin_mode=_adapter_margin_mode(margin),
            signed_readback_at=readback_at,
        )
        confirmed_at = completion.get("confirmed_at") if isinstance(completion, dict) else None
        try:
            if isinstance(confirmed_at, str):
                confirmed_at = _aware_datetime(
                    datetime.fromisoformat(confirmed_at.replace("Z", "+00:00")),
                    "confirmed_at",
                )
            else:
                confirmed_at = _aware_datetime(confirmed_at, "confirmed_at")
        except (TypeError, ValueError):
            confirmed_at = None
        if (
            not isinstance(completion, dict)
            or completion.get("reservation_id") != reservation_id
            or completion.get("lease_id") != lease_id
            or isinstance(completion.get("fencing_generation"), bool)
            or completion.get("fencing_generation") != lease_generation
            or completion.get("state") != "RELEASED"
            or not isinstance(completion.get("replayed"), bool)
            or confirmed_at != readback_at
        ):
            raise FixedCapitalAuthorizationDenied(
                "symbol risk completion evidence is contradictory"
            )

    submitted = _authoritative_decimal(
        prepared.submitted_quantity,
        "submitted_quantity",
    )
    requirement = _authoritative_decimal(
        prepared.approved_reservation_requirement,
        "approved_reservation_requirement",
    )
    accounting = _fixed_capital_adapter_envelope(
        futures=futures,
        request_id=request_id,
        reservation_id=reservation_id,
        submitted_quantity=submitted,
        reservation_requirement=requirement,
        owner_strategy_id=_adapter_identity(
            str(getattr(strategy, "id", "")),
            "strategy_id",
        ),
        owner_instance_id=owner_instance,
        instrument_id=normalized_instrument,
        position_side=normalized_position,
        native_side=prepared.native_side,
        claim_id=claim_id,
        lease_id=lease_id,
        lease_generation=lease_generation,
        desired_leverage=prepared.desired_leverage,
        desired_margin_type=prepared.desired_margin_type,
        signed_readback_at=readback_at,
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
    _register_fixed_capital_route_binding(
        strategy,
        request_id,
        accounting,
        instrument_id=normalized_instrument,
    )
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
    *,
    instrument_id: str,
) -> None:
    owner = _strategy_id(strategy)
    reservation_id = str(accounting["reservation_id"])
    existing_lifecycle = _ensure_fixed_lifecycle_slot(
        owner,
        request_id,
        reservation_id,
    )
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
    lifecycle_key = (owner, request_id)
    if existing_lifecycle is None:
        requirement = _decimal(
            accounting["approved_reservation_requirement"],
            "approved_reservation_requirement",
        )
        approved_quantity = _decimal(
            accounting["approved_order_quantity"],
            "approved_order_quantity",
        )
        position_side = str(accounting["position_side"])
        full_instrument = _canonical_text(instrument_id, "instrument_id")
        _fixed_capital_lifecycle_bindings[lifecycle_key] = _FixedCapitalLifecycleBinding(
            strategy_id=owner,
            pool_key=_runtime.policy.pool if _runtime.policy is not None else "",
            claim_id=str(accounting["claim_id"]),
            reservation_id=reservation_id,
            instrument_id=full_instrument,
            position_side=position_side,
            venue_position_id=(
                f"{full_instrument}-{position_side}"
                if position_side in {"LONG", "SHORT"}
                else None
            ),
            request_id=request_id,
            client_order_id=request_id,
            claim_lifecycle_state="ACTIVE",
            reservation_state="SUBMITTING",
            venue_order_id=None,
            held_quantity=requirement,
            committed_quantity=Decimal(0),
            approved_order_quantity=approved_quantity,
            route_strategy=strategy,
        )


def _ensure_fixed_route_slot(
    strategy: Any,
    request_id: str,
    reservation_id: str,
) -> None:
    owner = _strategy_id(strategy)
    _ensure_fixed_lifecycle_slot(owner, request_id, reservation_id)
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


def _ensure_fixed_lifecycle_slot(
    owner: str,
    request_id: str,
    reservation_id: str,
) -> _FixedCapitalLifecycleBinding | None:
    lifecycle_key = (owner, request_id)
    existing = _fixed_capital_lifecycle_bindings.get(lifecycle_key)
    if existing is not None and existing.reservation_id != reservation_id:
        raise FixedCapitalAuthorizationDenied(
            "nonterminal lifecycle identity is contradictory"
        )
    if existing is None and sum(
        registered_owner == owner
        for registered_owner, _ in _fixed_capital_lifecycle_bindings
    ) >= _MAX_FIXED_CAPITAL_LIFECYCLE_BINDINGS_PER_STRATEGY:
        raise FixedCapitalAuthorizationDenied(
            "fixed capital lifecycle registry is full"
        )
    return existing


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
        recorded = _persist_entry_intent(
            strategy,
            client_order_id=client_order_id,
            instrument_id=instrument_id,
            side=side,
            position_side=position_side,
            desired_capital=comparison.current_desired_capital,
            desired_quantity=desired_quantity,
            price_evidence=price_evidence,
            price_evidence_source=price_evidence_source,
            leverage=leverage,
            margin_mode=margin_mode,
            price_evidence_at=price_evidence_at,
            authority=None,
        )

        if comparison.delta is not None:
            _safe_log(
                strategy,
                "info",
                "[ACCOUNTING] shadow capital comparison "
                f"current={comparison.current_desired_capital} "
                f"frozen={comparison.shadow_desired_capital} delta={comparison.delta}",
            )
        return recorded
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


def _canonical_utc_datetime(value: datetime) -> str:
    """Serialize exact signed evidence in one adapter-verifiable UTC shape."""
    aware = _aware_datetime(value, "signed_readback_at").astimezone(timezone.utc)
    return aware.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _fixed_capital_adapter_envelope(
    *,
    futures: bool,
    request_id: str,
    reservation_id: str,
    submitted_quantity: Decimal,
    reservation_requirement: Decimal,
    owner_strategy_id: str,
    owner_instance_id: str | None,
    instrument_id: str,
    position_side: str,
    native_side: str,
    claim_id: str,
    lease_id: str | None,
    lease_generation: int | None,
    desired_leverage: Decimal | None,
    desired_margin_type: str | None,
    signed_readback_at: datetime | None,
) -> dict[str, Any]:
    """Build the one exact account-specific adapter envelope after authorization."""
    accounting: dict[str, Any] = {
        "classification": "ENTRY_INCREASE",
        "request_id": request_id,
        "reservation_id": reservation_id,
        "approved_order_quantity": _canonical_fixed_point(submitted_quantity),
        "approved_reservation_requirement": _canonical_fixed_point(
            reservation_requirement
        ),
        "owner_strategy_id": owner_strategy_id,
        "symbol": _binance_symbol(instrument_id),
        "position_side": position_side,
        "native_side": native_side,
        "claim_id": claim_id,
    }
    if not futures:
        return accounting
    if (
        owner_instance_id is None
        or lease_id is None
        or lease_generation is None
        or desired_leverage is None
        or signed_readback_at is None
    ):
        raise FixedCapitalAuthorizationDenied("signed risk readback is unavailable")
    accounting.update(
        {
            "owner_instance_id": owner_instance_id,
            "lease_id": lease_id,
            "lease_generation": lease_generation,
            "recovery_required": False,
            "desired_leverage": int(desired_leverage),
            "desired_margin_type": _adapter_margin_mode(desired_margin_type),
        }
    )
    accounting["signed_config_readback"] = {
        "signed_readback_at": _canonical_utc_datetime(signed_readback_at),
        "request_id": request_id,
        "reservation_id": reservation_id,
        "lease_id": lease_id,
        "lease_generation": lease_generation,
        "owner_instance_id": owner_instance_id,
        "symbol": accounting["symbol"],
        "desired_leverage": accounting["desired_leverage"],
        "desired_margin_type": accounting["desired_margin_type"],
    }
    return accounting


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
