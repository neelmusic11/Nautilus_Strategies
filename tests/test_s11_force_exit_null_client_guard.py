"""C1 guard (2026-06-16, updated Phase 15 M-CL3 2026-06-18) — ns4dca force_exit
refuses LOUDLY on a null NUI client.

Forensics: NT-V3 docs/sys_docs/_forensics/2026-06-16/
FINDING_force_exit_bridge_silent_noop_drift.md

Phase 15 M-CL3 flow: the bridge claims force_exit and PUBLISHES it on the
in-process msgbus (`commands.exec.{sid}`); the shared command-lifecycle
subscriber invokes `_handle_force_exit_command(payload, command_id)` on the NT
loop. If the NUI client failed to initialize (null client / None), pos_dir cannot
be resolved from PG, so the handler must raise — the lifecycle then records
`manual_action_required` and the operator sees an actionable error, never a
silent no-op or a guessed direction (unsafe on spot). The handler accepts the new
`(payload, command_id)` signature; command_id is optional so the guard is reached
the same way regardless of how it is invoked.
"""
from __future__ import annotations

import pytest

from strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT import (
    Newstrategy4dcaCTL_NTStrategy,
    _NullNUIClient,
)


class _Stub:
    """force_exit guard only reads self._nui_client before raising."""
    def __init__(self, client):
        self._nui_client = client


def test_force_exit_raises_on_null_client():
    stub = _Stub(_NullNUIClient())
    with pytest.raises(RuntimeError) as exc:
        Newstrategy4dcaCTL_NTStrategy._handle_force_exit_command(
            stub, {"tradeid": "all"}, command_id=1)
    assert "NUI client not initialized" in str(exc.value)


def test_force_exit_raises_when_client_is_none():
    stub = _Stub(None)
    with pytest.raises(RuntimeError):
        Newstrategy4dcaCTL_NTStrategy._handle_force_exit_command(
            stub, {"tradeid": "all"}, command_id=1)


def test_force_exit_guard_reached_without_explicit_command_id():
    """command_id is optional — the null-client guard fires the same way when the
    handler is called positionally (back-compat) as via the lifecycle."""
    stub = _Stub(_NullNUIClient())
    with pytest.raises(RuntimeError):
        Newstrategy4dcaCTL_NTStrategy._handle_force_exit_command(stub, {"tradeid": "all"})
