"""RC-004 / ST-001 — cross-view reconciliation health for live strategies.

Pure comparison of the three position-truth views a NautilusTrader strategy
must keep in agreement after a restart / venue reconciliation:

  * **cache** — open positions in the NT cache (post-ExecEngine reconcile).
  * **db**    — open rows in PostgreSQL ``live_trades`` (the durable ledger).
  * **venue** — the exchange's actual net position. At runtime the NT cache
    *is* the venue view once reconciliation completes, so a venue position
    the strategy never claimed under its canonical PositionId surfaces here
    as a cache entry whose id is NOT canonical-prefixed — a ghost claim. The
    captured RC-004 case: venue HUSDT 578 reconciled under
    ``HUSDT-PERP.BINANCE-LONG`` (claimed by ``RalliV1_NTStrategy-000``)
    instead of the strategy's canonical ``S4-RALLI-HUSDT-PERP-8-LONG``, while
    the durable ledger row id=61 still carries the canonical id.

This module is intentionally dependency-free (no nautilus / no I/O imports)
so the detector can be unit-proven from captured forensic fixtures with no
live node — see ``tests/test_rc004_recon_health.py``. RC-004 wires it into
S4 Ralli only; RC-005 generalises the same helper across the fleet.

Operator decision (2026-06-11): a detected mismatch is surfaced as an
explicit ``recon_state="degraded"`` + a loud WARN and is written into the
heartbeat health file, but does NOT flip the container's Docker healthcheck
unhealthy. The healthcheck reads only the top-level ``ts`` (liveness parity
with the pre-RC-004 bare-timestamp file); recon-truth is observability, not
a liveness gate. RC-005 / the operator decide if/when degraded should gate.
"""
from __future__ import annotations

from typing import Callable, Optional

# Recon states. "unknown" is the pre-first-computation value so a freshly
# booted strategy never reports a false "ok".
STATE_OK = "ok"
STATE_DEGRADED = "degraded"
STATE_UNKNOWN = "unknown"


def default_base_symbol(sym: str) -> str:
    """Normalise a venue / instrument / db symbol to its canonical LOGICAL
    base token — the SAME normaliser the live_trades writer uses.

    RC-004 R1 audit C1: the durable ledger stores ``live_trades.symbol`` in
    1000-stripped *logical* form (``1000PEPEUSDT-PERP`` → ``PEPE``) via
    ``strategies.shared.symbol_normalization.normalize_logical_symbol`` (see
    nui_bridge_actor). The detector MUST normalise both the cache view and the
    db view through that exact function, or a perfectly-reconciled 1000* pair
    lands in two different buckets and reports a permanent false ``db_orphan``
    (and masks a real ghost on those symbols). Delegating here — rather than
    keeping a divergent local normaliser — makes detector and writer agree by
    construction. Examples that must collapse to one token:
      cache ghost id ``HUSDT-PERP.BINANCE-LONG`` → ``H``
      instrument symbol ``HUSDT-PERP``           → ``H``     (db ``H``)
      instrument symbol ``1000PEPEUSDT-PERP``    → ``PEPE``  (db ``PEPE``)
    """
    from strategies.shared.symbol_normalization import normalize_logical_symbol
    return normalize_logical_symbol(sym)


def _norm_dir(direction) -> str:
    """Canonical direction token: 'long' / 'short' (default 'long')."""
    d = str(direction or "long").strip().lower()
    if d in ("sell", "short", "s"):
        return "short"
    return "long"


def direction_of(pos) -> str:
    """Classify an NT-core Position's side as 'long'/'short'.

    R2 audit R2-1: do NOT use ``str(pos.side)`` — for NT-core PositionSide that
    yields the enum *value* ("2"/"3"), never the word "SHORT", so a substring
    check silently maps every short to long (the same latent bug lives in the
    bridge writer at nui_bridge_actor.py:1283, logged as an RC-005 follow-up).
    Prefer the ``is_short`` boolean; fall back to signed quantity. Duck-typed
    so it is unit-testable without importing nautilus.
    """
    is_short = getattr(pos, "is_short", None)
    if is_short is None:
        sq = getattr(pos, "signed_qty", None)
        if sq is None:
            sq = getattr(pos, "signed_decimal_qty", 0)
        try:
            is_short = float(sq) < 0
        except (TypeError, ValueError):
            is_short = False
    return "short" if is_short else "long"


def _is_canonical(position_id: str, prefix: str) -> bool:
    return str(position_id).upper().startswith(prefix)


def compute_recon_state(
    cache_positions: list[dict],
    db_rows: list[dict],
    canonical_prefix: str,
    *,
    normalize: Callable[[str], str] = default_base_symbol,
    qty_tol: float = 1e-9,
) -> dict:
    """Compare the cache / db (/ venue-via-cache) views and classify drift.

    Parameters
    ----------
    cache_positions
        ``[{"position_id": str, "symbol": str, "qty": float}, ...]`` — open
        positions visible to the strategy (canonical + any ghost claims on
        this strategy's symbols).
    db_rows
        ``[{"symbol": str, "qty": float}, ...]`` — open ``live_trades`` rows
        owned by this strategy (durable ledger view).
    canonical_prefix
        The strategy's PositionId prefix, e.g. ``"S4-RALLI"`` (a trailing
        ``-`` is tolerated). Cache positions NOT carrying this prefix are
        treated as ghost / foreign claims.

    Each position/row may carry a ``direction`` ("long"/"short", default
    "long"); the comparison is keyed by ``(base, direction)`` so a cache LONG
    vs a ledger SHORT on the same symbol is NOT cancelled out (RC-004 R1 audit
    C2 — load-bearing for the RC-005 generalisation to bidirectional
    strategies). Opposing-direction quantities are never summed together.

    Returns
    -------
    ``{"recon_state": "ok"|"degraded", "mismatches": [ {...}, ... ]}`` where
    each mismatch has a ``kind`` of ``ghost_claim`` / ``db_orphan`` /
    ``qty_mismatch`` plus a human-readable ``detail``.
    """
    prefix = (canonical_prefix or "").rstrip("-").upper()
    # L1 audit: an empty prefix makes ``startswith("")`` always-True → every
    # position counts as canonical → ghost detection silently disabled. That
    # is worse than failing, so refuse it loudly.
    if not prefix:
        raise ValueError(
            "recon_health.compute_recon_state: canonical_prefix is empty — "
            "ghost detection would be silently disabled; pass the strategy's "
            "position_id_prefix (e.g. 'S4-RALLI-')."
        )

    def _key(sym: str, direction) -> tuple:
        return (normalize(sym), _norm_dir(direction))

    cache_by_key: dict[tuple, list[dict]] = {}
    for p in cache_positions:
        cache_by_key.setdefault(_key(p.get("symbol", ""), p.get("direction")), []).append(p)
    db_by_key: dict[tuple, list[dict]] = {}
    for r in db_rows:
        db_by_key.setdefault(_key(r.get("symbol", ""), r.get("direction")), []).append(r)

    mismatches: list[dict] = []
    for key in sorted(set(cache_by_key) | set(db_by_key)):
        base, direction = key
        cps = cache_by_key.get(key, [])
        canonical = [p for p in cps if _is_canonical(p.get("position_id", ""), prefix)]
        ghost = [p for p in cps if not _is_canonical(p.get("position_id", ""), prefix)]
        drows = db_by_key.get(key, [])
        db_qty = sum(float(d.get("qty", 0) or 0) for d in drows)

        # (a) ghost claim — a venue position held under a non-canonical id.
        for g in ghost:
            mismatches.append({
                "symbol": base,
                "direction": direction,
                "kind": "ghost_claim",
                "cache_position_id": g.get("position_id"),
                "cache_qty": float(g.get("qty", 0) or 0),
                "db_qty": db_qty if drows else None,
                "detail": (
                    f"venue {direction} position for {base} held under "
                    f"non-canonical PositionId {g.get('position_id')!r} "
                    f"(expected prefix {prefix!r}-) — likely an -EXTERNAL/-000 "
                    f"ghost claim"
                ),
            })

        # (b) db orphan — durable ledger says open, no canonical cache pos.
        if drows and not canonical:
            mismatches.append({
                "symbol": base,
                "direction": direction,
                "kind": "db_orphan",
                "cache_position_id": None,
                "cache_qty": None,
                "db_qty": db_qty,
                "detail": (
                    f"db live_trades has {len(drows)} open {direction} row(s) "
                    f"for {base} (qty {db_qty}) but no canonical cache "
                    f"position (prefix {prefix!r}-)"
                ),
            })

        # (c) qty disagreement between the canonical cache view and the db.
        if canonical and drows:
            cqty = sum(float(p.get("qty", 0) or 0) for p in canonical)
            if abs(cqty - db_qty) > qty_tol:
                mismatches.append({
                    "symbol": base,
                    "direction": direction,
                    "kind": "qty_mismatch",
                    "cache_qty": cqty,
                    "db_qty": db_qty,
                    "detail": (
                        f"qty disagreement for {base} {direction}: "
                        f"cache={cqty} db={db_qty}"
                    ),
                })

    return {
        "recon_state": STATE_DEGRADED if mismatches else STATE_OK,
        "mismatches": mismatches,
    }


def health_payload(ts: float, recon: Optional[dict]) -> dict:
    """Heartbeat-file body: ``{ts, recon_state, mismatches}``.

    ``ts`` stays a top-level float so the container healthcheck reads liveness
    without parsing recon detail (operator decision: a mismatch does not flip
    the container unhealthy). ``recon`` may be ``None`` (pre-first-compute) →
    ``recon_state="unknown"``.
    """
    recon = recon or {}
    return {
        "ts": round(float(ts), 3),
        "recon_state": recon.get("recon_state", STATE_UNKNOWN),
        "mismatches": recon.get("mismatches", []),
    }
