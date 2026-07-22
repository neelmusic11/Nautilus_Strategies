from __future__ import annotations

import threading

from strategies.shared import nui_bridge_actor
from strategies.shared.nui_bridge_actor import NUIBridgeActor, NUIBridgeConfig


def _bridge_stub() -> NUIBridgeActor:
    bridge = NUIBridgeActor.__new__(NUIBridgeActor)
    bridge._pg_available = False
    bridge._pg_conn = None
    bridge._pg_lock = threading.RLock()
    bridge._pg_reconnect_at = 0.0
    bridge._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    bridge._fallback_price_persist_ts = {}
    bridge._notify_channel = "nautilus_events"
    bridge.reconnect_calls = 0

    def reconnect() -> None:
        bridge.reconnect_calls += 1

    bridge._reconnect_pg = reconnect
    return bridge


def test_mark_price_fallback_attempts_reconnect_when_pg_unavailable():
    bridge = _bridge_stub()

    bridge._persist_mark_price_to_pg(
        "BTCUSDT-PERP.BINANCE",
        65000.0,
        1_800_000_000_000_000_000,
    )

    assert bridge.reconnect_calls == 1


def test_quote_snapshot_attempts_reconnect_when_pg_unavailable():
    bridge = _bridge_stub()

    bridge._upsert_quote_snapshot({
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "bid_price": 65000.0,
        "ask_price": 65001.0,
        "bid_size": 1.0,
        "ask_size": 1.0,
        "spread": 1.0,
        "spread_bps": 0.15,
        "ts_event": 1_800_000_000_000_000_000,
    })

    assert bridge.reconnect_calls == 1


def test_unavailable_pg_reconnect_is_rate_limited(monkeypatch):
    bridge = _bridge_stub()
    bridge._pg_reconnect_at = 105.0
    monkeypatch.setattr(nui_bridge_actor.time, "monotonic", lambda: 100.0)

    bridge._persist_mark_price_to_pg(
        "BTCUSDT-PERP.BINANCE",
        65000.0,
        1_800_000_000_000_000_000,
    )

    assert bridge.reconnect_calls == 0


class _Cursor:
    rowcount = 1

    def __init__(self, sink):
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params):
        self._sink.append((" ".join(sql.split()), params))


class _Conn:
    def __init__(self):
        self.executed = []

    def cursor(self):
        return _Cursor(self.executed)


def test_mark_price_fallback_updates_numeric_pnl_columns():
    bridge = _bridge_stub()
    bridge._pg_available = True
    bridge._pg_conn = _Conn()
    bridge._ensure_pg_available = lambda: True
    bridge._pg_notify = lambda *args, **kwargs: None

    bridge._persist_mark_price_to_pg(
        "EIGENUSDT-PERP.BINANCE",
        0.23475,
        1_800_000_000_000_000_000,
    )

    assert len(bridge._pg_conn.executed) == 1
    sql, params = bridge._pg_conn.executed[0]
    assert "current_price_num = %s" in sql
    assert "upnl_usdt_num = CASE" in sql
    assert params[:6] == (
        0.23475,
        0.23475,
        0.23475,
        0.23475,
        0.23475,
        0.23475,
    )


def test_reconciliation_watchdog_runs_overdue_cycle_once(monkeypatch):
    bridge = NUIBridgeActor(NUIBridgeConfig(
        strategy_id="s8_elliotv5ho_5m_binance_nt",
        recon_interval_secs=300,
    ))
    bridge._pg_available = True
    bridge._recon_running = False
    bridge._last_recon_trigger_monotonic_ns = 1_000_000_000
    bridge.cycles = 0
    monkeypatch.setattr(nui_bridge_actor.time, "monotonic_ns", lambda: 305_000_000_000)

    bridge._reconciliation_runtime_enabled = lambda: True
    bridge._run_reconciliation_cycle = lambda event=None: setattr(
        bridge,
        "cycles",
        bridge.cycles + 1,
    )

    bridge._run_reconciliation_watchdog()

    assert bridge.cycles == 1


def test_reconciliation_watchdog_skips_fresh_cycle(monkeypatch):
    bridge = NUIBridgeActor(NUIBridgeConfig(
        strategy_id="s8_elliotv5ho_5m_binance_nt",
        recon_interval_secs=300,
    ))
    bridge._pg_available = True
    bridge._recon_running = False
    bridge._last_recon_trigger_monotonic_ns = 250_000_000_000
    bridge.cycles = 0
    monkeypatch.setattr(nui_bridge_actor.time, "monotonic_ns", lambda: 305_000_000_000)

    bridge._reconciliation_runtime_enabled = lambda: True
    bridge._run_reconciliation_cycle = lambda event=None: setattr(
        bridge,
        "cycles",
        bridge.cycles + 1,
    )

    bridge._run_reconciliation_watchdog()

    assert bridge.cycles == 0
