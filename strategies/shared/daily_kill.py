"""strategies/shared/daily_kill.py — L2 daily realized-PnL helper.

Phase 1.3 of SLBT Gate-3 Remediation
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.4).

Provides the canonical "today's realized PnL" data source for the
``DailyPnLKillMixin`` threshold check on every SLBT-port strategy.

Design contract (§4.4):
  * **PG primary**: SQL sum over ``live_trades.pnl_abs`` where
    ``strategy_id`` matches, ``status='closed'``, and ``exit_ts_ns`` is
    >= today's 00:00 UTC. Durable across container restarts.
  * **Cache fallback**: sum ``cache.positions_closed(strategy_id).realized_pnl``
    where ``ts_closed`` is >= today's 00:00 UTC. Loses pre-restart closed
    PnL if the cache rebuild missed them, so PG primary is preferred.

"Today" is defined as the period since the most recent 00:00 UTC roll —
matches the daily-kill semantic in production strategies (S6 ATV11
``_realized_pnl_tally`` reset at midnight UTC).

The PG row-shape we sum over: ``live_trades`` (postgres/init/11_trading_ops_schema.sql)
defines ``pnl_usdt DOUBLE PRECISION`` (the realized-PnL column; the PgTradeWriter
``pnl_abs`` parameter at pg_trade_writer.py:261 is written INTO this column).
``exit_ts_ns`` is added by postgres/init/26_entry_exit_ts_ns.sql. Status filter
uses the canonical ``IN ('closed', 'reconciled_closed')`` pattern from
nui/manager/pg_trades.py:534 + nui/sdk/client.py:494 — ``reconciled_closed``
rows carry valid pnl after bridge healing (nui_bridge_actor.py:2085) and would
otherwise be silently missed by a ``status='closed'``-only filter.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def _now_utc() -> datetime:
    """Indirection so tests can monkeypatch the "now" source without
    mocking datetime.now() (which would affect unrelated callers)."""
    return datetime.now(timezone.utc)


def _utc_today_start_ns(now_utc: Optional[datetime] = None) -> int:
    """Return nanoseconds since epoch for 00:00 UTC of the given datetime's date.

    Parameters
    ----------
    now_utc : datetime | None
        Reference instant. If None, uses ``_now_utc()``. Must be UTC-aware
        when supplied.

    Returns
    -------
    int
        Nanoseconds since 1970-01-01 00:00:00 UTC.
    """
    if now_utc is None:
        now_utc = _now_utc()
    midnight = datetime(
        now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc
    )
    return int(midnight.timestamp() * 1e9)


def _query_pg_realized_pnl_since(pg, strategy_id: str, since_ts_ns: int) -> float:
    """Sum ``live_trades.pnl_usdt`` for the given strategy since ``since_ts_ns``.

    Schema notes:
      * The realized-PnL column is ``pnl_usdt`` (postgres/init/11_trading_ops_schema.sql).
        The ``pnl_abs`` name appears only as a PgTradeWriter PARAMETER name
        (pg_trade_writer.py:261) — it gets WRITTEN into the ``pnl_usdt`` column.
      * Status filter uses the canonical NT-V3 pattern
        ``IN ('closed', 'reconciled_closed')`` per nui/manager/pg_trades.py:534
        and nui/sdk/client.py:494. ``reconciled_closed`` rows carry valid
        pnl_usdt after bridge healing (nui_bridge_actor.py:2085) — omitting
        them silently undercounts daily realized PnL.
      * ``exit_ts_ns`` was added by postgres/init/26_entry_exit_ts_ns.sql.

    Implementation note: this issues a raw SQL query against the PG
    connection wrapped by ``PgTradeWriter`` (``pg._conn``). The boundary
    into PgTradeWriter internals is intentional — daily_kill is part of
    the same SDK trust boundary.

    Returns 0.0 when the query returns NULL (no qualifying rows).

    Raises any psycopg2 exception encountered — the caller
    (``get_strategy_realized_pnl_today``) catches and falls back to cache.

    Idle-in-transaction release (added 2026-05-17, Lens C audit):
    PgTradeWriter constructs the conn with ``autocommit=False`` at
    ``nui/sdk/pg_trade_writer.py:113``, so the SELECT above implicitly
    opens a transaction. The cursor context manager closes the cursor
    but does NOT touch the conn-level tx. Without an explicit
    rollback() in finally, the conn stays in `idle in transaction`
    forever — same pattern as the 2026-05-16 8.5-day incident on
    ``log_truth.fetch_log_truth_keys`` (PIDs 160545/160661) which
    silently starved the Phase 2 NEW-1 CREATE UNIQUE INDEX migration
    for 4 hours with manager healthz returning 503 every 5s. daily_kill
    fires on EVERY 30m bar via SL-11's _daily_kill_equity (PG-8), so
    accumulation rate is hundreds of leaks/day vs log_truth's once-
    per-startup pattern — making the regression more consequential.
    Rollback is semantically correct (read-only query); commit would
    also work.
    """
    try:
        with pg._conn.cursor() as cur:
            cur.execute(
                """
                -- Use the same verified realized-PnL function as NUI capital
                -- reporting so daily kill does not drift on derivable rows.
                SELECT
                  COALESCE(SUM(verified_realized_pnl(
                    'USDT',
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
                  )), 0) AS realized_pnl,
                  COUNT(*) FILTER (WHERE verified_realized_pnl(
                    'USDT',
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
                  ) IS NULL) AS unknown_pnl_rows
                FROM live_trades
                WHERE strategy_id = %s
                  AND status IN ('closed', 'reconciled_closed')
                  AND exit_ts_ns IS NOT NULL
                  AND exit_ts_ns >= %s
                """,
                (strategy_id, since_ts_ns),
            )
            row = cur.fetchone()
            unknown_rows = int(row[1] or 0) if row and len(row) > 1 else 0
            if unknown_rows > 0:
                return float("-inf")
            return float(row[0]) if row and row[0] is not None else 0.0
    finally:
        # Release the implicit read-only tx whether the query succeeded
        # or raised. Mirrors the canonical fix at log_truth.py:215-234.
        try:
            pg._conn.rollback()
        except Exception:
            # If the conn itself is broken (e.g., remote already closed),
            # there's nothing we can do — but swallowing keeps the caller's
            # exception (or return value) intact.
            pass


def _sum_cache_realized_pnl_since(strategy, since_ts_ns: int) -> float:
    """Sum ``position.realized_pnl.as_double()`` over closed positions for
    this strategy whose ``ts_closed`` is at or after ``since_ts_ns``.

    Skips positions with ``realized_pnl is None`` (e.g. transient state
    where NT-core hasn't stamped the FLAT-close PnL yet).
    """
    total = 0.0
    for p in strategy.cache.positions_closed(strategy_id=strategy.id):
        if p.ts_closed and p.ts_closed >= since_ts_ns and p.realized_pnl is not None:
            total += float(p.realized_pnl.as_double())
    return total


def get_strategy_realized_pnl_today(
    strategy,
    pg=None,
    *,
    now_utc: Optional[datetime] = None,
) -> float:
    """Return the strategy's realized PnL accumulated since 00:00 UTC today.

    PG primary path: durable across restarts. Cache fallback: works during
    PG outages or PG-not-configured scenarios but loses pre-restart closed
    PnL if the cache rebuild missed them.

    Parameters
    ----------
    strategy : object exposing ``id``, ``cache``, ``log``, and (optionally)
        ``_pg``. PositionMetadataMixin / SDK-bootstrap-wired surface.
    pg : PgTradeWriter | None
        Override the PG handle. Defaults to ``strategy._pg`` when None.
        Set to ``None`` explicitly to force the cache path.
    now_utc : datetime | None
        For test determinism. Defaults to ``_now_utc()``.

    Returns
    -------
    float
        Realized PnL in settlement currency (USDT for Binance USDT-M).
        0.0 when no closed trades exist for today.
    """
    if pg is None:
        pg = getattr(strategy, "_pg", None)

    today_start_ns = _utc_today_start_ns(now_utc)

    if pg is not None and getattr(pg, "connected", False):
        try:
            return _query_pg_realized_pnl_since(pg, str(strategy.id), today_start_ns)
        except Exception as exc:
            if _is_verified_pnl_function_missing(exc):
                strategy.log.warning(
                    f"daily_kill PG schema fault: {exc}; blocking cache fallback"
                )
                raise
            strategy.log.warning(
                f"daily_kill PG primary failed: {exc}; falling back to cache"
            )

    return _sum_cache_realized_pnl_since(strategy, today_start_ns)


def _is_verified_pnl_function_missing(exc: Exception) -> bool:
    if getattr(exc, "pgcode", None) == "42883":
        return True
    message = str(exc).lower()
    return "verified_realized_pnl" in message and (
        "does not exist" in message or "undefinedfunction" in message
    )
