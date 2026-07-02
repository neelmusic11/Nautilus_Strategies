"""I-4 H1 (NS side) — thread the canonical "safety" order tag into order_events.

The Failed Entries panel classifies a protective/exit order as SAFETY by the
"safety" tag rather than the order_type='STOP*' proxy (which missed denied
MARKET reduce-only closes — the SAHARA case). The bridge enriches each
order_events row with the cached Order's tags and writes them to the
order_events.tags column (NT-V3 migration 51).

Because that column is apply-gated, the bridge must keep persisting order events
when it boots against the pre-migration schema (writing rows without tags)
rather than failing every insert and reconnect-storming. These behavioural
tests cover:

  1. _probe_order_events_tags — flips the flag from the live schema; degrades to
     False (not raise) on any probe error.
  2. _insert_order_event — emits the tags-carrying INSERT only when the flag is
     set; the historical INSERT otherwise.
  3. _on_order_event — enriches row["tags"] from the cached order (incl. the
     denied-order case, which IS in the cache per NT RiskEngine._deny_order).

Structural regressions are asserted against the source text so a future edit
that drops the guard fails immediately.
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

class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._conn.calls.append((sql, params))

    def fetchone(self):
        return self._conn.fetchone_result


class _FakeConn:
    def __init__(self, fetchone_result=None):
        self.calls: list = []
        self.fetchone_result = fetchone_result

    def cursor(self):
        return _FakeCursor(self)


class _FakeSelf:
    """Minimal stand-in for the actor so unbound methods can be exercised."""

    def __init__(self, conn, has_tags=False):
        self._pg_conn = conn
        self._pg_available = True
        self._order_events_has_tags = has_tags
        self.log = types.SimpleNamespace(
            warning=lambda *a, **k: None, info=lambda *a, **k: None
        )
        self.reconnected = False

    def _reconnect_pg(self):
        self.reconnected = True


# ── 1. _probe_order_events_tags ──────────────────────────────────────────────

def test_probe_sets_flag_true_when_column_present():
    m = _module()
    s = _FakeSelf(_FakeConn(fetchone_result=(1,)))
    m.NUIBridgeActor._probe_order_events_tags(s)
    assert s._order_events_has_tags is True


def test_probe_sets_flag_false_when_column_absent():
    m = _module()
    s = _FakeSelf(_FakeConn(fetchone_result=None), has_tags=True)
    m.NUIBridgeActor._probe_order_events_tags(s)
    assert s._order_events_has_tags is False


def test_probe_degrades_to_false_on_error_never_raises():
    m = _module()

    class _Boom(_FakeConn):
        def cursor(self):
            raise RuntimeError("connection reset")

    s = _FakeSelf(_Boom(), has_tags=True)
    m.NUIBridgeActor._probe_order_events_tags(s)  # must not raise
    assert s._order_events_has_tags is False


# ── 2. _insert_order_event schema tolerance ──────────────────────────────────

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


def test_insert_includes_tags_column_when_flag_set():
    m = _module()
    conn = _FakeConn()
    s = _FakeSelf(conn, has_tags=True)
    m.NUIBridgeActor._insert_order_event(s, _row())
    sql, params = conn.calls[-1]
    assert re.search(r"ts_init,\s*tags\)", sql), sql
    assert "%(tags)s" in sql
    assert params["tags"] == ["safety"]
    assert s.reconnected is False


def test_insert_omits_tags_column_when_flag_unset():
    m = _module()
    conn = _FakeConn()
    s = _FakeSelf(conn, has_tags=False)
    m.NUIBridgeActor._insert_order_event(s, _row())
    sql, _ = conn.calls[-1]
    assert "tags" not in sql
    assert "%(tags)s" not in sql
    assert s.reconnected is False


# ── 3. _on_order_event tag enrichment ────────────────────────────────────────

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


# ── 4. structural regression guards ──────────────────────────────────────────

def test_probe_called_on_connect():
    assert "self._probe_order_events_tags()" in SRC


def test_insert_gates_tags_on_flag():
    assert 'if self._order_events_has_tags else ""' in SRC
