"""strategies/shared/nui_pg_wiring.py — L3 SDK bootstrap helpers.

Phase 1.6 of SLBT Gate-3 Remediation
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.5 + Q1).

Collapses the §4.5 per-strategy SDK-bootstrap boilerplate into two L3
helpers callable from `on_start`:

  • ``init_nui_and_pg(strategy)`` — creates ``strategy._pg``
    (``PgTradeWriter``), creates ``strategy._nui_client``
    (``NautilusUIClient``), calls ``client.register(actor=strategy)``
    so the SDK advertises capability flags + queries pre-session realized
    PnL, and schedules the periodic heartbeat timer via
    ``strategy.clock.set_timer``.

  • ``register_force_exit_callback(strategy, *, on_cancel_floor,
    on_pre_close)`` — installs the Phase-15 M-CL3 command-lifecycle
    subscriber (``commands.exec.{sid}``) with a force_exit handler that
    cancels the hard-floor stop for the symbol BEFORE submitting the
    ``cmd:<id>``-tagged close(s). Optional ``on_cancel_floor`` and
    ``on_pre_close`` kwargs let strategies override the default
    cancel-by-symbol behavior or hook a pre-close observation point.

Both helpers read from ``strategy.cfg.*`` (per the §4.5 contract — see
[STRATEGY_ARCHITECTURE.md §4](../STRATEGY_ARCHITECTURE.md)):

  required:    nui_strategy_id, nui_display_name, nui_version, dry_run,
               initial_equity
  optional:    heartbeat_interval_secs (default 180s)

The strategy must also expose:
  • ``_nui_heartbeat(self, _)`` method — heartbeat timer callback, typically
    wraps ``self._nui_client.poll(equity=..., open_pnl=..., ...)``.
  • ``clock.set_timer(name, interval, callback)`` — provided by NT-core
    ``Actor``.

force_exit path (Phase 15 M-CL3)
================================
force_exit is NO LONGER wired on the SDK-daemon command-callback path: the
daemon excludes force_exit from its claim query (nui/sdk/client.py:1327), so a
daemon callback would never fire. ``init_nui_and_pg`` therefore registers no
force_exit callback; ``register_force_exit_callback`` instead installs the
shared command-lifecycle subscriber (``strategies/shared/command_lifecycle.py``)
on the in-process msgbus topic ``commands.exec.{sid}`` the bridge publishes
operator force_exit onto. The strategy submits ``cmd:<id>``-tagged close orders
and the CommandProjection completes the command from REAL position-flat events.
Each strategy calls ``init_nui_and_pg(self)`` then
``register_force_exit_callback(self)`` from ``on_start`` (msgbus + ``_nui_client``
are both ready by then). The installer is idempotent across restarts.
"""
from __future__ import annotations

import os
from datetime import timedelta
from typing import Any, Callable, Optional

# ``sdk`` is bind-mounted into the strategy container at /app/sdk per
# NT-V3/strategies.d/*.yml.example — not pip-installed and not importable
# on the host where tests run. Conditional imports let tests monkeypatch
# these module-level names via setattr without an import-time crash.
try:
    from sdk.client import NautilusUIClient  # type: ignore[import-not-found]
except ImportError:
    NautilusUIClient = None  # type: ignore[assignment,misc]

try:
    from sdk.pg_trade_writer import PgTradeWriter  # type: ignore[import-not-found]
except ImportError:
    PgTradeWriter = None  # type: ignore[assignment,misc]

from strategies.shared.hard_floor_stop import cancel_hard_floor_stop
from strategies.shared.command_lifecycle import install_command_lifecycle


DEFAULT_HEARTBEAT_INTERVAL_SECS = 180
DEFAULT_VENUE = "BINANCE"
DEFAULT_ACCOUNT_TYPE = "futures"  # SLBT ports are HEDGING futures


def _resolve_nui_mode(cfg: Any) -> str:
    """N-21: resolve the NUI display mode string honoring runtime env over
    cfg-level static state.

    Hierarchy (highest precedence wins):
      1. ``cfg.dry_run=True`` → ``"dry"`` (yaml safety flag — no real orders)
      2. ``STRATEGY_MODE`` env var (compose-set inside strategy containers
         per ``NT-V3/strategies.d/*.yml`` overlays, value
         ``${BINANCE_MODE:-demo}``) → use verbatim
      3. ``BINANCE_MODE`` env var (host-level / non-compose fallback) → use
         verbatim
      4. ``"live"`` default

    Replaces the previous ``getattr(cfg, "nui_mode", "live")`` fallback.
    ``run.py:665`` injects ``nui_mode`` into the strategy config dict, but
    production strategy config dataclasses don't declare ``nui_mode`` as a
    field, so the value is silently dropped during dataclass hydration —
    the L224 wiring site has been falling through to ``"live"`` regardless
    of the actual venue mode since day one. Reading ``STRATEGY_MODE``
    directly aligns the NUI display with what ``shared/venue_binance.py``
    already uses for endpoint selection and what the S2/S7/S8 live-mode
    guards already check (``os.environ.get("STRATEGY_MODE", "demo") !=
    "live"``).

    Returns whatever the env var holds verbatim (after strip+lower), so
    ``BinanceEnvironment.{DEMO,LIVE,TESTNET}`` all flow through. Empty /
    whitespace-only env values are treated as unset.
    """
    if getattr(cfg, "dry_run", False):
        return "dry"
    env_mode = (
        os.environ.get("STRATEGY_MODE")
        or os.environ.get("BINANCE_MODE")
        or ""
    ).strip().lower()
    return env_mode or "live"


def _is_numeric_tradeid(value: Any) -> bool:
    """Type guard for force_exit tradeid: accept int values or numeric
    strings (e.g., "456" from JSON payloads). Booleans are rejected even
    though ``isinstance(True, int)`` is True in Python — a boolean
    tradeid is unambiguously a payload corruption.

    Phase 3a Lens C audit 2026-05-17: extends the Phase 1.6 closeout
    None guard (c6b750b) to cover all non-numeric types that would
    crash at ``int(...)`` AFTER cancel_hard_floor_stop already fired.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        # Allow negative numerics in case future schema permits them;
        # str.isdigit() rejects '-1' so we round-trip through int().
        try:
            int(value)
            return True
        except (TypeError, ValueError):
            return False
    return False


# Telegram alert + Docker log line readability ceiling. A pathological
# payload (huge nested dict, custom __repr__ that raises or recurses)
# must NOT in turn blow up the guard the way the printf-style %s used
# to. Truncate, escape, and never raise.
_PAYLOAD_REPR_MAX_CHARS = 500


def _safe_truncated_repr(value: Any) -> str:
    """Return a `repr(value)` that is guaranteed not to raise and is
    capped at ``_PAYLOAD_REPR_MAX_CHARS`` with an explicit truncation
    marker. Used inside log refusals where the payload is potentially
    operator/UI-controlled and could carry custom __repr__ that raises.

    Why catch ``BaseException`` rather than ``Exception``
    ------------------------------------------------------
    This helper is invoked ONLY on the refusal paths of
    ``_force_exit_cb`` — the operator just sent us a malformed payload
    and we are about to log the refusal and return. Swallowing a
    ``KeyboardInterrupt`` or ``SystemExit`` raised from a pathological
    ``__repr__`` IS acceptable here because:

      a. The cost is bounded to the ``repr()`` call itself; we do not
         enter any further blocking I/O.
      b. The immediate caller logs the refusal text and returns to
         the CMD-dispatch poll loop in ``nui/sdk/client.py`` — the loop
         is itself wrapped in ``try/except`` (client.py:2400) so a
         legitimate shutdown signal still gets a chance to surface on
         the next poll iteration.
      c. The alternative — letting the exception escape — is the exact
         failure mode of the 2026-06-03 S4 ralli-v1 FORCE_EXIT incident
         this whole fix exists to seal. A swallowed Ctrl+C is recoverable;
         a guard that crashes mid-refusal leaves the live position
         un-protected.

    The except also covers the rare-but-legal case of ``__repr__``
    returning a non-str: Python's built-in ``repr()`` raises
    ``TypeError`` in that case, which is caught here too.
    """
    try:
        text = repr(value)
    except BaseException as exc:  # noqa: BLE001 — log path; never raise
        return f"<repr failed: {type(exc).__name__}>"
    if len(text) > _PAYLOAD_REPR_MAX_CHARS:
        return text[:_PAYLOAD_REPR_MAX_CHARS] + "…[truncated]"
    return text


def _build_force_exit_handler(
    strategy,
    *,
    on_cancel_floor: Optional[Callable[[Any, str], None]] = None,
    on_pre_close: Optional[Callable[[Any, dict], None]] = None,
) -> Callable[[dict, int], int]:
    """Build the Phase-15 M-CL3 force_exit *handler* installed on the in-process
    ``commands.exec.{sid}`` msgbus subscription (NOT the SDK-daemon command
    callback — the daemon EXCLUDES force_exit at its claim query,
    ``nui/sdk/client.py:1327``, so a daemon callback would be dead). Shape is the
    shared command-lifecycle contract (``strategies/shared/command_lifecycle.py``):
    ``(payload, command_id) -> int`` returning the number of close orders
    submitted.

      1) Validate the trade reference BEFORE any side effect. The lifecycle's
         ``resolve_force_exit_targets`` already pre-validates and refuses a
         malformed payload before this handler is ever reached, so this guard is
         defense-in-depth for any future caller that skips resolution — but it is
         the live-safety invariant: a malformed payload returns 0 with NO
         hard-floor cancel, so the position stays protected (the 2026-06-03 S4
         ralli-v1 incident where a guard crashing mid-refusal left a position
         un-closed).
      2) Cancel the catastrophic hard-floor stop for ``symbol`` (custom override
         or default) so a post-close orphan stop can't fire phantom SELLs.
      3) Optional pre-close hook for state snapshot / observability.
      4) Submit the close(s) via the SDK with ``command_id`` so every order is
         tagged ``cmd:<command_id>`` and the CommandProjection completes the
         command from REAL position-flat events. Returns the order count (the
         lifecycle treats 0 → ``manual_action_required``).

    Completion is owned by the projection — this handler NEVER writes a terminal
    lifecycle for a tagged submit (M-CL3 precedence rule).
    """
    def _force_exit_handler(payload: dict, command_id: int) -> int:
        # Trade-id resolution: dashboard may send 'tradeid' (UI) or
        # 'trade_row_id' (legacy). 'all' is a sentinel for close-all.
        trade_id_or_all = payload.get("tradeid", payload.get("trade_row_id"))
        symbol = payload.get("symbol")

        # Type guard (Lens C audit 2026-05-17 CRITICAL): refuse a malformed
        # tradeid BEFORE cancel_hard_floor_stop fires. cancel_hard_floor_stop is
        # destructive (pops _hard_floor_stops and submits cancel_order on the
        # exchange per strategies/shared/hard_floor_stop.py:156,164), so running
        # it from a corrupt payload would leave the live position un-protected.
        # Accept only: the literal "all" sentinel, int values, or numeric
        # strings. NT-core's `strategy.log.error(msg, color=LogColor.RED)` is
        # Cython-backed and rejects extra positional args — MUST pass a single
        # fully-formatted string (the 2026-06-03 S4 ralli-v1 FORCE_EXIT incident
        # where the guard itself crashed on a malformed payload). `payload` and
        # `trade_id_or_all` go through `_safe_truncated_repr` because either may
        # carry a __repr__ that raises (adversarial inputs); the repr is lazy —
        # only computed inside the refusal branches.
        if trade_id_or_all is None:
            _payload_repr = _safe_truncated_repr(payload)
            strategy.log.error(
                "force_exit refused — payload is missing both 'tradeid' "
                "and 'trade_row_id'. The dashboard should send one of: "
                "{'tradeid': 'all'} to close every position, "
                "{'tradeid': <int>} to close a single open position, "
                "or {'trade_row_id': <int>} (legacy form). Received "
                f"payload: {_payload_repr}"
            )
            return 0
        if trade_id_or_all != "all" and not _is_numeric_tradeid(trade_id_or_all):
            _value_repr = _safe_truncated_repr(trade_id_or_all)
            _payload_repr = _safe_truncated_repr(payload)
            strategy.log.error(
                "force_exit refused — 'tradeid' must be the string 'all', "
                "an integer, or a numeric string. Received "
                f"type={type(trade_id_or_all).__name__} "
                f"value={_value_repr} payload={_payload_repr}"
            )
            return 0

        # A6 (audit 3h / DF-1): determine WHICH hard-floor stop(s) to cancel. For a
        # single trade it's the payload symbol; for close-all it's EVERY tracked
        # floor (a close-all with no `symbol` previously orphaned all floors → a
        # post-close stop could fire a phantom order).
        if trade_id_or_all == "all":
            floor_keys = list(getattr(strategy, "_hard_floor_stops", {}) or {})
        else:
            floor_keys = [symbol] if symbol else []

        # 1) Optional pre-close hook (state snapshot, observability) BEFORE submit.
        if on_pre_close is not None:
            on_pre_close(strategy, payload)

        # 2) Submit tagged close(s) via the SDK FIRST — close_all (tradeid='all') or
        #    a single trade. submit_force_exit threads command_id → cmd:<id> tags on
        #    every order and returns the number of orders submitted.
        submitted = int(strategy._nui_client.submit_force_exit(payload, command_id))

        # 3) A5 (audit 3h / DF-2): cancel the catastrophic hard-floor stop(s) only
        #    AFTER a close is actually in-flight. If submit failed (returns 0 / would
        #    have raised), the protective floor is LEFT INTACT — the prior
        #    cancel-before-submit order stripped protection whenever a force_exit
        #    errored mid-flight (the exact scenario that needs the floor most).
        if submitted > 0:
            for _key in floor_keys:
                if not _key:
                    continue
                if on_cancel_floor is not None:
                    on_cancel_floor(strategy, _key)
                else:
                    cancel_hard_floor_stop(strategy=strategy, position_key=_key)
        return submitted

    return _force_exit_handler


def seed_strategy_config_metadata(client, cfg) -> None:
    """Seed the 6 canonical ``config_*`` metadata keys for a strategy.

    Telegram-relay's ``/strategy_config`` (queries.py::get_strategy_config)
    reads ``metadata WHERE key LIKE 'config_%%'`` and the manager UI tile
    "Active Config" expects (``initial_equity``, ``venue``, ``timeframe``,
    ``dry_run``, ``max_long_trades``, ``max_short_trades``). ``config_account``
    is separately written by ``nui_bridge_actor.py``.

    Called automatically by ``init_nui_and_pg`` after ``register()``. Strategies
    with a custom ``_init_nui`` (S1V1C / S1V12 / S6 / S7 / S11) call this
    explicitly after their own ``client.register()`` step.

    Tolerant of ``cfg`` shape variation:
      - ``max_long_trades`` falls back to ``max_open_trades`` (long-only strategies)
      - ``max_short_trades`` defaults to 0
      - ``timeframe`` defaults to "5m"
      - ``venue`` is uppercased

    Citation: AUD-009 (PARTIALLY-VERIFIED HIGH MANIFESTS NOW;
    AUDIT_NT-V3_2026_05_20_VERIFIED.md:223-227) +
    canonical-plan §4.1.3 W1.T3 acceptance.
    """
    if client is None:
        return
    payload = {
        "initial_equity":   float(getattr(cfg, "initial_equity", 0.0) or 0.0),
        "venue":            str(getattr(cfg, "venue", "BINANCE") or "BINANCE").upper(),
        "timeframe":        str(getattr(cfg, "timeframe", "5m") or "5m"),
        "dry_run":          bool(getattr(cfg, "dry_run", True)),
        "max_long_trades":  int(
            getattr(cfg, "max_long_trades", None)
            if getattr(cfg, "max_long_trades", None) is not None
            else getattr(cfg, "max_open_trades", 0) or 0
        ),
        "max_short_trades": int(getattr(cfg, "max_short_trades", 0) or 0),
    }
    try:
        client.set_config(payload)
    except Exception:
        # Non-fatal: strategy still boots; UI tile shows defaults. Logged by
        # NUI client at the warning level.
        pass


def init_nui_and_pg(strategy) -> None:
    """Bootstrap the SDK side of the strategy (§4.5 contract).

    Sets:
      - ``strategy._pg``         — connected ``PgTradeWriter``
      - ``strategy._nui_client`` — registered ``NautilusUIClient``
                                   (with default force_exit callback)
      - schedules the ``nui_heartbeat`` timer on ``strategy.clock``

    Required ``strategy.cfg`` fields: ``nui_strategy_id``,
    ``nui_display_name``, ``nui_version``, ``dry_run``, ``initial_equity``.
    Optional: ``heartbeat_interval_secs`` (defaults to 180).

    After this call, the strategy still needs to register its own
    ``force_exit`` callback via ``register_force_exit_callback`` if the
    default SDK behavior (no hard-floor cancellation) is not acceptable —
    SLBT-port strategies should ALWAYS call ``register_force_exit_callback``
    after ``init_nui_and_pg``.

    Raises
    ------
    RuntimeError
        ``sdk.client`` or ``sdk.pg_trade_writer`` not importable
        (container missing ``/app/sdk`` bind mount).
    """
    if NautilusUIClient is None or PgTradeWriter is None:
        raise RuntimeError(
            "sdk.* not available — init_nui_and_pg must be called from "
            "within a strategy container where /app/sdk is bind-mounted "
            "(see NT-V3/strategies.d/*.yml.example)."
        )

    cfg = strategy.cfg

    # 1) PG writer — supplementary persistence path. NUIBridgeActor (the
    # primary WS-2 writer) is auto-registered via run.py:1381-1398.
    strategy._pg = PgTradeWriter(
        strategy_id=cfg.nui_strategy_id,
        venue=DEFAULT_VENUE,
    )
    strategy._pg.connect()

    # 2) NUI client — handles registration, heartbeat, command callbacks,
    # equity reporting. Constructor at nui/sdk/client.py:52.
    strategy._nui_client = NautilusUIClient(
        strategy_id=cfg.nui_strategy_id,
        display_name=cfg.nui_display_name,
        version=cfg.nui_version,
        mode=_resolve_nui_mode(cfg),
        venue=DEFAULT_VENUE,
        initial_equity=cfg.initial_equity,
        account_type=DEFAULT_ACCOUNT_TYPE,
    )

    # 3) force_exit is NO LONGER wired on the SDK-daemon command-callback path
    # (Phase 15 M-CL3): the SDK daemon excludes force_exit from its claim query
    # (client.py:1327), so a daemon callback would be dead. force_exit now flows
    # bridge → in-process msgbus `commands.exec.{sid}` → the shared
    # command-lifecycle subscriber → tagged close → CommandProjection completion.
    # That subscriber is installed by register_force_exit_callback (below / called
    # by each strategy right after init_nui_and_pg). Strategies MUST call
    # register_force_exit_callback to receive operator force_exit commands.

    # 4) Register — SDK upserts the strategies row, queries pre-session
    # realized_pnl, wires the remaining default
    # reduce_position/resubmit_order callbacks via setdefault.
    strategy._nui_client.register(actor=strategy)

    # 4b) Seed canonical config_* metadata so /strategy_config in the Telegram
    # relay returns a 7-key reply (was returning {} when the YAML reparse path
    # was dead-code; see AUD-009 / W1.T3). Equivalent to AT-V11's inline
    # set_config() call at AdaptiveTrendV11_NT.py:4009 — generalised here.
    seed_strategy_config_metadata(strategy._nui_client, cfg)

    # 5) Heartbeat timer — strategy provides _nui_heartbeat(self, _)
    # which typically calls client.poll(...) to update strategies.last_heartbeat.
    # Validate the callback exists at wiring time so the failure is here
    # (clear stack trace) rather than 180s later when the timer first fires
    # (deferred crash that's hard to debug). Per audit Lens C CRITICAL #5.
    if not hasattr(strategy, "_nui_heartbeat") or not callable(strategy._nui_heartbeat):
        raise RuntimeError(
            "strategy must define a callable `_nui_heartbeat(self, _)` "
            "method before calling init_nui_and_pg — see "
            "STRATEGY_DEVELOPMENT_GUIDE.md §4 for the canonical heartbeat shape."
        )
    # Match §4.5 spec literal: `cfg.heartbeat_interval_secs or 180`. The
    # truthy-coalescing makes 0 fall back to the default (audit Lens A
    # MEDIUM #1) — timedelta(seconds=0) would fire the timer continuously
    # and overwhelm the strategy's main loop.
    interval_secs = (
        getattr(cfg, "heartbeat_interval_secs", None)
        or DEFAULT_HEARTBEAT_INTERVAL_SECS
    )
    strategy.clock.set_timer(
        name="nui_heartbeat",
        interval=timedelta(seconds=interval_secs),
        callback=strategy._nui_heartbeat,
    )


def register_force_exit_callback(
    strategy,
    *,
    on_cancel_floor: Optional[Callable[[Any, str], None]] = None,
    on_pre_close: Optional[Callable[[Any, dict], None]] = None,
) -> None:
    """Install the Phase-15 M-CL3 command-lifecycle subscriber for this strategy,
    with a force_exit handler that cancels the hard-floor stop BEFORE submitting
    the tagged close(s).

    Without this wiring the strategy never subscribes to the in-process
    ``commands.exec.{sid}`` topic the bridge publishes operator force_exit onto,
    so a "Force Exit" click would publish into the void and the command row would
    sit ``processing`` until the reaper backstop. The handler also cancels the
    catastrophic hard-floor stop tracked at ``strategy._hard_floor_stops[symbol]``
    so a post-close orphan stop can't fire phantom SELLs.

    Wire AFTER ``init_nui_and_pg`` (which sets ``strategy._nui_client``).
    ``install_command_lifecycle`` is idempotent — a repeated call / restart does
    not double-subscribe or double-submit. force_exit completion is owned by the
    CommandProjection (position-flat); this path never marks a tagged force_exit
    done.

    Parameters
    ----------
    strategy
        Must have ``strategy._nui_client`` set (call after ``init_nui_and_pg``)
        and an in-process ``strategy.msgbus`` (true within ``on_start``).
    on_cancel_floor : Optional[Callable[(strategy, symbol), None]]
        Override the default ``cancel_hard_floor_stop(strategy=...,
        position_key=symbol)`` behavior. Use when the strategy tracks
        hard-floor stops by something other than symbol (e.g. position_id).
        Default: ``cancel_hard_floor_stop`` from
        ``strategies.shared.hard_floor_stop``.
    on_pre_close : Optional[Callable[(strategy, payload), None]]
        Hook fired AFTER hard-floor cancel + BEFORE the tagged close submit.
        Use for state snapshots, structured logging, or cross-cutting
        observability without touching the close path itself.
    """
    install_command_lifecycle(
        strategy,
        nui_client=strategy._nui_client,
        force_exit_handler=_build_force_exit_handler(
            strategy,
            on_cancel_floor=on_cancel_floor,
            on_pre_close=on_pre_close,
        ),
    )
