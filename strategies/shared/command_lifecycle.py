"""Shared command-lifecycle installer/dispatcher — Phase 15 M-CL3 3d.

SYSTEMWIDE CONTRACT for every runnable strategy (not S11-only). Each strategy
calls ``install_command_lifecycle(self, nui_client=...)`` from ``on_start`` (after
``self.id`` and ``self._nui_client`` are ready). The installer subscribes ONCE to
the in-process msgbus topic the bridge publishes operator commands on, validates
each command, and executes it with ``cmd:<command_id>``-tagged orders so the
CommandProjection (M-CL2) completes it from REAL order/position events — never a
submit-return.

🔑 TOPIC CORRELATION (discovery 2026-06-18): the bridge publishes
``commands.exec.{config.nui.strategy_id}`` (the NUI strategy id, run.py:1787), NOT
the NT ``StrategyId``. The SDK client carries the SAME id as
``nui_client.strategy_id``. We therefore subscribe with ``nui_client.strategy_id``;
subscribing with NT ``self.id`` would silently drop every command.

Completion ownership (M-CL3 precedence rule):
- If execution submits one or more ``cmd:<id>``-tagged close orders, this module
  does NOT write a terminal — the projection owns completion (position-flat).
- If execution submits NO order (already-flat / malformed / unsupported / target
  resolution failure), no tagged order will ever exist, so the projection can
  never complete it → this module writes the terminal itself
  (``completed`` w/ ``already_flat`` evidence, or ``failed``/``manual_action_required``
  w/ evidence). These are the only terminals this module is allowed to write.

Required ``nui_client`` interface (duck-typed so tests use a fake):
- ``strategy_id`` : str — the NUI strategy id (topic key).
- ``resolve_force_exit_targets(payload) -> list[str]`` — target nt_position_ids
  for this command; ``[]`` means already flat / nothing open. Raises ValueError
  on a malformed payload (bad/non-numeric tradeid).
- ``set_command_targets(command_id, target_position_ids) -> None`` — persist
  ``nui_commands.target_position_ids`` (so the projection knows the target set).
  Raises on DB failure (we then fail the command rather than submit untrackably).
- ``submit_force_exit(payload, command_id) -> int`` — submit the tagged closes
  (SDK ``close_all_positions``/``close_position`` with ``command_id``); returns the
  number of orders submitted. (A strategy may inject a custom handler instead.)
- ``finalize_untracked_command(command_id, *, lifecycle_state, failure_stage=None,
  error=None, next_action=None, evidence=None) -> None`` — terminal write for the
  NO-ORDER cases only.
- ``audit_command_event(command_id, action, *, result, detail) -> None`` — best
  effort audit row (used when we cannot even resolve a command_id).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

# Canonical operator commands this module dispatches. force_exit is the M-CL3
# reference; the rest are wired in M-CL4/M-CL5 (kept here so an early arrival is
# routed, not silently dropped). Must stay lowercase-canonical (M-CL1 ingress
# normalizes producers; consumers accept ONLY canonical lowercase).
_FORCE_EXIT = "force_exit"
_KNOWN_COMMANDS = frozenset({
    _FORCE_EXIT,
    # M-CL4/M-CL5 (not executed here yet — arrive as unsupported until wired):
    "reduce_position", "resubmit_order", "cancel_order", "modify_stop",
})

_INSTALL_FLAG = "_command_lifecycle_installed"


class MalformedCommand(ValueError):
    """Raised when a commands.exec.{sid} message fails validation."""


def _validate_message(msg: Any) -> tuple:
    """Validate a commands.exec message → (command_id:int, command:str, payload:dict).

    Raises MalformedCommand(reason) on any violation. ``command_id`` is extracted
    even from an otherwise-bad message when possible so the caller can finalize the
    right row as failed.
    """
    if not isinstance(msg, dict):
        raise MalformedCommand(f"command message is not a dict: {type(msg).__name__}")
    raw_cid = msg.get("command_id")
    # command_id must be an int (or an int-valued string); bools are not ints here.
    if isinstance(raw_cid, bool) or raw_cid is None:
        raise MalformedCommand(f"missing/invalid command_id: {raw_cid!r}")
    if isinstance(raw_cid, int):
        command_id = raw_cid
    elif isinstance(raw_cid, str) and raw_cid.strip().lstrip("-").isdigit():
        command_id = int(raw_cid.strip())
    else:
        raise MalformedCommand(f"command_id is not an integer: {raw_cid!r}")

    command = msg.get("command")
    if not isinstance(command, str) or not command:
        raise MalformedCommand(f"missing/invalid command verb: {command!r}")
    if command != command.lower():
        # M-CL1 normalizes at ingress; a non-lowercase verb here means a bypass.
        raise MalformedCommand(f"non-canonical (non-lowercase) command verb: {command!r}")

    payload = msg.get("payload", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise MalformedCommand(f"payload is not a dict: {type(payload).__name__}")
    return command_id, command, payload


def _execute_force_exit(
    nui_client,
    log,
    command_id: int,
    payload: dict,
    force_exit_handler: Optional[Callable[[dict, int], int]],
) -> None:
    """Resolve targets → persist target_position_ids → submit tagged closes.

    Never raises (best-effort; a force_exit handler must not break the NT loop).
    Writes a terminal ONLY when no tagged order is submitted (see module docstring).
    """
    # 1) resolve target positions (raises MalformedCommand-ish ValueError on bad payload)
    try:
        targets = list(nui_client.resolve_force_exit_targets(payload))
    except ValueError as exc:
        log.warning(
            f"[cmd-lifecycle] force_exit command_id={command_id} malformed target: {exc}"
        )
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="failed",
            failure_stage="malformed_command", error=str(exc),
            next_action="Re-issue with a valid 'tradeid' (an integer) or 'all'.",
        )
        return
    except Exception as exc:
        log.warning(f"[cmd-lifecycle] force_exit command_id={command_id} target-resolve failed: {exc}")
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="manual_action_required",
            failure_stage="target_resolution_error", error=str(exc),
            next_action="Could not resolve target positions; check the strategy/DB and re-issue.",
        )
        return

    # 2) already flat → complete with evidence, NO order submission (idempotent retry safe)
    if not targets:
        log.info(f"[cmd-lifecycle] force_exit command_id={command_id}: already flat, nothing to close")
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="completed",
            evidence={"already_flat": True},
            next_action="No open position matched — nothing to close.",
        )
        return

    # 3) persist target_position_ids BEFORE submit (projection needs the set). A DB
    #    failure here means an untrackable close — fail instead of submitting blind.
    try:
        nui_client.set_command_targets(command_id, targets)
    except Exception as exc:
        log.warning(f"[cmd-lifecycle] force_exit command_id={command_id} set_command_targets failed: {exc}")
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="manual_action_required",
            failure_stage="targets_persist_error", error=str(exc),
            next_action="Could not record the command's target positions; do NOT assume it ran — re-issue.",
        )
        return

    # 3b) A3 idempotency (§6a.6, audit 3h): if an EARLIER active force_exit already
    #     targets these positions (a duplicate from two clicks straddling the 5s
    #     enqueue-idempotency window), this command is a NO-OP — the sibling's
    #     in-flight close handles them; submitting again would double-/over-close
    #     (reduce_only=False spot/S6/S11 path). No tagged order is submitted, so the
    #     projection can never complete it → we finalize it here (deduplicated).
    try:
        if getattr(nui_client, "has_earlier_inflight_force_exit", None) and \
                nui_client.has_earlier_inflight_force_exit(command_id, targets):
            log.info(
                f"[cmd-lifecycle] force_exit command_id={command_id}: deduplicated — "
                f"an earlier in-flight force_exit already targets these positions"
            )
            _safe_finalize(
                nui_client, log, command_id, lifecycle_state="completed",
                evidence={"deduplicated": True, "targets": list(targets)},
                next_action="A duplicate of an already in-flight Force-Exit — the "
                            "earlier command is closing these positions.",
            )
            return
    except Exception as exc:  # best-effort guard; never block a real close
        log.warning(f"[cmd-lifecycle] force_exit command_id={command_id} dedup check failed: {exc}")

    # 3c) Ensure a close-permitting trading state BEFORE submitting (M-CL5) — ONLY when
    #     the command opts in via `ensure_reducible` (set exclusively by the kill-switch
    #     halt_flat path). A HALTED RiskEngine denies every submit incl. the reduce-only
    #     close; move HALTED → REDUCING here, on the SAME consumer thread that submits
    #     below, so the state change is ordered before the submit and the kill-switch's
    #     separately-enqueued set_risk_state REDUCING can't lose the cross-consumer race.
    #     The flag is REQUIRED so a regular operator force_exit (CLOSE_POSITION / an
    #     un-flagged CLOSE_ALL) NEVER un-halts a strategy — e.g. one halted by the
    #     autonomous drawdown breaker — which would silently re-open its order flow
    #     (R2-F1). getattr-guarded for older nui_clients. Best-effort; never blocks the
    #     close.
    #     R2-F2 (deferred, MEDIUM): on the kill-switch path this is a second cross-thread
    #     set_trading_state writer (the endpoint's daemon-side REDUCING is the first); the
    #     two are idempotent (set_trading_state no-ops when already in the target state)
    #     and cross-thread msgbus access is pre-existing — serializing trading-state
    #     writes onto one loop is a tracked follow-up.
    ensure_state = getattr(nui_client, "ensure_reducible_for_force_exit", None)
    if payload.get("ensure_reducible") is True and callable(ensure_state):
        try:
            ensure_state()
        except Exception as exc:  # never block a real close on the state nudge
            log.warning(f"[cmd-lifecycle] force_exit command_id={command_id} ensure-reducible failed: {exc}")

    # 4) submit the tagged closes. submit_force_exit MUST tag every order cmd:<id>.
    handler = force_exit_handler or nui_client.submit_force_exit
    try:
        submitted = int(handler(payload, command_id) or 0)
    except Exception as exc:
        log.warning(f"[cmd-lifecycle] force_exit command_id={command_id} submit raised: {exc}")
        # An exception MAY have left some tagged orders in-flight → manual review,
        # NOT a flat 'failed' (the projection may still complete the submitted ones).
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="manual_action_required",
            failure_stage="submit_error", error=str(exc),
            next_action="Close submission errored mid-flight; verify open positions on the venue.",
        )
        return

    if submitted <= 0:
        # targets existed but nothing was submitted (e.g. all rows unmanaged / qty<=0)
        log.warning(f"[cmd-lifecycle] force_exit command_id={command_id}: targets={len(targets)} but 0 orders submitted")
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="manual_action_required",
            failure_stage="no_order_submitted", error="targets resolved but no close order was submitted",
            next_action="Positions could not be closed (unmanaged rows / sizing); close manually on the venue.",
        )
        return

    # 5) tagged orders submitted → DO NOT finalize. The CommandProjection completes
    #    the command from real order/position events (position-flat). Bridge/handler
    #    never write a terminal for a cmd-tagged command (M-CL3 precedence rule).
    log.info(
        f"[cmd-lifecycle] force_exit command_id={command_id}: submitted {submitted} "
        f"tagged close order(s) for {len(targets)} target(s); projection owns completion"
    )


def _safe_finalize(nui_client, log, command_id, **kwargs) -> None:
    try:
        nui_client.finalize_untracked_command(command_id, **kwargs)
    except Exception as exc:
        log.warning(f"[cmd-lifecycle] finalize command_id={command_id} failed: {exc}")


def make_dispatcher(
    nui_client,
    log,
    *,
    force_exit_handler: Optional[Callable[[dict, int], int]] = None,
) -> Callable[[Any], None]:
    """Build the commands.exec.{sid} message handler. Exposed for unit testing."""

    def _dispatch(msg: Any) -> None:
        # validate first — extract command_id so we can finalize the right row.
        try:
            command_id, command, payload = _validate_message(msg)
        except MalformedCommand as exc:
            # Try to salvage a command_id to fail the row; else audit-only.
            cid = msg.get("command_id") if isinstance(msg, dict) else None
            log.warning(f"[cmd-lifecycle] rejected malformed command (cid={cid!r}): {exc}")
            if isinstance(cid, int) and not isinstance(cid, bool):
                _safe_finalize(
                    nui_client, log, cid, lifecycle_state="failed",
                    failure_stage="malformed_command", error=str(exc),
                    next_action="The command message was malformed; re-issue from the UI.",
                )
            else:
                try:
                    nui_client.audit_command_event(
                        None, "cmd_rejected", result="failure", detail=str(exc)
                    )
                except Exception:
                    pass
            return

        if command == _FORCE_EXIT:
            _execute_force_exit(nui_client, log, command_id, payload, force_exit_handler)
            return

        # Canonical but not executed here yet (M-CL4/M-CL5) — fail loudly, never drop.
        reason = (
            f"command '{command}' is not yet supported on the strategy command path"
            if command in _KNOWN_COMMANDS
            else f"unknown command '{command}'"
        )
        log.warning(f"[cmd-lifecycle] command_id={command_id}: {reason}")
        _safe_finalize(
            nui_client, log, command_id, lifecycle_state="failed",
            failure_stage="unsupported_command", error=reason,
            next_action="This command is not handled by the strategy yet.",
        )

    return _dispatch


def install_command_lifecycle(
    strategy,
    *,
    nui_client,
    force_exit_handler: Optional[Callable[[dict, int], int]] = None,
) -> bool:
    """Install the command-lifecycle subscription on ``strategy`` (call from on_start).

    Idempotent: a repeated call / restart does not double-subscribe or double-submit.
    Returns True if newly installed, False if it was already installed or could not
    be installed (logged). Never raises — a wiring failure must not crash on_start.
    """
    log = getattr(strategy, "log", None)

    def _log(level: str, m: str) -> None:
        if log is not None:
            getattr(log, level, log.info)(m)

    if getattr(strategy, _INSTALL_FLAG, False):
        _log("debug", "[cmd-lifecycle] already installed; skipping re-subscribe")
        return False
    if nui_client is None:
        _log("warning", "[cmd-lifecycle] NOT installed: nui_client is None "
                         "(operator commands will not reach this strategy until restart)")
        return False
    sid = getattr(nui_client, "strategy_id", None)
    if not sid:
        _log("warning", "[cmd-lifecycle] NOT installed: nui_client.strategy_id is empty")
        return False
    msgbus = getattr(strategy, "msgbus", None)
    if msgbus is None:
        _log("warning", "[cmd-lifecycle] NOT installed: strategy has no msgbus")
        return False

    topic = f"commands.exec.{sid}"
    dispatcher = make_dispatcher(nui_client, log, force_exit_handler=force_exit_handler)
    try:
        msgbus.subscribe(topic=topic, handler=dispatcher)
    except Exception as exc:
        _log("warning", f"[cmd-lifecycle] subscribe to {topic} failed: {exc}")
        return False
    setattr(strategy, _INSTALL_FLAG, True)
    # stash for unsubscribe symmetry / introspection
    setattr(strategy, "_command_lifecycle_topic", topic)
    setattr(strategy, "_command_lifecycle_dispatcher", dispatcher)
    _log("info", f"[cmd-lifecycle] installed: subscribed {topic} (NUI strategy id)")
    return True
