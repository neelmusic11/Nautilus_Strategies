"""Tests for strategies.shared.nui_pg_wiring (Phase 1.6 of SLBT Gate-3
Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.5 + Q1).

L3 helpers that collapse the per-strategy SDK bootstrap boilerplate
(PgTradeWriter + NautilusUIClient + force_exit callback + heartbeat timer)
into one call from on_start().

Tests monkeypatch the SDK class names (PgTradeWriter, NautilusUIClient)
on the wiring module so no real PG / NUI client is instantiated during
unit tests.
"""
from __future__ import annotations

import types
from datetime import timedelta

import pytest

from strategies.shared import nui_pg_wiring


# -----------------------------------------------------------------------------
# Test doubles for the SDK classes
# -----------------------------------------------------------------------------

class _PgWriterStub:
    """Records construction args + connect() call."""

    def __init__(self, strategy_id: str, venue: str):
        self.strategy_id = strategy_id
        self.venue = venue
        self.connected_called = False

    def connect(self) -> None:
        self.connected_called = True


class _NuiClientStub:
    """Records ALL method calls + the ORDER they happened so tests can
    assert set_command_callback ran BEFORE register (the §4.5 "custom
    callbacks win via setdefault" contract)."""

    def __init__(self, **init_kwargs):
        self.init_kwargs = init_kwargs
        self.call_order: list[str] = []
        self.command_callbacks: dict = {}
        self.register_actor = None

    def set_command_callback(self, command: str, callback):
        self.call_order.append(f"set_command_callback:{command}")
        self.command_callbacks[command] = callback

    def register(self, actor=None):
        self.call_order.append("register")
        self.register_actor = actor

    def close_position(self, *, trade_id, order_type):
        self.call_order.append(f"close_position:{trade_id}:{order_type}")

    def close_all_positions(self, *, order_type):
        self.call_order.append(f"close_all_positions:{order_type}")


class _ClockStub:
    """Records set_timer calls."""

    def __init__(self):
        self.timers: list[dict] = []

    def set_timer(self, *, name, interval, callback):
        self.timers.append({"name": name, "interval": interval, "callback": callback})


def _make_strategy_for_wiring(
    *,
    nui_strategy_id="test_strategy",
    nui_display_name="Test Strategy",
    nui_version="1.0.0",
    dry_run=False,
    initial_equity=1000.0,
    heartbeat_interval_secs=None,
):
    """Build a minimal strategy stub exposing the .cfg, .clock, .log,
    and the no-op _nui_heartbeat method the wiring helper looks for."""
    import logging

    s = types.SimpleNamespace()
    s.cfg = types.SimpleNamespace(
        nui_strategy_id=nui_strategy_id,
        nui_display_name=nui_display_name,
        nui_version=nui_version,
        dry_run=dry_run,
        initial_equity=initial_equity,
        heartbeat_interval_secs=heartbeat_interval_secs,
    )
    s.clock = _ClockStub()
    s.log = logging.getLogger("strategy_stub")
    s._nui_heartbeat_calls = 0

    def heartbeat(_):
        s._nui_heartbeat_calls += 1

    s._nui_heartbeat = heartbeat
    return s


@pytest.fixture
def patched_sdk(monkeypatch):
    """Patch PgTradeWriter and NautilusUIClient on the wiring module."""
    monkeypatch.setattr(nui_pg_wiring, "PgTradeWriter", _PgWriterStub)
    monkeypatch.setattr(nui_pg_wiring, "NautilusUIClient", _NuiClientStub)
    return None


# -----------------------------------------------------------------------------
# init_nui_and_pg
# -----------------------------------------------------------------------------

def test_init_nui_and_pg_creates_pg_writer_and_connects(patched_sdk):
    """strategy._pg must be a connected PgTradeWriter after the helper runs."""
    s = _make_strategy_for_wiring(nui_strategy_id="sx_test")

    nui_pg_wiring.init_nui_and_pg(s)

    assert isinstance(s._pg, _PgWriterStub)
    assert s._pg.strategy_id == "sx_test"
    assert s._pg.venue == "BINANCE"
    assert s._pg.connected_called is True


def test_init_nui_and_pg_creates_nui_client_with_cfg_values(
    patched_sdk, monkeypatch
):
    """NautilusUIClient is constructed with values from strategy.cfg."""
    # N-21 hardening: clear env so the mode default is exercised, not
    # whatever the developer has in their shell.
    monkeypatch.delenv("STRATEGY_MODE", raising=False)
    monkeypatch.delenv("BINANCE_MODE", raising=False)

    s = _make_strategy_for_wiring(
        nui_strategy_id="sx_test",
        nui_display_name="SX Test Strategy",
        nui_version="2.1.0",
        dry_run=False,
        initial_equity=5000.0,
    )

    nui_pg_wiring.init_nui_and_pg(s)

    assert isinstance(s._nui_client, _NuiClientStub)
    kw = s._nui_client.init_kwargs
    assert kw["strategy_id"] == "sx_test"
    assert kw["display_name"] == "SX Test Strategy"
    assert kw["version"] == "2.1.0"
    assert kw["mode"] == "live"  # dry_run=False, no STRATEGY_MODE/BINANCE_MODE
    assert kw["venue"] == "BINANCE"
    assert kw["initial_equity"] == 5000.0
    assert kw["account_type"] == "futures"  # SLBT-port default


def test_init_nui_and_pg_dry_run_mode_propagates(patched_sdk, monkeypatch):
    """cfg.dry_run=True → NuiClient mode="dry" (overrides any env)."""
    monkeypatch.setenv("STRATEGY_MODE", "live")  # dry_run must still win
    s = _make_strategy_for_wiring(dry_run=True)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "dry"


# -----------------------------------------------------------------------------
# N-21: STRATEGY_MODE / BINANCE_MODE env-var resolution
# -----------------------------------------------------------------------------

def test_n21_strategy_mode_env_demo_displays_as_demo(patched_sdk, monkeypatch):
    """N-21: live container with STRATEGY_MODE=demo (compose default) must
    pass mode="demo" to NUI so the dashboard shows DEMO, not LIVE."""
    monkeypatch.setenv("STRATEGY_MODE", "demo")
    monkeypatch.delenv("BINANCE_MODE", raising=False)
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "demo"


def test_n21_strategy_mode_env_live_displays_as_live(patched_sdk, monkeypatch):
    """N-21: STRATEGY_MODE=live → mode="live"."""
    monkeypatch.setenv("STRATEGY_MODE", "live")
    monkeypatch.delenv("BINANCE_MODE", raising=False)
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "live"


def test_n21_strategy_mode_env_testnet_passes_through(patched_sdk, monkeypatch):
    """N-21: BinanceEnvironment supports DEMO/LIVE/TESTNET — STRATEGY_MODE
    flows through verbatim. NUI client accepts any string."""
    monkeypatch.setenv("STRATEGY_MODE", "testnet")
    monkeypatch.delenv("BINANCE_MODE", raising=False)
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "testnet"


def test_n21_binance_mode_env_used_when_strategy_mode_unset(
    patched_sdk, monkeypatch,
):
    """N-21: non-compose deployments may set BINANCE_MODE directly (no
    overlay to remap to STRATEGY_MODE). Resolver falls back to it."""
    monkeypatch.delenv("STRATEGY_MODE", raising=False)
    monkeypatch.setenv("BINANCE_MODE", "demo")
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "demo"


def test_n21_strategy_mode_wins_over_binance_mode_when_both_set(
    patched_sdk, monkeypatch,
):
    """N-21: STRATEGY_MODE is the container-canonical name (set by compose
    overlay); BINANCE_MODE is the host fallback. When both are set,
    STRATEGY_MODE wins."""
    monkeypatch.setenv("STRATEGY_MODE", "live")
    monkeypatch.setenv("BINANCE_MODE", "demo")
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "live"


def test_n21_no_env_no_dry_run_falls_back_to_live(patched_sdk, monkeypatch):
    """N-21: when neither env var is set and dry_run=False, the default is
    "live" — preserves backward compatibility for any caller that
    bypasses compose."""
    monkeypatch.delenv("STRATEGY_MODE", raising=False)
    monkeypatch.delenv("BINANCE_MODE", raising=False)
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "live"


def test_n21_env_value_normalized_strip_and_lower(patched_sdk, monkeypatch):
    """N-21: env values are stripped of whitespace and lowercased before
    matching, so the resolver tolerates compose interpolation artefacts."""
    monkeypatch.setenv("STRATEGY_MODE", "  DEMO  ")
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "demo"


def test_n21_empty_env_value_treated_as_unset(patched_sdk, monkeypatch):
    """N-21: STRATEGY_MODE="" must NOT short-circuit to an empty string —
    treat as unset and fall through to BINANCE_MODE / default."""
    monkeypatch.setenv("STRATEGY_MODE", "")
    monkeypatch.setenv("BINANCE_MODE", "demo")
    s = _make_strategy_for_wiring(dry_run=False)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["mode"] == "demo"


def test_init_nui_and_pg_registers_force_exit_callback_BEFORE_register(patched_sdk):
    """§4.5 contract: custom set_command_callback must be invoked BEFORE
    register(actor=self) because client.py:1328 set_actor_ref uses
    setdefault — first-registered wins. Wiring helper must respect this
    order or the operator's force_exit will hit the SDK default that
    doesn't cancel the hard-floor first."""
    s = _make_strategy_for_wiring()

    nui_pg_wiring.init_nui_and_pg(s)

    order = s._nui_client.call_order
    set_idx = order.index("set_command_callback:force_exit")
    reg_idx = order.index("register")
    assert set_idx < reg_idx, (
        f"set_command_callback must precede register; got order={order}"
    )


def test_init_nui_and_pg_register_called_with_actor_self(patched_sdk):
    """register(actor=strategy) is required for SDK to advertise capability
    flags + query pre-session realized PnL (per client.py:404 register docstring)."""
    s = _make_strategy_for_wiring()

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.register_actor is s


def test_init_nui_and_pg_schedules_heartbeat_timer_default_interval(patched_sdk):
    """cfg.heartbeat_interval_secs unset → default 180s timedelta."""
    s = _make_strategy_for_wiring(heartbeat_interval_secs=None)

    nui_pg_wiring.init_nui_and_pg(s)

    assert len(s.clock.timers) == 1
    timer = s.clock.timers[0]
    assert timer["name"] == "nui_heartbeat"
    assert timer["interval"] == timedelta(seconds=180)
    assert timer["callback"] is s._nui_heartbeat


def test_init_nui_and_pg_schedules_heartbeat_timer_override_interval(patched_sdk):
    """cfg.heartbeat_interval_secs=60 → 60s timedelta."""
    s = _make_strategy_for_wiring(heartbeat_interval_secs=60)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s.clock.timers[0]["interval"] == timedelta(seconds=60)


def test_init_nui_and_pg_raises_runtime_error_when_sdk_unavailable(monkeypatch):
    """If sdk.* modules aren't bind-mounted (container misconfigured),
    PgTradeWriter / NautilusUIClient are None → helper raises
    RuntimeError with a descriptive message, not an opaque NoneError."""
    monkeypatch.setattr(nui_pg_wiring, "PgTradeWriter", None)
    monkeypatch.setattr(nui_pg_wiring, "NautilusUIClient", None)
    s = _make_strategy_for_wiring()

    with pytest.raises(RuntimeError, match="sdk.* not available"):
        nui_pg_wiring.init_nui_and_pg(s)


# -----------------------------------------------------------------------------
# register_force_exit_callback
# -----------------------------------------------------------------------------

def test_register_force_exit_callback_cancels_hard_floor_then_closes_position(
    patched_sdk, monkeypatch
):
    """The registered callback: (1) cancels hard-floor for the symbol,
    (2) calls client.close_position(trade_id) for single-trade exit."""
    cancel_calls: list = []

    def fake_cancel(*, strategy, position_key):
        cancel_calls.append({"strategy": strategy, "position_key": position_key})

    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", fake_cancel)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    # Invoke the registered callback as the SDK would
    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "42", "symbol": "BTCUSDT"})

    assert len(cancel_calls) == 1
    assert cancel_calls[0]["position_key"] == "BTCUSDT"
    # The close_position SDK call recorded after hard_floor cancel
    assert "close_position:42:market" in s._nui_client.call_order


def test_register_force_exit_callback_handles_all_keyword(patched_sdk, monkeypatch):
    """tradeid='all' → close_all_positions (not close_position(int('all')))."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "all", "symbol": "BTCUSDT"})

    assert "close_all_positions:market" in s._nui_client.call_order


def test_register_force_exit_callback_handles_missing_symbol(patched_sdk, monkeypatch):
    """Payload without symbol → skip hard-floor cancel but still close."""
    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "99"})  # no symbol

    assert cancel_calls == []  # no cancel without symbol
    assert "close_position:99:market" in s._nui_client.call_order


def test_register_force_exit_callback_with_custom_on_pre_close(patched_sdk, monkeypatch):
    """Optional on_pre_close hook fires AFTER hard_floor cancel + BEFORE
    the SDK close. Tests can use this to log, snapshot state, etc."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    pre_close_calls: list = []

    def on_pre_close(strategy, payload):
        pre_close_calls.append({"strategy": strategy, "payload": dict(payload)})

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s, on_pre_close=on_pre_close)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "55", "symbol": "BTCUSDT"})

    assert len(pre_close_calls) == 1
    assert pre_close_calls[0]["payload"]["tradeid"] == "55"


def test_register_force_exit_callback_custom_on_cancel_floor_override(
    patched_sdk, monkeypatch
):
    """Optional on_cancel_floor lets strategies override the default
    cancel_hard_floor_stop behavior (e.g. cancel by position_id instead
    of symbol)."""
    default_called: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: default_called.append(kw),
    )

    custom_calls: list = []

    def custom_cancel(strategy, symbol):
        custom_calls.append((strategy, symbol))

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s, on_cancel_floor=custom_cancel)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "77", "symbol": "BTCUSDT"})

    # Default NOT called; custom IS called
    assert default_called == []
    assert len(custom_calls) == 1
    assert custom_calls[0][1] == "BTCUSDT"


# -----------------------------------------------------------------------------
# Audit-driven additions (Lens A MEDIUM heartbeat=0 + Lens C CRITICALs)
# -----------------------------------------------------------------------------

def test_init_nui_and_pg_heartbeat_zero_falls_back_to_default(patched_sdk):
    """Lens A MEDIUM + Lens C CRITICAL: cfg.heartbeat_interval_secs=0 must
    fall back to the 180s default — matches §4.5 spec literal
    `cfg.heartbeat_interval_secs or 180`. A 0-second timer would fire
    continuously and overwhelm the strategy's main loop."""
    s = _make_strategy_for_wiring(heartbeat_interval_secs=0)

    nui_pg_wiring.init_nui_and_pg(s)

    assert s.clock.timers[0]["interval"] == timedelta(seconds=180), (
        "0 must fall back to the 180s default per §4.5 spec literal"
    )


def test_init_nui_and_pg_raises_when_strategy_missing_nui_heartbeat(
    patched_sdk,
):
    """Lens C CRITICAL: validate _nui_heartbeat method exists at wiring
    time. Without this validation, a missing method would only crash 180s
    later when the timer first fires — making debug stack traces miles
    away from the actual config bug."""
    s = _make_strategy_for_wiring()
    # Remove the heartbeat method to simulate a misconfigured strategy
    del s._nui_heartbeat

    with pytest.raises(RuntimeError, match="_nui_heartbeat"):
        nui_pg_wiring.init_nui_and_pg(s)


def test_init_nui_and_pg_raises_when_nui_heartbeat_is_not_callable(
    patched_sdk,
):
    """Same Lens C CRITICAL: catch the case where _nui_heartbeat exists but
    isn't callable (e.g., set to a string by mistake)."""
    s = _make_strategy_for_wiring()
    s._nui_heartbeat = "not_a_function"

    with pytest.raises(RuntimeError, match="_nui_heartbeat"):
        nui_pg_wiring.init_nui_and_pg(s)


def test_force_exit_callback_falls_back_to_trade_row_id_when_tradeid_missing(
    patched_sdk, monkeypatch
):
    """Lens C CRITICAL: the dashboard's NUI Manager sends `trade_row_id`
    (legacy key) in some code paths — see
    /home/neelesh/NT-V3/nui/manager/manager.py:1564
    `cmd_payload["trade_row_id"] = trade_row_id`. The fallback
    `payload.get("tradeid", payload.get("trade_row_id"))` must correctly
    pick up trade_row_id when tradeid is absent."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    # Send payload WITHOUT tradeid; trade_row_id should be picked up.
    cb({"trade_row_id": 88, "symbol": "BTCUSDT"})

    assert "close_position:88:market" in s._nui_client.call_order, (
        "fallback chain payload.get('tradeid', payload.get('trade_row_id')) "
        "must resolve to trade_row_id when tradeid is absent"
    )


def test_force_exit_callback_handles_missing_tradeid_logs_and_returns(
    patched_sdk, monkeypatch, caplog
):
    """Phase-1-closeout CRITICAL: a malformed force_exit payload with
    neither `tradeid` nor `trade_row_id` (e.g. {"symbol": "BTCUSDT"})
    previously crashed the callback with `TypeError: int() argument
    must be a string or number, not 'NoneType'` at the `int(trade_id_or_all)`
    call site.

    Manager-side rejects such payloads at the HTTP boundary
    (manager.py:1500-1502 raises HTTP 400), but durable-command replay,
    PG injection, or third-party tooling could still produce them.
    The callback must:
      (a) log a clear error (operator-debuggable),
      (b) return without touching anything destructive — specifically
          cancel_hard_floor_stop MUST NOT run, since it would pop the
          tracking dict and cancel the exchange-level protective stop
          for the symbol (shared/hard_floor_stop.py:156,164), leaving
          the live position un-protected.
    """
    import logging

    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    pre_close_calls: list = []

    def on_pre_close(strategy, payload):
        pre_close_calls.append(payload)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s, on_pre_close=on_pre_close)

    cb = s._nui_client.command_callbacks["force_exit"]

    # Capture only the strategy_stub logger we wired in _make_strategy_for_wiring
    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        cb({"symbol": "BTCUSDT"})  # NEITHER tradeid NOR trade_row_id

    # (a) error logged with the offending payload
    assert any(
        "force_exit refused" in rec.message and "BTCUSDT" in str(rec.args)
        for rec in caplog.records
    ), f"expected error log mentioning the payload; got {[r.message for r in caplog.records]}"

    # (b) destructive side effects DID NOT run — hard-floor stop preserved
    assert cancel_calls == [], (
        "cancel_hard_floor_stop MUST NOT run for a malformed payload — "
        "it pops _hard_floor_stops and cancels the exchange protective "
        "stop. Got calls: %s" % cancel_calls
    )
    assert pre_close_calls == [], (
        "on_pre_close MUST NOT fire for a malformed payload (avoid "
        "polluting telemetry with corrupt-payload snapshots)."
    )

    # (c) no SDK close call was made
    close_calls = [
        x for x in s._nui_client.call_order
        if x.startswith("close_position") or x.startswith("close_all_positions")
    ]
    assert close_calls == [], (
        f"no SDK close call expected on malformed payload; got {close_calls}"
    )


def test_force_exit_callback_handles_empty_payload(patched_sdk, monkeypatch):
    """Companion to the malformed-payload test: `payload={}` (no keys at
    all) should be handled the same way — log + return, no side effects."""
    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({})  # completely empty payload

    assert cancel_calls == []
    close_calls = [
        x for x in s._nui_client.call_order
        if x.startswith("close_position") or x.startswith("close_all_positions")
    ]
    assert close_calls == []


def test_force_exit_callback_handles_non_numeric_tradeid_after_hard_floor_cancel(
    patched_sdk, monkeypatch, caplog
):
    """Lens C audit 2026-05-17 CRITICAL: a malformed force_exit payload
    with a non-numeric tradeid (e.g. {"tradeid": "abc", "symbol": "BTCUSDT"})
    crashed at `int(trade_id_or_all)` AFTER cancel_hard_floor_stop already
    fired — leaving the live position un-protected mid-fail.

    Same class of bug as the Phase 1.6 closeout `int(None)` finding
    (`c6b750b`); the existing guard only handled the None case, NOT
    arbitrary non-numeric strings, lists, dicts, etc.

    The callback must validate the tradeid type BEFORE step 1's
    destructive cancel_hard_floor_stop runs. Order matters:

      (a) refuse before any side effects (cancel + close)
      (b) log a clear operator error
      (c) hard-floor stop on the exchange MUST remain in place
    """
    import logging

    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        # Must not raise — guard refuses cleanly.
        cb({"tradeid": "abc", "symbol": "BTCUSDT"})

    # (a) destructive side effects DID NOT run
    assert cancel_calls == [], (
        "cancel_hard_floor_stop MUST NOT run for a non-numeric tradeid "
        "— it pops _hard_floor_stops and cancels the exchange-level "
        "protective stop, leaving the live position un-protected. "
        "Got calls: %s" % cancel_calls
    )

    # (b) error logged with the offending payload
    assert any(
        "force_exit refused" in rec.message for rec in caplog.records
    ), (
        "expected an operator-debuggable error log; got %s"
        % [r.message for r in caplog.records]
    )

    # (c) no SDK close call was made
    close_calls = [
        x for x in s._nui_client.call_order
        if x.startswith("close_position") or x.startswith("close_all_positions")
    ]
    assert close_calls == [], (
        "no SDK close call expected on malformed tradeid; got %s" % close_calls
    )


def test_force_exit_callback_handles_list_tradeid(patched_sdk, monkeypatch):
    """Companion: a list value (e.g. operator dashboard sends an array
    of trade IDs as a single payload) must also be refused — int([1]) raises
    TypeError mid-callback after the hard-floor was already cancelled."""
    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    # Must not raise.
    cb({"tradeid": [1, 2, 3], "symbol": "BTCUSDT"})

    assert cancel_calls == []
    close_calls = [
        x for x in s._nui_client.call_order
        if x.startswith("close_position") or x.startswith("close_all_positions")
    ]
    assert close_calls == []


def test_force_exit_callback_still_accepts_numeric_string_tradeid(
    patched_sdk, monkeypatch
):
    """Positive regression: '123' (numeric string from JSON payload) is
    a legitimate format the dashboard may send. The guard must accept
    it, not falsely reject. int('123') succeeds; the type guard's job
    is to refuse INPUTS THAT WOULD RAISE int()."""
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: None,
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "456", "symbol": "BTCUSDT"})

    # close_position with trade_id=456 SHOULD have been called
    assert any(
        x == "close_position:456:market" for x in s._nui_client.call_order
    ), (
        "guard incorrectly rejected a valid numeric-string tradeid; "
        "call order: %s" % s._nui_client.call_order
    )


def test_force_exit_callback_still_accepts_int_tradeid(
    patched_sdk, monkeypatch
):
    """Positive regression: native int tradeid (the most common dashboard
    format) must still pass the guard."""
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: None,
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": 789, "symbol": "BTCUSDT"})

    assert any(
        x == "close_position:789:market" for x in s._nui_client.call_order
    ), (
        "guard incorrectly rejected an int tradeid; call order: %s"
        % s._nui_client.call_order
    )


def test_force_exit_callback_still_accepts_all_sentinel(
    patched_sdk, monkeypatch
):
    """Positive regression: the 'all' sentinel must still route to
    close_all_positions and NOT trip the type guard."""
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: None,
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    cb = s._nui_client.command_callbacks["force_exit"]
    cb({"tradeid": "all", "symbol": "BTCUSDT"})

    assert any(
        x == "close_all_positions:market" for x in s._nui_client.call_order
    ), (
        "'all' sentinel must route to close_all_positions; call order: %s"
        % s._nui_client.call_order
    )


def test_register_force_exit_callback_replaces_default_set_in_init(
    patched_sdk, monkeypatch
):
    """init_nui_and_pg registers a default force_exit callback BEFORE
    register() (so it wins the SDK setdefault race). Calling
    register_force_exit_callback AFTER init_nui_and_pg REPLACES the
    default — set_command_callback at client.py:1314 uses direct
    assignment, not setdefault.

    Pins: (a) default registered before register, (b) override
    registered after register, (c) the override is the active callback
    in the registry."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    default_cb = s._nui_client.command_callbacks["force_exit"]

    nui_pg_wiring.register_force_exit_callback(s)
    override_cb = s._nui_client.command_callbacks["force_exit"]

    # Order: set_command_callback (default) → register → set_command_callback (override)
    order = s._nui_client.call_order
    set_indices = [i for i, x in enumerate(order) if x == "set_command_callback:force_exit"]
    reg_idx = order.index("register")
    assert len(set_indices) == 2, f"expected 2 set_command_callback calls; got {order}"
    assert set_indices[0] < reg_idx < set_indices[1], (
        f"default must be set BEFORE register; override AFTER. got order={order}"
    )

    # The active callback is the override, not the default
    assert override_cb is not default_cb
