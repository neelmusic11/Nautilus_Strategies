"""SCH-010 — the bridge funding-adjustment writer must be idempotent (ON CONFLICT).

PG Audit 01 SCH-010 (NT-V3 init/44_funding_adjustments_unique.sql): a UNIQUE
index now guards funding_adjustments on the natural event identity
(position_id, ts_event, adjustment_type). `_insert_funding_adjustment` in
nui_bridge_actor.py was a plain INSERT, so a bridge reconnect/replay of the same
PositionAdjusted event appended a duplicate that double-counted funding PnL.
Once the index exists a plain duplicate INSERT RAISES (unique_violation); the
writer MUST use `ON CONFLICT (...) DO NOTHING` so a true replay is discarded.

This source-level gate catches a regression to insert-only and pins the exact
conflict key to the migration's index. The behavioural proof (real postgres,
duplicate INSERT collapses to one row) lives in NT-V3
tests/test_f008_sch010_funding_unique.py. Deploy coupling (writer + index must
go live together, rule 10) is documented in the method + the migration header.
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


def test_funding_writer_inserts_on_conflict_do_nothing():
    src = BRIDGE.read_text(encoding="utf-8")
    body = _method_body(src, "def _insert_funding_adjustment(")
    assert "INSERT INTO funding_adjustments" in body
    # Conflict key MUST match NT-V3 init/44's unique index EXACTLY (4 columns
    # incl. event_id), else the ON CONFLICT inference fails at runtime
    # ("no matching constraint").
    assert (
        "ON CONFLICT (position_id, ts_event, adjustment_type, event_id) DO NOTHING"
        in body
    ), "funding writer must be idempotent on the SCH-010 4-column key (incl. event_id)."
    # event_id must be in the INSERT column list + params, sourced from the event.
    assert "event_id" in body
    assert '"event_id": str(event.id)' in src, "handler must pass the event UUID"


def test_funding_writer_documents_deploy_coupling():
    """The writer cannot ship before the index exists — the method must say so,
    so a future deploy does not break funding inserts (rule 10 cross-repo atomic)."""
    src = BRIDGE.read_text(encoding="utf-8")
    body = _method_body(src, "def _insert_funding_adjustment(")
    assert "DEPLOY-COUPLED" in body and "init/44" in body


def test_startup_guard_present_and_skips_when_index_missing():
    """The bridge must verify the unique index on connect and, if missing, skip
    funding writes loudly instead of reconnect-looping on every ON CONFLICT."""
    src = BRIDGE.read_text(encoding="utf-8")
    # guard method exists, queries for the index, logs ERROR on miss
    guard = _method_body(src, "def _verify_funding_unique_index(")
    assert "uniq_funding_adj_position_ts_type_event" in guard
    assert "SCH010_INDEX_MISSING" in guard and "self.log.error" in guard
    # called on connect
    assert "self._verify_funding_unique_index()" in src
    # writer honors the flag (skip, not error-loop)
    wbody = _method_body(src, "def _insert_funding_adjustment(")
    assert "if not self._funding_unique_index_ok:" in wbody
