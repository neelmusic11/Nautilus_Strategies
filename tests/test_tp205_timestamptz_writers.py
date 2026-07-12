"""T-P2-05 regression — NS-side writers must not bind float-epoch into the
timestamptz columns that migration 005 converted.

Background
----------
Migration 005 (``NT-V3/alembic/versions/005_timestamp_convention.py``) converted
13 float-epoch (``DOUBLE PRECISION`` Unix-seconds) columns to ``timestamptz`` —
including ``nui_commands.{lease_expires_ts,acked_at,completed_at,issued_at}`` and
``metadata.updated_at``. The migration laundered the NT-V3-side writers but MISSED
the strategy-side writers in this repo (``NUIBridgeActor`` + friends), which kept
binding ``EXTRACT(EPOCH FROM now())`` / Python ``time.time()``. Postgres rejects a
numeric bind into a ``timestamptz`` column, so ``recon_adopt`` and the
``nui_commands`` claim/complete polls aborted every cycle → reconciliation and
operator commands went dead fleet-wide (2026-07-12 incident).

Two gates
---------
1. ``test_no_epoch_bind_into_timestamptz_column`` — a fast, always-on *reintroduction
   lint*: it fails if any of the fixed writer statements assigns a known timestamptz
   column from an ``EXTRACT(EPOCH ...)`` expression. This is deliberately a source
   check (not a behavioural assertion) — its only job is to stop the exact regression
   from silently coming back in a future refactor. The carve-out ``nui_audit_log.ts``
   (which stays ``double precision`` by design) is explicitly excluded.
2. ``test_claim_and_complete_against_live_timestamptz_schema`` — the behavioural
   proof: against a reachable Postgres carrying the migrated schema, run the real
   claim + completion SQL in a rolled-back transaction and assert it succeeds. Skips
   (loudly, with reason) when no DSN is reachable — it is an integration check, not a
   CI acceptance gate; the always-on gate #1 is what protects CI.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]

# Columns migration 005 converted to timestamptz (the ones written from this repo).
_TZ_COLUMNS = (
    "lease_expires_ts",
    "acked_at",
    "completed_at",
    "issued_at",
    "updated_at",
    "last_heartbeat",
    "last_data_ts",
    "registered_at",
    "peak_seeded_at",
)

# Files that carry the fixed writers.
_WRITER_FILES = (
    "strategies/shared/nui_bridge_actor.py",
    "strategies/shared/circuit_breaker.py",
    "strategies/shared/command_projection.py",
    "strategies/run.py",
)

# `<tzcol> =` opening an assignment (SET or ON CONFLICT ... = ).
_TZ_ASSIGN = re.compile(r"\b(" + "|".join(_TZ_COLUMNS) + r")\b\s*=(?!=)")
# Two regression forms on the assignment's right-hand side:
#   1. an EXTRACT(EPOCH ...) numeric expression (the SQL-literal form), or
#   2. a raw %s / %(name)s param bind NOT wrapped in to_timestamp( — the
#      param-bind form (e.g. re-binding a raw time.time() float, the exact
#      shape of the original incident). now()/interval expressions have no
#      param and are fine.
_EPOCH_EXPR = re.compile(r"EXTRACT\s*\(\s*EPOCH", re.IGNORECASE)
_PARAM_BIND = re.compile(r"%\(?\w*\)?s")


def test_no_epoch_bind_into_timestamptz_column():
    offenders: list[str] = []
    for rel in _WRITER_FILES:
        path = _ROOT / rel
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not _TZ_ASSIGN.search(line):
                continue
            rhs = line.split("=", 1)[1]
            wrapped = "to_timestamp(" in rhs
            if _EPOCH_EXPR.search(rhs) or (_PARAM_BIND.search(rhs) and not wrapped):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "T-P2-05 regression — float-epoch bound into a timestamptz column "
        "(use now() / to_timestamp(<epoch>) instead):\n" + "\n".join(offenders)
    )


def test_audit_log_ts_carveout_preserved():
    # nui_audit_log.ts intentionally STAYS double precision (folded into the
    # audit-hash-chain). Its EXTRACT(EPOCH FROM now()) default must remain — this
    # asserts we did not "fix" the carve-out by mistake.
    src = (_ROOT / "strategies/shared/command_projection.py").read_text(encoding="utf-8")
    assert "INSERT INTO nui_audit_log" in src
    assert "EXTRACT(EPOCH FROM now())" in src, (
        "nui_audit_log.ts carve-out (float epoch) was removed — it must stay "
        "double precision for verify_audit_chain()"
    )


def _reachable_dsn() -> str | None:
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        return resolve_dsn_or_none("trading_ops") or None
    except Exception:
        return None


def test_claim_and_complete_against_live_timestamptz_schema():
    dsn = _reachable_dsn()
    if not dsn:
        pytest.skip("no trading_ops DSN reachable — integration check, gate #1 covers CI")
    try:
        import psycopg2
    except Exception:  # pragma: no cover
        pytest.skip("psycopg2 unavailable")

    conn = psycopg2.connect(dsn, connect_timeout=5)
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            # Anchor to any existing strategy_id (FK to strategies).
            cur.execute("SELECT strategy_id FROM strategies LIMIT 1")
            row = cur.fetchone()
            if not row:
                pytest.skip("no strategies rows to anchor the FK")
            sid = row[0]

            cur.execute(
                "INSERT INTO nui_commands "
                "(strategy_id, command, issued_at, status, retry_count, lifecycle_state) "
                "VALUES (%s, 'recon_adopt', now(), 'pending', 0, 'requested')",
                (sid,),
            )
            # FIXED claim — the statement that used to throw pre-fix.
            cur.execute(
                "UPDATE nui_commands "
                "   SET status='processing', lifecycle_state='claimed', "
                "       lease_expires_ts = now() + interval '120 seconds', "
                "       acked_at = now() "
                " WHERE strategy_id=%s AND lower(command)='recon_adopt' AND status='pending' "
                " RETURNING round(extract(epoch FROM (lease_expires_ts - now())))",
                (sid,),
            )
            claimed = cur.fetchone()
            assert claimed is not None, "claim UPDATE matched no row"
            assert 100 <= claimed[0] <= 130, f"lease not ~120s: {claimed[0]}"

            # FIXED completion.
            cur.execute(
                "UPDATE nui_commands "
                "   SET status='done', lifecycle_state='completed', "
                "       completed_at = now(), "
                "       acked_at = COALESCE(acked_at, now()) "
                " WHERE strategy_id=%s AND lower(command)='recon_adopt' AND status='processing' "
                " RETURNING completed_at IS NOT NULL",
                (sid,),
            )
            done = cur.fetchone()
            assert done is not None and done[0] is True
    finally:
        conn.rollback()  # never persist the test rows
        conn.close()
