"""T-P2-02a — the bridge funding-adjustment writer must be idempotent (ON CONFLICT).

v2-hardening Phase 2. `_insert_funding_adjustment` in nui_bridge_actor.py writes
one row per PositionAdjusted(FUNDING/commission) event. A bridge reconnect/replay
re-emitting the same event at the same natural identity
(position_id, ts_event, adjustment_type) must NOT double-count funding PnL — the
writer's `ON CONFLICT DO NOTHING` is the coupled half of the live UNIQUE index
`uniq_funding_adj_position_ts_type` (migration 44_funding_adjustments_unique.sql).

This source-level gate catches a regression to a plain (non-idempotent) INSERT.
The behavioural proof (real postgres, double-insert -> 1 row) lives in NT-V3
tests/test_p2_02a_funding_adjustments_idempotent.py, mirroring the F-001 split.
"""
from __future__ import annotations

from pathlib import Path

BRIDGE = (
    Path(__file__).resolve().parents[1]
    / "strategies" / "shared" / "nui_bridge_actor.py"
)


def _method_body(src: str, signature: str) -> str:
    """Return the text of a method from its `def` to the next top-level `def`."""
    i = src.index(signature)
    nxt = src.find("\n    def ", i + len(signature))
    return src[i: nxt if nxt != -1 else len(src)]


def test_funding_adjustment_writer_is_on_conflict_do_nothing():
    src = BRIDGE.read_text(encoding="utf-8")
    body = _method_body(src, "def _insert_funding_adjustment(")
    assert "INSERT INTO funding_adjustments" in body, (
        "_insert_funding_adjustment must still write funding_adjustments."
    )
    # Match the SQL region only -- NOT the docstring. The method's docstring
    # mentions "ON CONFLICT DO NOTHING" in prose BEFORE the INSERT; a regressor
    # who reverts only the SQL to a plain INSERT but leaves the docstring must
    # NOT keep this gate green (audit T-P2-02a A2). The INSERT statement is the
    # first occurrence of the table name, so slicing from it drops the docstring.
    sql = body[body.index("INSERT INTO funding_adjustments"):]
    assert "ON CONFLICT DO NOTHING" in sql, (
        "_insert_funding_adjustment's INSERT must be idempotent on the natural "
        "key (position_id, ts_event, adjustment_type) via ON CONFLICT DO NOTHING "
        "-- a plain INSERT double-counts funding PnL on bridge replay "
        "(T-P2-02a; coupled to uniq_funding_adj_position_ts_type)."
    )
    # DO NOTHING, never DO UPDATE SET: settled funding/commission amounts are
    # immutable, so the first-write value must win (migration 44 header).
    assert "DO UPDATE SET" not in sql, (
        "funding amounts are immutable once settled -- keep DO NOTHING, "
        "not DO UPDATE (T-P2-02a)."
    )
