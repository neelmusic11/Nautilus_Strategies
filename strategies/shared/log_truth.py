"""Log-truth helpers for strategy cache reads (WS-2.1, 2026-05-01).

PG ``live_trades`` is the canonical record of what THIS strategy owns. NT
cache may contain cross-strategy phantoms when multiple strategies share a
venue account (the 2026-05-01 AT_V11 -> S1_VD DOGE-PERP incident). These
helpers let strategy cache-read sites filter out foreign positions before
sourcing trade-routing data (PositionId, qty, etc).

See also:
- docs/RECONCILIATION_ARCHITECTURE.md section 13 (log-truth principle, 4-layer arch)
- docs/LOG_TRUTH_MIGRATION_PLAN.md (Stage 3b)
- strategies/shared/nui_bridge_actor.py ``_project_cache_to_pg`` (L3, same rules)

Two admission rules, mirroring the bridge L3 filter exactly:
  (a) ``nt_position_id`` carries a known ownership marker substring
  (b) (logical_symbol, direction) is in the strategy's PG-open log
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Optional


logger = logging.getLogger(__name__)


# Strategy ownership markers. KEEP IN SYNC with
# nui_bridge_actor.NUIBridgeActor._STRATEGY_PREFIX_TOKENS. Case-insensitive
# substring match. NETTING-default phantom ids of the form
# ``<INSTRUMENT_ID>-LONG`` / ``-SHORT`` cannot contain any of these tokens
# by construction, so the substring match is sound (zero false-positives).
#
# WARNING (multi-strategy environments): this is the FLEET-WIDE union of
# every strategy's ownership prefixes. Using it as the default in
# ``is_strategy_owned_position`` / ``admit_cache_position`` will admit
# any sibling strategy's position as "owned" by this strategy. Callers
# running on a venue account shared with other strategies MUST pass an
# explicit per-strategy ``prefix_tokens`` subset (e.g. AT-V11 should pass
# ``{"ATV11-", "ADAPTIVE"}``). The fleet-wide default exists only for
# single-strategy deployments, tests, and the bridge L3 projector
# (which is fleet-scoped by design).
STRATEGY_PREFIX_TOKENS: frozenset[str] = frozenset({
    "ATV11-",
    "S1-",
    "S1V12-",
    "NS4DCA-",
    "S3-MACHETE-",   # MacheteV8b port (slot S3) — position_id_prefix
    "S4-RALLI-",     # SL-08 RalliV1 port (slot S4)
    "S5-E5HO30-",    # SL-11 ElliotV5HO_30m port (slot S5)
    "S8-ELLIOT-",    # ElliotV5HO_5m port (slot S8) — position_id_prefix.
                     # Distinct from S5's "S5-E5HO30-"; the NT-internal-id token
                     # "ELLIOTV5HO" below does NOT match the truncated
                     # "S8-ELLIOT-" venue PositionId namespace. Omitting it
                     # mislabelled S8's own positions as cross_strategy_orphan
                     # (2026-06-21 S8 kill-switch incident).
    "DEMO-",         # demo_strategy template placeholder (position_id_prefix).
                     # The template is never deployed live; registered so the
                     # canonical-wiring reference + its parity tests admit their
                     # own positions. Clones MUST override to a unique slot token.
    "NEWSTRATEGY",   # ns4dca NT-internal id (Newstrategy4dcaCTL_NTStrategy-...)
    "VISION",        # S1 V1 / V1.2 NT-internal id (VisionDonchianV1...)
    "ADAPTIVE",      # AT-V11 NT-internal id (AdaptiveTrendV11...)
    "ELLIOTV5HO",    # SL-11 NT-internal id (ElliotV5HO_30m_NTStrategy-...)
    "RALLIV1",       # SL-08 NT-internal id (RalliV1_NTStrategy-...)
    "-EXTERNAL",     # user-imported wallet holdings (position_recovery.py)
})


def is_strategy_owned_position(
    position: Any,
    prefix_tokens: Iterable[str] = STRATEGY_PREFIX_TOKENS,
) -> bool:
    """True iff the cache position carries a known ownership marker substring.

    Cross-strategy phantom positions (NETTING-default ids) cannot contain
    any of these tokens, so a True return is sound proof of ownership at
    the marker-id layer (rule a). False return is NOT proof of foreignness
    -- own positions just rediscovered from venue may briefly carry
    NETTING-default ids; use ``fetch_log_truth_keys`` (rule b) for that.

    WARNING: ``prefix_tokens`` defaults to the FLEET-WIDE
    ``STRATEGY_PREFIX_TOKENS`` union. In multi-strategy deployments
    (multiple strategies sharing one venue account) the default will
    falsely admit a sibling strategy's position as own. Pass an explicit
    per-strategy subset whenever this risk applies. The default is safe
    only for single-strategy deployments, tests, and the bridge L3
    projector (which is fleet-scoped by design).
    """
    pid_obj = getattr(position, "id", None)
    if pid_obj is None:
        return False
    pid_str = getattr(pid_obj, "value", None) or str(pid_obj)
    if not pid_str:
        return False
    upper = str(pid_str).upper()
    return any(str(token).upper() in upper for token in prefix_tokens)


def position_sym_dir(
    position: Any,
    normalize_symbol: Optional[Any] = None,
) -> tuple[str, str]:
    """Extract (logical_symbol_upper, direction) from an NT Position.

    Mirrors the bridge ``_norm`` semantics (uppercase + strip USDT
    suffix). Optional ``normalize_symbol`` callable lets the caller pass
    the strategy's existing symbol normalizer for additional venue-
    specific normalisation (e.g. removing ``-PERP``).
    """
    iid = getattr(position, "instrument_id", None)
    sym_obj = getattr(iid, "symbol", None)
    sym_value = getattr(sym_obj, "value", None) or sym_obj or str(iid or "")
    raw = str(sym_value or "").upper().strip()
    normalized_ok = False
    if normalize_symbol is not None:
        try:
            raw = str(normalize_symbol(raw) or raw).upper().strip()
            normalized_ok = True
        except Exception as exc:  # noqa: BLE001 — best-effort normaliser
            # The strategy's normalize_symbol callable is best-effort -- a
            # malformed venue symbol or buggy normaliser must not crash the
            # log-truth check. Fall back to the raw upper/strip form. Emit a
            # debug-level log so the failure leaves a trail for future
            # investigation without polluting production logs.
            logger.debug(
                "[log_truth] normalize_symbol(%r) failed (%s: %s); "
                "using raw upper/strip fallback. normalize_symbol=%r",
                raw, type(exc).__name__, exc, normalize_symbol,
            )
            # Reset to the unnormalised form so the manual fallback can
            # canonicalise without inheriting partial normaliser output.
            raw = str(sym_value or "").upper().strip()
    # WS-2.1 hardening (2026-05-01): always apply the manual canonicaliser.
    # When normalize_symbol is None or has failed we still need to strip
    # NT-style suffixes like "BTCUSDT-PERP.BINANCE" -> "BTC". When
    # normalize_symbol succeeded the strip is a no-op on a clean base
    # symbol, so it's safe to run unconditionally.
    if not normalized_ok:
        for sep in ("-", "."):
            if sep in raw:
                raw = raw.split(sep, 1)[0]
        for quote in ("USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP", "USD", "BTC"):
            if raw.endswith(quote) and len(raw) > len(quote):
                raw = raw[: -len(quote)]
                break
    elif raw.endswith("USDT"):
        # Preserve legacy behaviour for the normalize_symbol-success path:
        # the historical contract was a single USDT-suffix strip.
        raw = raw[:-4]
    side_raw = str(getattr(position, "side", "") or "").lower()
    direction = "short" if "short" in side_raw or "sell" in side_raw else "long"
    return raw, direction


def fetch_log_truth_keys(
    pg_helper: Any,
    strategy_id: str,
) -> set[tuple[str, str]]:
    """Fetch (logical_symbol_upper, direction) keys from PG ``live_trades``.

    ``pg_helper`` is the strategy's ``self._pg`` PgTradeWriter-like object
    with ``.connected`` (bool) and ``._conn`` (psycopg2 connection)
    attributes. Returns an empty set on PG unavailability or query error.

    The set is the rule-(b) input for ``admit_cache_position``. Refresh
    each call (it is small and per-strategy) so the strategy never acts on
    a stale log snapshot.

    PG-FAIL-CLOSED SEMANTICS (intentional, audit H3):
        On any PG error -- connection lost, query timeout, transient
        network hiccup -- this returns an empty set. Combined with
        admit_cache_position, that means rule (b) admits NOTHING during
        a PG outage. Cache positions whose nt_position_id lacks a
        strategy-prefix marker (rule a) are then rejected.

        Concretely: post-restart venue rediscovery assigns NETTING-default
        ids; without rule (b) those positions are skipped, and the
        strategy cannot exit them via cache-derived position_ids until PG
        recovers. This is the deliberate trade-off:

          • PG up + log empty for (sym, dir) -> reject (cross-strategy phantom)
          • PG up + log has match -> admit (own position recovered)
          • PG down (returns set()) -> admit only rule (a) (own-prefix ids)

        This means PG outage degrades exit responsiveness for NETTING-
        default own positions. This is preferable to fail-open, which
        would re-introduce the cross-strategy phantom risk during the
        PG outage window. Operators must monitor PG availability as a
        first-class signal; sustained PG outage requires manual
        intervention to flatten via the venue UI.
    """
    if pg_helper is None or not strategy_id:
        return set()
    try:
        if not getattr(pg_helper, "connected", False):
            return set()
    except Exception:
        return set()
    conn = getattr(pg_helper, "_conn", None)
    if conn is None:
        return set()
    keys: set[tuple[str, str]] = set()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, pos_dir FROM live_trades "
                "WHERE strategy_id = %s AND status = 'open'",
                (str(strategy_id),),
            )
            for row in cur.fetchall():
                symbol = str(row[0] or "").upper().strip()
                pos_dir_raw = row[1]
                try:
                    pos_dir = int(pos_dir_raw) if pos_dir_raw is not None else 1
                except (TypeError, ValueError):
                    pos_dir = 1
                direction = "long" if pos_dir >= 1 else "short"
                if symbol:
                    keys.add((symbol, direction))
    except Exception as exc:
        logger.exception(
            "[log_truth] fetch_log_truth_keys query failed for strategy_id=%s: %s",
            strategy_id, exc,
        )
        return set()
    finally:
        # Release the read-only transaction. PgTradeWriter constructs
        # the conn with `autocommit=False` (nui/sdk/pg_trade_writer.py:113),
        # so the SELECT above implicitly opened a transaction. Without
        # this rollback, the conn would stay in `idle in transaction`
        # forever — incident 2026-05-16 traced an 8.5-day-old idle-in-tx
        # session from this exact function (PIDs 160545/160661) silently
        # starving the Phase 2 NEW-1 migration's CREATE UNIQUE INDEX for
        # 4 hours, causing manager healthz to return 503 every 5s.
        # Rollback is semantically correct (no writes); commit would
        # also work. The cursor context manager closes the cursor but
        # does NOT touch the conn-level transaction.
        try:
            if conn is not None:
                conn.rollback()
        except Exception as rollback_exc:
            logger.error(
                "[log_truth] post-fetch rollback failed for strategy_id=%s: %s",
                strategy_id, rollback_exc,
            )
    return keys


def admit_cache_position(
    position: Any,
    log_truth_keys: set[tuple[str, str]],
    prefix_tokens: Iterable[str] = STRATEGY_PREFIX_TOKENS,
    normalize_symbol: Optional[Any] = None,
) -> bool:
    """True iff the cache position passes the WS-2.1 log-truth filter.

    Same admission rules as ``nui_bridge_actor._project_cache_to_pg``:
      (a) position id contains a known ownership marker (rule a), OR
      (b) (logical, direction) key is in the strategy's open log (rule b)

    Strategy-side call sites should ``continue`` past positions where this
    returns False, with a warning-level log so phantom-encounters surface
    in production.

    WARNING: ``prefix_tokens`` defaults to the FLEET-WIDE
    ``STRATEGY_PREFIX_TOKENS`` union, which makes rule (a) admit ANY
    sibling strategy's position when multiple strategies share one venue
    account. Callers in multi-strategy deployments MUST pass an explicit
    per-strategy subset (e.g. AT-V11 -> ``{"ATV11-", "ADAPTIVE"}``). The
    default is safe only for single-strategy deployments, tests, and the
    bridge L3 projector (which is fleet-scoped by design). Rule (b) is
    already strategy-scoped via ``log_truth_keys`` and is unaffected.
    """
    if is_strategy_owned_position(position, prefix_tokens):
        return True
    sym, direction = position_sym_dir(position, normalize_symbol=normalize_symbol)
    return (sym, direction) in log_truth_keys
