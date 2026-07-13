"""
shared/universe_discovery.py — PG-backed universe discovery for all strategies.

Two public functions:
  discover_symbols_from_pg(dsn, venue, timeframe) -> set[str]
    Discovers active symbols from the PG candles hypertable and strips a hard
    blacklist (LUNA / LUNC / USTC).  Returns an empty set on ImportError so the
    caller can decide whether to abort or fall back to a config-file list.

  filter_by_rc1(dsn, symbols, min_history_months, ...) -> list[str]
    Phase 2 stub.  When min_history_months <= 0 the function is a no-op and
    returns the input list unchanged.  Full RC1 filtering (requires a new
    instrument_listing_dates table) is deferred to Phase 2.

Import pattern mirrors shared/pg_cold_start_preload.py: the sdk package is
bind-mounted into strategy containers at /app/sdk — not pip-installed — so we
guard the import with try/except so test-runners can monkeypatch the function
at module level without crashing on import.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

log = logging.getLogger(__name__)


def read_pg_dsn() -> str:
    """Resolve the PG DSN via canonical sdk.dsn (AUD-025).

    Delegates to sdk.dsn.resolve_dsn_or_none("strategy"), which is the
    single source of truth for DSN resolution across NT-V3 + NS. Reachable
    in strategy containers via the ./nui/sdk:/app/sdk:ro bind-mount declared
    in every strategies.d/*.yml overlay.

    Returns "" if sdk.dsn is not importable (host test harness without the
    bind-mount on sys.path) OR if no DSN is configured — caller must decide
    whether to abort. Preserves the pre-AUD-025 graceful-degrade contract.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("strategy") or ""

_HARD_BLACKLIST: frozenset[str] = frozenset({"LUNA", "LUNC", "USTC"})

try:
    from sdk.pg_marketdata import load_candles_s1 as _load_candles_s1  # type: ignore[import-not-found]
except ImportError:
    _load_candles_s1 = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_candles_s1_spot as _load_candles_s1_spot  # type: ignore[import-not-found]
except ImportError:
    _load_candles_s1_spot = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_first_bar_per_symbol_s1 as _load_first_bar  # type: ignore[import-not-found]
except ImportError:
    _load_first_bar = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_first_bar_per_symbol_s1_spot as _load_first_bar_spot  # type: ignore[import-not-found]
except ImportError:
    _load_first_bar_spot = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_last_bar_per_symbol_s1 as _load_last_bar  # type: ignore[import-not-found]
except ImportError:
    _load_last_bar = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_last_bar_per_symbol_s1_spot as _load_last_bar_spot  # type: ignore[import-not-found]
except ImportError:
    _load_last_bar_spot = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_latest_market_caps as _load_market_caps  # type: ignore[import-not-found]
except ImportError:
    _load_market_caps = None  # type: ignore[assignment]

try:
    from sdk.pg_marketdata import load_instrument_listing_dates as _load_instrument_listing_dates  # type: ignore[import-not-found]
except ImportError:
    _load_instrument_listing_dates = None  # type: ignore[assignment]


def discover_symbols_from_pg(
    dsn: str = "",
    venue: str = "BINANCE",
    timeframe: str = "1h",
    account_type: str = "futures",
    max_staleness_hours: float = 72.0,
) -> set[str]:
    """Return the set of active symbols from the PG candles table.

    Removes the hard blacklist (LUNA / LUNC / USTC) from the result, then drops
    stale/delisted symbols whose most recent bar is older than
    ``max_staleness_hours`` (recency filter — see below).

    Returns an empty set on ImportError (sdk not available) or on any PG
    failure; the caller is responsible for deciding whether to abort or
    fall back to a config-file universe.

    ``account_type``:
      * "futures" (default) — queries the ``candles`` table at 1h (existing
        S2/S3/S7/S8 path). The ``venue`` and ``timeframe`` parameters are
        accepted for API clarity but ``load_candles_s1`` currently hardcodes
        WHERE timeframe='1h' AND venue='BINANCE'.
      * "spot" — queries the ``candles_5m`` table (N-08 / S11 ns4dca). The
        ``timeframe`` parameter is ignored for SPOT (5m only). Universe is
        whatever has bars in the last 60d via load_candles_s1_spot.

    ``max_staleness_hours``:
        A symbol is DROPPED if its latest bar is older than this many hours
        (default 72h). ``load_candles_s1`` admits anything with bars in the
        last 60 days and RC1 only filters *first*-bar history depth, so a
        delisted symbol (e.g. TON, dead since 2026-06-23) keeps passing while
        its price is frozen — strategies then churn-trade the stale bar. The
        recency filter closes that gap. Set to 0 (or negative) to disable.
        Values above 30 days (720h) are capped (the last-bar loader only looks
        back 30 days). Default is 72h, not tighter, because the candles table
        is a *backfill* that LAGS the live WS feed and catches up in multi-hour
        cycles — a tight cutoff would false-drop live-but-lagging symbols.

        FAIL-OPEN, two ways (a freshness hiccup must never starve the fleet):
          1. If the last-bar loader/query is unavailable or errors, the
             unfiltered set is returned.
          2. PROPORTIONAL: if the filter would drop more than
             ``_RECENCY_MAX_DROP_FRACTION`` of the discovered set, that is
             treated as a market-data backfill fault (partial/non-uniform
             staleness), NOT a wave of delistings — the full universe is kept
             and an ERROR is logged. Real delistings are a handful of symbols;
             a large drop means the data pipeline is behind.
    """
    account_type_lc = (account_type or "futures").strip().lower()

    if account_type_lc == "spot":
        if _load_candles_s1_spot is None:
            log.warning(
                "[universe_discovery] sdk.pg_marketdata.load_candles_s1_spot not available — "
                "SPOT discovery returning empty set"
            )
            return set()
        loader = _load_candles_s1_spot
    else:
        if _load_candles_s1 is None:
            log.warning(
                "[universe_discovery] sdk.pg_marketdata not available — "
                "discover_symbols_from_pg returning empty set"
            )
            return set()
        loader = _load_candles_s1

    if not dsn:
        dsn = read_pg_dsn()

    try:
        syms_set, _ = loader(dsn, "", max_bars=0)
    except Exception as exc:
        log.warning("[universe_discovery] PG symbol discovery failed: %s — returning empty set", exc)
        return set()

    before = len(syms_set)
    syms_set -= _HARD_BLACKLIST
    after = len(syms_set)

    log.info(
        "[universe_discovery] Discovered %d symbols from PG (account=%s venue=%s tf=%s); "
        "%d removed by hard blacklist → %d symbols",
        before, account_type_lc, venue, timeframe, before - after, after,
    )

    syms_set = _filter_by_recency(
        syms_set, dsn, account_type_lc, venue, timeframe, max_staleness_hours
    )
    return syms_set


# Recency-filter safety rails (2026-07-13 adversarial audit O-1/O-4/C-1/R2-1).
_RECENCY_MAX_DROP_FRACTION = 0.35        # drop more than this ⇒ infra fault, keep all
_RECENCY_NOTABLE_DROP_FRACTION = 0.10    # drop more than this ⇒ log at ERROR (operator-visible)
_RECENCY_LOADER_WINDOW_HOURS = 30 * 24   # SDK last-bar loaders only see the last 30 days


def _filter_by_recency(
    symbols: set[str],
    dsn: str,
    account_type_lc: str,
    venue: str,
    timeframe: str,
    max_staleness_hours: float,
) -> set[str]:
    """Drop symbols whose most recent bar is older than ``max_staleness_hours``.

    Two-way FAIL-OPEN so a market-data hiccup can never starve the fleet:
      * any missing loader / query error / non-dict result → keep all;
      * PROPORTIONAL: if the drop would exceed ``_RECENCY_MAX_DROP_FRACTION`` of
        the discovered set, that is a backfill fault (partial staleness), not a
        wave of delistings → keep all + ERROR. An all-or-nothing "only if 100%
        stale" guard is useless here because a lagging updater fails the tail
        of symbols, not every symbol at once.

    A symbol absent from the last-bar map has no recent data at all → stale.
    """
    if not max_staleness_hours or max_staleness_hours <= 0:
        return symbols
    if not symbols:
        return symbols

    # C-1: the last-bar loaders only look back 30 days, so anything older is
    # indistinguishable from "no data". Honoring a wider window would silently
    # drop keep-intended symbols — cap it and say so loudly.
    if max_staleness_hours > _RECENCY_LOADER_WINDOW_HOURS:
        log.error(
            "[universe_discovery] max_staleness_hours=%.0f exceeds the 30-day "
            "last-bar lookback; capping at 30 days (symbols older than that "
            "cannot be distinguished from delisted).",
            max_staleness_hours,
        )
        max_staleness_hours = float(_RECENCY_LOADER_WINDOW_HOURS)

    last_bar_loader = _load_last_bar_spot if account_type_lc == "spot" else _load_last_bar
    if last_bar_loader is None:
        log.warning(
            "[universe_discovery] last-bar loader unavailable — skipping recency "
            "filter (keeping all %d symbols)",
            len(symbols),
        )
        return symbols

    try:
        if account_type_lc == "spot":
            last_ts = last_bar_loader(dsn, venue)
        else:
            # C-2: pin to 1h. Discovery (load_candles_s1) is hardcoded to 1h, so
            # the recency map must query 1h too, or a non-1h caller drops fresh
            # symbols that merely lack bars at the requested timeframe.
            last_ts = last_bar_loader(dsn, venue, "1h")
        # C-4: reject a non-dict that still has a ``.get`` (e.g. a pandas
        # Series) — it would silently filter on the wrong structure instead of
        # raising. A None/list return raises AttributeError, already caught by
        # the ``except`` below; this guard covers the mapping-lookalike case.
        if not isinstance(last_ts, dict):
            raise TypeError(
                f"last-bar loader returned {type(last_ts).__name__}, expected dict"
            )
        cutoff_ns = int((time.time() - max_staleness_hours * 3600.0) * 1_000_000_000)
        fresh = {s for s in symbols if last_ts.get(s, 0) >= cutoff_ns}
    except Exception as exc:
        log.warning(
            "[universe_discovery] recency query failed: %s — skipping recency "
            "filter (keeping all %d symbols)",
            exc, len(symbols),
        )
        return symbols

    dropped = symbols - fresh
    drop_fraction = len(dropped) / len(symbols)

    # O-1/O-2: the realistic backfill failure is PARTIAL staleness (majors fresh,
    # the tail stale), which slips past an "all dropped" guard and silently
    # amputates the universe fleet-wide (and it is a sticky boot-time snapshot,
    # so a fleet-restart during a lag window poisons every strategy). If the
    # filter wants to drop an implausibly large share, it is the backfill that
    # is behind, not the market that delisted — keep the whole universe + ERROR.
    # (``not fresh`` is subsumed: empty fresh ⇒ drop_fraction == 1.0 > threshold.)
    if drop_fraction > _RECENCY_MAX_DROP_FRACTION:
        log.error(
            "[universe_discovery] Recency filter would drop %d of %d symbols "
            "(%.0f%%, threshold %.0f%%) — treating as a market-data backfill "
            "fault, NOT delistings; keeping the full universe. Check the "
            "binance-data-updater.",
            len(dropped), len(symbols), drop_fraction * 100.0,
            _RECENCY_MAX_DROP_FRACTION * 100.0,
        )
        return symbols

    if dropped:
        shown = sorted(dropped)
        # R2-1: a drop above the "notable" fraction is very likely the backfill
        # lagging (partial staleness), not that many real delistings (which are a
        # handful, ~2%). Escalate to ERROR so a partial-lag amputation is
        # operator-visible even below the keep-all threshold; a small drop stays
        # WARNING (routine). The keep-all guard above still covers > 35%.
        level = (
            logging.ERROR
            if drop_fraction > _RECENCY_NOTABLE_DROP_FRACTION
            else logging.WARNING
        )
        log.log(
            level,
            "[universe_discovery] Dropped %d of %d symbol(s) (%.0f%%) with no bar "
            "in the last %.0fh (kept %d): %s",
            len(dropped), len(symbols), drop_fraction * 100.0,
            max_staleness_hours, len(fresh),
            ", ".join(shown[:30]) + (" …" if len(shown) > 30 else ""),
        )
    return fresh


def filter_by_market_cap(
    dsn: str,
    symbols: list[str],
    min_market_cap_usd: int,
    max_age_days: int = 14,
) -> list[str]:
    """N-08 market-cap filter for universe selection.

    Drops symbols whose latest ``market_caps.market_cap_usd`` is below
    ``min_market_cap_usd``, or whose most recent row is older than
    ``max_age_days``, or which have no row at all (almost always means the
    coin is too new or too obscure for CMC/CG coverage).

    Fail-open behaviour: on any PG / SDK failure returns ``symbols`` unchanged
    with a WARNING. Better to over-subscribe than to blank the universe.
    """
    if min_market_cap_usd <= 0:
        return list(symbols)

    if _load_market_caps is None:
        log.warning(
            "[universe_discovery] filter_by_market_cap: sdk.pg_marketdata not available — "
            "returning all %d symbols unchanged",
            len(symbols),
        )
        return list(symbols)

    if not dsn:
        dsn = read_pg_dsn()

    try:
        mcap_map = _load_market_caps(dsn, list(symbols), max_age_days=max_age_days)
    except Exception as exc:
        log.warning(
            "[universe_discovery] filter_by_market_cap failed: %s — returning all %d symbols unchanged",
            exc, len(symbols),
        )
        return list(symbols)

    kept: list[str] = []
    dropped_low: list[str] = []
    dropped_missing: list[str] = []
    for sym in symbols:
        mcap = mcap_map.get(sym)
        if mcap is None:
            dropped_missing.append(sym)
            continue
        if mcap < min_market_cap_usd:
            dropped_low.append(sym)
            continue
        kept.append(sym)

    log.info(
        "[universe_discovery] market_cap filter: %d → %d symbols "
        "(min=$%s, max_age=%dd; dropped %d low-cap, %d missing)",
        len(symbols), len(kept), f"{min_market_cap_usd:,}", max_age_days,
        len(dropped_low), len(dropped_missing),
    )
    if dropped_low:
        log.debug("[universe_discovery] market_cap dropped (low): %s", dropped_low)
    if dropped_missing:
        log.debug("[universe_discovery] market_cap dropped (missing): %s", dropped_missing)
    return kept




def filter_by_rc1(
    dsn: str,
    symbols: list[str],
    min_history_months: int,
    now_dt: Optional[object] = None,
    venue: str = "BINANCE",
    timeframe: str = "1h",
    futures_symbol_map: Optional[dict[str, str]] = None,
    account_type: str = "futures",
) -> list[str]:
    """RC1 first-listing-date filter — fail-open.

    When min_history_months <= 0 the function is a no-op and returns the
    input list unchanged.

    Age source priority (N-08 Phase 3):
      1. ``instruments.listing_date`` table (populated weekly by
         ``ops/binance-data-updater/scripts/fetch_listing_dates.py`` from
         Binance Futures ``onboardDate``). Authoritative when present.
      2. Fallback per ``account_type``:
         - "futures": ``load_first_bar_per_symbol_s1`` on ``candles`` 1h.
         - "spot":    ``load_first_bar_per_symbol_s1_spot`` on ``candles_5m``.
         Used for symbols not present in ``instruments`` (e.g. a SPOT pair
         without a USDT-perp listing).

    On any PG failure the function logs a WARNING and returns the input list
    unchanged (fail-open — better to over-subscribe than to blank the universe).
    """
    if min_history_months <= 0:
        return list(symbols)

    account_type_lc = (account_type or "futures").strip().lower()
    if account_type_lc == "spot":
        fallback_loader = _load_first_bar_spot
        fallback_args = (dsn, venue)
    else:
        fallback_loader = _load_first_bar
        fallback_args = (dsn, venue, timeframe)

    if fallback_loader is None and _load_instrument_listing_dates is None:
        log.warning(
            "[universe_discovery] filter_by_rc1: sdk.pg_marketdata not available — "
            "returning all %d symbols unchanged",
            len(symbols),
        )
        return list(symbols)

    try:
        import pandas as pd  # noqa: PLC0415

        # Primary: instruments.listing_date (Phase 3).
        listing_map: dict[str, int] = {}
        if _load_instrument_listing_dates is not None:
            try:
                listing_map = _load_instrument_listing_dates(dsn, venue)
            except Exception as exc:
                log.warning(
                    "[universe_discovery] filter_by_rc1: instruments.listing_date read failed: %s — "
                    "falling back to candles MIN(ts) for all symbols", exc,
                )
                listing_map = {}

        # Fallback: candles MIN(ts) per account_type. Only loaded if we'll need it.
        fallback_map: dict[str, int] = {}
        need_fallback = any(s not in listing_map for s in symbols)
        if need_fallback and fallback_loader is not None:
            fallback_map = fallback_loader(*fallback_args)

        if now_dt is None:
            import datetime as _dt
            now_dt = _dt.datetime.now(_dt.timezone.utc)
        cutoff = pd.Timestamp(now_dt).tz_convert("UTC") - pd.DateOffset(months=min_history_months)

        kept: list[str] = []
        fm = futures_symbol_map or {}
        n_via_instruments = 0
        n_via_candles = 0
        for sym in symbols:
            db_sym = fm.get(sym, sym)
            ts_ns = listing_map.get(sym) or listing_map.get(db_sym)
            via_instruments = ts_ns is not None
            if ts_ns is None:
                ts_ns = fallback_map.get(sym) or fallback_map.get(db_sym)
            if ts_ns is None:
                log.debug("[universe_discovery] RC1: %s not in PG — dropping", sym)
                continue
            first_bar = pd.Timestamp(ts_ns, unit="ns", tz="UTC")
            if first_bar <= cutoff:
                kept.append(sym)
                if via_instruments:
                    n_via_instruments += 1
                else:
                    n_via_candles += 1
            else:
                log.debug(
                    "[universe_discovery] RC1: %s listing=%s > cutoff=%s — dropping (via %s)",
                    sym, first_bar.date(), cutoff.date(),
                    "instruments" if via_instruments else "candles",
                )

        log.info(
            "[universe_discovery] RC1 filter: %d → %d symbols "
            "(min_history=%d months; %d via instruments, %d via candles)",
            len(symbols), len(kept), min_history_months,
            n_via_instruments, n_via_candles,
        )
        return kept

    except Exception as exc:
        log.warning(
            "[universe_discovery] filter_by_rc1 failed: %s — returning all %d symbols unchanged",
            exc, len(symbols),
        )
        return list(symbols)
