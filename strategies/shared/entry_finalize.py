"""strategies/shared/entry_finalize.py — P7-K final-slice entry finalization.

Owns the entry-finalize ceremony that must run **once per logical entry**,
not once per OrderFilled event. Both the shared fill-handler dispatcher
(``strategies.shared.fill_handlers.handle_entry_fill``) and the per-strategy
inline dispatchers in S6 / S7 / S11 delegate here on the final slice of a
multi-slice cascade.

Why a dedicated module
----------------------
P7-C (NS PR #24, squash ``ccb1089``, deployed 2026-06-05 02:29 UTC) tried
to make the per-slice handler cumulative — but two filters in the
dispatch chain (per-strategy ``coid in self._pending_entry_ctx`` gate +
shared ``pop_pending_entry_context`` on slice 1) drop slices 2+ into the
orphan branch. Result: the hard-floor stop was still sized to slice-1 qty
on every multi-slice cascade across the fleet (~17% protection on the
audited B trade — 67 of 397 units).

P7-K's approach: defer ALL side-effects (hard-floor stop submit,
``live_trades`` INSERT, metadata attach) to the final slice. Detect the
final slice via NT-core's canonical FSM transition
``order.status == OrderStatus.FILLED`` (per
``nautilus_core/nautilus_trader/model/orders/base.pyx:117-157``). This
collapses the per-slice resize-cancel-resubmit window to zero — only one
stop is ever submitted per entry. Closes NS issue #25 (R1-C2 cancel-then-
resubmit atomicity) + NS issue #26 (R2-M1 deploy-time dual-stop window)
by construction.

Two helpers
-----------
``finalize_entry`` is the happy path: order reached
``OrderStatus.FILLED``. Reads cumulative ``filled_qty`` + volume-weighted
``avg_px`` directly off the NT-core Order (mutated BEFORE the OrderFilled
event publishes, per ``engine.pyx:1310-1324``).

``finalize_partial_on_terminal`` covers the hybrid case: order was
partially filled (``filled_qty > 0``) then cancelled / expired / rejected.
A real position exists on the venue but the parent order will never
reach FILLED. Caller (``handle_cancel_or_expire`` / ``handle_rejection``)
invokes this BEFORE the strategy-side ``_on_entry_rejected`` hook — that
hook wipes per-symbol state for an "entry that didn't happen", and here
the entry partially happened, so the hook must NOT fire.

Design memo: ``docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md`` (§3 + §4).

Standing contracts (R1 + R2 audit 2026-06-06)
---------------------------------------------
* **Strategy config attribute** — shared helpers read ``strategy.config``,
  the canonical attribute NT-core's ``Strategy.__init__`` assigns at
  ``trading/strategy.pyx:163`` (plain settable attribute, not a property;
  the S6 source comment claiming otherwise is wrong). Every fleet strategy
  inherits ``Strategy`` and calls ``super().__init__(config)``, so
  ``strategy.config`` is uniformly populated. Per-strategy ``self.cfg``
  / ``self._cfg`` aliases are cosmetic duplication; shared code does NOT
  read them. R1's resolver helper was unnecessary — dropped per R2-1.

* **Hard-floor position key convention** — the helper passes
  ``position_key=event.instrument_id.symbol.value`` (venue-form, e.g.
  ``"BTCUSDT-PERP"``) to ``submit_hard_floor_stop``. Strategies
  migrating to this helper MUST update their exit-side
  ``cancel_hard_floor_stop`` calls to use the SAME venue-form key
  (typically ``event.instrument_id.symbol.value`` in ``on_order_filled``
  or ``order.instrument_id.symbol.value`` from a cache lookup). The
  fleet-wide convention is venue-form per operator decision 2026-06-06
  (R1 CRIT-3). Bare-form exit-side cancels (e.g.
  ``cancel_hard_floor_stop(position_key=sym)`` where ``sym`` is
  ``"BTC"``) WILL silently leak stops on the venue after migration.

* **Entry-price resolution** — :func:`_resolve_entry_price` validates
  candidates via :func:`_validate_positive_finite` (NaN / inf / non-
  positive all rejected) and loud-fails ERROR if none qualify (CRIT-6).
  Single source of truth used by BOTH finalize paths (R2-4).

* **hard_floor_pct coercion** — :func:`_resolve_hard_floor_pct` treats
  None / missing / non-numeric as 0.0 (CRIT-5). Prevents a TypeError
  mid-finalize that would leave a position registered but stopless.
"""
from __future__ import annotations

import math
from typing import Optional

from nautilus_trader.model.events import OrderFilled

from strategies.shared.hard_floor_stop import submit_hard_floor_stop
from strategies.shared.trade_logging import record_open


def _resolve_direction(side) -> str:
    """OrderSide → ``"long"`` | ``"short"`` (matches L2 metadata convention)."""
    name = getattr(side, "name", str(side))
    return "long" if name == "BUY" else "short"


def _validate_positive_finite(value) -> Optional[float]:
    """Return ``value`` as a positive finite float, or None.

    Rejects NaN, +/-inf, non-positive, and non-numeric. Used by both
    finalize paths so the entry-price guard contract is one source of
    truth (R2-4 dedup).
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _resolve_entry_price(strategy, *candidates, where: str) -> Optional[float]:
    """Pick the first positive-finite value from ``candidates``; loud-
    fail ERROR + return None if none qualify.

    ``where`` is the calling-site name woven into the ERROR log so an
    operator at 3 AM can grep for the exact failure site.
    """
    for c in candidates:
        validated = _validate_positive_finite(c)
        if validated is not None:
            return validated
    strategy.log.error(
        f"[P7-K] {where}: cannot resolve a valid finite entry price "
        f"(candidates={list(candidates)}). Skipping finalize to avoid "
        f"corrupt stop + INSERT."
    )
    return None


_ANALYTICS_FIELDS = ("theta", "alpha", "L", "is_sharpe", "weight", "month_key")


def _warn_missing_analytics_once(strategy, meta) -> None:
    """F-2 (2026-06-06 fleet audit): SL-port strategies (S2 / S3 / S4 /
    S5 / S8) carry ``_EntryMeta`` shapes that don't expose the analytics
    columns (``theta`` / ``alpha`` / ``L`` / ``is_sharpe`` / ``weight``
    / ``month_key``) — those are S6 / S11-style regime-detector outputs.

    Pre-this-fix, the shared ``record_open`` call silently wrote 0 / ""
    into the corresponding ``live_trades`` columns for those strategies'
    entries. Operator had no signal that data was absent vs zero.

    This helper emits ONE info log per strategy lifetime naming the
    missing fields, so the operator can either (a) accept the absence as
    intentional for SL-port strategies, or (b) populate the missing
    fields per-strategy if analytics are required. Sticky via a strategy
    instance attribute; survives restart-reset because in-memory
    attribute resets on container restart.

    Not a WARN: missing analytics is intentional for SL-port strategies,
    not an error. INFO level + a single emission is the operator-
    actionable contract.
    """
    if getattr(strategy, "_p7k_analytics_logged", False):
        return
    missing = [
        name for name in _ANALYTICS_FIELDS
        if not hasattr(meta, name)
    ]
    if missing:
        cfg = strategy.config
        nui_id = getattr(cfg, "nui_strategy_id", "unknown")
        strategy.log.info(
            f"[P7-K] strategy={nui_id} metadata missing analytics fields: "
            f"{missing}. live_trades analytics columns will be 0/empty "
            f"for entries on this strategy until those fields are "
            f"populated. Intentional for SL-port strategies; populate "
            f"via the per-strategy entry-metadata dataclass if analytics "
            f"are needed. (logged once per strategy lifetime)"
        )
    try:
        strategy._p7k_analytics_logged = True
    except Exception:
        # Frozen strategy stub (unusual) — best-effort no-op.
        pass


def _resolve_hard_floor_pct(cfg) -> float:
    """Coerce ``cfg.hard_floor_pct`` to a usable float.

    Treats None / missing / non-numeric as 0.0. Explicit cast guards
    against operator configs that set the field to None as an opt-out
    sentinel — ``None > 0.0`` would raise TypeError mid-finalize.

    Out of scope: msgspec/dataclass-level field validation would be a
    cleaner long-term solution. This shim covers the in-flight period
    while strategy configs migrate to typed (non-nullable) fields.
    """
    raw = getattr(cfg, "hard_floor_pct", 0.0)
    if raw is None:
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _declared_position_mode(cfg) -> Optional[str]:
    """Normalize the runner-threaded NT OMS mode without inferring it.

    The value is a declaration from the effective strategy configuration,
    not venue-verified evidence.  Fresh core readiness is the only path that
    may later promote it to verified repair evidence.
    """
    raw = getattr(cfg, "oms_type", None)
    value = getattr(raw, "name", raw)
    if type(value) is not str:
        return None
    normalized = value.strip().upper()
    return normalized if normalized in {"HEDGING", "NETTING"} else None


def finalize_entry(
    strategy,
    *,
    event: OrderFilled,
    order,
    reduce_only: bool = True,
) -> Optional[int]:
    """Finalize a fully-filled entry order.

    Pre-condition (caller's contract): ``order.status == OrderStatus.FILLED``
    AND ``event.client_order_id.value`` was previously registered via
    ``strategy.register_pending_entry``.

    Steps
    -----
    1. Pop ``_pending_entry_ctx[coid]``. Missing context is loud-failed to
       ERROR — the caller's pre-condition guarantees presence, so absence
       indicates a double-invocation bug or a restart-mid-cascade (in-memory
       context lost; the latter is a known limitation deferred to Phase B+
       persistence per memo §6).
    2. H9 FLAT-guard: read ``cache.position(pid).quantity``; if absent or
       FLAT (e.g. a same-instrument exit interleaved between entry slices
       and consumed the position), skip the hard-floor submit + INSERT
       to avoid orphaning a stop on a zero-qty position. WARN + return None.
       The H9 check runs BEFORE attach_metadata to keep
       ``strategy._position_metadata`` clean on the FLAT path.
    3. Attach metadata to the position keyed by ``event.position_id.value``.
    4. Hard-floor stop sized to ``order.filled_qty.as_double()`` (cumulative)
       anchored at ``order.avg_px`` (volume-weighted). Skipped when
       ``cfg.hard_floor_pct == 0``.
    5. ``record_open`` one ``live_trades`` row at cumulative qty + avg_px.

    Notes
    -----
    * ``order.avg_px`` is a raw ``double`` (not a Price wrapper) per
      ``base.pxd:106``; no ``.as_double()`` needed.
    * ``order.filled_qty`` IS a Quantity per ``base.pxd:100``;
      ``.as_double()`` is required.
    * Per memo §5, the entry anchor shifts from per-slice ``last_px`` (P7-C
      behaviour) to volume-weighted ``avg_px`` (P7-K). This is an
      operator-visible change — document in release notes.

    Returns
    -------
    Optional[int]
        PG row id from ``record_open``, or ``None`` if the FLAT-guard
        tripped or pending context was missing.
    """
    coid = event.client_order_id.value
    # NT-core's Strategy.__init__ always sets self.config (strategy.pyx:163,
    # plain attribute assignment after type-check). Every fleet strategy
    # inherits Strategy and calls super().__init__(config), so this is
    # uniformly populated. Per-strategy self.cfg / self._cfg aliases are
    # cosmetic and coexist with self.config.
    cfg = strategy.config

    # R2-7: position_id guard BEFORE pop_pending_entry_context so the meta
    # stays in pending state if we bail (operator-recoverable). Pre-R2-fix
    # version popped first, destroying meta on a guard trip.
    pid = getattr(event, "position_id", None)
    if pid is None:
        strategy.log.error(
            f"[P7-K] finalize_entry: event.position_id is None for "
            f"coid={coid} on a FILLED order. NT-core normally stamps "
            f"position_id on the first fill (base.pyx:1181); a None here "
            f"indicates an inferred-fill reconciliation or an adapter "
            f"edge-case. Skipping finalize; pending context retained for "
            f"operator inspection."
        )
        return None

    meta = strategy.pop_pending_entry_context(coid)
    if meta is None:
        strategy.log.error(
            f"[P7-K] finalize_entry: pending entry context missing for "
            f"client_order_id={coid} on a FILLED order. This indicates "
            f"either double-invocation (the handler ran twice for one "
            f"final slice) or restart-mid-cascade context loss (in-memory "
            f"_pending_entry_ctx wiped between slices). Skipping finalize "
            f"to avoid double-INSERT / double-stop submit. Operator: "
            f"investigate via logs around this client_order_id."
        )
        return None

    pid_value = pid.value
    qty_cum = float(order.filled_qty.as_double())
    # NT-core Order.avg_px is `cdef readonly double` (base.pxd:106),
    # initialized to 0.0 (base.pyx:225) — never None, float() can't raise.
    # event.last_px is enforced not-None at OrderFilled construction
    # (events/order.pyx:4583), so .as_double() always returns a float.
    # Fall through to event.last_px when avg_px is still 0.0 (degenerate /
    # pre-final-slice edge).
    avg_px = _resolve_entry_price(
        strategy,
        float(order.avg_px),
        float(event.last_px.as_double()),
        where="finalize_entry",
    )
    if avg_px is None:
        # R2-7-derived: meta was already popped — restore it so the
        # bailout doesn't strand the entry's metadata.
        strategy.register_pending_entry(coid, meta)
        return None
    direction = _resolve_direction(event.order_side)
    symbol = event.instrument_id.symbol.value

    # H9 FLAT-guard: trust NT-core's Cache.position contract (dict-lookup,
    # never raises for a valid pid per cache.pyx:5189-5205). If the position
    # has gone FLAT between entry slices (e.g. an exit interleaved), skip
    # the side-effects to avoid orphaning a stop on a zero-qty position.
    # Position absent (None) means NT-core never opened it for this pid —
    # also skip rather than submit a stop on a phantom position.
    # The H9 check runs BEFORE attach_metadata so a FLAT position does not
    # accumulate orphaned metadata in strategy._position_metadata.
    position = strategy.cache.position(pid)
    if position is None:
        strategy.log.warning(
            f"[P7-K] finalize_entry: cache.position({pid_value}) returned "
            f"None despite an OrderFilled with this position_id. NT-core "
            f"should have opened the position on the first slice — skipping "
            f"finalize to avoid phantom stop / live_trades row."
        )
        return None
    current_qty = float(position.quantity.as_double())
    if current_qty <= 0.0:
        strategy.log.warning(
            f"[P7-K] finalize_entry: position {pid_value} is FLAT at "
            f"finalize time (current_qty={current_qty}, expected "
            f"cumulative={qty_cum}). An exit may have interleaved between "
            f"entry slices; skipping hard-floor submit + live_trades INSERT "
            f"to avoid orphaning a stop on a zero-qty position."
        )
        return None

    strategy.attach_metadata(pid_value, meta)
    _warn_missing_analytics_once(strategy, meta)

    floor_pct = _resolve_hard_floor_pct(cfg)
    if floor_pct > 0.0:
        submit_hard_floor_stop(
            strategy=strategy,
            instrument_id=event.instrument_id,
            direction=direction,
            entry_price=avg_px,
            quantity=qty_cum,
            position_id=pid,
            position_key=symbol,
            floor_pct=floor_pct,
            reduce_only=reduce_only,
        )

    return record_open(
        strategy._pg,
        symbol=symbol,
        direction=direction,
        entry_price=avg_px,
        qty=qty_cum,
        entry_time_ns=int(event.ts_event),
        strategy_version=getattr(
            cfg, "nui_version", getattr(cfg, "strategy_version", ""),
        ),
        month_key=getattr(meta, "month_key", ""),
        theta=getattr(meta, "theta", 0.0),
        alpha=getattr(meta, "alpha", 0.0),
        l_val=getattr(meta, "L", 0.0),
        is_sharpe=getattr(meta, "is_sharpe", 0.0),
        weight=getattr(meta, "weight", 0.0),
        dry_run=bool(getattr(cfg, "dry_run", False)),
        nt_position_id=pid_value,
        opening_order_id=event.client_order_id.value,
        account_id=str(event.account_id) if event.account_id is not None else None,
        declared_position_mode=_declared_position_mode(cfg),
        position_mode_source="runner_config",
        instrument_id=str(event.instrument_id),
        nt_strategy_id=str(strategy.id),
        venue_order_id=event.venue_order_id.value if event.venue_order_id else None,
        trade_id=event.trade_id.value if event.trade_id else None,
    )


def finalize_partial_on_terminal(
    strategy,
    *,
    event,
    order,
    reduce_only: bool = True,
) -> Optional[int]:
    """Finalize a partially-filled entry terminated by cancel / expire / reject.

    Called from ``handle_cancel_or_expire`` and ``handle_rejection`` when
    ``order.filled_qty > 0`` AND ``coid`` was a pending entry. The parent
    order will never reach ``OrderStatus.FILLED``, but a real position
    exists on the venue (size = ``order.filled_qty`` < ``order.quantity``)
    that must be registered + protected.

    Caller's contract:
      - ``order is not None`` and ``order.filled_qty.as_double() > 0``.
      - ``order.position_id`` is populated (NT-core sets it on first fill
        per ``base.pyx:1181``; guaranteed by ``filled_qty > 0``).
      - ``event.client_order_id.value`` is a pending entry coid.
      - Caller skips invoking ``_on_entry_rejected`` when this helper
        runs — the entry partially happened, so per-symbol state should
        STAY populated.

    Differs from ``finalize_entry`` in three ways:
      1. Direction / instrument_id / position_id are read off the Order
         (terminal events don't carry order_side or last_px; some don't
         carry position_id at all).
      2. ``entry_price`` falls back to ``meta.entry_price`` when
         ``order.avg_px == 0`` (shouldn't happen if ``filled_qty > 0``,
         but defensive against NT-core edge cases).
      3. ``trade_id`` is None — terminal events don't carry trade_id;
         ``venue_order_id`` carried through when present.

    Returns
    -------
    Optional[int]
        PG row id from ``record_open``, or ``None`` if precondition not
        satisfied (caller should already have screened, but the helper
        defends in depth).
    """
    coid = event.client_order_id.value
    qty_cum = float(order.filled_qty.as_double())
    if qty_cum <= 0.0:
        return None

    cfg = strategy.config

    pid = getattr(order, "position_id", None)
    if pid is None:
        strategy.log.error(
            f"[P7-K] finalize_partial_on_terminal: order.position_id is None "
            f"for coid={coid} despite filled_qty={qty_cum} > 0. NT-core "
            f"should have set this on first fill (base.pyx:1181); "
            f"investigate. Skipping finalize to avoid corrupt INSERT."
        )
        return None

    meta = strategy.pop_pending_entry_context(coid)
    if meta is None:
        strategy.log.error(
            f"[P7-K] finalize_partial_on_terminal: pending entry context "
            f"missing for coid={coid} on a terminated order with "
            f"filled_qty={qty_cum}. Caller should have screened — skipping."
        )
        return None

    pid_value = pid.value
    direction = _resolve_direction(order.side)
    # Two candidates: order.avg_px (volume-weighted across partial fills)
    # then meta.entry_price (caller-supplied intent price). Same validator
    # as finalize_entry — one source of truth (R2-4).
    avg_px = _resolve_entry_price(
        strategy,
        float(order.avg_px),
        getattr(meta, "entry_price", None),
        where="finalize_partial_on_terminal",
    )
    if avg_px is None:
        # Restore meta so the bailout doesn't strand caller state.
        strategy.register_pending_entry(coid, meta)
        return None
    symbol = order.instrument_id.symbol.value

    # H9 FLAT-guard mirrors finalize_entry. A partial-fill cascade that
    # interleaves a full exit on the same position will leave cache.position
    # FLAT by the time the terminal cancel/expire arrives — submitting a
    # stop here would orphan it on the venue.
    position = strategy.cache.position(pid)
    if position is None:
        strategy.log.warning(
            f"[P7-K] finalize_partial_on_terminal: cache.position({pid_value}) "
            f"returned None despite order.filled_qty={qty_cum} > 0. NT-core "
            f"should have opened the position on the first fill — skipping "
            f"finalize to avoid phantom stop / live_trades row."
        )
        return None
    current_qty = float(position.quantity.as_double())
    if current_qty <= 0.0:
        strategy.log.warning(
            f"[P7-K] finalize_partial_on_terminal: position {pid_value} is "
            f"FLAT at finalize time (current_qty={current_qty}, "
            f"filled_qty={qty_cum}). An exit may have closed the position "
            f"before the terminal event arrived; skipping hard-floor submit "
            f"+ live_trades INSERT."
        )
        return None

    strategy.attach_metadata(pid_value, meta)
    _warn_missing_analytics_once(strategy, meta)

    floor_pct = _resolve_hard_floor_pct(cfg)
    if floor_pct > 0.0:
        submit_hard_floor_stop(
            strategy=strategy,
            instrument_id=order.instrument_id,
            direction=direction,
            entry_price=avg_px,
            quantity=qty_cum,
            position_id=pid,
            position_key=symbol,
            floor_pct=floor_pct,
            reduce_only=reduce_only,
        )

    return record_open(
        strategy._pg,
        symbol=symbol,
        direction=direction,
        entry_price=avg_px,
        qty=qty_cum,
        entry_time_ns=int(getattr(event, "ts_event", 0)),
        strategy_version=getattr(
            cfg, "nui_version", getattr(cfg, "strategy_version", ""),
        ),
        month_key=getattr(meta, "month_key", ""),
        theta=getattr(meta, "theta", 0.0),
        alpha=getattr(meta, "alpha", 0.0),
        l_val=getattr(meta, "L", 0.0),
        is_sharpe=getattr(meta, "is_sharpe", 0.0),
        weight=getattr(meta, "weight", 0.0),
        dry_run=bool(getattr(cfg, "dry_run", False)),
        nt_position_id=pid_value,
        opening_order_id=order.client_order_id.value,
        account_id=str(event.account_id) if event.account_id is not None else None,
        declared_position_mode=_declared_position_mode(cfg),
        position_mode_source="runner_config",
        instrument_id=str(order.instrument_id),
        nt_strategy_id=str(strategy.id),
        venue_order_id=event.venue_order_id.value if getattr(event, "venue_order_id", None) else None,
        trade_id=None,
    )
