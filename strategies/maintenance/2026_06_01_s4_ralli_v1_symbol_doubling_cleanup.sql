-- ───────────────────────────────────────────────────────────────────────────
-- One-shot cleanup script: S4 ralli-v1 symbol-doubling historical rows
-- Incident date: 2026-06-01
-- Code fix:     strategies/shared/nui_bridge_actor.py — MISSED_INSERTED branch
--               wraps action.symbol via _to_logical(...) so all three
--               live_trades writers agree on the bare logical form.
-- ───────────────────────────────────────────────────────────────────────────
--
-- WHAT THIS SCRIPT DOES
-- --------------------
--   Marks the historical "-PERP"-form live_trades rows for s4_ralli_v1
--   (22 rows as of 2026-06-01 19:55 UTC) so a forensic reviewer can
--   immediately tell they are NOT separate trades — they are the venue-
--   form leg of a logical position whose canonical record is the bare-
--   symbol row written by the cache projector.
--
--   The script does NOT delete any row. It rewrites the `reason` column
--   on closed venue-form rows to a self-explanatory message, and does
--   not touch pnl_usdt, qty, entry_price, exit_price, or any other field.
--   The audit trail (row ids, timestamps, prices, qtys) is preserved.
--
-- WHO/WHEN
-- --------
--   Run by the operator AFTER the code fix (this PR) is merged to main
--   AND the strategy container has been recreated so it picks up the
--   normaliser. Running it BEFORE the code fix would not cause damage
--   but would also not help — the next reconciliation cycle would emit
--   fresh `-PERP` rows.
--
-- HOW TO RUN
-- ----------
--   1. Dry-run inside a transaction first (the default below).
--   2. Inspect the row count + sample. If it matches the expected ~22
--      rows for strategy_id='s4_ralli_v1_binance_nt' with symbol matching
--      '%USDT-PERP', uncomment the COMMIT at the bottom and re-run.
--   3. There is no automated downstream consumer of the `reason` column
--      that I am aware of; if there is, vet that change before running.
--
--   Example:
--     docker exec -i nt-v3-postgres psql -U nt_trading_ops -d nt_trading \
--         < strategies/maintenance/2026_06_01_s4_ralli_v1_symbol_doubling_cleanup.sql
--
-- ROLLBACK
-- --------
--   If a problem surfaces post-commit, the original `reason` values are
--   gone (this is an UPDATE, not an INSERT). The audit_log table — if
--   wired — would have the prior values. There is no auto-rollback path,
--   so the dry-run + sample review is the safety net.
--
-- ───────────────────────────────────────────────────────────────────────────

BEGIN;

-- 1. Dry-run: how many rows match the cleanup predicate?
SELECT
    COUNT(*) AS will_update,
    MIN(entry_ts) AS earliest_entry,
    MAX(entry_ts) AS latest_entry
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed');

-- 2. Sample of what will change (first 5 rows).
SELECT id, symbol, status, reason, entry_ts, exit_ts, pnl_usdt
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed')
ORDER BY entry_ts DESC
LIMIT 5;

-- 3. The UPDATE itself.
UPDATE live_trades
SET reason = (
        'Historical row preserved for audit only. Superseded by the '
        || 'canonical bare-symbol position record (see live_trades rows '
        || 'on the same strategy with symbol = '
        || regexp_replace(symbol, 'USDT-PERP$', '')
        || '). Caused by the MISSED_INSERTED writer not normalising the '
        || 'venue-form symbol before this PR. Original reason was: '
        || COALESCE(reason, '<null>')
    )
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed')
  AND reason NOT LIKE 'Historical row preserved for audit only.%';

-- 4. Show row count actually affected.
SELECT
    'rows updated' AS metric,
    COUNT(*) FILTER (
        WHERE reason LIKE 'Historical row preserved for audit only.%'
    ) AS value
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP';

-- ── To make the change permanent, uncomment the next line and re-run.
-- COMMIT;
ROLLBACK;
