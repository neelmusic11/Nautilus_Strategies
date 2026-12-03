"""
shared/trade_logging.py — thin wrapper around PgTradeWriter.log_trade_open().

The SDK's ``log_trade_open`` raises ``ValueError`` on a missing or
non-positive ``qty`` (a boundary contract introduced after BUG-CONFIG-VIS-001
/ the 2026-04-16 qty-required refactor). Every live strategy has two paths
that hit the SDK:

* **Live fill** — ``qty = float(event.last_qty)`` from ``OrderFilled``.
* **Dry-run shortcut** — ``qty = size_usdt / entry_price`` synthesised
  locally because no fill event exists.

``record_open()`` centralises the dry-run qty computation so strategy
code cannot silently pass ``0.0`` or forget the divide. Callers may pass
either ``qty=`` (live) or ``size_usdt=`` (dry-run); passing both is an
error, passing neither is an error.

The wrapper is a no-op when ``pg is None`` so call sites don't need the
``if self._pg:`` guard. Everything else forwards verbatim to the SDK.
"""
from __future__ import annotations

from typing import Optional


def record_open(
    pg,
    *,
    symbol: str,
    direction: str,
    entry_price: float,
    entry_time_ns: int,
    strategy_version: str,
    dry_run: bool,
    qty: Optional[float] = None,
    size_usdt: Optional[float] = None,
    month_key: str = "",
    theta: float = 0.0,
    alpha: float = 0.0,
    l_val: float = 0.0,
    is_sharpe: float = 0.0,
    weight: float = 0.0,
    stop_at_entry: Optional[float] = None,
    nt_position_id: Optional[str] = None,
    opening_order_id: Optional[str] = None,
    account_id: Optional[str] = None,
    declared_position_mode: Optional[str] = None,
    position_mode_source: Optional[str] = None,
    instrument_id: Optional[str] = None,
    nt_strategy_id: Optional[str] = None,
    # AL-P1-DATA-004: Exchange-assigned IDs
    venue_order_id: Optional[str] = None,
    trade_id: Optional[str] = None,
) -> None:
    """Insert an open row into ``live_trades``.

    Parameters
    ----------
    pg : PgTradeWriter | None
        The strategy's PG handle (``self._pg``). ``None`` makes the call
        a silent no-op so callers don't need a ``if self._pg:`` guard.
    qty : float, optional
        Base-unit position size from the fill event. Mutually exclusive
        with ``size_usdt``.
    size_usdt : float, optional
        USDT notional for dry-run shortcuts. Converted to base units via
        ``qty = size_usdt / entry_price``. Mutually exclusive with
        ``qty``. Requires ``entry_price > 0``.

    Raises
    ------
    ValueError
        If both ``qty`` and ``size_usdt`` are provided, if neither is,
        if ``size_usdt`` is given with a non-positive ``entry_price``,
        or if the SDK rejects the resulting ``qty`` (<= 0).
    """
    if pg is None:
        return

    if qty is not None and size_usdt is not None:
        raise ValueError(
            f"record_open({symbol}): pass qty= OR size_usdt=, not both"
        )
    if qty is None and size_usdt is None:
        raise ValueError(
            f"record_open({symbol}): must pass qty= (live) or "
            f"size_usdt= (dry-run)"
        )
    if qty is None:
        if float(entry_price) <= 0.0:
            raise ValueError(
                f"record_open({symbol}): size_usdt requires "
                f"entry_price > 0, got {entry_price!r}"
            )
        qty = float(size_usdt) / float(entry_price)

    kwargs = {}
    if stop_at_entry is not None:
        kwargs["stop_at_entry"] = stop_at_entry
    if nt_position_id is not None:
        kwargs["nt_position_id"] = nt_position_id
    if opening_order_id is not None:
        kwargs["opening_order_id"] = opening_order_id
    if account_id is not None:
        kwargs["account_id"] = account_id
    if declared_position_mode is not None:
        kwargs["declared_position_mode"] = declared_position_mode
    if position_mode_source is not None:
        kwargs["position_mode_source"] = position_mode_source
    if instrument_id is not None:
        kwargs["instrument_id"] = instrument_id
    if nt_strategy_id is not None:
        kwargs["nt_strategy_id"] = nt_strategy_id
    if venue_order_id is not None:
        kwargs["venue_order_id"] = venue_order_id
    if trade_id is not None:
        kwargs["trade_id"] = trade_id

    pg.log_trade_open(
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        qty=qty,
        entry_time_ns=entry_time_ns,
        strategy_version=strategy_version,
        month_key=month_key,
        theta=theta,
        alpha=alpha,
        l_val=l_val,
        is_sharpe=is_sharpe,
        weight=weight,
        dry_run=dry_run,
        **kwargs,
    )
