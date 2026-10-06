"""Three-way position reconciliation primitives for AL-P1-RECON-002.

This module is deliberately pure Python and has no NautilusTrader imports. It
classifies discrepancies between Binance venue-truth positions, PG
``live_trades`` rows, and optional NT cache snapshots. The live actor applies
the returned actions in a single PG transaction.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

try:
    from strategies.shared.symbol_normalization import normalize_logical_symbol
except ImportError:  # pragma: no cover - local package import fallback
    from .symbol_normalization import normalize_logical_symbol

STATE_CHANGING_ACTIONS = {
    "GHOST_CLOSED",
    "MISSED_INSERTED",
    "QTY_CORRECTED",
    "PRICE_CORRECTED",
}


class ReconciliationAction:
    __slots__ = (
        "action_type",
        "severity",
        "strategy_id",
        "symbol",
        "direction",
        "binance_state",
        "pg_state",
        "nt_state",
        "resolved",
        "reason",
        "expected_update",
    )

    def __init__(
        self,
        *,
        action_type: str,
        severity: str,
        strategy_id: str,
        symbol: str,
        direction: str,
        binance_state: Mapping[str, Any] | None = None,
        pg_state: Mapping[str, Any] | None = None,
        nt_state: Mapping[str, Any] | None = None,
        resolved: bool = True,
        reason: str = "",
        expected_update: Mapping[str, Any] | None = None,
    ) -> None:
        self.action_type = action_type
        self.severity = severity
        self.strategy_id = strategy_id
        self.symbol = symbol
        self.direction = direction
        self.binance_state = dict(binance_state or {})
        self.pg_state = dict(pg_state or {})
        self.nt_state = dict(nt_state or {})
        self.resolved = bool(resolved)
        self.reason = reason
        self.expected_update = dict(expected_update or {})

    @property
    def is_state_changing(self) -> bool:
        return self.action_type in STATE_CHANGING_ACTIONS

    def to_log_row(self, cycle_id: str) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "cycle_id": cycle_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "action_type": self.action_type,
            "severity": self.severity,
            "binance_state": self.binance_state,
            "pg_state": self.pg_state,
            "nt_state": self.nt_state,
            "expected_update": self.expected_update,
            "resolved": self.resolved,
            "reason": self.reason,
        }

    def __repr__(self) -> str:
        return (
            "ReconciliationAction("
            f"action_type={self.action_type!r}, symbol={self.symbol!r}, "
            f"direction={self.direction!r}, severity={self.severity!r})"
        )


def _decimal(value: Any, default: str = "0") -> Decimal:
    if value is None:
        return Decimal(default)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _symbol(value: Any) -> str:
    return normalize_logical_symbol(str(value or ""))


def _direction(row: Mapping[str, Any]) -> str:
    direction = str(row.get("direction") or row.get("position_side") or "").lower()
    if direction in {"long", "short"}:
        return direction
    pos_dir = row.get("pos_dir")
    if pos_dir is not None:
        return "long" if int(pos_dir) >= 1 else "short"
    side = str(row.get("side") or "").lower()
    return "short" if side in {"sell", "short"} else "long"


def _key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (
        _symbol(row.get("logical_symbol") or row.get("symbol") or row.get("instrument_id")),
        _direction(row),
    )


def _normalise_keys(values: Iterable[Any] | None) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for value in values or ():
        if isinstance(value, tuple) and len(value) >= 2:
            out.add((_symbol(value[0]), str(value[1]).lower()))
        elif isinstance(value, Mapping):
            out.add(_key(value))
        else:
            sym = _symbol(value)
            if sym:
                out.add((sym, "long"))
                out.add((sym, "short"))
    return out


def _normalise_mapping(values: Mapping[str, Any] | None) -> dict[str, Any]:
    if not values:
        return {}
    return {_symbol(key): value for key, value in values.items() if _symbol(key)}


def _normalise_hint_mapping(values: Mapping[Any, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    if not values:
        return out
    for raw_key, raw_value in values.items():
        row = dict(raw_value or {}) if isinstance(raw_value, Mapping) else {}
        if isinstance(raw_key, tuple) and len(raw_key) >= 2:
            key = (_symbol(raw_key[0]), str(raw_key[1]).lower())
        elif row:
            key = _key(row)
        else:
            continue
        if key[0]:
            out[key] = row
    return out


def reconcile(
    *,
    binance_positions: list[dict],
    pg_open_trades: list[dict],
    strategy_id: str,
    other_strategy_symbols: Iterable[Any] | None = None,
    nt_positions: list[dict] | None = None,
    managed_symbols: Iterable[str] | None = None,
    managed_keys: Iterable[Any] | None = None,
    managed_hints: Mapping[Any, Any] | None = None,
    expected_margin_modes: Mapping[str, Any] | None = None,
    expected_leverages: Mapping[str, Any] | None = None,
    strategy_running: bool = True,
    qty_tolerance: Decimal = Decimal("0.00000001"),
    price_tolerance: Decimal = Decimal("0.00000001"),
) -> list[ReconciliationAction]:
    """Classify Binance/PG/NT position state into reconciliation actions.

    A venue snapshot has no strategy identity.  It may confirm absence only for
    an already-owned journal row, so malformed ownership is a hard invariant
    failure rather than an opportunity to infer a match from symbol, direction,
    price, or time proximity.
    """
    position_ids: set[tuple[str, str]] = set()
    for pg_row in pg_open_trades:
        owner = str(pg_row.get("strategy_id") or "").strip()
        position_id = str(pg_row.get("nt_position_id") or "").strip()
        if owner != str(strategy_id):
            raise ValueError("strategy_id invariant failed for reconciliation row")
        if not position_id:
            raise ValueError("nt_position_id invariant failed for reconciliation row")
        identity = (owner, position_id)
        if identity in position_ids:
            raise ValueError("duplicate nt_position_id invariant failed for reconciliation row")
        position_ids.add(identity)

    actions: list[ReconciliationAction] = []
    binance_by_key = {_key(row): row for row in binance_positions}
    pg_by_key = {_key(row): row for row in pg_open_trades}
    nt_by_key = {_key(row): row for row in nt_positions or []}
    other_keys = _normalise_keys(other_strategy_symbols)
    managed = {_symbol(sym) for sym in managed_symbols or () if _symbol(sym)}
    managed_keyset = _normalise_keys(managed_keys)
    managed_hint_map = _normalise_hint_mapping(managed_hints)
    margin_modes = _normalise_mapping(expected_margin_modes)
    leverages = _normalise_mapping(expected_leverages)

    for key, pg_row in sorted(pg_by_key.items()):
        symbol, direction = key
        binance_row = binance_by_key.get(key)
        nt_row = nt_by_key.get(key, {})
        cache_missing = False
        if key in other_keys:
            actions.append(ReconciliationAction(
                action_type="STRATEGY_CONFLICT",
                severity="P0",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                resolved=False,
                reason="Current strategy and another strategy both claim this venue position",
                expected_update={"recon_status": "strategy_conflict", "block_new_orders": True},
            ))
        if binance_row is None:
            if nt_row:
                actions.append(ReconciliationAction(
                    action_type="PHANTOM_POSITION",
                    severity="P0",
                    strategy_id=strategy_id,
                    symbol=symbol,
                    direction=direction,
                    pg_state=pg_row,
                    nt_state=nt_row,
                    resolved=False,
                    reason="NT/PG show an open strategy position absent from Binance venue truth",
                    expected_update={"recon_status": "phantom_position", "halt_strategy": True},
                ))
            actions.append(ReconciliationAction(
                action_type="GHOST_CLOSED",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                pg_state=pg_row,
                nt_state=nt_row,
                reason="PG/NT open position absent from Binance venue truth",
                expected_update={"status": "reconciled_closed", "recon_status": "reconciled_closed"},
            ))
            continue

        if not nt_row:
            cache_missing = True
            actions.append(ReconciliationAction(
                action_type="CACHE_MISSING",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                resolved=False,
                reason="Managed Binance/PG position is missing from NT cache",
                expected_update={"cache_action": "adopt"},
            ))

        expected_margin_mode = str(margin_modes.get(symbol) or "").lower()
        actual_margin_mode = str(binance_row.get("margin_mode") or "").lower()
        if expected_margin_mode and actual_margin_mode and expected_margin_mode != actual_margin_mode:
            actions.append(ReconciliationAction(
                action_type="MARGIN_MODE_MISMATCH",
                severity="P0",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                resolved=False,
                reason=f"Binance margin mode {actual_margin_mode} differs from config {expected_margin_mode}",
                expected_update={"recon_status": "margin_conflict", "block_new_orders": True},
            ))

        expected_leverage = _decimal(leverages.get(symbol), default="0")
        actual_leverage = _decimal(binance_row.get("leverage"), default="0")
        if expected_leverage > 0 and actual_leverage > 0 and expected_leverage != actual_leverage:
            actions.append(ReconciliationAction(
                action_type="LEVERAGE_MISMATCH",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                resolved=False,
                reason=f"Binance leverage {actual_leverage} differs from config {expected_leverage}",
                expected_update={"recon_status": "leverage_conflict"},
            ))

        qty_delta = abs(_decimal(binance_row.get("quantity")) - _decimal(pg_row.get("qty")))
        binance_entry_price = _decimal(binance_row.get("entry_price"))
        price_comparable = binance_entry_price > 0
        price_delta = abs(binance_entry_price - _decimal(pg_row.get("entry_price")))
        if qty_delta > qty_tolerance:
            actions.append(ReconciliationAction(
                action_type="QTY_CORRECTED",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                reason=f"PG quantity differs from Binance by {qty_delta}",
                expected_update={
                    "qty": str(_decimal(binance_row.get("quantity"))),
                    "recon_status": "quantity_corrected",
                },
            ))
        if price_comparable and price_delta > price_tolerance:
            actions.append(ReconciliationAction(
                action_type="PRICE_CORRECTED",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                reason=f"PG entry price differs from Binance by {price_delta}",
                expected_update={
                    "entry_price": str(_decimal(binance_row.get("entry_price"))),
                    "recon_status": "price_corrected",
                },
            ))
        if (
            not cache_missing
            and qty_delta <= qty_tolerance
            and (not price_comparable or price_delta <= price_tolerance)
        ):
            actions.append(ReconciliationAction(
                action_type="VERIFIED",
                severity="INFO",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=pg_row,
                nt_state=nt_row,
                reason="Binance and PG open position match within tolerance",
                expected_update={"recon_status": "confirmed"},
            ))

    for key, binance_row in sorted(binance_by_key.items()):
        if key in pg_by_key:
            continue
        symbol, direction = key
        nt_row = nt_by_key.get(key, {})
        hint_row = managed_hint_map.get(key, {})
        nt_strategy_id = str(nt_row.get("strategy_id") or "").strip()
        nt_owned_by_strategy = bool(nt_strategy_id) and nt_strategy_id == strategy_id
        if key in other_keys:
            actions.append(ReconciliationAction(
                action_type="OTHER_STRATEGY_OWNED",
                severity="INFO",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                nt_state=nt_row,
                reason="Binance position is claimed by another strategy",
                expected_update={"recon_status": "other_strategy_owned"},
            ))
        elif nt_owned_by_strategy or key in managed_keyset or symbol in managed or bool(hint_row):
            actions.append(ReconciliationAction(
                action_type="MISSED_INSERTED",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                pg_state=hint_row,
                nt_state=nt_row,
                reason=(
                    "Recently strategy-owned Binance position missing from PG live_trades"
                    if hint_row else
                    "Binance/NT open position missing from PG live_trades"
                ),
                expected_update={"status": "open", "recon_status": "reconciliation_inserted"},
            ))
        elif not strategy_running:
            actions.append(ReconciliationAction(
                action_type="UNMANAGED_ALERT",
                severity="P0",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                nt_state=nt_row,
                reason="Strategy not running while Binance position is open",
                expected_update={"recon_status": "unmanaged"},
                resolved=False,
            ))
        else:
            actions.append(ReconciliationAction(
                action_type="EXTERNAL_FLAGGED",
                severity="WARN",
                strategy_id=strategy_id,
                symbol=symbol,
                direction=direction,
                binance_state=binance_row,
                nt_state=nt_row,
                reason="Binance position has no PG/NT owner",
                expected_update={"recon_status": "external_position"},
                resolved=False,
            ))

    for key, nt_row in sorted(nt_by_key.items()):
        if key in pg_by_key or key in binance_by_key:
            continue
        symbol, direction = key
        nt_strategy_id = str(nt_row.get("strategy_id") or "").strip()
        if nt_strategy_id and nt_strategy_id != strategy_id and symbol not in managed:
            continue
        actions.append(ReconciliationAction(
            action_type="NT_ONLY_PHANTOM",
            severity="WARN",
            strategy_id=strategy_id,
            symbol=symbol,
            direction=direction,
            nt_state=nt_row,
            resolved=False,
            reason="NT cache contains an open position absent from both Binance venue truth and PG live_trades",
            expected_update={"cache_action": "purge"},
        ))

    return actions
