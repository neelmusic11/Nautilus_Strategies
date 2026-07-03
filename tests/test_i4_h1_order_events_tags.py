"""I-4 H1 (NS side) — thread the canonical "safety" order tag into order_events.

The Failed Entries panel classifies a protective/exit order as SAFETY by the
"safety" tag rather than the order_type='STOP*' proxy (which missed denied
MARKET reduce-only closes — the SAHARA case). The bridge enriches each
order_events row with the cached Order's tags and writes them to the
order_events.tags column (NT-V3 migration 51).

Because that column is apply-gated, the writer SELF-HEALS across the migration
boundary: it attempts the tags-carrying INSERT and, only if the column is not
yet applied, retries once WITHOUT tags — so the order-event row is never dropped
and no stale connect-probe can silently suppress tags for the life of a
long-lived connection (the 2026-07-03 fleet-wide tag-drop bug; forensics
_forensics/2026-07-03/i4-tags-proof/RESULT.md). These behavioural tests cover:

  1. _insert_order_event — writes the tags-carrying INSERT when tags are present;
     the historical no-tags INSERT when absent; retries WITHOUT tags on a
     tags-column failure (never drops the row); reconnects only when the
     no-tags write also fails.
  2. _on_order_event — enriches row["tags"] from the cached order (incl. the
     denied-order case, which IS in the cache per NT RiskEngine._deny_order).

Structural regressions are asserted against the source text so a future edit
that re-introduces a probe gate or drops the retry fails immediately.
"""
from __future__ import annotations

import re
import sys
import types
from pathlib import Path

import pytest

SHARED = Path(__file__).resolve().parents[1] / "strategies" / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

SRC = (SHARED / "nui_bridge_actor.py").read_text(encoding="utf-8")


def _module():
    import nui_bridge_actor as m
    return m


# ── fakes ───────────────────────────────────────────────────────────────────

_OK = object()  # sentinel: this execute() call succeeds


class _FakePgError(Exception):
    """Stand-in for a psycopg2 error carrying a SQLSTATE ``pgcode``."""

    def __init__(self, msg, pgcode=None):
        super().__init__(msg)
        self.pgcode = pgcode


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._conn.calls.append((sql, params))
        self._conn.events.append("execute")
        # Per-execute outcome from the queue: _OK → succeed; a pgcode string →
        # raise _FakePgError with that SQLSTATE (e.g. "42703" UndefinedColumn,
        # "40P01" deadlock); "" → a non-psycopg error (pgcode absent).
        if self._conn.results:
            r = self._conn.results.pop(0)
            if r is not _OK:
                raise _FakePgError("boom", pgcode=(r or None))

    def fetchone(self):
        return self._conn.fetchone_result


class _FakeConn:
    def __init__(self, fetchone_result=None, results=None):
        self.calls: list = []
        self.events: list = []  # ordered "execute"/"rollback" trace
        self.fetchone_result = fetchone_result
        self.results = list(results or [])  # empty → every execute succeeds
        self.rolled_back = 0

    def cursor(self):
        return _FakeCursor(self)

    def rollback(self):
        self.rolled_back += 1
        self.events.append("rollback")


class _FakeSelf:
    """Minimal stand-in for the actor so unbound methods can be exercised."""

    def __init__(self, conn):
        self._pg_conn = conn
        self._pg_available = True
        self._order_events_tags_absent_logged = False
        self.log = types.SimpleNamespace(
            warning=lambda *a, **k: None, info=lambda *a, **k: None
        )
        self.reconnected = False

    def _reconnect_pg(self):
        self.reconnected = True


# ── 1. _insert_order_event — self-healing tags write ─────────────────────────

def _row(**over):
    base = {
        "event_type": "DENIED", "trader_id": "T", "strategy_id": "S8",
        "instrument_id": "X.BINANCE", "client_order_id": "O-1", "venue_order_id": None,
        "account_id": None, "side": "SELL", "order_type": "MARKET", "quantity": 1.0,
        "price": None, "trigger_price": None, "reason": "throttle", "last_qty": None,
        "last_px": None, "cum_qty": None, "avg_px": None, "commission": None,
        "liquidity_side": None, "reconciliation": False, "ts_event": 1, "ts_init": 1,
        "tags": ["safety"],
    }
    base.update(over)
    return base


def test_insert_writes_tags_column_when_tags_present():
    m = _module()
    conn = _FakeConn()
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row())
    assert len(conn.calls) == 1  # succeeds on the first (with-tags) attempt
    sql, params = conn.calls[-1]
    assert re.search(r"ts_init,\s*tags\)", sql), sql
    assert "%(tags)s" in sql
    assert params["tags"] == ["safety"]
    assert s.reconnected is False


def test_insert_omits_tags_column_when_tags_absent():
    m = _module()
    conn = _FakeConn()
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row(tags=None))
    assert len(conn.calls) == 1  # common path: no doomed first attempt
    sql, _ = conn.calls[-1]
    assert "tags" not in sql
    assert "%(tags)s" not in sql
    assert s.reconnected is False


def test_insert_empty_tags_takes_no_tags_path():
    # tags == [] is falsy → historical no-tags INSERT, single attempt.
    m = _module()
    conn = _FakeConn()
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row(tags=[]))
    assert len(conn.calls) == 1
    sql, _ = conn.calls[-1]
    assert "%(tags)s" not in sql
    assert s.reconnected is False


def test_insert_retries_without_tags_ONLY_on_undefined_column_42703():
    # Pre-migration: the tags column is absent (SQLSTATE 42703) → first (with-tags)
    # attempt raises UndefinedColumn; the writer rolls back then retries WITHOUT
    # tags. Row persisted, NO reconnect (not a conn fault), degraded-mode latched.
    m = _module()
    conn = _FakeConn(results=["42703", _OK])
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row())
    assert len(conn.calls) == 2  # with-tags (42703) → without-tags (ok)
    assert "%(tags)s" in conn.calls[0][0]
    assert "%(tags)s" not in conn.calls[1][0]
    assert conn.rolled_back >= 1        # guarded rollback before retry (H2)
    assert s.reconnected is False
    assert s._order_events_tags_absent_logged is True  # one-time degraded log (M1)


def test_insert_does_NOT_retry_on_transient_error_no_duplicate():
    # H1: a transient error (e.g. deadlock 40P01, or statement_timeout) must NOT
    # trigger a no-tags retry — that could duplicate the row or strip tags.
    # Single attempt, then reconnect. No second INSERT.
    m = _module()
    for pgcode in ("40P01", "57014", ""):  # deadlock, query_canceled, non-pg error
        conn = _FakeConn(results=[pgcode])
        s = _FakeSelf(conn)
        m.NUIBridgeActor._insert_order_event(s, _row())
        assert len(conn.calls) == 1, f"{pgcode!r} must not retry (dup risk)"
        assert s.reconnected is True


def test_insert_undefined_TABLE_42P01_does_not_retry():
    # 3.2: pin "only 42703" as BEHAVIOR — a related Undefined-family SQLSTATE
    # (42P01 UndefinedTable) must NOT downgrade (retrying without tags can't help
    # a missing table). Single attempt → reconnect.
    m = _module()
    conn = _FakeConn(results=["42P01"])
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row())
    assert len(conn.calls) == 1
    assert s.reconnected is True


def test_rollback_precedes_the_no_tags_retry_execute():
    # H2 ordering: the guarded rollback must happen BEFORE the 2nd (no-tags)
    # execute, else a retry can inherit recon's aborted transaction.
    m = _module()
    conn = _FakeConn(results=["42703", _OK])
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row())
    # events: execute(fail 42703) → rollback → execute(ok)
    assert conn.events == ["execute", "rollback", "execute"], conn.events


def test_degraded_log_fires_once_across_two_orders():
    # M1: the "column absent" notice must be latched (guarded by the flag), not
    # emitted per order event — otherwise degraded mode floods the log.
    m = _module()
    infos: list = []
    conn = _FakeConn(results=["42703", _OK, "42703", _OK])  # two tagged inserts
    s = _FakeSelf(conn)
    s.log = types.SimpleNamespace(
        warning=lambda *a, **k: None, info=lambda *a, **k: infos.append(a),
    )
    m.NUIBridgeActor._insert_order_event(s, _row())
    m.NUIBridgeActor._insert_order_event(s, _row())
    assert len(infos) == 1, f"degraded notice must log once, got {len(infos)}"
    assert s.reconnected is False


def test_pgcode_attribute_contract_matches_psycopg2():
    # 1.1 fidelity: the code reads `exc.pgcode` and compares to "42703". Pin the
    # psycopg2 contract the fix depends on so a psycopg2→psycopg3 migration (where
    # the attribute is `.sqlstate`, not `.pgcode`) breaks THIS test loudly rather
    # than silently reverting to dropping tags. (A server-originated 42703 error
    # carries pgcode="42703"; a hand-constructed instance does not — pgcode is a
    # readonly diag attribute — so _FakePgError is the faithful server stand-in.)
    import psycopg2
    import psycopg2.errors
    assert psycopg2.errors.lookup("42703") is psycopg2.errors.UndefinedColumn
    assert hasattr(psycopg2.Error(), "pgcode"), "code reads exc.pgcode; psycopg2 must expose it"


def test_insert_reconnects_when_both_attempts_fail_on_42703_path():
    # Column-absent on the first attempt AND the no-tags retry also fails → both
    # logged, reconnect. (Retry only entered because the first was 42703.)
    m = _module()
    conn = _FakeConn(results=["42703", "42703"])
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row())
    assert len(conn.calls) == 2
    assert s.reconnected is True


def test_insert_untagged_row_failure_reconnects_without_retry():
    # No tags → single attempt; a failure there is a real fault → reconnect.
    m = _module()
    conn = _FakeConn(results=["42703"])  # even a 42703 can't retry (no tags to drop)
    s = _FakeSelf(conn)
    m.NUIBridgeActor._insert_order_event(s, _row(tags=None))
    assert len(conn.calls) == 1  # no with-tags attempt to retry from
    assert s.reconnected is True


# ── 2. _on_order_event tag enrichment ────────────────────────────────────────

class _StrategyId:
    def __init__(self, name):
        self._name = name

    def is_external(self):
        return False

    def __str__(self):
        return self._name


class _Cid:
    def __init__(self, v):
        self.value = v

    def __str__(self):
        return self.value


class _FakeOrder:
    def __init__(self, tags):
        self.tags = tags
        self.filled_qty = 0.0
        self.avg_px = 0.0


class _FakeCache:
    def __init__(self, order):
        self._order = order

    def order(self, _cid):
        return self._order


def _fake_event(order_type="MARKET"):
    return types.SimpleNamespace(
        trader_id="TRADER-000",
        strategy_id=_StrategyId("S8-ELLIOT-000"),
        instrument_id="SAHARAUSDT.BINANCE",
        client_order_id=_Cid("O-1"),
        venue_order_id=None,
        account_id=None,
        order_side="SELL",
        order_type=order_type,
        quantity=1.0,
        price=None,
        trigger_price=None,
        reason="Exceeded MAX_ORDER_SUBMIT_RATE",
        ts_event=1_000_000,
        ts_init=1_000_000,
    )


def _on_event_self(order):
    captured = {}

    def _insert(row):
        captured["row"] = row

    s = types.SimpleNamespace(
        _capture_nt_strategy_id=lambda e: None,
        cache=_FakeCache(order),
        _command_projection=None,
        _pg_notify=lambda *a, **k: None,
        _insert_order_event=_insert,
        log=types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    return s, captured


def test_on_order_event_enriches_row_tags_from_cached_order():
    m = _module()
    order = _FakeOrder(tags=["safety"])  # denied MARKET reduce-only close
    s, captured = _on_event_self(order)
    m.NUIBridgeActor._on_order_event(s, _fake_event(order_type="MARKET"))
    assert captured["row"]["tags"] == ["safety"]


def test_on_order_event_tags_none_when_order_untagged():
    m = _module()
    s, captured = _on_event_self(_FakeOrder(tags=None))
    m.NUIBridgeActor._on_order_event(s, _fake_event())
    assert captured["row"]["tags"] is None


def test_on_order_event_tags_none_when_order_absent_from_cache():
    m = _module()
    s, captured = _on_event_self(None)
    m.NUIBridgeActor._on_order_event(s, _fake_event())
    assert captured["row"]["tags"] is None


def test_on_order_event_empty_tags_coerced_to_none():
    # An order with tags=[] must store NULL, not an empty array — matches the
    # pg_trade_writer empty→NULL coercion (cross-writer consistency).
    m = _module()
    s, captured = _on_event_self(_FakeOrder(tags=[]))
    m.NUIBridgeActor._on_order_event(s, _fake_event())
    assert captured["row"]["tags"] is None


# ── 3. structural regression guards ──────────────────────────────────────────

def test_no_connect_probe_gate_reintroduced():
    # The stale-latching probe MUST NOT come back (root cause of the tag-drop bug).
    # Guard the *code* (method def + attribute use), not docstring mentions of the
    # removed name that explain what this replaced.
    assert "def _probe_order_events_tags" not in SRC
    assert "self._order_events_has_tags" not in SRC


def test_insert_self_heals_via_want_tags_retry():
    assert "want_tags = bool(row.get(\"tags\"))" in SRC
    # the retry-without-tags fallback must be present
    assert "_do_insert(False)" in SRC


def test_no_tags_retry_is_scoped_to_undefined_column_42703():
    # H1: the retry MUST be gated on SQLSTATE 42703 so a transient error never
    # downgrades (duplicate/tag-strip). H2: a rollback must precede the retry.
    assert 'getattr(exc, "pgcode", None) == "42703"' in SRC
    assert "self._pg_conn.rollback()" in SRC
