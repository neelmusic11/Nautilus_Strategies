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
        self.resolve_calls: list[dict] = []
        self.force_exit_targets: list = []

    def register(self, actor=None):
        self.call_order.append("register")
        self.register_actor = actor

    def submit_force_exit(self, payload: dict, command_id: int) -> int:
        self.submit_calls.append((payload, command_id))
        return self.submit_return

    def resolve_force_exit_targets(self, payload: dict) -> list:
        """Phase 15 3G-D: the wiring re-resolves the target nt_position_id(s)
        (read-only, pre-submit) to scope the protective-order cancel. The stub
        returns whatever the test seeded on ``force_exit_targets``."""
        self.resolve_calls.append(dict(payload))
        return list(self.force_exit_targets)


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


# -----------------------------------------------------------------------------
# Test doubles for the NT cache / orders (Phase 15 3G-D protective-order cancel)
# -----------------------------------------------------------------------------

class _FakeOrder:
    """Minimal NT Order stand-in for the protective-order cancel path."""

    def __init__(
        self, coid, instrument_id, *, tags=(), reduce_only=False,
        is_open=True, order_type="STOP_MARKET",
    ):
        self.client_order_id = coid
        self.instrument_id = instrument_id
        self.tags = list(tags)
        self.is_reduce_only = reduce_only
        self.is_open = is_open
        self.order_type = order_type


class _FakeCache:
    """Stand-in for NT Cache: orders_open(strategy_id=) + the order→position
    index position_id(client_order_id). ``order_positions`` maps a
    client_order_id -> nt_position_id string (set at submit, as NT-core's
    add_order does when a position_id is supplied — present for spot too, even
    though spot has no Position object)."""

    def __init__(self, *, orders=(), order_positions=None, accounts=()):
        self._orders = list(orders)
        self._order_positions = dict(order_positions or {})
        self._accounts = list(accounts)

    def orders_open(self, *, instrument_id=None, strategy_id=None, **_kw):
        out = [o for o in self._orders if o.is_open]
        if instrument_id is not None:
            out = [o for o in out if o.instrument_id == instrument_id]
        return out

    def position_id(self, client_order_id):
        return self._order_positions.get(client_order_id)

    def accounts(self):
        return list(self._accounts)


def _make_strategy_for_wiring(
    *,
    nui_strategy_id="test_strategy",
    nui_display_name="Test Strategy",
    nui_version="1.0.0",
    dry_run=False,
    initial_equity=1000.0,
    heartbeat_interval_secs=None,
    account_ids=("BINANCE-FUTURES-master",),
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
        oms_type="HEDGING",
    )
    s.clock = _ClockStub()
    s.msgbus = _MsgbusStub()
    s.log = logging.getLogger("strategy_stub")
    s._nui_heartbeat_calls = 0
    # Phase 15 3G-D protective-order cancel needs strategy.id + cache + cancel_order.
    s.id = "TEST-STRATEGY"
    s.cache = _FakeCache(
        accounts=[types.SimpleNamespace(id=value) for value in account_ids],
    )
    s.cancelled_orders = []
    s.cancel_order = lambda order: s.cancelled_orders.append(order)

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
    assert kw["runtime_account_id"] == "BINANCE-FUTURES-master"
    assert kw["runtime_declared_position_mode"] == "HEDGING"
    assert kw["runtime_position_mode_source"] == "runner_config"
    assert kw["runtime_nt_strategy_id"] == "TEST-STRATEGY"


def test_init_nui_and_pg_disables_retry_identity_context_for_ambiguous_accounts(
    patched_sdk,
):
    s = _make_strategy_for_wiring(
        account_ids=("BINANCE-SPOT-master", "BINANCE-FUTURES-master"),
    )

    nui_pg_wiring.init_nui_and_pg(s)

    assert s._nui_client.init_kwargs["runtime_account_id"] == ""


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


def test_force_exit_handler_single_cancels_target_protective_orders(patched_sdk):
    """3G-D: the built handler (1) delegates the tagged close to
    submit_force_exit, then (2) cancels the TARGET position's protective working
    orders — matched by the cache order→position index to the exact target
    nt_position_id, NOT by the fragile payload symbol."""
    s = _make_strategy_for_wiring()
    iid = "BTCUSDT-PERP.BINANCE"
    floor = _FakeOrder("O-FLOOR-1", iid, tags=["hard_floor"], reduce_only=True)
    other = _FakeOrder("O-OTHER-1", "ETHUSDT-PERP.BINANCE",
                       tags=["hard_floor"], reduce_only=True)
    s.cache = _FakeCache(
        orders=[floor, other],
        order_positions={"O-FLOOR-1": "S8-BTC-1-LONG", "O-OTHER-1": "S8-ETH-1-LONG"},
    )
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["S8-BTC-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    payload = {"tradeid": "42", "symbol": "BTC"}
    assert handler(payload, 7) == 1

    # Only the TARGET position's floor is cancelled; the other position's
    # floor is untouched.
    assert s.cancelled_orders == [floor]
    assert s._nui_client.submit_calls == [(payload, 7)]


def test_force_exit_handler_3gd_regression_key_namespace_mismatch(patched_sdk):
    """3G-D regression: the floor is keyed by the instrument symbol
    ('LAUSDT-PERP') while the payload carries the bare live_trades symbol
    ('LA'). The OLD per-symbol cancel popped 'LA' and missed → orphan. The new
    position-scoped cancel matches the cache order→position index regardless."""
    s = _make_strategy_for_wiring()
    iid = "LAUSDT-PERP.BINANCE"
    floor = _FakeOrder("O-LA-FLOOR", iid, tags=["hard_floor"], reduce_only=True)
    # The in-memory dict is keyed by the INSTRUMENT symbol, not the payload one.
    s._hard_floor_stops = {"LAUSDT-PERP": "O-LA-FLOOR"}
    s.cache = _FakeCache(orders=[floor], order_positions={"O-LA-FLOOR": "S8-LA-1-LONG"})
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["S8-LA-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "2", "symbol": "LA"}, 2) == 1
    assert s.cancelled_orders == [floor], "the orphaned-stop bug must be fixed"
    # bookkeeping for the cancelled coid is dropped
    assert s._hard_floor_stops == {}


def test_force_exit_handler_hedging_does_not_strip_sibling_stop(patched_sdk):
    """3G-D R1 C1: under HEDGING two positions share one instrument. Force-exiting
    ONE must NOT cancel the sibling position's stop on the same instrument."""
    s = _make_strategy_for_wiring()
    iid = "BTCUSDT-PERP.BINANCE"
    floor_a = _FakeOrder("O-A-FLOOR", iid, tags=["hard_floor"], reduce_only=True)
    floor_b = _FakeOrder("O-B-FLOOR", iid, tags=["hard_floor"], reduce_only=True)
    s.cache = _FakeCache(
        orders=[floor_a, floor_b],
        order_positions={"O-A-FLOOR": "AT-V11-BTC-LONG-1",
                         "O-B-FLOOR": "AT-V11-BTC-LONG-2"},
    )
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["AT-V11-BTC-LONG-1"]  # close A only
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "1", "symbol": "BTC"}, 5) == 1
    assert s.cancelled_orders == [floor_a]  # B's stop survives — still protected


def test_force_exit_handler_spot_cancels_via_order_position_index(patched_sdk):
    """3G-D R1 C2: spot positions are NOT in NT's position cache, but the
    order→position index IS set at submit. The position-scoped cancel matches
    via that index (the PG-resolved target pid), so the spot stop is cancelled
    — not re-orphaned. Spot floor is a stop_limit: tagged 'hard_floor' but NOT
    reduce_only."""
    s = _make_strategy_for_wiring()
    iid = "DOGEUSDT.BINANCE"
    spot_floor = _FakeOrder("O-DOGE-FLOOR", iid, tags=["hard_floor"],
                            reduce_only=False, order_type="STOP_LIMIT")
    s.cache = _FakeCache(orders=[spot_floor],
                         order_positions={"O-DOGE-FLOOR": "S11-DOGE-1-LONG"})
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["S11-DOGE-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "3", "symbol": "DOGE"}, 4) == 1
    assert s.cancelled_orders == [spot_floor]


def test_force_exit_handler_never_cancels_the_cmd_tagged_close(patched_sdk):
    """The just-submitted reduce_only cmd:<id> close must never be cancelled by
    the protective-order sweep (it is reduce_only, so the tag exclusion is what
    protects it)."""
    s = _make_strategy_for_wiring()
    iid = "BTCUSDT-PERP.BINANCE"
    floor = _FakeOrder("O-FLOOR", iid, tags=["hard_floor"], reduce_only=True)
    close = _FakeOrder("O-CLOSE", iid, tags=["cmd:7"], reduce_only=True,
                       order_type="MARKET")
    s.cache = _FakeCache(
        orders=[floor, close],
        order_positions={"O-FLOOR": "S8-BTC-1-LONG", "O-CLOSE": "S8-BTC-1-LONG"},
    )
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["S8-BTC-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "42", "symbol": "BTC"}, 7) == 1
    assert s.cancelled_orders == [floor]  # close NOT cancelled


def test_force_exit_handler_all_cancels_every_closed_positions_protective_order(patched_sdk):
    """A6/DF-1 + 3G-D: close-all cancels the protective order of every position
    it closes (resolved from PG, symbol-filtered), matched via the order→position
    index, excluding the cmd-tagged closes."""
    s = _make_strategy_for_wiring()
    f1 = _FakeOrder("O-1", "BTCUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    f2 = _FakeOrder("O-2", "ETHUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    close = _FakeOrder("O-CLOSE", "BTCUSDT-PERP.BINANCE", tags=["cmd:9"], reduce_only=True)
    s.cache = _FakeCache(
        orders=[f1, f2, close],
        order_positions={"O-1": "P-BTC-1", "O-2": "P-ETH-1", "O-CLOSE": "P-BTC-1"},
    )
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["P-BTC-1", "P-ETH-1"]  # 'all' resolves both
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "all"}, 9) == 1  # stub submit_return default 1
    assert sorted(o.client_order_id for o in s.cancelled_orders) == ["O-1", "O-2"]


def test_force_exit_handler_symbol_filtered_all_does_not_over_cancel(patched_sdk):
    """3G-D R1 M1: a symbol-filtered close-all closes only that symbol and so
    must cancel ONLY that symbol's positions' stops — the PG resolver returns
    just the filtered pids, so another instrument's floor is untouched."""
    s = _make_strategy_for_wiring()
    f_btc = _FakeOrder("O-BTC", "BTCUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    f_eth = _FakeOrder("O-ETH", "ETHUSDT-PERP.BINANCE", tags=["hard_floor"], reduce_only=True)
    s.cache = _FakeCache(
        orders=[f_btc, f_eth],
        order_positions={"O-BTC": "P-BTC-1", "O-ETH": "P-ETH-1"},
    )
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["P-BTC-1"]  # symbol-filtered 'all' → BTC only
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "all", "symbol": "BTC"}, 9) == 1
    assert s.cancelled_orders == [f_btc]  # ETH floor untouched


def test_force_exit_handler_unstamped_protective_order_not_cancelled(patched_sdk):
    """A protective order with no cache position_id (submitted without a
    position_id) is NOT cancelled by a targeted force_exit — we will not strip a
    stop we cannot prove belongs to the target (would re-open the HEDGING hole)."""
    s = _make_strategy_for_wiring()
    iid = "BTCUSDT-PERP.BINANCE"
    floor = _FakeOrder("O-UNSTAMPED", iid, tags=["hard_floor"], reduce_only=True)
    s.cache = _FakeCache(orders=[floor], order_positions={})  # no index entry
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.force_exit_targets = ["S8-BTC-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "1", "symbol": "BTC"}, 6) == 1
    assert s.cancelled_orders == []


def test_force_exit_handler_with_custom_on_pre_close(patched_sdk):
    """Optional on_pre_close hook fires BEFORE the tagged submit."""
    pre_close_calls: list = []

    def on_pre_close(strategy, payload):
        pre_close_calls.append({"strategy": strategy, "payload": dict(payload)})

    s = _make_strategy_for_wiring()
    nui_pg_wiring.init_nui_and_pg(s)
    handler = nui_pg_wiring._build_force_exit_handler(s, on_pre_close=on_pre_close)

    handler({"tradeid": "55", "symbol": "BTCUSDT"}, 2)

    assert len(pre_close_calls) == 1
    assert pre_close_calls[0]["payload"]["tradeid"] == "55"


def test_force_exit_handler_submit_failure_leaves_floor_intact(patched_sdk):
    """A5/DF-2: submit-then-cancel — if submit returns 0 (failed) the protective
    orders are NOT cancelled, so a force_exit that errors mid-flight leaves the
    catastrophic protection intact."""
    s = _make_strategy_for_wiring()
    iid = "BTCUSDT-PERP.BINANCE"
    floor = _FakeOrder("O-FLOOR", iid, tags=["hard_floor"], reduce_only=True)
    s.cache = _FakeCache(orders=[floor], order_positions={"O-FLOOR": "S8-BTC-1-LONG"})
    nui_pg_wiring.init_nui_and_pg(s)
    s._nui_client.submit_return = 0  # submit "fails"
    s._nui_client.force_exit_targets = ["S8-BTC-1-LONG"]
    handler = nui_pg_wiring._build_force_exit_handler(s)

    assert handler({"tradeid": "5", "symbol": "BTC"}, 7) == 0
    assert s.cancelled_orders == [], "protection must stay armed when no close was submitted"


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
