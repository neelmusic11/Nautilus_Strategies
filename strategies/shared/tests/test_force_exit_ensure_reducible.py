"""M-CL5: force_exit puts a HALTED strategy into a close-permitting state BEFORE
submitting its close — but ONLY when the command opts in via ``ensure_reducible``
(set exclusively by the kill-switch halt_flat path).

A HALTED RiskEngine denies the reduce-only close, so the kill-switch ``halt_flat``
(which enqueues ``set_risk_state REDUCING`` and ``CLOSE_ALL`` to two *different*
consumers with no ordering) flags its CLOSE_ALL so the force_exit dispatch nudges
HALTED→REDUCING on the SAME consumer thread, ordered before the submit. A regular
operator force_exit (no flag) must NEVER un-halt a strategy (R2-F1) — e.g. one
halted by the autonomous drawdown breaker — so its close stays denied under HALTED.
"""
from __future__ import annotations

import logging

from strategies.shared.command_lifecycle import _execute_force_exit

log = logging.getLogger("test")

_FLAGGED = {"tradeid": "all", "ensure_reducible": True}   # kill-switch halt_flat payload
_PLAIN = {"tradeid": "all"}                                # regular operator force_exit


class _Client:
    def __init__(self, *, with_ensure=True):
        self.calls: list = []
        if not with_ensure:
            # Older nui_client predating the helper: shadow with None so the
            # dispatch's ``callable(getattr(...))`` guard skips it.
            self.ensure_reducible_for_force_exit = None

    def resolve_force_exit_targets(self, payload):
        return ["S8-ELLIOT-BCHUSDT-PERP-1-LONG"]

    def set_command_targets(self, command_id, targets):
        self.calls.append(("set_targets", list(targets)))

    def ensure_reducible_for_force_exit(self):
        self.calls.append(("ensure_reducible",))

    def submit_force_exit(self, payload, command_id):
        self.calls.append(("submit", command_id))
        return 1


def test_flagged_ensure_reducible_runs_immediately_before_submit():
    c = _Client()
    _execute_force_exit(c, log, command_id=7, payload=_FLAGGED, force_exit_handler=None)
    kinds = [k[0] for k in c.calls]
    assert "ensure_reducible" in kinds, "kill-switch force_exit must ensure a reducible state"
    assert "submit" in kinds
    # Ordered: the state nudge happens before the close submit (race-free).
    assert kinds.index("ensure_reducible") < kinds.index("submit")


def test_unflagged_force_exit_never_un_halts():
    """R2-F1: a regular operator force_exit (no ensure_reducible flag) must NOT call
    ensure_reducible — it must never un-HALT a strategy halted by the autonomous
    breaker. The close still submits (denied by the engine if HALTED — pre-existing)."""
    c = _Client()
    _execute_force_exit(c, log, command_id=8, payload=_PLAIN, force_exit_handler=None)
    kinds = [k[0] for k in c.calls]
    assert "ensure_reducible" not in kinds, "an un-flagged force_exit must never un-HALT"
    assert "submit" in kinds, "the close is still submitted (engine decides if it's allowed)"


def test_non_bool_truthy_flag_does_not_un_halt():
    """Defense-in-depth (R3 attack-5): only the bool ``True`` triggers the un-HALT
    (``is True``), so a stray truthy non-bool (e.g. a string that slipped through) is
    ignored rather than silently un-halting the strategy."""
    c = _Client()
    _execute_force_exit(c, log, command_id=12,
                        payload={"tradeid": "all", "ensure_reducible": "true"},
                        force_exit_handler=None)
    assert "ensure_reducible" not in [k[0] for k in c.calls]


def test_flagged_ensure_reducible_runs_before_a_custom_handler_too():
    """S6/S11 pass a custom force_exit_handler; the (flagged) ensure-state must still
    run before it."""
    c = _Client()
    handler_calls: list = []

    def custom_handler(payload, command_id):
        handler_calls.append(command_id)
        return 1

    _execute_force_exit(c, log, command_id=9, payload=_FLAGGED, force_exit_handler=custom_handler)
    assert ("ensure_reducible",) in c.calls
    assert handler_calls == [9]


def test_missing_helper_does_not_break_flagged_close():
    """A nui_client that predates the helper (no ensure_reducible_for_force_exit) must
    still submit the close even with the flag set — the call is getattr-guarded."""
    c = _Client(with_ensure=False)
    _execute_force_exit(c, log, command_id=11, payload=_FLAGGED, force_exit_handler=None)
    assert ("submit", 11) in c.calls
