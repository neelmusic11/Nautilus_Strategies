"""strategies/shared/entry_drift_warn.py — H8 startup WARN helper.

One-shot startup scan for positions whose live PG row was under-sized by
the P7-C-era multi-slice bug. Per the P7-K design memo §7 finding H8:
positions currently open across the fleet may carry a hard-floor stop
sized to first-slice qty (because slices 2+ were dropped by the
pop-on-slice-1 filter), AND their ``live_trades.qty`` was under-recorded
for the same reason.

P7-K fixes the bug class going forward (the shared ``finalize_entry``
defers ALL side-effects to the final slice, using cumulative qty from
``order.filled_qty``). Existing open positions, though, silently inherit
the prior bug — neither the hard-floor stop nor the PG row will be
corrected by the new code path.

This helper logs an operator-actionable WARN per drift instance so the
operator can choose whether to:

  * close the position cleanly (via dashboard / venue UI), accepting the
    under-protection in the meantime;
  * issue a manual SQL UPDATE backfilling ``live_trades.qty`` to match
    cache (analytics-only — does not change venue exposure);
  * accept the drift as-is until the position closes via normal exit.

The helper is **informational only** — it never mutates PG, never
cancels/resubmits stops, never fails strategy startup. Production
adoption: each P7-K-migrated strategy invokes ``warn_on_currently_open_drift(self)``
once from ``on_start`` after the position cache is healthy AND
``strategy._pg`` is connected.

Defensive contract:
  * silent no-op when ``strategy._pg`` is None or not connected;
  * silent no-op when ``strategy.cache`` has no open positions for this
    strategy_id;
  * any PG error is caught and logged ONCE; further iterations are
    skipped — the helper never raises.

Design memo: ``docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md`` §7 (H8).
"""
from __future__ import annotations

import logging
from typing import Optional

from strategies.shared.entry_finalize import resolve_strategy_cfg

logger = logging.getLogger(__name__)

# Absolute float fuzz below which a positive drift is treated as rounding
# noise rather than a real under-recording. Cache.quantity and live_trades.qty
# are both stored as DOUBLE PRECISION; venue + adapter rounding can produce
# sub-1e-9 differences that should not page the operator.
_DRIFT_FUZZ_ABS = 1e-9


def warn_on_currently_open_drift(strategy) -> int:
    """Scan open positions for ``cache.quantity > live_trades.qty`` drift.

    Returns
    -------
    int
        Count of drift WARNs emitted. Useful for tests / health metrics.
        Returns 0 when the helper short-circuits (no PG, no open
        positions, query failure).

    Parameters
    ----------
    strategy : object exposing
        ``cache.positions_open(strategy_id=...)``,
        ``_pg`` (PgTradeWriter-like with ``.connected`` + ``._conn``),
        ``id`` (StrategyId),
        ``log`` (Python logger or LoggerAdapter).

    The helper logs WARN per drift with:
      * the strategy_id, nt_position_id, instrument symbol
      * cache_qty (the real venue size NT-core knows about)
      * pg_qty (the under-recorded PG value)
      * an operator-readable hint about what to do
    """
    pg = getattr(strategy, "_pg", None)
    if pg is None:
        return 0
    try:
        connected = bool(pg.connected)
    except Exception:
        return 0
    if not connected:
        return 0

    # R1-CRIT-1 (2026-06-06 audit): the PG ``live_trades.strategy_id``
    # column is written by ``PgTradeWriter`` (nui/sdk/pg_trade_writer.py)
    # using ``cfg.nui_strategy_id`` (e.g. ``"s4_ralli_v1_binance_nt"``),
    # NOT NT-core's ``StrategyId.value`` (e.g. ``"S4-RalliV1-001"``).
    # Filter on the canonical write-side key so the join actually matches.
    try:
        cfg = resolve_strategy_cfg(strategy)
    except AttributeError:
        return 0
    nui_strategy_id = getattr(cfg, "nui_strategy_id", None)
    if not nui_strategy_id:
        return 0
    nui_strategy_id = str(nui_strategy_id)

    # Cache filter still uses the NT-core StrategyId object (the cache is
    # keyed against NT-core's own indexing). Separate from the PG join key.
    strategy_id_obj = getattr(strategy, "id", None)

    cache = getattr(strategy, "cache", None)
    if cache is None:
        return 0
    try:
        open_positions = list(
            cache.positions_open(strategy_id=strategy_id_obj)
        )
    except TypeError:
        # Older Cache shims don't take strategy_id kwarg — fall back.
        try:
            open_positions = list(cache.positions_open())
        except Exception:
            return 0
    except Exception:
        return 0
    if not open_positions:
        return 0

    pg_qty_by_id = _fetch_pg_open_qty_by_nt_position_id(pg, nui_strategy_id)
    if pg_qty_by_id is None:
        # PG query failed; the helper already logged the error.
        return 0

    drift_count = 0
    for position in open_positions:
        pid_value = _resolve_position_id_value(position)
        if pid_value is None:
            continue
        try:
            cache_qty = float(position.quantity.as_double())
        except Exception:
            continue
        if cache_qty <= 0.0:
            continue
        pg_qty = pg_qty_by_id.get(pid_value)
        if pg_qty is None:
            # No matching open PG row — out of scope for H8 (this is a
            # different drift class: position present in NT cache but
            # absent in PG. The bridge's reconciliation owns that case.)
            continue
        if cache_qty <= pg_qty + _DRIFT_FUZZ_ABS:
            continue
        symbol = _resolve_symbol(position)
        strategy.log.warning(
            f"[P7-K H8] startup drift detected on position "
            f"{pid_value} ({symbol}): NT cache shows quantity="
            f"{cache_qty} but live_trades.qty={pg_qty} (strategy_id="
            f"{nui_strategy_id!r}). This is the P7-C-era multi-slice "
            f"under-recording pattern; the venue hard-floor stop on "
            f"this position is sized to {pg_qty} units, leaving "
            f"{cache_qty - pg_qty} units unprotected. P7-K fixes the "
            f"bug class for NEW entries; existing open positions are "
            f"not auto-corrected. Operator action: either close this "
            f"position to clear the drift, or issue a manual SQL "
            f"UPDATE live_trades SET qty=%s WHERE strategy_id=%s AND "
            f"nt_position_id=%s AND status='open' (analytics-only — "
            f"does not change venue exposure)."
        )
        drift_count += 1
    return drift_count


def _fetch_pg_open_qty_by_nt_position_id(
    pg, strategy_id: str
) -> Optional[dict]:
    """Read ``(nt_position_id, qty)`` for all open ``live_trades`` rows
    owned by this strategy. Returns ``None`` on query failure (caller
    treats this as "skip the scan").

    Schema reference: NT-V3/postgres/init/11_trading_ops_schema.sql:12-43
    (live_trades table + idx_live_trades_strategy_status + indexed
    nt_position_id WHERE NOT NULL).

    Pattern mirrors ``strategies.shared.log_truth.fetch_log_truth_keys``:
    explicit cursor, fail-closed on any error, rollback in finally to
    release the read-only transaction.
    """
    conn = getattr(pg, "_conn", None)
    if conn is None:
        return None
    out: dict = {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT nt_position_id, qty FROM live_trades "
                "WHERE strategy_id = %s AND status = 'open' "
                "AND nt_position_id IS NOT NULL",
                (strategy_id,),
            )
            for row in cur.fetchall():
                nt_pid = row[0]
                qty_raw = row[1]
                if nt_pid is None or qty_raw is None:
                    continue
                try:
                    out[str(nt_pid)] = float(qty_raw)
                except (TypeError, ValueError):
                    continue
    except Exception as exc:
        logger.error(
            "[entry_drift_warn] PG query for live_trades.qty failed for "
            "strategy_id=%s: %s. Skipping H8 startup drift scan.",
            strategy_id, exc,
        )
        return None
    finally:
        try:
            if conn is not None:
                conn.rollback()
        except Exception as rollback_exc:
            logger.error(
                "[entry_drift_warn] post-fetch rollback failed for "
                "strategy_id=%s: %s",
                strategy_id, rollback_exc,
            )
    return out


def _resolve_position_id_value(position) -> Optional[str]:
    pid = getattr(position, "id", None)
    if pid is None:
        return None
    value = getattr(pid, "value", None)
    return str(value) if value is not None else None


def _resolve_symbol(position) -> str:
    instrument_id = getattr(position, "instrument_id", None)
    if instrument_id is None:
        return "?"
    symbol = getattr(instrument_id, "symbol", None)
    if symbol is None:
        return str(instrument_id)
    return getattr(symbol, "value", str(symbol))
