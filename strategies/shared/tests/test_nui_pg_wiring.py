"""Tests for strategies.shared.nui_pg_wiring (Phase 1.6 of SLBT Gate-3
Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.5 + Q1).

L3 helpers that collapse the per-strategy SDK bootstrap boilerplate
(PgTradeWriter + NautilusUIClient + heartbeat timer) into init_nui_and_pg, plus
the Phase-15 M-CL3 command-lifecycle subscriber install in
register_force_exit_callback. force_exit no longer runs on the SDK-daemon
callback path (the daemon excludes it at its claim query) — it flows over the
in-process msgbus ``commands.exec.{sid}`` to a ``(payload, command_id) -> int``
handler that cancels the hard-floor stop then delegates the tagged close to the
SDK ``submit_force_exit``. The handler's malformed-payload guard is covered in
tests/test_force_exit_callback_guard.py.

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
    """Records register() + Phase-15 force_exit submit delegation.

    ``strategy_id`` mirrors the real SDK client (the topic key the
    command-lifecycle subscriber uses, NOT the NT StrategyId).
    ``submit_force_exit`` is what the force_exit handler delegates the tagged
    close to; it records the (payload, command_id) and returns an order count."""

    def __init__(self, **init_kwargs):
        self.init_kwargs = init_kwargs
        self.strategy_id = init_kwargs.get("strategy_id", "")
        self.call_order: list[str] = []
        self.register_actor = None
        self.submit_calls: list[tuple[dict, int]] = []
        self.submit_return = 1

    def register(self, actor=None):
        self.call_order.append("register")
        self.register_actor = actor

    def submit_force_exit(self, payload: dict, command_id: int) -> int:
        self.submit_calls.append((payload, command_id))
        return self.submit_return


class _MsgbusStub:
    """Records the command-lifecycle subscription (topic, handler)."""

    def __init__(self):
        self.subscriptions: list[tuple[str, object]] = []

    def subscribe(self, *, topic, handler):
        self.subscriptions.append((topic, handler))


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
    s.msgbus = _MsgbusStub()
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


def test_init_nui_and_pg_does_not_register_force_exit_on_daemon_path(patched_sdk):
    """Phase 15 M-CL3: init_nui_and_pg must NOT wire force_exit on the SDK-daemon
    command-callback path (the daemon excludes force_exit from its claim query,
    client.py:1327, so it would be dead). force_exit is installed on the msgbus
    by register_force_exit_callback instead. init_nui_and_pg therefore makes no
    set_command_callback call at all."""
    s = _make_strategy_for_wiring()

    nui_pg_wiring.init_nui_and_pg(s)

    # No daemon callback registration, and no msgbus subscription yet (that is
    # register_force_exit_callback's job, called next by the strategy).
    assert not hasattr(s._nui_client, "command_callbacks") or \
        not getattr(s._nui_client, "command_callbacks", {})
    assert s.msgbus.subscriptions == []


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

def test_register_force_exit_callback_installs_lifecycle_subscriber(patched_sdk):
    """Phase 15 M-CL3: register_force_exit_callback installs the shared
    command-lifecycle subscriber on the in-process msgbus, subscribing to
    ``commands.exec.{nui_strategy_id}`` (the NUI id, NOT the NT StrategyId)
    exactly once. It must NOT touch the dead SDK-daemon callback path."""
    s = _make_strategy_for_wiring(nui_strategy_id="s_demo_nt")
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)

    assert s.msgbus.subscriptions, "expected a commands.exec subscription"
    topics = [t for t, _ in s.msgbus.subscriptions]
    assert topics == ["commands.exec.s_demo_nt"], (
        f"must subscribe to commands.exec.{{nui_strategy_id}} once; got {topics}"
    )
    assert getattr(s, "_command_lifecycle_installed", False) is True


def test_register_force_exit_callback_idempotent_across_restart(patched_sdk):
    """A repeated register (the duplicate on_start/bootstrap call sites in
    S2/S3/S8) must NOT double-subscribe or re-install."""
    s = _make_strategy_for_wiring(nui_strategy_id="s_demo_nt")
    nui_pg_wiring.init_nui_and_pg(s)
    nui_pg_wiring.register_force_exit_callback(s)
    nui_pg_wiring.register_force_exit_callback(s)  # second call (idempotent)

    assert len(s.msgbus.subscriptions) == 1, (
        f"install must be idempotent; got {s.msgbus.subscriptions}"
    )


def test_force_exit_handler_cancels_hard_floor_then_delegates(patched_sdk, monkeypatch):
    """The built handler: (1) cancels hard-floor for the symbol, (2) delegates
    the tagged close to submit_force_exit(payload, command_id), returning the
    SDK order count."""
    cancel_calls: list = []

    def fake_cancel(*, strategy, position_key):
        cancel_calls.append({"strategy": strategy, "position_key": position_key})

    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", fake_cancel)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s)

    payload = {"tradeid": "42", "symbol": "BTCUSDT"}
    assert handler(payload, 7) == 1

    assert len(cancel_calls) == 1
    assert cancel_calls[0]["position_key"] == "BTCUSDT"
    assert s._nui_client.submit_calls == [(payload, 7)]


def test_force_exit_handler_handles_all_keyword(patched_sdk, monkeypatch):
    """tradeid='all' passes the guard and delegates; the close_all routing
    itself is the SDK's job (submit_force_exit)."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s)

    payload = {"tradeid": "all", "symbol": "BTCUSDT"}
    assert handler(payload, 9) == 1
    assert s._nui_client.submit_calls == [(payload, 9)]


def test_force_exit_handler_missing_symbol_skips_cancel(patched_sdk, monkeypatch):
    """Payload without symbol → skip hard-floor cancel but still delegate."""
    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s)

    payload = {"tradeid": "99"}  # no symbol
    assert handler(payload, 1) == 1
    assert cancel_calls == []  # no cancel without symbol
    assert s._nui_client.submit_calls == [(payload, 1)]


def test_force_exit_handler_with_custom_on_pre_close(patched_sdk, monkeypatch):
    """Optional on_pre_close hook fires AFTER hard_floor cancel + BEFORE the
    tagged submit."""
    monkeypatch.setattr(nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: None)

    pre_close_calls: list = []

    def on_pre_close(strategy, payload):
        pre_close_calls.append({"strategy": strategy, "payload": dict(payload)})

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s, on_pre_close=on_pre_close)

    handler({"tradeid": "55", "symbol": "BTCUSDT"}, 2)

    assert len(pre_close_calls) == 1
    assert pre_close_calls[0]["payload"]["tradeid"] == "55"


def test_force_exit_handler_custom_on_cancel_floor_override(patched_sdk, monkeypatch):
    """Optional on_cancel_floor lets strategies override the default
    cancel_hard_floor_stop behavior (e.g. cancel by position_id)."""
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
    handler = nui_pg_wiring._build_force_exit_handler(s, on_cancel_floor=custom_cancel)

    handler({"tradeid": "77", "symbol": "BTCUSDT"}, 3)

    # Default NOT called; custom IS called
    assert default_called == []
    assert len(custom_calls) == 1
    assert custom_calls[0][1] == "BTCUSDT"


def test_force_exit_handler_submit_failure_leaves_floor_intact(patched_sdk, monkeypatch):
    """A5/DF-2: submit-then-cancel — if submit returns 0 (failed) the hard-floor
    stop is NOT cancelled, so a force_exit that errors mid-flight leaves the
    catastrophic protection intact."""
    cancel_calls: list = []
    monkeypatch.setattr(
        nui_pg_wiring, "cancel_hard_floor_stop", lambda **kw: cancel_calls.append(kw)
    )
    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.submit_return = 0  # submit "fails"
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "5", "symbol": "BTCUSDT"}, 7) == 0
    assert cancel_calls == [], "floor must stay armed when no close was submitted"


def test_force_exit_handler_close_all_cancels_every_tracked_floor(patched_sdk, monkeypatch):
    """A6/DF-1: close-all cancels EVERY tracked hard-floor stop (not just a payload
    symbol) so no orphan floor fires a phantom order after positions close."""
    cancelled: list = []
    monkeypatch.setattr(
        nui_pg_wiring,
        "cancel_hard_floor_stop",
        lambda **kw: cancelled.append(kw["position_key"]),
    )
    s = _make_strategy_for_wiring()
    s._hard_floor_stops = {"BTCUSDT": object(), "ETHUSDT": object()}
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "all"}, 9) == 1  # stub submit_return default 1
    assert sorted(cancelled) == ["BTCUSDT", "ETHUSDT"]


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
