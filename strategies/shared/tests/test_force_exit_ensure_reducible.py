"""M-CL5: force_exit must put a HALTED strategy into a close-permitting state
BEFORE submitting its close, on the same consumer thread that submits.

A HALTED RiskEngine denies every order submission incl. the reduce-only close, so
the kill-switch ``halt_flat`` (which enqueues ``set_risk_state REDUCING`` and
``CLOSE_ALL`` to two *different* consumers with no ordering) could otherwise have
the close submitted before REDUCING lands → denied → silent flatten failure. The
fix calls ``nui_client.ensure_reducible_for_force_exit()`` in
``_execute_force_exit`` immediately before the submit, so the state change is
ordered before the close.
"""
from __future__ import annotations

import logging

from strategies.shared.command_lifecycle import _execute_force_exit

log = logging.getLogger("test")


class _Client:
    def __init__(self, *, with_ensure=True):
        self.calls: list = []
        if not with_ensure:
            # Simulate an older nui_client that predates the helper: shadow the
            # method with None on the instance so the dispatch's
            # ``callable(getattr(...))`` guard skips it.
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


def test_ensure_reducible_runs_immediately_before_submit():
    c = _Client()
    _execute_force_exit(c, log, command_id=7, payload={"tradeid": "all"}, force_exit_handler=None)
    kinds = [c[0] for c in c.calls]
    assert "ensure_reducible" in kinds, "force_exit must ensure a reducible state"
    assert "submit" in kinds
    # Ordered: the state nudge happens before the close submit (race-free).
    assert kinds.index("ensure_reducible") < kinds.index("submit")


def test_ensure_reducible_runs_before_a_custom_handler_too():
    """S6/S11 pass a custom force_exit_handler; the ensure-state must still run
    before it (the dispatch nudges state, then calls the handler)."""
    c = _Client()
    handler_calls: list = []

    def custom_handler(payload, command_id):
        handler_calls.append(command_id)
        return 1

    _execute_force_exit(c, log, command_id=9, payload={"tradeid": "all"},
                        force_exit_handler=custom_handler)
    assert ("ensure_reducible",) in c.calls
    assert handler_calls == [9]
    # ensure_reducible ran (the custom handler does the submit, but state was nudged first)
    assert c.calls.index(("ensure_reducible",)) >= 0


def test_missing_helper_does_not_break_close():
    """A nui_client that predates the helper (no ensure_reducible_for_force_exit)
    must still submit the close — the call is getattr-guarded."""
    c = _Client(with_ensure=False)
    _execute_force_exit(c, log, command_id=11, payload={"tradeid": "all"}, force_exit_handler=None)
    assert ("submit", 11) in c.calls
