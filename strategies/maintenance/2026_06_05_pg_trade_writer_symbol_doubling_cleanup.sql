-- ───────────────────────────────────────────────────────────────────────────
-- One-shot cleanup script: S4 ralli-v1 venue-form rows from the SDK
-- pg_trade_writer leak (P7-D-1 forensic followup)
-- Incident date:  2026-06-04 (S4 RalliV1 adversarial audit P6 finding)
-- Code fix:       NT-V3 PR #56 — nui/sdk/pg_trade_writer.py adds
--                 normalize_logical_symbol at the SDK boundary for
--                 log_trade_open / log_trade_close / update_open_upnl /
--                 ensure_open_row_completeness.
-- Companion to:   strategies/maintenance/2026_06_01_s4_ralli_v1_symbol_doubling_cleanup.sql
--                 (the earlier MISSED_INSERTED bridge-writer cleanup;
--                 same row class, different code-path origin).
-- ───────────────────────────────────────────────────────────────────────────
--
-- WHAT THIS SCRIPT DOES
-- --------------------
--   Rewrites the `reason` column on the historical venue-form
--   live_trades rows that the SDK pg_trade_writer was still writing
--   between 2026-06-01 (when NS PR #17 fixed the bridge writer) and
--   the deploy of NT-V3 PR #56 (which fixes the SDK writer). These
--   rows are NOT separate trades — they are the venue-form leg of a
--   logical position whose canonical record is the bare-symbol row.
--
--   The script does NOT delete any row. It only rewrites `reason` for
--   audit-trail clarity. The audit fields (row ids, timestamps, prices,
--   qtys, pnl) are preserved.
--
--   Production query as of 2026-06-05 confirmed:
--     - 61 venue-form rows on strategy_id='s4_ralli_v1_binance_nt'
--       (59 closed + 2 reconciled_closed), all entry_ts between
--       2026-06-01 and 2026-06-05.
--     - 0 open venue-form rows fleet-wide.
--     - 0 venue-form rows on any other strategy.
--
--   Therefore the predicate is intentionally narrow (S4 only, closed
--   only, USDT-PERP-suffixed only, not already-rewritten). Idempotent
--   re-run is safe: the `reason NOT LIKE 'Historical row preserved%'`
--   clause excludes rows that the 2026-06-01 cleanup already touched
--   AND rows this script touched.
--
-- WHO/WHEN
-- --------
--   Run by the operator AFTER NT-V3 PR #56 is merged AND the affected
--   strategy containers are recreated. Running it before the code fix
--   would not cause damage but new venue-form rows would continue to
--   appear, so this script would be incomplete.
--
-- HOW TO RUN
-- ----------
--   1. Dry-run inside a transaction first (the default below).
--   2. Inspect the row count + sample. Expected ~39 rows
--      (61 venue-form minus ~22 already rewritten by the 2026-06-01
--      cleanup if it was run; or all 61 if it was not).
--   3. If counts look right, uncomment the COMMIT at the bottom and
--      re-run.
--
--   Example:
--     docker exec -i nt-v3-postgres psql -U nt_trading_ops -d nt_trading \
--         < strategies/maintenance/2026_06_05_pg_trade_writer_symbol_doubling_cleanup.sql
--
-- ROLLBACK
-- --------
--   The script is UPDATE-only and the predicate excludes already-touched
--   rows, so re-running after a partial-commit is idempotent. If a
--   problem surfaces post-commit, the original `reason` values are gone
--   (the audit_log table — if wired — would have the prior values).
--   Dry-run + sample review is the safety net.
--
-- ───────────────────────────────────────────────────────────────────────────

BEGIN;

-- 1. Dry-run: how many rows match the cleanup predicate?
SELECT
    COUNT(*)                     AS will_update,
    MIN(entry_ts)                AS earliest_entry,
    MAX(entry_ts)                AS latest_entry,
    COUNT(DISTINCT symbol)       AS distinct_symbols
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed')
  AND (reason IS NULL OR reason NOT LIKE 'Historical row preserved for audit only.%');

-- 2. Sample of what will change (first 5 rows).
SELECT id, symbol, status, entry_ts, exit_ts, pnl_usdt,
       LEFT(COALESCE(reason, '<null>'), 60) AS reason_preview
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed')
  AND (reason IS NULL OR reason NOT LIKE 'Historical row preserved for audit only.%')
ORDER BY entry_ts DESC
LIMIT 5;

-- 3. The UPDATE itself.
UPDATE live_trades
SET reason = (
        'Historical row preserved for audit only. Superseded by the '
        || 'canonical bare-symbol position record (see live_trades rows '
        || 'on the same strategy with symbol = '
        || regexp_replace(symbol, 'USDT-PERP$', '')
        || '). Cause: the SDK pg_trade_writer.log_trade_open was writing '
        || 'venue-form `symbol` between the 2026-06-01 bridge-writer fix '
        || '(NS PR #17) and the SDK-boundary normalisation fix '
        || '(NT-V3 PR #56 / P7-D-1) deployed 2026-06-05. The 2026-06-01 '
        || 'cleanup covered earlier rows from the MISSED_INSERTED bridge '
        || 'path; this row was leaked via the SDK path. Original reason '
        || 'was: '
        || COALESCE(reason, '<null>')
    )
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND status IN ('closed', 'reconciled_closed')
  AND (reason IS NULL OR reason NOT LIKE 'Historical row preserved for audit only.%');

-- 4. Show row count actually affected by this run.
SELECT
    'rows touched by THIS script' AS metric,
    COUNT(*)                       AS value
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND reason LIKE 'Historical row preserved for audit only.%P7-D-1%';

-- 5. Show total touched by the two cleanups together (this + 2026-06-01).
SELECT
    'rows touched cumulatively (this + 2026-06-01)' AS metric,
    COUNT(*)                                         AS value
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND reason LIKE 'Historical row preserved for audit only.%';

-- 6. Final sanity check: any venue-form rows STILL un-rewritten?
SELECT
    'rows still un-rewritten (should be 0)' AS metric,
    COUNT(*)                                 AS value
FROM live_trades
WHERE strategy_id = 's4_ralli_v1_binance_nt'
  AND symbol LIKE '%USDT-PERP'
  AND (reason IS NULL OR reason NOT LIKE 'Historical row preserved for audit only.%');

-- ── To make the change permanent, uncomment the next line and re-run.
-- COMMIT;
ROLLBACK;
