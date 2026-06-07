"""ClientOrderId sequence recovery helper (Week 1 audit G1 / K-07).

Problem
-------
Strategies that mint structured ``ClientOrderId`` values of the form
``{PREFIX}-{sym}-{seq}`` maintain an in-memory ``_order_seq`` counter. When the
container restarts, the counter resets to zero — the next submit collides with
a pre-existing order's CID and the exchange rejects it as a duplicate.

Fix
---
On ``on_start()``, scan ``strategy.cache.orders(strategy_id=strategy.id)`` and
seed the counter to the max sequence seen per symbol (plus one). Post-restart
submits then start beyond every CID the restore path replayed.

Why a pluggable parser
----------------------
CID formats differ across live strategies:
  - S1 V1.2 mints ``V12-LENTRY-{sym}-{seq}`` / ``V12-SENTRY-{sym}-{seq}``.
  - S1 V1C (archived) minted ``S1-TRAIL-{sym}-{seq}`` / ``S1-ENTRY-{sym}-{seq}``.
  - S6 and S11 rely on NT-auto-minted CIDs (which NT deduplicates on restore);
    they do not need this helper today.
  - S7 (pre-go-live) will adopt a schema TBD.

A fixed parser would be wrong for every current caller. The helper takes a
``parse_cid`` callable so each strategy controls its own schema. A generic
``prefix_sym_seq_parser`` utility is provided for the common case.

Container reachability
----------------------
The ``shared/`` package is volume-mounted at ``/app/strategies/shared`` in every
strategy container (via the main repo's ``user_data/strategies/`` bind-mount).
Import as::

    from strategies.shared.seq_recovery import (
        recover_max_order_seq,
        prefix_sym_seq_parser,
    )

Selectability
-------------
Adoption is gated at the call site, not inside the helper. Strategies expose
a ``seq_recovery_enabled: bool = True`` config knob and guard the seed call::

    if self.config.seq_recovery_enabled:
        seeds = recover_max_order_seq(self, parse_cid=...)
        for sym, max_seq in seeds.items():
            self._order_seq[sym] = max_seq + 1
"""

from __future__ import annotations

from typing import Callable, Optional


# Public type alias: a CID parser returns (symbol, sequence) or None to skip.
CidParser = Callable[[str], Optional[tuple[str, int]]]


def recover_max_order_seq(
    strategy,
    parse_cid: CidParser,
) -> dict[str, int]:
    """Return ``{symbol: max_seq_seen}`` by walking this strategy's cache orders.

    Parameters
    ----------
    strategy : nautilus_trader.trading.Strategy
        The live strategy instance. Only ``strategy.cache`` and ``strategy.id``
        are accessed, so any duck-typed stand-in works in tests.
    parse_cid : Callable[[str], tuple[str, int] | None]
        Called with each CID string. Return ``(symbol, seq)`` to record, or
        ``None`` to skip (e.g. CIDs that don't match this strategy's schema,
        or non-ordinal identifiers).

    Returns
    -------
    dict[str, int]
        Max sequence number observed per symbol. Empty dict if no matching
        CIDs are found (fresh container, first launch).

    Notes
    -----
    - Caller is responsible for the ``+1`` when seeding the live counter — this
      lets callers use the raw max for logging / metrics before incrementing.
    - A ``parse_cid`` that raises is treated as a hard error; wrap in try/except
      inside the parser if the caller wants to tolerate malformed CIDs.
    """
    out: dict[str, int] = {}
    for order in strategy.cache.orders(strategy_id=strategy.id):
        parsed = parse_cid(str(order.client_order_id))
        if parsed is None:
            continue
        sym, seq = parsed
        if seq > out.get(sym, -1):
            out[sym] = seq
    return out


def prefix_sym_seq_parser(*prefixes: str) -> CidParser:
    """Build a parser for CIDs of shape ``{PREFIX}-{sym}-{seq}``.

    Accepts multiple prefixes so a strategy with entry/exit schemas sharing
    one ``_order_seq`` namespace can match all of them in one pass::

        parse = prefix_sym_seq_parser("V12-LENTRY", "V12-SENTRY")
        seeds = recover_max_order_seq(self, parse_cid=parse)

    The parser splits on the LAST hyphen to extract the sequence. This is
    robust against symbols containing hyphens (none today, but Binance listings
    have included hyphenated tickers historically on the spot venue).

    Parameters
    ----------
    *prefixes : str
        One or more fixed prefix strings. Matched with a literal ``{prefix}-``
        separator — a CID whose prefix is a strict string-prefix of another
        registered prefix is disambiguated by registration order (first match
        wins), so register the longest / most specific prefix first.

    Returns
    -------
    CidParser
        Callable suitable to hand to :func:`recover_max_order_seq`.
    """
    # Snapshot the tuple so callers can't mutate it post-construction.
    frozen = tuple(prefixes)

    def _parse(cid: str) -> Optional[tuple[str, int]]:
        for p in frozen:
            sep = f"{p}-"
            if not cid.startswith(sep):
                continue
            rest = cid[len(sep):]
            # rsplit on the last '-' — the tail is the seq, the head is sym.
            head, _, tail = rest.rpartition("-")
            if not head or not tail:
                return None
            try:
                return head, int(tail)
            except ValueError:
                return None
        return None

    return _parse


# ─── P7-I (2026-06-07): position_id seq recovery for HEDGING strategies ─────
#
# Some strategies (S4, S5) mint structured ``PositionId`` values of the form
# ``{PREFIX}-{sym}-{seq}-{LONG|SHORT}`` via ``shared/position_id.py`` and keep
# ``entry_sequence`` as a per-symbol counter in ``_SymState``. On container
# restart the counter resets to 0; the next entry mints a PositionId that may
# collide with an existing position's id (e.g. ``S4-RALLI-BTC-0-LONG``
# already-exists), which silently mis-routes fills or makes the strategy think
# a brand-new entry already has open quantity.
#
# This is a different surface from CID seq recovery (orders vs positions) and
# requires a parallel pair of helpers: a parser factory for the HEDGING
# PositionId shape and a cache-walker that scans positions instead of orders.

# Public type alias: a PositionId parser returns (symbol, sequence) or None.
PositionIdParser = Callable[[str], Optional[tuple[str, int]]]


def recover_max_position_id_seq(
    strategy,
    parse_position_id: PositionIdParser,
) -> dict[str, int]:
    """Return ``{symbol: max_seq_seen}`` by walking this strategy's cache
    positions (open AND closed).

    Mirror of :func:`recover_max_order_seq` but for positions instead of
    orders. Scans every PositionId in NT-core's cache filtered by
    ``strategy_id``; the union of open + closed positions is required
    because a closed PositionId still counts as "used" and must not be
    re-minted by a post-restart entry on the same symbol.

    Parameters
    ----------
    strategy : nautilus_trader.trading.Strategy
        The live strategy instance. Only ``strategy.cache`` and ``strategy.id``
        are accessed, so any duck-typed stand-in works in tests.
    parse_position_id : Callable[[str], tuple[str, int] | None]
        Called with each PositionId string. Return ``(symbol, seq)`` to
        record, or ``None`` to skip. Use :func:`hedging_position_id_parser`
        for the standard ``{prefix}-{sym}-{seq}-{LONG|SHORT}`` shape minted
        by ``shared/position_id.build_hedging_position_id``.

    Returns
    -------
    dict[str, int]
        Max sequence number observed per symbol. Empty dict if no matching
        PositionIds are found.

    Notes
    -----
    - Caller is responsible for the ``+1`` when seeding the live counter.
    - Both open positions and closed positions (snapshots) are scanned
      because a closed position's id still occupies that seq slot — re-using
      it would silently mis-route a venue-side reconciliation event.
    - If ``strategy.cache.position_snapshots`` is unavailable (older
      NT-core or test stub), only open positions are scanned. Document at
      the call site.
    """
    out: dict[str, int] = {}
    seen: set[str] = set()

    # Open positions
    try:
        positions = strategy.cache.positions(strategy_id=strategy.id)
    except TypeError:
        # Defensive: duck-typed test stubs may not accept the kwarg.
        positions = strategy.cache.positions()
    for pos in positions:
        pid_str = str(pos.id)
        if pid_str in seen:
            continue
        seen.add(pid_str)
        parsed = parse_position_id(pid_str)
        if parsed is None:
            continue
        sym, seq = parsed
        if seq > out.get(sym, -1):
            out[sym] = seq

    # Closed position snapshots — only attempt if the cache exposes them.
    # R1-H2 (2026-06-07): narrow except to AttributeError (older NT-core
    # cache versions may omit the method). Other exception classes (e.g.
    # serialisation errors, schema drift) are REAL bugs that must surface
    # loudly rather than silently degrade recovery to open-only. Without
    # this, a broken snapshot read silently masks venue-occupied seq slots
    # and re-introduces the exact collision bug this helper exists to
    # prevent.
    snapshots_fn = getattr(strategy.cache, "position_snapshots", None)
    if callable(snapshots_fn):
        try:
            snapshots = snapshots_fn()
        except AttributeError:
            snapshots = []
        except Exception as exc:
            # Loud-fail: log the exception with traceback so operator + CI
            # see the degraded mode. Then fall through to open-only (no
            # snapshots) so the strategy still boots.
            import logging
            logging.getLogger(__name__).warning(
                "position_snapshots() raised %r — recovery degraded to "
                "open-only; investigate cache schema drift",
                exc, exc_info=True,
            )
            snapshots = []
        for snap in snapshots or []:
            pid_str = str(getattr(snap, "id", "") or "")
            if not pid_str or pid_str in seen:
                continue
            seen.add(pid_str)
            parsed = parse_position_id(pid_str)
            if parsed is None:
                continue
            sym, seq = parsed
            if seq > out.get(sym, -1):
                out[sym] = seq

    return out


def hedging_position_id_parser(prefix: str) -> PositionIdParser:
    """Build a parser for HEDGING PositionIds of shape
    ``{prefix}-{sym}-{seq}-{LONG|SHORT}``.

    The prefix is matched literally with a trailing ``-`` separator. The
    sym/seq/side triple is extracted by partitioning on the last two
    hyphens (defensive against future ticker shape changes).

    Parameters
    ----------
    prefix : str
        The strategy's PositionId prefix (e.g. ``"S4-RALLI"``). The
        trailing ``-`` is added automatically.

    Returns
    -------
    PositionIdParser
        Callable suitable to hand to :func:`recover_max_position_id_seq`.
    """
    sep = f"{prefix}-"

    def _parse(pid: str) -> Optional[tuple[str, int]]:
        if not pid.startswith(sep):
            return None
        rest = pid[len(sep):]
        # The string MUST end with -LONG or -SHORT (HEDGING contract per
        # shared/position_id.py:38-46). Split off the suffix first.
        head1, _, side = rest.rpartition("-")
        if side not in ("LONG", "SHORT"):
            return None
        # Then split off the seq (last token) from the sym (everything else).
        sym_part, _, seq_str = head1.rpartition("-")
        if not sym_part or not seq_str:
            return None
        try:
            return sym_part, int(seq_str)
        except ValueError:
            return None

    return _parse
