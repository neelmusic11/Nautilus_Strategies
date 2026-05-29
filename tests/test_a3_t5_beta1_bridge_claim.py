"""A3.T5-β.1 bridge regression gates — claim filter + Python-side lease_id.

Locks in the contract introduced by ``PR_STACK_REVIEW_2026_05_28.md``
findings #2 + #4. Source-grep over ``strategies/shared/nui_bridge_actor.py``;
no PG container required so this runs anywhere.

The matching NT-V3 SDK side ships in
``tests/test_a3_t5_beta1_claim_partition.py`` over there. The two test files
together describe a single invariant: bridge OWNS kill_switch only; SDK OWNS
force_exit + everything else; recon_adopt is bridge-only.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE = REPO_ROOT / "strategies" / "shared" / "nui_bridge_actor.py"


def _bridge_claim_sql_block() -> str:
    """Return the SQL string literal inside ``_poll_pending_nui_commands``
    that mints the lease + claims rows. Bounded narrowly so the assertions
    can't drift if someone refactors but moves the SQL elsewhere."""
    text = BRIDGE.read_text()
    fn_start = text.find("def _poll_pending_nui_commands(")
    assert fn_start >= 0, "_poll_pending_nui_commands vanished — refactor broke this gate"
    # Stop at the next method definition (any `    def `) or the file's end.
    next_method = text.find("\n    def ", fn_start + 1)
    block = text[fn_start : next_method if next_method > 0 else len(text)]
    return block


def test_bridge_claim_drops_force_exit():
    """β.1 finding #2: bridge claim filter must NOT include 'force_exit'.

    Bridge handler for force_exit was ACK-only — no order close. The
    strategy-registered _default_force_exit callback (dispatched by SDK)
    is the real implementation. Bridge owns ONLY kill_switch from β.1 on.
    """
    block = _bridge_claim_sql_block()
    # Find the WHERE ... command ... AND status = 'pending' filter.
    # Two acceptable forms:
    #   command = 'kill_switch' (β.1 — single-verb post-fix)
    #   command IN ('kill_switch', ...)  (allowed only if force_exit is absent)
    command_filter = re.search(
        r"command\s*(=|IN)\s*([^A]+?)\s+AND\s+status\s*=\s*['\"]pending['\"]",
        block,
        re.IGNORECASE | re.DOTALL,
    )
    assert command_filter, (
        "bridge claim WHERE clause shape changed — could not locate the "
        "command filter for the regression assertion"
    )
    filter_value = command_filter.group(2).lower()
    assert "force_exit" not in filter_value, (
        f"β.1 finding #2 broken — bridge claim must NOT include "
        f"'force_exit' (SDK is sole claimer); got filter: {filter_value!r}"
    )
    assert "kill_switch" in filter_value, (
        f"β.1 invariant — bridge claim must still include 'kill_switch'; "
        f"got filter: {filter_value!r}"
    )


def test_bridge_claim_does_not_use_gen_random_uuid():
    """β.1 finding #4: lease_id mint must be Python-side (uuid.uuid4().hex[:16]).

    The previous SQL-side `gen_random_uuid()` call depends on pgcrypto for
    PG < 13 (PG 16 has it in core). Any prod cluster predating init 35
    (which CREATE EXTENSION'd pgcrypto) on PG ≤ 12 silently breaks the
    claim path — every kill_switch is dropped until the bridge reconnects.

    Note: strip Python comments before grepping — the explanatory comment
    that documents the β.1 fix mentions ``gen_random_uuid`` by name, so a
    naive substring check has a false-positive on its own commit message.
    """
    block = _bridge_claim_sql_block()
    # Drop full-line `# ...` and trailing `... # ...` comments. Triple-string
    # docstrings are safe because no docstring on this method mentions
    # gen_random_uuid (verified during β.1 review).
    code_only = "\n".join(
        re.sub(r"#.*$", "", line) for line in block.splitlines()
    )
    assert "gen_random_uuid" not in code_only, (
        "β.1 finding #4 broken — bridge claim uses SQL-side gen_random_uuid; "
        "must mint Python-side via uuid.uuid4().hex[:16] for prod-cluster "
        "compatibility"
    )


def test_bridge_lease_id_uses_python_uuid():
    """β.1 finding #4 (positive): the Python mint must actually be in the
    function. uuid.uuid4().hex[:16] is the canonical pattern (matches
    nui/sdk/client.py:1145 on the NT-V3 side).
    """
    block = _bridge_claim_sql_block()
    assert re.search(r"uuid\.uuid4\(\)\.hex\[:16\]", block), (
        "β.1 finding #4 broken — bridge claim must mint lease_id via "
        "uuid.uuid4().hex[:16] (Python-side, matches SDK pattern)"
    )


def test_bridge_lease_passed_as_bound_param():
    """β.1 finding #4: the Python-minted lease_id must be passed as a
    psycopg2 bound parameter (``%s``), not interpolated into the SQL
    string (which would re-introduce an injection surface and disable
    PG's plan cache).
    """
    block = _bridge_claim_sql_block()
    # The UPDATE clause should set lease_id to %s (not a string literal).
    assert re.search(
        r"lease_id\s*=\s*%s",
        block,
    ), (
        "β.1 finding #4 broken — lease_id must be a bound parameter "
        "(`lease_id = %s`) on the UPDATE SET clause"
    )


def test_bridge_claim_still_atomic_update_returning():
    """β.1 invariant preserved from β: the claim must still be a single
    UPDATE…RETURNING (atomic against any concurrent claim attempt).
    Splitting into SELECT + UPDATE would re-introduce the race the β
    lease mechanism was designed to prevent.
    """
    block = _bridge_claim_sql_block()
    assert re.search(
        r"UPDATE\s+nui_commands.*?RETURNING\s+id,\s*command",
        block,
        re.IGNORECASE | re.DOTALL,
    ), (
        "β.1 regression — bridge claim must remain a single atomic "
        "UPDATE…RETURNING (not SELECT-then-UPDATE)"
    )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
