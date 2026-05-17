"""Phase 3c — SL-08 PG-6: HI-5 BNB-burn preflight + L3 SDK bootstrap.

Mirrors strategies/S5/.../tests/test_on_start_pg6_boot.py exactly, with
SL-08 class/module names substituted. Tests are inspect-based (no NT engine
wiring) following the _run_pg6_bootstrap extractable-helper pattern.

Per SLBT plan §5.1 PG-6 + STRATEGY_DEVELOPMENT_GUIDE.md §7.1/§9.1.
"""
from __future__ import annotations

import inspect
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfg(**kw):
    return RalliV1_NTConfig(strategy_id="S4-test", **kw)


def _states_with_open_count(n: int) -> dict:
    states = {}
    for i in range(n):
        ns = SimpleNamespace(entry_price=1.0 if i < n else None)
        states[f"SYM{i}"] = ns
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


def test_nui_heartbeat_calls_poll_with_kwargs():
    """Heartbeat must call self._nui_client.poll(...) with equity/open_pnl/
    open_positions/drawdown_pct — same shape as SL-11."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg()
    s._states = _states_with_open_count(0)
    mock_client = MagicMock()
    s._nui_client = mock_client

    from unittest.mock import patch as _patch
    with _patch(
        "strategies.shared.futures_risk.get_strategy_equity",
        return_value=1000.0,
    ):
        s._nui_heartbeat(None)

    assert mock_client.poll.called, "_nui_heartbeat must call _nui_client.poll"
    _, kwargs = mock_client.poll.call_args
    assert "equity" in kwargs or len(mock_client.poll.call_args.args) >= 1


def test_nui_heartbeat_swallows_exceptions():
    """A failing poll must not propagate — heartbeat crash kills the strategy."""
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg()
    s._states = {}
    mock_client = MagicMock()
    mock_client.poll.side_effect = RuntimeError("poll failed")
    s._nui_client = mock_client

    from unittest.mock import patch as _patch
    with _patch(
        "strategies.shared.futures_risk.get_strategy_equity",
        return_value=1000.0,
    ):
        s._nui_heartbeat(None)  # must not raise


# ---------------------------------------------------------------------------
# PG-6 — _run_pg6_bootstrap call order + propagation
# ---------------------------------------------------------------------------

def _run_pg6_bootstrap_with_mocks(cfg, *, allow_bnb_discount=False):
    """Run _run_pg6_bootstrap on a bare __new__ instance with SDK mocked."""
    import strategies.shared.nui_pg_wiring as _wiring

    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = cfg

    recorded = []

    def _fake_assert(fetcher, *, allow_override):
        recorded.append(("assert_bnb_burn_disabled", allow_override))

    def _fake_init_nui(strategy):
        recorded.append(("init_nui_and_pg",))
        strategy._pg = MagicMock()
        strategy._nui_client = MagicMock()

    def _fake_register_force_exit(strategy, **kw):
        recorded.append(("register_force_exit_callback",))

    with (
        patch("strategies.shared.boot_checks.assert_bnb_burn_disabled", _fake_assert),
        patch.object(_wiring, "init_nui_and_pg", _fake_init_nui),
        patch.object(_wiring, "register_force_exit_callback", _fake_register_force_exit),
    ):
        s._run_pg6_bootstrap()

    return recorded


def test_run_pg6_bootstrap_call_order():
    """Ordering: assert_bnb_burn_disabled → init_nui_and_pg →
    register_force_exit_callback.

    The assert must come BEFORE SDK init so a bad BNB-burn account never
    reaches PgTradeWriter.connect(); init must come before force_exit so
    _nui_client is set when the callback is registered."""
    cfg = _cfg(dry_run=True)
    recorded = _run_pg6_bootstrap_with_mocks(cfg)
    names = [r[0] for r in recorded]
    assert names == [
        "assert_bnb_burn_disabled",
        "init_nui_and_pg",
        "register_force_exit_callback",
    ]


def test_run_pg6_bootstrap_propagates_allow_bnb_discount():
    """cfg.allow_bnb_discount=True must be forwarded to assert_bnb_burn_disabled."""
    cfg = _cfg(dry_run=True, allow_bnb_discount=True)
    recorded = _run_pg6_bootstrap_with_mocks(cfg, allow_bnb_discount=True)
    assert_call = next(r for r in recorded if r[0] == "assert_bnb_burn_disabled")
    assert assert_call[1] is True


def test_run_pg6_bootstrap_propagates_boot_check_error():
    """BootCheckError from assert_bnb_burn_disabled must propagate up so the
    container CrashLoopBackoffs on BNB-burn enrollment."""
    from strategies.shared.boot_checks import BootCheckError

    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = _cfg(dry_run=True)

    with patch(
        "strategies.shared.boot_checks.assert_bnb_burn_disabled",
        side_effect=BootCheckError("BNB burn enrolled"),
    ):
        with pytest.raises(BootCheckError):
            s._run_pg6_bootstrap()
