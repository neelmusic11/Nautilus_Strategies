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
