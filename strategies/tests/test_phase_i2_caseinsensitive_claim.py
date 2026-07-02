"""Phase I (I-2) — case-insensitive bridge command-claim regression guard.

The NUIBridgeActor force_exit/kill_switch claim is the ONLY claimer of those
verbs; the SDK daemon EXCLUDES them. That partition is correct only if the claim
is case-insensitive — an un-normalized 'FORCE_EXIT' row must (a) be CLAIMED by the
bridge, (b) be LEASE-FREE (a 120s lease → reaper re-queue → DOUBLE force_exit),
and (c) DISPATCH down the force_exit branch (not the kill_switch else branch).
This guards all three against a case-sensitivity regression (the 2026-06-21
"no handler registered" fleet-wide flatten failure).

Text/AST guard: the claim logic is SQL embedded in Python; the behavioural proof
is the I-2c live re-prove (Halt+Flat + autonomous flatten on every strategy).
"""
from __future__ import annotations

import os
import re

_BRIDGE = os.path.join(
    os.path.dirname(__file__), "..", "shared", "nui_bridge_actor.py"
)


def _src() -> str:
    with open(_BRIDGE, "r", encoding="utf-8") as fh:
        return fh.read()


def test_claim_where_is_case_insensitive():
    src = _src()
    assert "lower(command) IN ('kill_switch', 'force_exit')" in src, \
        "bridge claim WHERE must use lower(command) IN (...) (I-2)"
    # And the pre-fix case-sensitive form must be gone.
    assert "AND command IN ('kill_switch', 'force_exit')" not in src


def test_lease_case_is_case_insensitive():
    # Lease-free decision must also be case-insensitive or an un-normalized
    # FORCE_EXIT gets a 120s lease → lease-reaper re-queue → double force_exit.
    src = _src()
    assert "lower(command) = 'force_exit'" in src
    assert re.search(r"CASE WHEN command = 'force_exit'", src) is None


def test_dispatch_normalizes_command_to_lower():
    # The Python `command == "force_exit"` dispatch branch requires the verb be
    # lowercased at fetch.
    src = _src()
    assert "str(row[1]).lower()" in src


def test_recon_adopt_claim_is_case_insensitive():
    # I-2 R1/C2: symmetry with the SDK daemon's case-insensitive exclusion, else
    # an un-normalized RECON_ADOPT is claimed by neither consumer → orphaned.
    src = _src()
    assert "lower(command) = 'recon_adopt'" in src
    assert "AND command = 'recon_adopt'" not in src


_PROJ = os.path.join(os.path.dirname(__file__), "..", "shared", "command_projection.py")


def test_force_exit_completion_is_case_insensitive():
    # I-2 R1/C1: the completion authority must match force_exit case-insensitively,
    # else an uppercase claimed row is orphaned (position-path) or false-completed
    # on the first leg of a close-all (order-path multi-target demote).
    with open(_PROJ, encoding="utf-8") as fh:
        proj = fh.read()
    assert "lower(command) = 'force_exit'" in proj            # position-path completer
    assert 'str(command).lower() == "force_exit"' in proj      # order-path multi-target demote
    assert "WHERE command = 'force_exit' " not in proj
