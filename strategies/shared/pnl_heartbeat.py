"""Heartbeat PnL helpers.

The NUI position table and Telegram PnL statement use ``live_trades`` as the
strategy-owned truth source for open-row uPnL. Strategy heartbeats should report
the same value into ``equity_snapshots.open_pnl`` so graph state matches the
operator-facing tables and messages.
"""
from __future__ import annotations

from typing import Any


def _strategy_id(strategy: Any) -> str:
    cfg = getattr(strategy, "cfg", None) or getattr(strategy, "_cfg", None)
    return str(getattr(cfg, "nui_strategy_id", "") or "").strip()


def get_strategy_open_upnl_from_pg(strategy: Any) -> float:
    """Return strategy-local open uPnL from PG ``live_trades``.

    Fail closed to ``0.0`` on PG absence/errors; heartbeat failures must never
    crash a live strategy. PgTradeWriter connections are non-autocommit, so the
    read-only transaction is explicitly rolled back in ``finally``.
    """
    sid = _strategy_id(strategy)
    if not sid:
        return 0.0
    pg = getattr(strategy, "_pg", None)
    if pg is None:
        return 0.0
    try:
        if not getattr(pg, "connected", False):
            return 0.0
    except Exception:
        return 0.0
    conn = getattr(pg, "_conn", None)
    if conn is None:
        return 0.0

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(SUM(COALESCE(upnl_usdt_num, upnl_usdt::numeric)), 0.0)
                FROM live_trades
                WHERE strategy_id = %s
                  AND status = 'open'
                """,
                (sid,),
            )
            row = cur.fetchone()
            if not row:
                return 0.0
            value = row.get("unrealized_pnl") if isinstance(row, dict) else row[0]
            return float(value or 0.0)
    except Exception:
        return 0.0
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
