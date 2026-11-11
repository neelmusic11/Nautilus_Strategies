"""strategies/shared/fill_handlers.py — L2 unified fill-handler helpers.

Phase 1.2 of SLBT Gate-3 Remediation
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.2 + §4.3).

Provides 5 unified handler functions that L1 strategy event hooks
(``on_order_filled`` / ``on_order_rejected`` / ``on_order_canceled`` /
``on_order_expired`` / ``on_order_denied``) delegate to. Each handler
takes ``strategy`` as the first arg and reads from ``strategy.*``
attributes wired by the §4.5 SDK bootstrap (``strategy._pg``,
``strategy._nui_client``, ``strategy.cfg.*``, ``strategy.cache``,
``strategy.log``, plus PositionMetadataMixin methods).

Reuses (do not duplicate):
  - ``record_open``                from strategies/shared/trade_logging.py
                                   (called by handle_exit_fill via record-paths;
                                   entry-fill INSERTs now route through
                                   ``strategies.shared.entry_finalize.finalize_entry``)
  - ``cancel_hard_floor_stop``     from strategies/shared/hard_floor_stop.py
                                   (called by handle_exit_fill)
  - ``finalize_entry``             from strategies/shared/entry_finalize.py
                                   (called by handle_entry_fill on final slice)
  - ``notify_rejection``           from strategies/_binance_error_classifier.py
                                   (lazy import inside handle_rejection)
  - ``PgTradeWriter.log_trade_close``  via strategy._pg

P7-K (2026-06-05): entry-fill side-effects moved to entry_finalize.py and
deferred to the final slice (``order.status == OrderStatus.FILLED``).
See ``docs/P7_K_SYSTEMWIDE_DEFER_FINAL_SLICE.md`` for the design.

Pattern source: S6 AdaptiveTrendV11_NT.on_order_filled at
strategies/S6/.../AdaptiveTrendV11_NT.py:2198-2351 (gold-standard reference
per the unified plan §2 fleet integration matrix). S6 / S7 / S11 retain
inline dispatchers; their P7-K patches mirror the shared dispatcher
flow (reconciliation gate → commission check → status gate → finalize).
"""
from __future__ import annotations

from typing import Optional, Tuple, Union

from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)

from nautilus_trader.model.enums import OrderStatus

from strategies.shared.boot_checks import check_commission_currency_on_first_fill
from strategies.shared.entry_finalize import (
    finalize_entry,
    finalize_partial_on_terminal,
)
from strategies.shared.hard_floor_stop import cancel_hard_floor_stop
from strategies.shared.structured_logging import log_event
from strategies.shared.strategy_capital import consume_fixed_capital_fill
from strategies.shared.trade_logging import record_open


# Tolerance for §4.3 hybrid PnL divergence warning (NT-core vs arithmetic shadow).
_PNL_DIVERGENCE_WARN_THRESHOLD = 0.005  # 0.5%


def _log_value(value) -> Optional[str]:
    if value is None:
        return None
    raw = getattr(value, "value", None)
    if raw is not None:
        return str(raw)
    return str(value)


def _log_strategy_id(strategy) -> Optional[str]:
    cfg = getattr(strategy, "config", None) or getattr(strategy, "cfg", None)
    configured = getattr(cfg, "nui_strategy_id", None) if cfg is not None else None
    if configured:
        return str(configured)
    sid = getattr(strategy, "id", None)
    return _log_value(sid)


def _resolve_close_pnl(strategy, event: OrderFilled, meta) -> Tuple[float, str]:
    """§4.3 hybrid PnL resolution for a closing fill.

    Reads the post-fill cache state via ``strategy.cache.position(event.position_id)``
    and branches:

    * **Partial exit** (``post_fill_qty > 0``): NT-core's ``realized_pnl``
      stays 0 until the position is FLAT. Use arithmetic shadow
      ``(exit - entry) * last_qty * direction_sign``. Tagged ``arithmetic_partial``.

    * **Full exit** (``post_fill_qty == 0``): NT-core's ``realized_pnl`` is
      reliable. Cross-check against arithmetic shadow; warn when relative
      divergence exceeds 0.5% (catches commission-currency mismatches /
      funding adjustments / venue-side rounding). Tagged ``nt_core``.

    * **Full exit, NT pnl unavailable**: fall back to shadow arithmetic.
      Tagged ``arithmetic_fallback``.

    Parameters
    ----------
    strategy : object exposing ``cache.position(PositionId)`` and ``log``.
    event : OrderFilled  closing fill event.
    meta : object with ``direction: str`` ("long" | "short") and
        ``entry_price: float`` attributes. F-7 (2026-06-06 fleet audit):
        S2 / S3 / S8 ``_EntryMeta`` shapes carry ``entry_price`` but
        NOT ``direction``. Fall back to inferring from the close-side
        event (close=SELL implies LONG entry; close=BUY implies SHORT
        entry) — symmetric with NT-core's own SHORT-open / SHORT-close
        ordering. Resolves the pre-existing AttributeError on every
        S2 / S3 / S8 exit.

    Returns
    -------
    (pnl_usdt, source_tag) : tuple[float, str]
    """
    direction = getattr(meta, "direction", None)
    if direction is None:
        # F-7: SL-port _EntryMeta omits direction. Infer from close side.
        close_side = getattr(event.order_side, "name", str(event.order_side))
        direction = "long" if close_side == "SELL" else "short"
    direction_sign = 1.0 if direction == "long" else -1.0
    last_qty = float(event.last_qty.as_double())
    last_px = float(event.last_px.as_double())

    position = strategy.cache.position(event.position_id)
    post_fill_qty = float(position.quantity.as_double()) if position else 0.0

    if post_fill_qty > 0:
        # PARTIAL exit: NT-core realized_pnl is not yet meaningful.
        pnl_usdt = (last_px - meta.entry_price) * last_qty * direction_sign
        return pnl_usdt, "arithmetic_partial"

    # FULL exit branch — shadow_pnl computed conditionally per §4.3 spec
    # ("if meta and meta.entry_price else None"). Defensive against
    # malformed or post-restart-recovered metadata where entry_price may be
    # absent or zero.
    nt_pnl: Optional[float] = None
    if position is not None and position.realized_pnl is not None:
        nt_pnl = float(position.realized_pnl.as_double())

    shadow_pnl: Optional[float] = None
    if meta and meta.entry_price:
        shadow_pnl = (last_px - meta.entry_price) * last_qty * direction_sign

    if nt_pnl is not None and shadow_pnl is not None:
        rel_div = abs(nt_pnl - shadow_pnl) / max(abs(nt_pnl), abs(shadow_pnl), 1e-9)
        if rel_div > _PNL_DIVERGENCE_WARN_THRESHOLD:
            log_event(
                strategy.log,
                "warning",
                "pnl_divergence",
                client_order_id=_log_value(event.client_order_id),
                instrument_id=_log_value(event.instrument_id),
                position_id=_log_value(event.position_id),
                component="FillHandler",
                error_code="PNL_DIVERGENCE",
                nt_pnl=nt_pnl,
                shadow_pnl=shadow_pnl,
                relative_divergence=rel_div,
                threshold=_PNL_DIVERGENCE_WARN_THRESHOLD,
                severity="WARNING",
            )

    pnl_usdt = nt_pnl if nt_pnl is not None else (shadow_pnl or 0.0)
    source = "nt_core" if nt_pnl is not None else "arithmetic_fallback"
    return pnl_usdt, source


def handle_entry_fill(strategy, event: OrderFilled) -> Optional[int]:
    """L2 entry-fill dispatcher (P7-K, supersedes P7-C).

    Defers ALL side-effects (hard-floor stop submit, ``live_trades`` INSERT,
    metadata attach) to the **final slice** of the order. Detects the final
    slice via NT-core's canonical FSM transition
    ``order.status == OrderStatus.FILLED``. Intermediate slices return None.

    Why the change
    --------------
    P7-C's per-slice resize-cancel-resubmit was non-functional in production
    because the per-strategy ``on_order_filled`` dispatch gate
    (``coid in self._pending_entry_ctx``) AND the shared
    ``pop_pending_entry_context`` on slice 1 dropped slices 2+ into the
    orphan branch. P7-K solves this at the architectural level: one
    finalize per logical entry, on the final slice, sized to
    ``order.filled_qty`` (cumulative) anchored at ``order.avg_px``
    (volume-weighted). Eliminates NS issue #25 (cancel/resubmit atomicity)
    + NS issue #26 (dual-stop reconciler) by construction.

    Flow
    ----
    1. Reconciliation gate (H1) — return early on replay events; the
       NUI bridge owns reconciliation, not the fill handler.
    2. Commission-currency one-shot check (H5) — must fire on every fill
       the handler sees so it triggers on the first observable slice
       regardless of cumulative status; sticky via
       ``strategy._commission_ccy_checked``.
    3. Cache.order(coid) lookup — loud-fail ERROR on None (NT-core should
       always have the order present when emitting OrderFilled).
    4. Status gate — return None when ``order.status != OrderStatus.FILLED``
       (intermediate slice — defer to final slice).
    5. Delegate to ``finalize_entry`` for the side-effects.

    Partial-fill termination (cancel / expire / reject mid-cascade with
    ``order.filled_qty > 0``) is owned by ``handle_cancel_or_expire`` and
    ``handle_rejection`` via ``finalize_partial_on_terminal``.

    Returns
    -------
    Optional[int]
        PG row id from ``finalize_entry``, or ``None`` if any of:
        reconciliation event, order absent from cache, intermediate slice,
        FLAT-guard tripped inside ``finalize_entry``.
    """
    if getattr(event, "reconciliation", False):
        return None

    # H5: commission check before the status gate so it fires on every
    # observable fill (sticky one-shot semantic preserved across slices).
    check_commission_currency_on_first_fill(strategy, event)

    order = strategy.cache.order(event.client_order_id)
    if order is None:
        log_event(
            strategy.log,
            "error",
            "entry_fill_cache_order_missing",
            client_order_id=_log_value(event.client_order_id),
            instrument_id=_log_value(event.instrument_id),
            position_id=_log_value(event.position_id),
            event_type=type(event).__name__,
            component="FillHandler",
            error_code="CACHE_ORDER_MISSING",
            severity="ERROR",
        )
        return None

    if not consume_fixed_capital_fill(strategy, event, order=order):
        log_event(
            strategy.log,
            "error",
            "entry_fill_reservation_blocked",
            client_order_id=_log_value(event.client_order_id),
            instrument_id=_log_value(event.instrument_id),
            component="FillHandler",
            error_code="RESERVATION_FILL_NOT_DURABLE",
            severity="CRITICAL",
        )
        return None

    if order.status != OrderStatus.FILLED:
        return None  # intermediate slice — defer to final slice

    return finalize_entry(strategy, event=event, order=order)


def handle_exit_fill(
    strategy,
    event: OrderFilled,
    *,
    exit_reason: str = "fill",
) -> Tuple[Optional[float], str]:
    """L2 exit-fill handler.

    Steps:
      1. Cancel hard-floor stop for this symbol (no-op if none was tracked).
      2. Detach metadata from PositionMetadataMixin store.
      3. Compute PnL via §4.3 hybrid resolution (``_resolve_close_pnl``).
      4. Log trade close to PG via ``strategy._pg.log_trade_close`` —
         guarded by ``strategy._pg`` truthiness.

    Returns ``(pnl_usdt, source_tag)`` or ``(None, "no_metadata")`` if no
    metadata was attached for this position (e.g. post-restart cache rebuild
    where pending-context was lost — strategy must reconcile via the bridge's
    venue-truth orphan-close pass, which closes stale open rows once NT-core's
    ExecutionMassStatus confirms the venue state). [Plan 14 S6: the former
    canonical-projection reconcile was removed with the CDC translator.]
    """
    coid = event.client_order_id.value
    symbol = event.instrument_id.symbol.value

    # Drop any pending exit tracking; we may have arrived without it
    # (e.g. operator force-exit took a different code path that didn't
    # register_pending_exit). No assertion either way.
    strategy.pop_pending_exit_context(coid)

    cancel_hard_floor_stop(strategy=strategy, position_key=symbol)

    pid_value = event.position_id.value
    meta = strategy.detach_metadata(pid_value)
    if meta is None:
        log_event(
            strategy.log,
            "warning",
            "exit_fill_metadata_missing",
            client_order_id=_log_value(event.client_order_id),
            instrument_id=_log_value(event.instrument_id),
            position_id=pid_value,
            strategy_id=_log_strategy_id(strategy),
            event_type=type(event).__name__,
            component="FillHandler",
            error_code="METADATA_MISSING",
            severity="WARNING",
        )
        return None, "no_metadata"

    pnl, source = _resolve_close_pnl(strategy, event, meta)

    if strategy._pg is not None:
        # log_trade_close uses the strategy-minted nt_position_id to UPDATE
        # the open live_trades row -> 'closed'. The entry_time_ns from meta
        # is the legacy match key for pre-migration NULL-position_id rows.
        entry_ts_ns = int(getattr(meta, "entry_time_ns", 0)) or int(event.ts_event)

        # pnl_pct: prefer S6 ATV11's gold-standard portfolio-relative formula
        # (pnl / (equity - pnl)) when the strategy maintains _equity; fall
        # back to position-notional relative (matches S11 NS4DCA pattern at
        # Newstrategy4dcaCTL_NT.py:1337) otherwise. live_trades.pnl_pct is
        # stored as a fraction per postgres/init/15_event_triggers.sql:77-78.
        equity = getattr(strategy, "_equity", None)
        if equity is not None and (equity - pnl) > 0:
            pnl_pct = pnl / (equity - pnl)
        else:
            notional = meta.entry_price * abs(float(event.last_qty.as_double()))
            pnl_pct = pnl / notional if notional > 0 else 0.0

        strategy._pg.log_trade_close(
            symbol=symbol,
            entry_time_ns=entry_ts_ns,
            exit_price=float(event.last_px.as_double()),
            exit_time_ns=int(event.ts_event),
            exit_reason=exit_reason,
            pnl_pct=pnl_pct,
            nt_position_id=pid_value,
            pnl_abs=pnl,
            venue_order_id_close=event.venue_order_id.value if event.venue_order_id else None,
            trade_id_close=event.trade_id.value if event.trade_id else None,
            closing_order_id=coid,
        )

    return pnl, source


def _cleanup_rejected_entry_position(strategy, coid: str) -> None:
    """N-13: clean strategy-side ``_positions[canon]`` shadow tracker for a
    rejected or canceled ENTRY order.

    SL-port strategies (S2 / S3 / S8 / demo template) set
    ``self._positions[canon] = price`` immediately after ``submit_order`` to
    serve as an in-process lock against duplicate entries during the
    rejection window. If the order is later rejected or canceled before any
    fill, the shadow dict is left stuck and the
    ``if canon not in self._positions:`` entry gate blocks future signals on
    the same symbol until either an operator force-exit or a phantom
    hard-stop eventually fires (which requires price to drift -stoploss%
    below the never-filled "entry" price — can take days, or never).

    This helper PEEKS at ``_pending_entry_ctx`` (no pop — the caller is
    still responsible for ``clear_pending_order``), so it does NOT fire for
    EXIT rejections where the live position should remain tracked.

    Defensive: silent no-op for strategies that don't store ``_positions``
    (e.g. RR-W1-001-migrated strategies relying on NT cache directly),
    that don't store ``_pending_entry_ctx``, or whose entry metadata
    doesn't expose a ``canon`` attribute.

    Long-term direction: ``position_metadata_mixin.py`` L1-L16 documents
    RR-W1-001 — strategy shadow dicts are being replaced with NT-cache
    reads via ``self.portfolio.is_flat()`` / ``self.cache.positions_open()``.
    Once SL strategies migrate, this helper becomes a permanent no-op and
    can be removed.
    """
    pending_entry = getattr(strategy, "_pending_entry_ctx", None)
    if not isinstance(pending_entry, dict):
        return
    meta = pending_entry.get(coid)
    if meta is None:
        return
    canon = getattr(meta, "canon", None)
    if not canon:
        return
    positions = getattr(strategy, "_positions", None)
    if not isinstance(positions, dict):
        return
    if canon not in positions:
        return
    positions.pop(canon, None)
    # FIX (audit S8R-1): also clear any shadow ROI/holding-time clock keyed by
    # canon (S8 ElliotV5HO sets self._entry_ts[canon] alongside _positions[canon]
    # at submit time). Defensive: silent no-op for strategies without it. Without
    # this, a rejected entry leaves a stale _entry_ts that a later adoption could
    # trust, corrupting the ROI clock.
    entry_ts = getattr(strategy, "_entry_ts", None)
    if isinstance(entry_ts, dict):
        entry_ts.pop(canon, None)
    log_event(
        strategy.log,
        "info",
        "rejected_entry_shadow_cleared",
        client_order_id=coid,
        strategy_id=_log_strategy_id(strategy),
        canon=canon,
        component="FillHandler",
        severity="INFO",
    )


def _hook_accepts_reason(hook) -> bool:
    """Introspect the hook signature ONCE per call site to decide whether
    to pass the ``reason`` kwarg. R2-H1: previously used ``except TypeError``
    blanket retry, but TypeErrors raised from INSIDE the hook body would
    also trigger the retry — causing double-invocation. Signature
    introspection is the contract-correct check."""
    import inspect
    try:
        sig = inspect.signature(hook)
    except (TypeError, ValueError):
        # Builtins / C-extensions without a Python signature — assume the
        # modern signature. If it isn't, the call below will fail and we
        # log it as a normal hook failure (no silent double-invoke).
        return True
    params = sig.parameters
    if "reason" in params:
        return True
    # `**kwargs` swallows arbitrary kwargs including `reason`.
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _invoke_entry_failed_hook(strategy, coid: str, reason: str) -> bool:
    """P7-E (2026-06-05): invoke strategy-side ``_on_entry_rejected``
    hook to restore per-symbol state populated pre-submit. Returns True
    on success (or hook absent), False if the hook raised.

    Defensive wrap: a buggy hook must NOT block the rest of the rejection
    cleanup. Invoked BEFORE ``clear_pending_order`` so the meta is still
    available via ``_pending_entry_ctx[coid]``. Modern signature is
    ``hook(coid, *, reason: str = "")``; legacy ``(coid)`` impls are
    still supported via signature introspection.

    R2-M2 dedup: hook-failure WARNs are deduplicated per (coid prefix +
    exception class) on a strategy-instance set bounded by container
    lifetime. Same exception-class repeat-firing produces one log line
    per restart.
    """
    hook = getattr(strategy, "_on_entry_rejected", None)
    if not callable(hook):
        return True
    try:
        if _hook_accepts_reason(hook):
            hook(coid, reason=reason)
        else:
            hook(coid)
        return True
    except Exception as exc:
        exc_class = type(exc).__name__
        dedup_set = getattr(strategy, "_p7e_hook_failure_dedup", None)
        if dedup_set is None:
            dedup_set = set()
            try:
                strategy._p7e_hook_failure_dedup = dedup_set
            except Exception:
                dedup_set = None  # frozen strategy stub — best-effort
        first_seen = dedup_set is None or exc_class not in dedup_set
        if dedup_set is not None:
            dedup_set.add(exc_class)
        if first_seen:
            log_event(
                strategy.log,
                "warning",
                "entry_failed_hook_exception",
                client_order_id=coid,
                reason=reason,
                component="FillHandler",
                error_code="STATE_RESTORATION_FAILED",
                error_description=str(exc),
                exception_type=exc_class,
                severity="WARNING",
            )
        return False


def _try_finalize_partial_entry(strategy, event) -> bool:
    """P7-K discriminator: route partially-filled pending ENTRY terminations
    through ``finalize_partial_on_terminal`` (registers + protects the real
    partial position) instead of the zero-fill cleanup flow (which would
    wipe per-symbol state for an entry that DID happen).

    Returns ``True`` when the partial-fill path was entered — caller MUST
    skip ``_cleanup_rejected_entry_position`` + ``_invoke_entry_failed_hook``
    + ``notify_rejection`` (the entry partially happened, none of those
    apply). The boolean reflects routing decision, NOT whether
    ``finalize_partial_on_terminal``'s internal logic succeeded: if its H9
    FLAT-guard trips (position closed between fills and the terminal
    event), we still bypass cleanup because the entry was real even though
    the position is now FLAT.

    Returns ``False`` for any of:
      - coid not in ``strategy._pending_entry_ctx`` (not a pending entry —
        could be a pending exit or an out-of-band order).
      - ``cache.order(coid)`` returns None (e.g. ``OrderDenied`` which is
        pre-submit by construction).
      - ``order.filled_qty == 0`` (true zero-fill termination — existing
        cleanup flow is correct).

    The discriminator uses NT-core's canonical ``order.filled_qty`` signal
    rather than inferring from positions / metadata heuristics. Per
    NT-core (engine.pyx + base.pyx), a partial fill leaves a real
    Position in cache that does NOT roll back on parent-order
    cancel/expire/reject; routing on ``filled_qty > 0`` matches NT-core's
    own state model.
    """
    coid = event.client_order_id.value
    pending = getattr(strategy, "_pending_entry_ctx", None)
    if not isinstance(pending, dict) or coid not in pending:
        return False
    order = strategy.cache.order(event.client_order_id)
    if order is None:
        return False
    if float(order.filled_qty.as_double()) <= 0.0:
        return False
    finalize_partial_on_terminal(strategy, event=event, order=order)
    return True


def handle_rejection(strategy, event: Union[OrderRejected, OrderDenied]) -> None:
    """L2 handler for OrderRejected and OrderDenied.

    Both event types signal that the parent order WILL NOT progress.
    Discrimination required (P7-K, 2026-06-05):

      * **Partial-fill termination** (``order.filled_qty > 0`` AND coid was
        a pending entry): the entry DID partially happen. NT-core leaves
        the real position open in cache; route through
        ``finalize_partial_on_terminal`` to register + protect it. Skip
        all zero-fill cleanup (state restore + dup-entry-lock cleanup +
        operator-alert). Operator visibility comes via the normal
        entry-recorded log + Telegram entry-open notifications.

      * **Zero-fill termination** (default): the entry didn't happen.
        Existing P7-E flow — invoke ``_on_entry_rejected`` to restore
        per-symbol state, ``_cleanup_rejected_entry_position`` to clear
        SL-port dup-entry locks, ``notify_rejection`` to alert operator.

    P7-E (2026-06-05) standing notes preserved on zero-fill path: S4/S5
    set per-symbol state BEFORE ``submit_order``; the
    ``_on_entry_rejected`` hook is opt-in via ``hasattr`` and a no-op for
    strategies that don't need state restoration. ``notify_rejection`` is
    lazy-imported to mirror S6 pattern + avoid circular imports.
    """
    coid = event.client_order_id.value
    reason = getattr(event, "reason", "unknown")
    event_type_name = type(event).__name__
    log_event(
        strategy.log,
        "warning",
        "order_rejection",
        client_order_id=coid,
        instrument_id=_log_value(event.instrument_id),
        strategy_id=_log_strategy_id(strategy),
        event_type=event_type_name,
        component="FillHandler",
        error_code=event_type_name,
        reason=str(reason),
        severity="WARNING",
    )

    if _try_finalize_partial_entry(strategy, event):
        strategy.clear_pending_order(coid)
        return

    _cleanup_rejected_entry_position(strategy, coid)

    hook_ok = _invoke_entry_failed_hook(strategy, coid, str(reason))

    strategy.clear_pending_order(coid)

    # R1-M3: if the hook failed, emit an additional CRITICAL-class WARN
    # so log-monitoring / kill-switch parsers flag the elevated severity.
    # The OrderRejected/Denied event is NT-core dataclass (frozen), so
    # we can't mutate reason on the event itself — the WARN line is the
    # operator's only signal beyond the normal Telegram alert.
    # `strategy.config` is set unconditionally by NT-core's Strategy.__init__
    # (trading/strategy.pyx:163) for every fleet strategy that calls
    # super().__init__(config). nui_strategy_id is a fleet-wide config
    # field; getattr default guards against operator misconfig.
    nui_strategy_id = getattr(strategy.config, "nui_strategy_id", "unknown")
    if not hook_ok:
        log_event(
            strategy.log,
            "warning",
            "entry_state_restoration_failed",
            client_order_id=coid,
            strategy_id=nui_strategy_id,
            component="FillHandler",
            error_code="STATE_RESTORATION_FAILED",
            reason=str(reason),
            severity="WARNING",
        )

    # Lazy import — mirrors S6 ATV11 pattern. Import error here is fatal at
    # call time (not import time), giving strategies a chance to upgrade
    # without breaking module load.
    from strategies._binance_error_classifier import notify_rejection
    notify_rejection(event, strategy_id=nui_strategy_id)


def handle_cancel_or_expire(
    strategy,
    event: Union[OrderCanceled, OrderExpired],
) -> None:
    """L2 handler for OrderCanceled and OrderExpired.

    Discrimination required (P7-K, 2026-06-05) — same shape as
    ``handle_rejection`` but never emits ``notify_rejection`` on the
    zero-fill path (cancel/expire are normal lifecycle, not failures).

      * **Partial-fill termination** (``order.filled_qty > 0`` AND coid was
        a pending entry): route through ``finalize_partial_on_terminal``
        to register + protect the real partial position. Skip the
        zero-fill cleanup.

      * **Zero-fill termination** (default): existing flow.
        ``_cleanup_rejected_entry_position`` clears SL-port dup-entry
        locks; ``_invoke_entry_failed_hook`` runs ``_on_entry_rejected``
        per P7-E R1-H1 — S4/S5 set per-symbol state BEFORE submit
        regardless of which lifecycle event eventually ends the order
        (operator cancel, IOC TTL expiry, NT-core lifecycle race all
        leave ``st.entry_price`` populated without a fill).
    """
    coid = event.client_order_id.value
    event_type_name = type(event).__name__
    log_event(
        strategy.log,
        "info",
        "order_terminal_cleanup",
        client_order_id=coid,
        instrument_id=_log_value(event.instrument_id),
        strategy_id=_log_strategy_id(strategy),
        event_type=event_type_name,
        component="FillHandler",
        severity="INFO",
    )

    if _try_finalize_partial_entry(strategy, event):
        strategy.clear_pending_order(coid)
        return

    _cleanup_rejected_entry_position(strategy, coid)
    hook_ok = _invoke_entry_failed_hook(strategy, coid, event_type_name)
    strategy.clear_pending_order(coid)

    # R2-M1: cancel/expire path also escalates on hook failure. Cancel is
    # "normal lifecycle" only when the strategy's state machine handles
    # it — for S4/S5 the phantom-state risk is identical to rejection.
    if not hook_ok:
        nui_strategy_id = getattr(
            strategy.config, "nui_strategy_id", "unknown",
        )
        log_event(
            strategy.log,
            "warning",
            "entry_state_restoration_failed",
            client_order_id=coid,
            strategy_id=nui_strategy_id,
            event_type=event_type_name,
            component="FillHandler",
            error_code="STATE_RESTORATION_FAILED",
            severity="WARNING",
        )
