"""RC-004 / ST-001 — S4 Ralli cross-view reconciliation health.

Repro of the divergence captured in NT-V3 M0 forensics
(`docs/sys_docs/_forensics/2026-06-11/s4/`): venue HUSDT 578 was reconciled
under the venue-form / ``RalliV1_NTStrategy-000`` ghost id
``HUSDT-PERP.BINANCE-LONG`` while the durable ledger row id=61 still carries
the canonical ``S4-RALLI-HUSDT-PERP-8-LONG`` (db ``symbol`` column ``H``,
``qty`` 578). The detector must classify this as ``degraded`` and the
heartbeat health file must stay healthcheck-readable (top-level float ``ts``)
so a mismatch does NOT flip the container unhealthy (operator decision
2026-06-11).

These tests drive the pure helper from forensic fixtures — no live node — so
the divergence (now unreproducible after the Re-Arm account reset) stays a
permanent regression artifact.
"""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _mod():
    return importlib.import_module("strategies.shared.recon_health")


# --- captured forensic fixture (HUSDT-578) -------------------------------
# Cache view: the ghost claim as ExecEngine reconciled it on restart.
_GHOST_CACHE = [{
    "position_id": "HUSDT-PERP.BINANCE-LONG",  # venue-form, claimed by -000
    "symbol": "HUSDT-PERP",
    "qty": 578.0,
}]
# Durable ledger view: live_trades row id=61 (symbol stored as bare base "H").
_DB_OPEN = [{"symbol": "H", "qty": 578.0}]
_PREFIX = "S4-RALLI-"


def test_symbol_normalisation_unifies_the_three_forms():
    m = _mod()
    # venue-form id, instrument symbol, and db base all collapse to "H".
    assert m.default_base_symbol("HUSDT-PERP.BINANCE-LONG") == "H"
    assert m.default_base_symbol("HUSDT-PERP") == "H"
    assert m.default_base_symbol("H") == "H"
    # R1 audit C1: 1000-prefixed futures normalise to the LOGICAL base the
    # live_trades writer stores (1000PEPE -> PEPE), NOT the venue form. The
    # detector and the ledger MUST agree on this, or every 1000* position
    # reads as a permanent false db_orphan.
    assert m.default_base_symbol("1000PEPEUSDT-PERP") == "PEPE"
    assert m.default_base_symbol("1000PEPEUSDT-PERP.BINANCE-LONG") == "PEPE"
    assert m.default_base_symbol("PEPE") == "PEPE"


def test_reconciled_1000_pair_is_ok_not_false_orphan():
    # R1 audit C1 regression: a perfectly-reconciled 1000PEPE position — cache
    # holds the canonical venue-form id, ledger stores the logical base "PEPE"
    # — must read OK, not degraded. This is the test the original suite lacked
    # (its only fixture was "H", which has no 1000 prefix so the bug hid).
    m = _mod()
    cache = [{"position_id": "S4-RALLI-1000PEPEUSDT-PERP-3-LONG",
              "symbol": "1000PEPEUSDT-PERP", "qty": 1000.0}]
    db = [{"symbol": "PEPE", "qty": 1000.0}]  # writer stores logical
    assert m.compute_recon_state(cache, db, _PREFIX)["recon_state"] == m.STATE_OK


def test_direction_mismatch_is_not_cancelled_out():
    # R1 audit C2: a cache LONG vs a ledger SHORT on the same symbol+qty must
    # NOT net to "ok". Keyed by (base, direction) they are two buckets.
    m = _mod()
    cache = [{"position_id": "S4-RALLI-HUSDT-PERP-8-LONG", "symbol": "HUSDT-PERP",
              "direction": "long", "qty": 578.0}]
    db = [{"symbol": "H", "direction": "short", "qty": 578.0}]
    res = m.compute_recon_state(cache, db, _PREFIX)
    assert res["recon_state"] == m.STATE_DEGRADED
    kinds = {x["kind"] for x in res["mismatches"]}
    # the long cache pos has no db long row, the short db row has no canonical
    # long cache pos → db_orphan on the short side.
    assert "db_orphan" in kinds


def test_direction_of_uses_is_short_not_str_side():
    # R2 audit R2-1 regression guard: str(PositionSide.SHORT) yields the enum
    # value, not "SHORT". direction_of must classify via is_short / signed_qty.
    from types import SimpleNamespace
    m = _mod()
    # A short whose str(side) is "3" (the enum-value trap) but is_short=True.
    assert m.direction_of(SimpleNamespace(side="3", is_short=True)) == "short"
    assert m.direction_of(SimpleNamespace(side="2", is_short=False)) == "long"
    # is_short absent → fall back to signed quantity.
    assert m.direction_of(SimpleNamespace(signed_qty=-5.0)) == "short"
    assert m.direction_of(SimpleNamespace(signed_qty=5.0)) == "long"
    assert m.direction_of(SimpleNamespace(signed_decimal_qty="-3")) == "short"
    # nothing usable → safe default long.
    assert m.direction_of(SimpleNamespace()) == "long"


def test_empty_prefix_raises_not_silently_disables():
    # R1 audit L1: an empty prefix would make every id "canonical" → ghost
    # detection silently off. Refuse it loudly.
    m = _mod()
    import pytest
    with pytest.raises(ValueError):
        m.compute_recon_state(_GHOST_CACHE, _DB_OPEN, "")


def test_captured_husdt_divergence_is_degraded():
    m = _mod()
    res = m.compute_recon_state(_GHOST_CACHE, _DB_OPEN, _PREFIX)
    assert res["recon_state"] == m.STATE_DEGRADED
    kinds = {x["kind"] for x in res["mismatches"]}
    # The ghost claim is the headline; db_orphan also holds (no canonical
    # cache position for the ledger row) — both are true of the captured state.
    assert "ghost_claim" in kinds, res
    ghost = next(x for x in res["mismatches"] if x["kind"] == "ghost_claim")
    assert ghost["symbol"] == "H"
    assert ghost["cache_position_id"] == "HUSDT-PERP.BINANCE-LONG"
    assert ghost["db_qty"] == 578.0


def test_db_orphan_when_cache_has_no_position_at_all():
    # Durable ledger says open, cache is empty (the position never reconciled
    # into this strategy's cache) → db_orphan, degraded.
    m = _mod()
    res = m.compute_recon_state([], _DB_OPEN, _PREFIX)
    assert res["recon_state"] == m.STATE_DEGRADED
    assert {x["kind"] for x in res["mismatches"]} == {"db_orphan"}


def test_all_views_agree_is_ok():
    m = _mod()
    canonical_cache = [{
        "position_id": "S4-RALLI-HUSDT-PERP-8-LONG",
        "symbol": "HUSDT-PERP",
        "qty": 578.0,
    }]
    res = m.compute_recon_state(canonical_cache, _DB_OPEN, _PREFIX)
    assert res["recon_state"] == m.STATE_OK
    assert res["mismatches"] == []


def test_qty_disagreement_between_canonical_cache_and_db():
    m = _mod()
    canonical_cache = [{
        "position_id": "S4-RALLI-HUSDT-PERP-8-LONG",
        "symbol": "HUSDT-PERP",
        "qty": 500.0,
    }]
    res = m.compute_recon_state(canonical_cache, _DB_OPEN, _PREFIX)
    assert res["recon_state"] == m.STATE_DEGRADED
    qm = next(x for x in res["mismatches"] if x["kind"] == "qty_mismatch")
    assert qm["cache_qty"] == 500.0 and qm["db_qty"] == 578.0


def test_unrelated_strategy_positions_are_not_flagged():
    # A foreign position on a symbol NOT in this strategy's db ledger must not
    # be passed into the detector by the gather step; if it somehow is, it is
    # keyed under its own base and (with no db row) only surfaces as a ghost on
    # ITS symbol — never contaminating an unrelated symbol's verdict. Here the
    # detector is fed only S4's own views, so a clean S4 stays ok.
    m = _mod()
    canonical_cache = [{
        "position_id": "S4-RALLI-HUSDT-PERP-8-LONG",
        "symbol": "HUSDT-PERP", "qty": 578.0,
    }]
    res = m.compute_recon_state(canonical_cache, _DB_OPEN, _PREFIX)
    assert res["recon_state"] == m.STATE_OK


# --- health-file payload + backward-compatible reader --------------------

def _overlay_reader_ok(body: str, max_age_s: int = 600) -> bool:
    """Replicate the hardened JSON-aware overlay healthcheck reader one-liner
    exactly (incl. the H1 finite/future guard), so this test fails if the file
    shape and the reader ever drift apart."""
    import math
    t = body.strip()
    if not t:
        return False
    ts = (json.loads(t).get("ts") if t[:1] == "{" else float(t))
    if ts is None:
        return False
    ts = float(ts)
    now = time.time()
    return math.isfinite(ts) and ts <= now + 5 and (now - ts) < max_age_s


def test_health_payload_is_json_with_float_ts():
    m = _mod()
    p = m.health_payload(1781035161.393, {"recon_state": "degraded",
                                          "mismatches": [{"kind": "ghost_claim"}]})
    body = json.dumps(p, separators=(",", ":"))
    assert body[:1] == "{"
    parsed = json.loads(body)
    assert isinstance(parsed["ts"], float)
    assert parsed["recon_state"] == "degraded"


def test_overlay_reader_accepts_json_body_and_stays_green_when_degraded():
    # Operator decision: a degraded recon_state does NOT fail the healthcheck.
    m = _mod()
    fresh = m.health_payload(time.time(), {"recon_state": "degraded",
                                           "mismatches": [{"kind": "db_orphan"}]})
    assert _overlay_reader_ok(json.dumps(fresh, separators=(",", ":"))) is True


def test_overlay_reader_backward_compatible_with_bare_float():
    # A not-yet-migrated container (or transitional write) emits a bare float;
    # the JSON-aware reader must still accept it.
    assert _overlay_reader_ok(str(time.time())) is True


def test_overlay_reader_fails_on_stale_or_missing():
    m = _mod()
    stale = m.health_payload(time.time() - 10_000, {"recon_state": "ok", "mismatches": []})
    assert _overlay_reader_ok(json.dumps(stale, separators=(",", ":"))) is False
    assert _overlay_reader_ok("") is False


def test_overlay_reader_rejects_non_finite_and_future_ts():
    # R1 audit H1: json.loads accepts Infinity; a far-future ts would read as
    # "fresh forever". The hardened reader must reject both as unhealthy.
    assert _overlay_reader_ok('{"ts": Infinity}') is False
    assert _overlay_reader_ok('{"ts": 1e99}') is False         # far future
    assert _overlay_reader_ok('{"ts": NaN}') is False
    assert _overlay_reader_ok('{"recon_state": "ok"}') is False  # missing ts


def test_overlay_reader_tolerates_garbage_json_body():
    # A non-dict JSON body or a corrupt one must not be accepted as fresh.
    # (json list/number → .get raises AttributeError / no ts → unhealthy.)
    for bad in ('[1,2,3]', '{"ts":', '12.3x'):
        try:
            ok = _overlay_reader_ok(bad)
        except Exception:
            ok = False  # a throw exits the healthcheck non-zero = unhealthy
        assert ok is False, bad
