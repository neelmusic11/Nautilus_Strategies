"""Gates for the shared command-lifecycle installer/dispatcher (Phase 15 M-CL3 3d).

Pure-logic + control-flow, no NT-core / no DB / no docker. Proves the §6b contract:
 * subscribe to commands.exec.{NUI strategy_id} (NOT self.id), exactly once;
 * malformed messages → no order submission, failed/audit with evidence;
 * already-flat → completed (already_flat), no submit;
 * tagged-order submit → NO terminal written here (projection owns completion);
 * target-persist failure / submit error / zero-submitted → manual_action, never silent;
 * unsupported command → failed(stage=unsupported_command), never dropped.
"""
from __future__ import annotations

import pytest

from strategies.shared.command_lifecycle import (
    MalformedCommand,
    _validate_message,
    install_command_lifecycle,
    make_dispatcher,
)


# ── fakes ─────────────────────────────────────────────────────────────────────
class _FakeLog:
    def __init__(self):
        self.msgs = []

    def _rec(self, lvl, m):
        self.msgs.append((lvl, m))

    def info(self, m, *a, **k):
        self._rec("info", m)

    def warning(self, m, *a, **k):
        self._rec("warning", m)

    def debug(self, m, *a, **k):
        self._rec("debug", m)

    def error(self, m, *a, **k):
        self._rec("error", m)


class _FakeNui:
    def __init__(self, *, strategy_id="ns4dca", targets=None, targets_exc=None,
                 set_targets_exc=None, submit_result=1, submit_exc=None,
                 inflight=False):
        self.strategy_id = strategy_id
        self._targets = targets if targets is not None else ["P-1"]
        self._targets_exc = targets_exc
        self._set_targets_exc = set_targets_exc
        self._submit_result = submit_result
        self._submit_exc = submit_exc
        self._inflight = inflight
        self.calls = []  # ordered method log

    def has_earlier_inflight_force_exit(self, command_id, targets):
        # not logged to .calls so existing call-order assertions are unperturbed;
        # the dedup test asserts the finalize outcome instead.
        return self._inflight

    def resolve_force_exit_targets(self, payload):
        self.calls.append(("resolve", payload))
        if self._targets_exc:
            raise self._targets_exc
        return list(self._targets)

    def set_command_targets(self, command_id, target_position_ids):
        self.calls.append(("set_targets", command_id, list(target_position_ids)))
        if self._set_targets_exc:
            raise self._set_targets_exc

    def submit_force_exit(self, payload, command_id):
        self.calls.append(("submit", command_id, payload))
        if self._submit_exc:
            raise self._submit_exc
        return self._submit_result

    def finalize_untracked_command(self, command_id, **kwargs):
        self.calls.append(("finalize", command_id, kwargs))

    def audit_command_event(self, command_id, action, *, result, detail):
        self.calls.append(("audit", command_id, action, result, detail))


def _kinds(nui):
    return [c[0] for c in nui.calls]


def _finalize_kwargs(nui):
    for c in nui.calls:
        if c[0] == "finalize":
            return c[2]
    return None


def _dispatch(nui, msg):
    make_dispatcher(nui, _FakeLog())(msg)


# ── _validate_message ──────────────────────────────────────────────────────────
def test_validate_ok():
    assert _validate_message({"command_id": 7, "command": "force_exit", "payload": {"tradeid": "all"}}) == (
        7, "force_exit", {"tradeid": "all"})


def test_validate_int_string_command_id():
    assert _validate_message({"command_id": "42", "command": "force_exit"})[0] == 42


@pytest.mark.parametrize("msg", [
    "notadict",
    {"command": "force_exit"},                       # missing command_id
    {"command_id": None, "command": "force_exit"},
    {"command_id": True, "command": "force_exit"},    # bool is not a valid id
    {"command_id": "abc", "command": "force_exit"},
    {"command_id": 1},                                # missing command
    {"command_id": 1, "command": ""},
    {"command_id": 1, "command": "FORCE_EXIT"},       # non-canonical case
    {"command_id": 1, "command": "force_exit", "payload": [1, 2]},  # payload not dict
])
def test_validate_rejects(msg):
    with pytest.raises(MalformedCommand):
        _validate_message(msg)


# ── force_exit happy path: submit → NO terminal (projection owns) ───────────────
def test_force_exit_submits_tagged_and_does_not_finalize():
    nui = _FakeNui(targets=["P-1", "P-2"], submit_result=2)
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {"tradeid": "all"}})
    assert _kinds(nui) == ["resolve", "set_targets", "submit"]   # NO finalize
    # targets persisted before submit
    assert nui.calls[1] == ("set_targets", 9, ["P-1", "P-2"])


# ── A3 idempotency: an earlier in-flight force_exit → no-op (deduplicated) ───────
def test_force_exit_dedup_when_earlier_inflight():
    nui = _FakeNui(targets=["P-1", "P-2"], inflight=True)
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {"tradeid": "all"}})
    # targets resolved + persisted, then deduped → finalize, NO submit.
    assert _kinds(nui) == ["resolve", "set_targets", "finalize"]
    fk = _finalize_kwargs(nui)
    assert fk["lifecycle_state"] == "completed"
    assert fk["evidence"]["deduplicated"] is True


def test_force_exit_no_dedup_when_not_inflight_submits():
    nui = _FakeNui(targets=["P-1"], inflight=False, submit_result=1)
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {"tradeid": 5}})
    assert _kinds(nui) == ["resolve", "set_targets", "submit"]   # not deduped → submits


# ── already flat → completed, no submit ─────────────────────────────────────────
def test_force_exit_already_flat_completes_without_submit():
    nui = _FakeNui(targets=[])
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {"tradeid": 5}})
    assert _kinds(nui) == ["resolve", "finalize"]   # no set_targets, no submit
    fk = _finalize_kwargs(nui)
    assert fk["lifecycle_state"] == "completed"
    assert fk["evidence"] == {"already_flat": True}


# ── malformed target (bad tradeid) → failed, no submit ──────────────────────────
def test_force_exit_malformed_target_fails():
    nui = _FakeNui(targets_exc=ValueError("tradeid 'abc' is not numeric"))
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {"tradeid": "abc"}})
    assert _kinds(nui) == ["resolve", "finalize"]
    fk = _finalize_kwargs(nui)
    assert fk["lifecycle_state"] == "failed"
    assert fk["failure_stage"] == "malformed_command"


# ── targets-persist failure → manual_action, no submit (no untrackable close) ───
def test_force_exit_targets_persist_failure_manual_action_no_submit():
    nui = _FakeNui(targets=["P-1"], set_targets_exc=RuntimeError("pg down"))
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {}})
    assert _kinds(nui) == ["resolve", "set_targets", "finalize"]   # NO submit
    assert _finalize_kwargs(nui)["lifecycle_state"] == "manual_action_required"


# ── submit raises → manual_action (may have in-flight orders) ───────────────────
def test_force_exit_submit_raises_manual_action():
    nui = _FakeNui(targets=["P-1"], submit_exc=RuntimeError("venue err"))
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {}})
    assert _kinds(nui) == ["resolve", "set_targets", "submit", "finalize"]
    assert _finalize_kwargs(nui)["lifecycle_state"] == "manual_action_required"


# ── targets but 0 submitted → manual_action ─────────────────────────────────────
def test_force_exit_zero_submitted_manual_action():
    nui = _FakeNui(targets=["P-1"], submit_result=0)
    _dispatch(nui, {"command_id": 9, "command": "force_exit", "payload": {}})
    fk = _finalize_kwargs(nui)
    assert fk["lifecycle_state"] == "manual_action_required"
    assert fk["failure_stage"] == "no_order_submitted"


# ── malformed message with recoverable id → failed; without id → audit only ─────
def test_dispatch_malformed_with_id_finalizes_failed():
    nui = _FakeNui()
    _dispatch(nui, {"command_id": 3, "command": "FORCE_EXIT"})   # non-canonical case
    assert _kinds(nui) == ["finalize"]
    assert _finalize_kwargs(nui)["failure_stage"] == "malformed_command"


def test_dispatch_malformed_without_id_audits_only():
    nui = _FakeNui()
    _dispatch(nui, {"command": "force_exit"})   # no command_id
    assert _kinds(nui) == ["audit"]


# ── unsupported / unknown command → failed(unsupported_command), never dropped ──
@pytest.mark.parametrize("cmd", ["reduce_position", "totally_unknown"])
def test_dispatch_unsupported_command_fails(cmd):
    nui = _FakeNui()
    _dispatch(nui, {"command_id": 4, "command": cmd, "payload": {}})
    assert _kinds(nui) == ["finalize"]
    assert _finalize_kwargs(nui)["failure_stage"] == "unsupported_command"


# ── custom force_exit handler is used + receives command_id ─────────────────────
def test_custom_force_exit_handler_used():
    nui = _FakeNui(targets=["P-1"])
    seen = {}

    def handler(payload, command_id):
        seen["cid"] = command_id
        seen["payload"] = payload
        return 1

    make_dispatcher(nui, _FakeLog(), force_exit_handler=handler)(
        {"command_id": 11, "command": "force_exit", "payload": {"tradeid": 5}})
    assert seen == {"cid": 11, "payload": {"tradeid": 5}}
    assert "submit" not in _kinds(nui)   # default submit NOT used when handler given


# ── install: idempotent, correct topic (NUI id), guards ─────────────────────────
class _FakeBus:
    def __init__(self):
        self.subs = []

    def subscribe(self, *, topic, handler):
        self.subs.append((topic, handler))


class _FakeStrategy:
    def __init__(self):
        self.msgbus = _FakeBus()
        self.log = _FakeLog()
        self.id = "Newstrategy4dcaCTL_NTStrategy-000"   # NT id (must NOT be used)


def test_install_subscribes_to_nui_strategy_id_topic_once():
    s = _FakeStrategy()
    nui = _FakeNui(strategy_id="ns4dca")
    assert install_command_lifecycle(s, nui_client=nui) is True
    assert s.msgbus.subs[0][0] == "commands.exec.ns4dca"      # NUI id, NOT self.id
    assert "commands.exec.Newstrategy4dcaCTL_NTStrategy-000" not in [t for t, _ in s.msgbus.subs]
    # idempotent: second call does not re-subscribe
    assert install_command_lifecycle(s, nui_client=nui) is False
    assert len(s.msgbus.subs) == 1


def test_install_guards_none_client_and_missing_id():
    s = _FakeStrategy()
    assert install_command_lifecycle(s, nui_client=None) is False
    assert s.msgbus.subs == []
    s2 = _FakeStrategy()
    assert install_command_lifecycle(s2, nui_client=_FakeNui(strategy_id="")) is False
    assert s2.msgbus.subs == []
