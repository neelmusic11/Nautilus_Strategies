"""Per-strategy realized-capital sizing helpers.

New entries must size from realized, strategy-local capital only. Open
positions reserve their entry capital; unrealized PnL is deliberately excluded
from available trade capital.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StrategyCapitalSnapshot:
    strategy_id: str
    initial_equity: float
    realized_pnl: float
    realized_capital: float
    open_reserved_capital: float
    open_positions: int
    max_open_trades: int
    remaining_slots: int
    available_trade_capital: float
    trade_capital_slice: float
    source: str


def get_strategy_entry_capital_slice(
    strategy: Any,
    *,
    open_positions: int,
    max_open_trades: int | None = None,
    pg: Any | None = None,
) -> float:
    """Return the realized-only capital slice for the strategy's next entry."""
    return get_strategy_capital_snapshot(
        strategy,
        open_positions=open_positions,
        max_open_trades=max_open_trades,
        pg=pg,
    ).trade_capital_slice


def get_strategy_capital_snapshot(
    strategy: Any,
    *,
    open_positions: int,
    max_open_trades: int | None = None,
    pg: Any | None = None,
) -> StrategyCapitalSnapshot:
    """Compute per-strategy capital available for new entries.

    Formula:
        realized_capital = initial_equity + verified/durable realized PnL
        available = realized_capital - reserved open capital
        next slice = available / remaining strategy slots

    The PG source is the strategy's own ``live_trades`` rows. If PG is
    unavailable, fall back to a conservative fixed-slice model that reserves
    ``initial_equity / max_open_trades`` for each known open slot.
    """
    cfg = _strategy_config(strategy)
    strategy_id = _strategy_id(strategy, cfg)
    initial_equity = _float_attr(cfg, "initial_equity", 0.0)
    capital_currency = _str_attr(cfg, "capital_currency", "USDT").upper()
    max_trades = int(max_open_trades or _float_attr(cfg, "max_open_trades", 1) or 1)
    max_trades = max(max_trades, 1)
    open_count = max(int(open_positions or 0), 0)
    remaining_slots = max(max_trades - open_count, 0)
    base_slot = initial_equity / max_trades if max_trades > 0 else 0.0

    if remaining_slots <= 0:
        return StrategyCapitalSnapshot(
            strategy_id=strategy_id,
            initial_equity=initial_equity,
            realized_pnl=0.0,
            realized_capital=initial_equity,
            open_reserved_capital=max(open_count * base_slot, 0.0),
            open_positions=open_count,
            max_open_trades=max_trades,
            remaining_slots=0,
            available_trade_capital=0.0,
            trade_capital_slice=0.0,
            source="capacity_full",
        )

    pg = pg if pg is not None else getattr(strategy, "_pg", None)
    realized_pnl = 0.0
    pg_open_reserved = 0.0
    source = "fixed_slice_fallback"

    if pg is not None and getattr(pg, "connected", False):
        try:
            realized_pnl, pg_open_reserved = _query_pg_capital(
                pg,
                strategy_id,
                capital_currency,
            )
            source = "pg_live_trades_realized_only"
        except Exception as exc:
            if _is_verified_pnl_function_missing(exc):
                _safe_warn(
                    strategy,
                    f"strategy_capital schema fault: {exc}; blocking new entries",
                )
                return StrategyCapitalSnapshot(
                    strategy_id=strategy_id,
                    initial_equity=initial_equity,
                    realized_pnl=0.0,
                    realized_capital=initial_equity,
                    open_reserved_capital=initial_equity,
                    open_positions=open_count,
                    max_open_trades=max_trades,
                    remaining_slots=remaining_slots,
                    available_trade_capital=0.0,
                    trade_capital_slice=0.0,
                    source="pg_schema_missing_verified_pnl_function",
                )
            _safe_warn(
                strategy,
                f"strategy_capital PG read failed: {exc}; using fixed-slice fallback",
            )

    realized_capital = initial_equity + realized_pnl
    # If PG is missing/stale for an open position, reserve at least the original
    # fixed slot for each known open slot. This is conservative and prevents
    # open positions from being funded twice.
    open_reserved = max(pg_open_reserved, min(open_count, max_trades) * base_slot)
    available = max(realized_capital - open_reserved, 0.0)
    trade_slice = available / remaining_slots

    return StrategyCapitalSnapshot(
        strategy_id=strategy_id,
        initial_equity=initial_equity,
        realized_pnl=realized_pnl,
        realized_capital=realized_capital,
        open_reserved_capital=open_reserved,
        open_positions=open_count,
        max_open_trades=max_trades,
        remaining_slots=remaining_slots,
        available_trade_capital=available,
        trade_capital_slice=trade_slice,
        source=source,
    )


def _query_pg_capital(pg: Any, strategy_id: str, capital_currency: str = "USDT") -> tuple[float, float]:
    """Return ``(realized_pnl, open_reserved_capital)`` for one strategy."""
    currency = str(capital_currency or "USDT").upper()
    try:
        with pg._conn.cursor() as cur:
            cur.execute(
                """
                SELECT
	                    COALESCE(SUM(
	                        CASE
	                            WHEN status IN ('closed', 'reconciled_closed')
	                            THEN verified_realized_pnl(
	                                %s,
	                                pnl_currency,
	                                pnl_usdt_num,
	                                pnl_usdt,
	                                entry_price_num,
	                                entry_price,
	                                exit_price_num,
	                                exit_price,
	                                qty_num,
	                                qty,
	                                fee_usdt_num,
	                                fee_usdt,
	                                direction,
	                                pos_dir
	                            )
	                            ELSE NULL
	                        END
	                    ), 0) AS realized_pnl,
                    COALESCE(SUM(
                        CASE
                            WHEN status = 'open'
                            THEN COALESCE(
                                stake_amount_num,
                                NULLIF(stake_amount::text, '')::numeric,
                                ABS(COALESCE(qty_num, NULLIF(qty::text, '')::numeric, 0)
                                  * COALESCE(entry_price_num, NULLIF(entry_price::text, '')::numeric, 0)),
                                0
                            )
                            ELSE 0
                        END
                    ), 0) AS open_reserved_capital
                FROM live_trades
                WHERE strategy_id = %s
                """,
                (currency, strategy_id),
            )
            row = cur.fetchone()
            if not row:
                return 0.0, 0.0
            return float(row[0] or 0.0), float(row[1] or 0.0)
    finally:
        try:
            pg._conn.rollback()
        except Exception:
            pass


def _strategy_config(strategy: Any) -> Any:
    return getattr(strategy, "cfg", None) or getattr(strategy, "config", None)


def _is_verified_pnl_function_missing(exc: Exception) -> bool:
    if getattr(exc, "pgcode", None) == "42883":
        return True
    message = str(exc).lower()
    return "verified_realized_pnl" in message and (
        "does not exist" in message or "undefinedfunction" in message
    )


def _strategy_id(strategy: Any, cfg: Any) -> str:
    for obj in (cfg, strategy):
        if obj is None:
            continue
        value = getattr(obj, "nui_strategy_id", None)
        if value:
            return str(value)
    return str(getattr(strategy, "id", ""))


def _float_attr(obj: Any, name: str, default: float) -> float:
    try:
        return float(getattr(obj, name, default) or default)
    except (TypeError, ValueError):
        return float(default)


def _str_attr(obj: Any, name: str, default: str) -> str:
    try:
        value = getattr(obj, name, default)
    except Exception:
        return str(default)
    if value is None:
        return str(default)
    return str(value or default)


def _safe_warn(strategy: Any, message: str) -> None:
    log = getattr(strategy, "log", None)
    if log is None:
        return
    try:
        log.warning(message)
    except Exception:
        pass
