"""F-003 — the bridge recon_adopt poll must CLAIM atomically before dispatch.

`_poll_recon_adopt_commands` used to SELECT pending recon_adopt rows then call
`_execute_recon_adopt` with no claim at all, so a concurrent poll / restart
overlap could adopt the same unmanaged position twice. It must now claim via
`UPDATE ... WHERE status='pending' ... RETURNING` (the same shape as the
already-atomic `_poll_pending_nui_commands`) so exactly one consumer adopts.
The PG-level concurrency proof lives in NT-V3
tests/test_f003_atomic_command_claim.py.
"""
from __future__ import annotations

from pathlib import Path

BRIDGE = (
    Path(__file__).resolve().parents[1]
    / "strategies" / "shared" / "nui_bridge_actor.py"
)


def _method_body(sig: str) -> str:
    src = BRIDGE.read_text(encoding="utf-8")
    i = src.index(sig)
    nxt = src.find("\n    def ", i + len(sig))
    return src[i: nxt if nxt != -1 else len(src)]


def test_recon_adopt_poll_claims_with_update_returning():
    body = _method_body("def _poll_recon_adopt_commands(")
    assert "UPDATE nui_commands" in body, "recon_adopt poll must claim, not bare SELECT"
    assert "status = 'pending'" in body or "status='pending'" in body
    assert "RETURNING" in body
    # I-2 (2026-06-24): claim is case-insensitive via lower(command).
    assert "lower(command) = 'recon_adopt'" in body
    # The non-atomic SELECT-then-execute pattern must be gone.
    assert "SELECT id, payload" not in body, (
        "regression: recon_adopt reverted to SELECT-then-execute (double-adopt race)"
    )


def test_recon_adopt_claim_mints_a_lease_for_reaper_recovery():
    # Parity with _poll_pending_nui_commands: a per-row lease + 120s expiry so
    # the manager reaper can recover a stuck PROCESSING recon_adopt row.
    body = _method_body("def _poll_recon_adopt_commands(")
    assert "lease_id" in body and "lease_expires_ts" in body
