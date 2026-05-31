"""Phase 3a PG-6 — verify SL-11 wires the HI-5 BNB-burn preflight + L3
SDK bootstrap (init_nui_and_pg + register_force_exit_callback) + the
canonical _nui_heartbeat method required by init_nui_and_pg's wiring-
time validation.

Per SLBT plan §5.1 PG-6 (SL-11 inherits via §5.2). STRATEGY_DEVELOPMENT_
GUIDE.md §7.1 + §9.1-§9.4 are the source-of-truth contracts.

Test pattern follows test_cold_start_preload_branch.py: tests invoke a
private orchestrator method (``_run_pg6_bootstrap``) directly on a
__new__-bypassed strategy instance. The orchestrator wraps the 3 new
calls (assert_bnb_burn_disabled + init_nui_and_pg + register_force_
exit_callback) so they can be tested in isolation from on_start's
engine-bound super() + subscribe_bars + mixin init.

Test boundaries:
  1. ``_fetch_bnb_burn_status``: SL-11-specific HI-5 fetcher. In paper/
     dry mode returns the safe-default stub (``spotBNBBurn=False``,
     ``interestBNBBurn=False``) so the preflight wiring still runs end-
     to-end. In live mode (paper_mode=False AND dry_run=False) raises
     NotImplementedError pointing at Phase 3.1.17 epic — forces operator
     to wire a real Binance HTTP client before going live.
  2. ``_nui_heartbeat``: clock-timer callback. Calls ``self._nui_client.
     poll(equity, open_pnl, open_positions, drawdown_pct)``. Wrapped in
     try/except — heartbeat must never crash the strategy.
  3. ``_run_pg6_bootstrap`` sequence: invokes the HI-5 preflight via
     ``assert_bnb_burn_disabled``, then ``init_nui_and_pg``, then
     ``register_force_exit_callback`` — in that order. Order matters
     because ``init_nui_and_pg`` creates ``self._nui_client`` which
     ``register_force_exit_callback`` mutates.
"""
from __future__ import annotations

import types

import pytest

from strategies.shared.boot_checks import BootCheckError

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)


def _build_strategy_stub(**cfg_overrides):
    """Minimal SL-11 stub bypassing NT engine init via __new__."""
    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-pg6-test",
        universe=("BTC",),
        **cfg_overrides,
    )
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    return s


# ---------------------------------------------------------------------------
# _fetch_bnb_burn_status — SL-11-specific HI-5 fetcher
# ---------------------------------------------------------------------------

def test_fetch_bnb_burn_status_returns_safe_stub_in_dry_run():
    """dry_run=True (default for SLBT-port testing) -> safe-default stub.

    No Binance HTTP traffic flows in dry_run; the preflight wiring still
    exercises the boot_checks code path so a regression in argument
    plumbing is caught."""
    s = _build_strategy_stub(dry_run=True, paper_mode=False)
    response = s._fetch_bnb_burn_status()
    assert response == {"spotBNBBurn": False, "interestBNBBurn": False}


def test_fetch_bnb_burn_status_returns_safe_stub_in_paper_mode():
    """paper_mode=True (suppresses real-order routing) -> safe stub."""
    s = _build_strategy_stub(dry_run=False, paper_mode=True)
    response = s._fetch_bnb_burn_status()
    assert response == {"spotBNBBurn": False, "interestBNBBurn": False}


def test_fetch_bnb_burn_status_raises_in_live_mode_without_http_client():
    """paper_mode=False AND dry_run=False -> NotImplementedError.

    SL-11 has no real Binance HTTP client wired yet (Phase 3.1.17 epic).
    Going live with paper_mode=False, dry_run=False without wiring a
    signed-request fetcher would let the preflight silently pass a
    fabricated stub against a real account — defeating the HI-5 guard.
    The strategy must FAIL FAST so the operator wires HTTP before
    flipping the live flags."""
    s = _build_strategy_stub(dry_run=False, paper_mode=False)
    with pytest.raises(NotImplementedError) as exc_info:
        s._fetch_bnb_burn_status()
    assert "3.1.17" in str(exc_info.value) or "HTTP" in str(exc_info.value), (
        "NotImplementedError must point operator at the 3.1.17 unification "
        f"epic; got: {exc_info.value}"
    )


def test_fetch_bnb_burn_status_passes_assert_bnb_burn_disabled_in_dry_run():
    """End-to-end smoke: the SL-11 fetcher returns a shape that the L2
    ``assert_bnb_burn_disabled`` preflight accepts as the happy path."""
    from strategies.shared.boot_checks import assert_bnb_burn_disabled

    s = _build_strategy_stub(dry_run=True, paper_mode=True)
    # Must not raise.
    assert_bnb_burn_disabled(
        s._fetch_bnb_burn_status,
        allow_override=s.cfg.allow_bnb_discount,
    )


# ---------------------------------------------------------------------------
# _nui_heartbeat — clock-timer callback (REQUIRED by init_nui_and_pg
# wiring-time validation per Phase 1.6 CRITICAL fix at nui_pg_wiring.py:210)
# ---------------------------------------------------------------------------

class _NuiClientPollStub:
    """Records poll() kwargs so heartbeat tests can assert what's reported."""

    def __init__(self):
        self.poll_calls: list[dict] = []
        self.poll_raises: Exception | None = None

    def poll(self, **kwargs):
        if self.poll_raises is not None:
            raise self.poll_raises
        self.poll_calls.append(kwargs)


def _states_with_open_count(n: int) -> dict:
    """Build the shadow ``_states`` dict that ``_count_open_positions``
    (G3.T2 fallback path at SL-11:688-693) inspects when the NT cache
    is unavailable on ``__new__``-bypassed instances. Each entry with a
    non-None ``entry_price`` counts as an open position."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _SymState,
    )

    states: dict = {}
    for i in range(n):
        st = _SymState()
        st.entry_price = 100.0 + i  # marks the slot as open
        states[f"SYM{i}"] = st
    return states


def test_nui_heartbeat_method_is_defined_on_strategy_class():
    """init_nui_and_pg validates that the strategy class defines a
    callable _nui_heartbeat at wiring time (nui_pg_wiring.py:210). The
    method must therefore exist on the class — not bound only after
    a successful on_start."""
    assert hasattr(ElliotV5HO_30m_NTStrategy, "_nui_heartbeat"), (
        "init_nui_and_pg validates at wiring time (nui_pg_wiring.py:210) "
        "that the strategy class defines a callable _nui_heartbeat. The "
        "method must be declared on the class even if invoked only via "
        "the heartbeat clock timer."
    )
    assert callable(ElliotV5HO_30m_NTStrategy._nui_heartbeat)


def test_nui_heartbeat_polls_client_with_expected_kwargs():
    """Heartbeat must report equity, open_pnl, open_positions, drawdown
    to NUI so the dashboard's strategies.last_heartbeat row stays fresh.

    ``_count_open_positions`` falls back to the shadow ``_states`` dict
    when ``self.cache`` is unavailable (G3.T2 / SL-11:688-693), which
    lets us assert the count without mounting a real NT cache."""
    s = _build_strategy_stub(dry_run=True, paper_mode=True)
    s._nui_client = _NuiClientPollStub()
    s._states = _states_with_open_count(2)

    s._nui_heartbeat(None)

    assert len(s._nui_client.poll_calls) == 1
    kwargs = s._nui_client.poll_calls[0]
    assert "equity" in kwargs
    assert "open_pnl" in kwargs
    assert "open_positions" in kwargs
    assert "drawdown_pct" in kwargs
    assert kwargs["open_positions"] == 2, (
        f"open_positions must reflect _count_open_positions (cache primary "
        f"+ shadow _states fallback); got {kwargs['open_positions']}"
    )


def test_nui_heartbeat_swallows_poll_exceptions_to_prevent_strategy_crash():
    """If client.poll fails (e.g. NUI DB outage, network), heartbeat
    must log and continue — a heartbeat that raises would propagate up
    through clock.set_timer and crash the strategy event loop."""
    s = _build_strategy_stub(dry_run=True, paper_mode=True)
    stub = _NuiClientPollStub()
    stub.poll_raises = RuntimeError("simulated NUI DB outage")
    s._nui_client = stub
    s._states = _states_with_open_count(0)

    # Must not raise.
    s._nui_heartbeat(None)


# ---------------------------------------------------------------------------
# _run_pg6_bootstrap — extracted-from-on_start orchestrator (testable in
# isolation; mirrors _run_cold_start_preload pattern at SL-11:333-384).
# ---------------------------------------------------------------------------

class _RecorderStub:
    """Records ordered call labels across multiple monkeypatched targets."""

    def __init__(self):
        self.call_order: list[str] = []


def _patch_pg6_targets(monkeypatch, recorder, *, preflight_raises=None):
    """Monkeypatch the three module-level call sites that _run_pg6_bootstrap
    invokes. Records call order so tests can assert the §7+§9 sequence."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as mod

    captured = {"preflight_kwargs": None}

    def fake_preflight(fetcher, *, allow_override=False):
        recorder.call_order.append("assert_bnb_burn_disabled")
        captured["preflight_kwargs"] = {
            "fetcher_result": fetcher(),
            "allow_override": allow_override,
        }
        if preflight_raises is not None:
            raise preflight_raises

    def fake_init(strategy):
        recorder.call_order.append("init_nui_and_pg")
        # Simulate the side effects so register_force_exit_callback can
        # mutate self._nui_client without AttributeError.
        strategy._nui_client = types.SimpleNamespace(
            set_command_callback=lambda *a, **kw: None,
        )
        strategy._pg = types.SimpleNamespace()

    def fake_register(strategy, **kwargs):
        recorder.call_order.append("register_force_exit_callback")

    monkeypatch.setattr(mod, "assert_bnb_burn_disabled", fake_preflight)
    monkeypatch.setattr(mod, "init_nui_and_pg", fake_init)
    monkeypatch.setattr(mod, "register_force_exit_callback", fake_register)
    return captured


def test_run_pg6_bootstrap_calls_preflight_then_init_then_register(monkeypatch):
    """The 3 new calls must run in this exact order:
        1. assert_bnb_burn_disabled (preflight)
        2. init_nui_and_pg (creates self._pg, self._nui_client, schedules timer)
        3. register_force_exit_callback (REPLACES the default force_exit cb)

    Order matters: init_nui_and_pg creates self._nui_client; the
    register helper mutates that client. Calling register first would
    raise AttributeError on missing _nui_client."""
    recorder = _RecorderStub()
    _patch_pg6_targets(monkeypatch, recorder)

    s = _build_strategy_stub(dry_run=True, paper_mode=True)
    s._run_pg6_bootstrap()

    assert recorder.call_order == [
        "assert_bnb_burn_disabled",
        "init_nui_and_pg",
        "register_force_exit_callback",
    ], (
        f"_run_pg6_bootstrap sequence wrong. Expected preflight -> init -> "
        f"register; got: {recorder.call_order}"
    )


def test_run_pg6_bootstrap_propagates_cfg_allow_bnb_discount(monkeypatch):
    """The preflight must read ``cfg.allow_bnb_discount`` so an operator
    can opt-in to BNB-burn enrollment after acknowledging the realized_pnl
    consequence. Default False = fail-fast."""
    recorder = _RecorderStub()
    captured = _patch_pg6_targets(monkeypatch, recorder)

    s = _build_strategy_stub(dry_run=True, paper_mode=True, allow_bnb_discount=True)
    s._run_pg6_bootstrap()

    assert captured["preflight_kwargs"]["allow_override"] is True, (
        "Preflight must propagate cfg.allow_bnb_discount via allow_override "
        f"kwarg; got: {captured['preflight_kwargs']['allow_override']!r}"
    )
    assert captured["preflight_kwargs"]["fetcher_result"] == {
        "spotBNBBurn": False, "interestBNBBurn": False,
    }


def test_run_pg6_bootstrap_propagates_boot_check_error(monkeypatch):
    """When the preflight raises (e.g. account is BNB-burn enrolled with
    allow_override=False), _run_pg6_bootstrap MUST propagate the
    BootCheckError so the strategy container fails to start (CrashLoopBackoff
    is the operator's signal). Silently swallowing would defeat the HI-5
    invariant per STRATEGY_DEVELOPMENT_GUIDE.md §7.1."""
    recorder = _RecorderStub()
    _patch_pg6_targets(
        monkeypatch, recorder,
        preflight_raises=BootCheckError("simulated BNB-burn enrolled"),
    )

    s = _build_strategy_stub(dry_run=True, paper_mode=True)
    with pytest.raises(BootCheckError):
        s._run_pg6_bootstrap()

    # After the preflight raises, the L3 calls must NOT have happened.
    assert recorder.call_order == ["assert_bnb_burn_disabled"]
