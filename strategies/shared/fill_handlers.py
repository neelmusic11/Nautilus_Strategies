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
  - ``submit_hard_floor_stop``     from strategies/shared/hard_floor_stop.py
  - ``cancel_hard_floor_stop``     from strategies/shared/hard_floor_stop.py
  - ``notify_rejection``           from strategies/_binance_error_classifier.py
                                   (lazy import inside handle_rejection)
  - ``PgTradeWriter.log_trade_close``  via strategy._pg

Pattern source: S6 AdaptiveTrendV11_NT.on_order_filled at
strategies/S6/.../AdaptiveTrendV11_NT.py:2198-2351 (gold-standard reference
per the unified plan §2 fleet integration matrix).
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

from strategies.shared.boot_checks import check_commission_currency_on_first_fill
from strategies.shared.hard_floor_stop import (
    cancel_hard_floor_stop,
    submit_hard_floor_stop,
)
from strategies.shared.trade_logging import record_open


# Tolerance for §4.3 hybrid PnL divergence warning (NT-core vs arithmetic shadow).
_PNL_DIVERGENCE_WARN_THRESHOLD = 0.005  # 0.5%


# R1-M1 (audit 2026-06-05): emit a single WARN per process when the
# hard-floor cumulative-qty cache lookup falls back to per-fill last_qty
# because the cache raised. Bounds noise so production logs aren't flooded
# but a silent contract violation still produces an operator-actionable
# signal.
_FLOOR_CACHE_WARN_FIRED: dict = {}


def _log_floor_cache_warning_once(strategy, exc: BaseException) -> None:
    """Log a WARN once per (strategy_id, exception-type) pair."""
    try:
        strategy_id = str(strategy.id) if hasattr(strategy, "id") else "unknown"
    except Exception:
        strategy_id = "unknown"
    key = (strategy_id, type(exc).__name__)
    if key in _FLOOR_CACHE_WARN_FIRED:
        return
    _FLOOR_CACHE_WARN_FIRED[key] = True
    try:
        strategy.log.warning(
            f"[fill_handlers] hard-floor cumulative-qty cache lookup raised "
            f"{type(exc).__name__}: {exc!r} — falling back to per-fill last_qty. "
            f"Production may be running with under-sized hard-floor stops on "
            f"multi-slice entries until the cache contract is restored. This "
            f"WARN fires once per (strategy, exception-type)."
        )
    except Exception:
        pass  # never let the WARN path itself break the fill handler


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
        ``entry_price: float`` attributes.

    Returns
    -------
    (pnl_usdt, source_tag) : tuple[float, str]
    """
    direction_sign = 1.0 if meta.direction == "long" else -1.0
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
            strategy.log.warning(
                f"PnL divergence > {_PNL_DIVERGENCE_WARN_THRESHOLD:.1%}: "
                f"nt={nt_pnl:.4f} shadow={shadow_pnl:.4f} "
                f"(rel={rel_div:.2%}, pos={event.position_id.value})"
            )

    pnl_usdt = nt_pnl if nt_pnl is not None else (shadow_pnl or 0.0)
    source = "nt_core" if nt_pnl is not None else "arithmetic_fallback"
    return pnl_usdt, source


def handle_entry_fill(strategy, event: OrderFilled) -> Optional[int]:
    """L2 entry-fill handler.

    Looks up the pending entry context via ``PositionMetadataMixin
    .pop_pending_entry_context`` and, if found:
      1. Attaches the metadata to the position (keyed by ``event.position_id.value``).
      2. Submits a hard-floor stop when ``cfg.hard_floor_pct > 0``.
      3. Records the open via ``record_open(strategy._pg, ...)``
         (the wrapper handles the ``self._pg is None`` no-op guard +
         qty validation).

    Returns the PG row id from ``record_open`` on success, or ``None`` if
    no pending context was registered (event is for an unknown order —
    e.g. an out-of-band fill or post-restart cache rebuild).
    """
    coid = event.client_order_id.value
    meta = strategy.pop_pending_entry_context(coid)
    if meta is None:
        strategy.log.info(
            f"handle_entry_fill: no pending entry context for client_order_id={coid}; "
            f"skipping (likely out-of-band or stale)"
        )
        return None

    pid_value = event.position_id.value
    strategy.attach_metadata(pid_value, meta)

    # §4.7 HI-5 first-fill commission-currency check (one-shot via
    # _commission_ccy_checked sticky flag). Centralized in L2 so all 5
    # SLBT-port strategies get the check automatically rather than each
    # wiring it in their L1 on_order_filled override.
    check_commission_currency_on_first_fill(strategy, event)

    fill_qty = float(event.last_qty.as_double())
    fill_px = float(event.last_px.as_double())
    direction = "long" if event.order_side.name == "BUY" else "short"
    symbol = event.instrument_id.symbol.value

    # Hard-floor stop (catastrophic protection); skipped when not configured.
    #
    # P7-C (audit 2026-06-04 CRIT-A1 / CRIT-C2): resize-on-each-fill discipline.
    # The venue may split a single entry order into multiple partial fills
    # ("slice fills") when the order's qty exceeds available liquidity at the
    # top of book. Each slice triggers a separate ``handle_entry_fill`` call.
    # The prior implementation submitted ONE stop on the first fill sized to
    # ``last_qty`` and the per-position dedup in ``submit_hard_floor_stop``
    # blocked subsequent submissions, so the stop covered only the
    # first-slice qty (~17% of intended position in the audited B trade).
    # The fix below cancels any prior stop for this ``position_key`` and
    # resubmits a new stop sized to the CUMULATIVE ``position.quantity``
    # from the NT cache. On the first fill ``cancel`` is a no-op; on
    # subsequent fills it removes the prior stop before the new one is
    # submitted so the venue carries exactly one stop matching current
    # position size. See ``project_telegram_killswitch_incident_2026_06_04.md``
    # §11.3 P7-CRIT-A1 + P7-CRIT-C2 for the forensic record.
    #
    # Standing assumptions (R1 audit 2026-06-05 H4 + M2):
    #   - ``cfg.hard_floor_pct`` is IMMUTABLE across the multi-slice entry
    #     cascade. Hot-reconfig that flips it 0 → N or N → 0 mid-cascade
    #     leaves an orphaned stop (only cleaned at exit). Strategies must
    #     not mutate this field after first fill.
    #   - ``cancel_hard_floor_stop`` pops ``_hard_floor_stops[key]`` BEFORE
    #     issuing the venue cancel, so the immediately-following
    #     ``submit_hard_floor_stop`` dedup check at line 104 of
    #     ``hard_floor_stop.py`` always sees the slot empty. This invariant
    #     is what makes the cancel-then-resubmit pattern work.
    #   - The cancel-then-resubmit window is not atomic — venue briefly
    #     holds zero stops between cancel-ack and submit-ack. On a flash-
    #     crash mid-window the position is unprotected. R1-C2 documents
    #     this as a known follow-up (sequence the submit BEFORE the cancel
    #     to flip the failure mode to "venue briefly holds two stops").
    floor_pct = getattr(strategy.cfg, "hard_floor_pct", 0.0)
    if floor_pct > 0.0:
        # Read cumulative position qty from NT cache. Falls back to the
        # per-fill ``last_qty`` if the cache is unexpectedly stale or the
        # position is already flat — preserves the "stop somewhere" floor
        # rather than skipping protection entirely. Duck-typed on
        # ``position.quantity`` so the test ``StubPosition`` works without
        # an ``is_closed`` attribute.
        #
        # R1-M1: exception type/repr is logged once per process when the
        # cache-fallback path is taken, so production has a signal if the
        # cache contract is silently violated.
        # R1-L1: only adopt the cached qty if it is STRICTLY GREATER than
        # this fill's ``last_qty`` (cumulative is by definition >= the
        # current slice; a smaller cached value would indicate the cache
        # is stale and the safer fall-back is the visible fill_qty).
        cumulative_qty: float = fill_qty
        try:
            position = strategy.cache.position(event.position_id)
        except Exception as exc:
            position = None
            _log_floor_cache_warning_once(strategy, exc)
        if position is not None:
            try:
                cached_qty = float(position.quantity.as_double())
                if cached_qty > fill_qty:
                    cumulative_qty = cached_qty
            except Exception as exc:
                _log_floor_cache_warning_once(strategy, exc)
        # Cancel-then-resubmit. ``cancel_hard_floor_stop`` is a safe no-op
        # when nothing is tracked for this key (first fill, or after a prior
        # close). After cancel the dedup in ``submit_hard_floor_stop`` lets
        # the new submission through.
        cancel_hard_floor_stop(strategy=strategy, position_key=symbol)
        submit_hard_floor_stop(
            strategy=strategy,
            instrument_id=event.instrument_id,
            direction=direction,
            entry_price=fill_px,
            quantity=cumulative_qty,
            position_id=event.position_id,
            position_key=symbol,
            floor_pct=floor_pct,
            reduce_only=True,
        )

    # PG persistence (record_open is a no-op when strategy._pg is None).
    return record_open(
        strategy._pg,
        symbol=symbol,
        direction=direction,
        entry_price=fill_px,
        qty=fill_qty,
        entry_time_ns=int(event.ts_event),
        strategy_version=getattr(strategy.cfg, "strategy_version", ""),
        month_key=getattr(meta, "month_key", ""),
        theta=getattr(meta, "theta", 0.0),
        alpha=getattr(meta, "alpha", 0.0),
        l_val=getattr(meta, "L", 0.0),
        is_sharpe=getattr(meta, "is_sharpe", 0.0),
        weight=getattr(meta, "weight", 0.0),
        dry_run=bool(getattr(strategy.cfg, "dry_run", False)),
        nt_position_id=pid_value,
        venue_order_id=event.venue_order_id.value if event.venue_order_id else None,
        trade_id=event.trade_id.value if event.trade_id else None,
    )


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
    where pending-context was lost — strategy must reconcile via the
    bridge's _reconcile_open_pg_against_canonical cycle).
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
        strategy.log.warning(
            f"handle_exit_fill: no metadata for position_id={pid_value}; "
            f"PnL resolution skipped (post-restart or out-of-band exit)"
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
    strategy.log.info(
        f"[N-13] cleared stuck _positions[{canon}] after rejected/canceled "
        f"entry client_order_id={coid}"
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
            strategy.log.warning(
                f"[P7-E] _on_entry_rejected({coid}, reason={reason!r}) "
                f"raised {exc_class}: {exc}; STATE RESTORATION FAILED — "
                f"operator intervention may be required (further "
                f"{exc_class} occurrences suppressed)"
            )
        return False


def handle_rejection(strategy, event: Union[OrderRejected, OrderDenied]) -> None:
    """L2 handler for OrderRejected and OrderDenied.

    Both event types signal that the order WILL NOT fill — pending state
    must be cleared so the strategy can re-attempt on the next bar without
    a phantom in-flight reservation. Operator visibility comes via
    ``notify_rejection`` (lazy-imported to mirror S6 pattern at
    AdaptiveTrendV11_NT.py:2358 and avoid circular imports).

    P7-E (2026-06-05): strategies that set per-symbol state BEFORE
    ``submit_order`` (S4 RalliV1, S5 Elliot V5HO 30m) must also restore
    that state on rejection — otherwise ``st.entry_price`` etc. stay
    populated from the never-filled attempt and next-bar entry signal is
    blocked indefinitely. The strategy-side hook ``_on_entry_rejected``
    is invoked here (opt-in via ``hasattr``); strategies whose state
    pattern does not bleed across submits omit the hook and the call is
    a no-op.
    """
    coid = event.client_order_id.value
    reason = getattr(event, "reason", "unknown")
    strategy.log.warning(
        f"[{type(event).__name__.upper()}] {coid} reason={reason}"
    )
    _cleanup_rejected_entry_position(strategy, coid)

    hook_ok = _invoke_entry_failed_hook(strategy, coid, str(reason))

    strategy.clear_pending_order(coid)

    # R1-M3: if the hook failed, emit an additional CRITICAL-class WARN
    # so log-monitoring / kill-switch parsers flag the elevated severity.
    # The OrderRejected/Denied event is NT-core dataclass (frozen), so
    # we can't mutate reason on the event itself — the WARN line is the
    # operator's only signal beyond the normal Telegram alert.
    if not hook_ok:
        strategy.log.warning(
            f"[P7-E STATE RESTORATION FAILED] {coid} reason={reason!r} "
            f"strategy={strategy.cfg.nui_strategy_id} — manual reset "
            f"of strategy state may be required; next-bar entry signal "
            f"may be blocked on this symbol"
        )

    # Lazy import — mirrors S6 ATV11 pattern. Import error here is fatal at
    # call time (not import time), giving strategies a chance to upgrade
    # without breaking module load.
    from strategies._binance_error_classifier import notify_rejection
    notify_rejection(event, strategy_id=strategy.cfg.nui_strategy_id)


def handle_cancel_or_expire(
    strategy,
    event: Union[OrderCanceled, OrderExpired],
) -> None:
    """L2 handler for OrderCanceled and OrderExpired.

    These are normal lifecycle events (operator cancel, TTL expire) — clear
    pending state but DO NOT call ``notify_rejection`` (which is reserved
    for failure modes that warrant operator alerts).

    P7-E R1-H1 (2026-06-05): the state-restoration hook
    ``_on_entry_rejected`` IS invoked here too. S4/S5 set per-symbol
    state BEFORE ``submit_order`` regardless of which lifecycle event
    eventually ends the order. Cancel + Expire produce the same phantom
    state as Rejection — operator-initiated cancel, IOC TTL expiry, or
    NT-core lifecycle race all leave ``st.entry_price`` etc. populated
    without a fill. Original R1 framing ("normal lifecycle, retry on
    next bar") was wrong for S4/S5; only the SL-port ``_positions[canon]``
    pattern was retry-safe and that's already covered by
    ``_cleanup_rejected_entry_position``.
    """
    coid = event.client_order_id.value
    strategy.log.info(f"[{type(event).__name__.upper()}] {coid}")
    _cleanup_rejected_entry_position(strategy, coid)
    event_type_name = type(event).__name__
    hook_ok = _invoke_entry_failed_hook(strategy, coid, event_type_name)
    strategy.clear_pending_order(coid)

    # R2-M1: cancel/expire path also escalates on hook failure. Cancel is
    # "normal lifecycle" only when the strategy's state machine handles
    # it — for S4/S5 the phantom-state risk is identical to rejection.
    if not hook_ok:
        strategy.log.warning(
            f"[P7-E STATE RESTORATION FAILED] {coid} "
            f"event={event_type_name} "
            f"strategy={strategy.cfg.nui_strategy_id} — manual reset "
            f"of strategy state may be required; next-bar entry signal "
            f"may be blocked on this symbol"
        )
