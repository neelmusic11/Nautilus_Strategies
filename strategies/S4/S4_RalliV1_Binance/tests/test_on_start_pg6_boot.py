"""Phase 3c — SL-08 PG-6: HI-5 BNB-burn preflight + L3 SDK bootstrap.

Mirrors strategies/S5/.../tests/test_on_start_pg6_boot.py exactly, with
SL-08 class/module names substituted. Tests are inspect-based (no NT engine
wiring) following the _run_pg6_bootstrap extractable-helper pattern.

Per SLBT plan §5.1 PG-6 + STRATEGY_DEVELOPMENT_GUIDE.md §7.1/§9.1.
"""
from __future__ import annotations

import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfg(**kw):
    return RalliV1_NTConfig(strategy_id="S4-test", **kw)


def _states_with_open_count(n: int) -> dict:
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import _SymState
    states = {}
    for i in range(n):
        st = _SymState()
        st.entry_price = 100.0 + i
        states[f"SYM{i}"] = st
    return states


# ---------------------------------------------------------------------------
# PG-1 — SDK bootstrap config fields present in RalliV1_NTConfig
# ---------------------------------------------------------------------------

def test_config_has_pg_dsn():
    cfg = _cfg()
    assert hasattr(cfg, "pg_dsn"), "RalliV1_NTConfig must have pg_dsn field"
    assert cfg.pg_dsn == ""


def test_config_has_pg_marketdata_dsn():
    cfg = _cfg()
    assert hasattr(cfg, "pg_marketdata_dsn"), (
        "RalliV1_NTConfig must have pg_marketdata_dsn field"
    )
    assert cfg.pg_marketdata_dsn == ""


def test_config_has_nui_display_name():
    cfg = _cfg()
    assert hasattr(cfg, "nui_display_name")
    assert cfg.nui_display_name == "S4 RalliV1"


def test_config_has_nui_version():
    cfg = _cfg()
    assert hasattr(cfg, "nui_version")
    assert cfg.nui_version == "1.0.0"


def test_config_has_heartbeat_interval_secs():
    cfg = _cfg()
    assert hasattr(cfg, "heartbeat_interval_secs")
    assert cfg.heartbeat_interval_secs == 180


def test_config_has_allow_bnb_discount():
    cfg = _cfg()
    assert hasattr(cfg, "allow_bnb_discount")
    assert cfg.allow_bnb_discount is False


def test_config_has_settlement_currency():
    cfg = _cfg()
    assert hasattr(cfg, "settlement_currency")
    assert cfg.settlement_currency == "USDT"


# ---------------------------------------------------------------------------
# PG-6 — _fetch_bnb_burn_status
# ---------------------------------------------------------------------------

def test_fetch_bnb_burn_status_dry_run_returns_safe_stub():
    """dry_run=True -> stub {spotBNBBurn: False, interestBNBBurn: False}."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True, paper_mode=False)
    result = s._fetch_bnb_burn_status()
    assert result == {"spotBNBBurn": False, "interestBNBBurn": False}


def test_fetch_bnb_burn_status_paper_mode_returns_safe_stub():
    """paper_mode=True -> stub regardless of dry_run."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=False, paper_mode=True)
    result = s._fetch_bnb_burn_status()
    assert result == {"spotBNBBurn": False, "interestBNBBurn": False}


def test_fetch_bnb_burn_status_live_raises_not_implemented():
    """live mode (dry_run=False AND paper_mode=False) -> NotImplementedError."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=False, paper_mode=False)
    with pytest.raises(NotImplementedError):
        s._fetch_bnb_burn_status()


def test_fetch_bnb_burn_status_propagates_through_assert_bnb_burn_disabled():
    """End-to-end: assert_bnb_burn_disabled(fetcher) with safe stub passes."""
    from strategies.shared.boot_checks import assert_bnb_burn_disabled

    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True)
    assert_bnb_burn_disabled(
        s._fetch_bnb_burn_status,
        allow_override=False,
    )   # must not raise


# ---------------------------------------------------------------------------
# PG-6 — _nui_heartbeat method
# ---------------------------------------------------------------------------

def test_nui_heartbeat_method_exists_on_class():
    assert hasattr(RalliV1_NTStrategy, "_nui_heartbeat"), (
        "_nui_heartbeat must be defined on RalliV1_NTStrategy so "
        "init_nui_and_pg can validate and schedule it at boot time."
    )
    assert callable(RalliV1_NTStrategy._nui_heartbeat)


class _PollStub:
    def __init__(self, raises=None):
        self.poll_calls: list[dict] = []
        self._raises = raises

    def poll(self, **kwargs):
        if self._raises is not None:
            raise self._raises
        self.poll_calls.append(kwargs)


def test_nui_heartbeat_calls_poll_with_kwargs():
    """Heartbeat must call self._nui_client.poll(...) with equity/open_pnl/
    open_positions/drawdown_pct."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg()
    s._states = _states_with_open_count(2)
    stub = _PollStub()
    s._nui_client = stub
    s._nui_heartbeat(None)
    assert len(stub.poll_calls) == 1
    kw = stub.poll_calls[0]
    assert "equity" in kw
    assert "open_pnl" in kw
    assert "open_positions" in kw
    assert "drawdown_pct" in kw
    assert kw["open_positions"] == 2


def test_nui_heartbeat_swallows_exceptions():
    """A failing poll must not propagate — heartbeat crash kills the strategy."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg()
    s._states = {}
    s._nui_client = _PollStub(raises=RuntimeError("poll failed"))
    s._nui_heartbeat(None)  # must not raise


# ---------------------------------------------------------------------------
# PG-6 — _run_pg6_bootstrap call order + propagation
# ---------------------------------------------------------------------------

class _RecorderStub:
    def __init__(self):
        self.call_order: list[str] = []


def _patch_pg6_targets(monkeypatch, recorder, *, preflight_raises=None):
    """Patch the three module-level call sites at the strategy module
    (where they are imported) so monkeypatch.setattr replaces the local
    binding. Mirrors SL-11 test pattern."""
    import strategies.S4.S4_RalliV1_Binance.RalliV1_NT as mod

    captured: dict = {}

    def fake_preflight(fetcher, *, allow_override=False):
        recorder.call_order.append("assert_bnb_burn_disabled")
        captured["allow_override"] = allow_override
        if preflight_raises is not None:
            raise preflight_raises

    def fake_init(strategy):
        recorder.call_order.append("init_nui_and_pg")
        strategy._nui_client = types.SimpleNamespace(
            set_command_callback=lambda *a, **kw: None,
        )
        strategy._pg = types.SimpleNamespace()

    def fake_register(strategy, **kw):
        recorder.call_order.append("register_force_exit_callback")

    monkeypatch.setattr(mod, "assert_bnb_burn_disabled", fake_preflight)
    monkeypatch.setattr(mod, "init_nui_and_pg", fake_init)
    monkeypatch.setattr(mod, "register_force_exit_callback", fake_register)
    return captured


def test_run_pg6_bootstrap_call_order(monkeypatch):
    """Ordering: assert_bnb_burn_disabled → init_nui_and_pg →
    register_force_exit_callback. Mirrors SL-11 STRATEGY_DEVELOPMENT_GUIDE §9."""
    recorder = _RecorderStub()
    _patch_pg6_targets(monkeypatch, recorder)
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True)
    s._run_pg6_bootstrap()
    assert recorder.call_order == [
        "assert_bnb_burn_disabled",
        "init_nui_and_pg",
        "register_force_exit_callback",
    ]


def test_run_pg6_bootstrap_propagates_allow_bnb_discount(monkeypatch):
    """cfg.allow_bnb_discount=True must be forwarded to the preflight."""
    recorder = _RecorderStub()
    captured = _patch_pg6_targets(monkeypatch, recorder)
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True, allow_bnb_discount=True)
    s._run_pg6_bootstrap()
    assert captured["allow_override"] is True


def test_run_pg6_bootstrap_propagates_boot_check_error(monkeypatch):
    """BootCheckError from assert_bnb_burn_disabled must propagate up so the
    container CrashLoopBackoffs on BNB-burn enrollment."""
    from strategies.shared.boot_checks import BootCheckError

    recorder = _RecorderStub()
    _patch_pg6_targets(monkeypatch, recorder,
                       preflight_raises=BootCheckError("BNB burn enrolled"))
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True)
    with pytest.raises(BootCheckError):
        s._run_pg6_bootstrap()
