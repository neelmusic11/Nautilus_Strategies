"""B.0 boot-phase state-machine unit tests.

Behavioural tests (per `feedback_test_gates_must_be_behavioral.md`) for
the module shipped at `strategies/shared/b0_boot_phase.py`. The NT-V3
side ships AST + design-doc gates in `tests/test_b0_safety_first_boot.py`
(PR #37); this NS-side suite tests the runtime semantics:

  - Phase 0 PG-down loud-fail (subprocess invocation; checks exit code).
  - `b0_phase_allows` default-deny for unknown phase + unknown action.
  - `b0_enter_phase1` populates strategy attrs + returns recovered list.
  - `b0_promote_to_phase2` honors the dwell lower bound.
  - `b0_promote_to_phase3` refuses to skip phase 2; honors all four
    AND-gate conditions.
  - `b0_install_phase_promote_timer` is a no-op when `strategy.clock`
    is absent (host/test env).

Per `feedback_skip_in_acceptance_gates_is_silent_failure.md`: no test
in this suite uses `pytest.skip` for normal CI flow. The Phase 0
subprocess test gracefully degrades only when psycopg2 isn't installed
on the host (which is the same legitimate skip pattern the existing
`test_pg_connect_timeouts.py` uses) — and the in-process Phase 0 test
covers the no-DSN-configured path without needing psycopg2.
"""
from __future__ import annotations

import importlib
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

b0 = importlib.import_module("strategies.shared.b0_boot_phase")


# ─────────────────────────────────────────────────────────────────────────────
# Phase constants + allowed-action table
# ─────────────────────────────────────────────────────────────────────────────

def test_phase_constants_are_monotonic() -> None:
    assert b0.PHASE_DEGRADED == 0
    assert b0.PHASE_IMMEDIATE_SAFETY == 1
    assert b0.PHASE_POSITION_CARE == 2
    assert b0.PHASE_FULL_FUNCTIONALITY == 3


def test_allowed_actions_table_obeys_safety_invariants() -> None:
    """Phase 0/1/2 MUST NOT allow `enter_new_position` or
    `subscribe_full_universe`. This is the whole point of B.0 — the
    table is the load-bearing source of truth, so the invariant gets
    its own test even though it duplicates the table contents."""
    t = b0.ALLOWED_ACTIONS_BY_PHASE
    for phase in (b0.PHASE_DEGRADED, b0.PHASE_IMMEDIATE_SAFETY, b0.PHASE_POSITION_CARE):
        assert "enter_new_position" not in t[phase]
        assert "subscribe_full_universe" not in t[phase]
        assert "reconcile_full_universe" not in t[phase]
    # Phase 3 unlocks the entry + universe set
    assert "enter_new_position" in t[b0.PHASE_FULL_FUNCTIONALITY]
    assert "subscribe_full_universe" in t[b0.PHASE_FULL_FUNCTIONALITY]
    assert "reconcile_full_universe" in t[b0.PHASE_FULL_FUNCTIONALITY]
    # Phase 1 must permit `accept_force_exit` — the design's safety claim
    # ("force_exit accepted within 5s") depends on this.
    assert "accept_force_exit" in t[b0.PHASE_IMMEDIATE_SAFETY]
    assert "honor_existing_sl_tp" in t[b0.PHASE_IMMEDIATE_SAFETY]


# ─────────────────────────────────────────────────────────────────────────────
# b0_phase_allows — default-deny + known-good paths
# ─────────────────────────────────────────────────────────────────────────────

def test_phase_allows_default_denies_when_phase_unset() -> None:
    """A bare strategy with no `_b0_phase` attribute must read as
    PHASE_DEGRADED and reject every action. This is the safety
    invariant: a coding error that forgets to call `b0_enter_phase1`
    short-circuits every gate site, never panics."""
    strat = SimpleNamespace()
    for action in (
        "enter_new_position", "subscribe_full_universe",
        "reconcile_full_universe", "compute_indicators_full_universe",
        "honor_existing_sl_tp", "accept_force_exit",
    ):
        assert b0.b0_phase_allows(strat, action) is False


def test_phase_allows_default_denies_for_unknown_phase() -> None:
    """An unknown phase value (typo, fork, future) must read as deny."""
    strat = SimpleNamespace(_b0_phase=7)  # not in ALLOWED_ACTIONS_BY_PHASE
    assert b0.b0_phase_allows(strat, "enter_new_position") is False
    assert b0.b0_phase_allows(strat, "honor_existing_sl_tp") is False


def test_phase_allows_default_denies_for_unknown_action() -> None:
    """Even in phase 3, an unknown action key must read as deny —
    typos at gate sites should fail closed, not silently allow."""
    strat = SimpleNamespace(_b0_phase=b0.PHASE_FULL_FUNCTIONALITY)
    assert b0.b0_phase_allows(strat, "release_the_kraken") is False


def test_phase_allows_grants_phase1_safety_actions() -> None:
    strat = SimpleNamespace(_b0_phase=b0.PHASE_IMMEDIATE_SAFETY)
    assert b0.b0_phase_allows(strat, "honor_existing_sl_tp") is True
    assert b0.b0_phase_allows(strat, "accept_force_exit") is True
    assert b0.b0_phase_allows(strat, "enter_new_position") is False


def test_phase_allows_grants_phase3_full() -> None:
    strat = SimpleNamespace(_b0_phase=b0.PHASE_FULL_FUNCTIONALITY)
    for action in b0.ALLOWED_ACTIONS_BY_PHASE[b0.PHASE_FULL_FUNCTIONALITY]:
        assert b0.b0_phase_allows(strat, action) is True


# ─────────────────────────────────────────────────────────────────────────────
# b0_enter_phase1 — transition + attribute population
# ─────────────────────────────────────────────────────────────────────────────

def test_enter_phase1_with_empty_pg_still_transitions(monkeypatch) -> None:
    """Empty position list is the normal case for strategies with no
    open positions. The transition must still fire — phase 1 dwell is
    timer-driven from the moment of transition, not from position count."""

    def _fake_load(*_args, **_kwargs):
        return []

    monkeypatch.setattr(
        "strategies.shared.position_recovery.load_open_positions_from_pg",
        _fake_load,
    )
    fake_clock = [0.0]

    def _now():
        return fake_clock[0]

    cfg = SimpleNamespace(nui_strategy_id="test_strat")
    strat = SimpleNamespace(cfg=cfg, _pg=SimpleNamespace(_conn=object()))

    recovered = b0.b0_enter_phase1(strat, now_ts_fn=_now)
    assert recovered == []
    assert strat._b0_phase == b0.PHASE_IMMEDIATE_SAFETY
    assert strat._b0_phase_entered_at == 0.0
    assert strat._b0_open_positions_at_boot == []


def test_enter_phase1_loads_open_positions(monkeypatch) -> None:
    from strategies.shared.position_recovery import RecoveredOpenTrade

    fake_rows = [
        RecoveredOpenTrade(
            symbol="BTC", side="buy", pos_dir=1, qty=0.5,
            entry_price=50000.0, entry_ts_ns=0, nt_position_id="ATV11-BTC",
        ),
        RecoveredOpenTrade(
            symbol="ETH", side="sell", pos_dir=-1, qty=2.0,
            entry_price=3000.0, entry_ts_ns=0, nt_position_id="ATV11-ETH",
        ),
    ]

    def _fake_load(_conn, strategy_id, **_kw):
        assert strategy_id == "atv11"
        return fake_rows

    monkeypatch.setattr(
        "strategies.shared.position_recovery.load_open_positions_from_pg",
        _fake_load,
    )
    cfg = SimpleNamespace(nui_strategy_id="atv11")
    strat = SimpleNamespace(cfg=cfg, _pg=SimpleNamespace(_conn=object()))

    recovered = b0.b0_enter_phase1(strat, now_ts_fn=lambda: 1.0)
    assert recovered == fake_rows
    assert strat._b0_open_positions_at_boot == fake_rows


def test_enter_phase1_survives_pg_query_failure(monkeypatch) -> None:
    """A PG query failure inside phase 1 must NOT abort the transition —
    the strategy still enters phase 1 (with empty recovered list) so
    the force_exit callback gets registered and SLs from cfg fire."""

    def _fake_load(*_args, **_kwargs):
        raise RuntimeError("connection lost mid-query")

    monkeypatch.setattr(
        "strategies.shared.position_recovery.load_open_positions_from_pg",
        _fake_load,
    )
    cfg = SimpleNamespace(nui_strategy_id="atv11")
    strat = SimpleNamespace(cfg=cfg, _pg=SimpleNamespace(_conn=object()))

    recovered = b0.b0_enter_phase1(strat, now_ts_fn=lambda: 0.0)
    assert recovered == []
    assert strat._b0_phase == b0.PHASE_IMMEDIATE_SAFETY


# ─────────────────────────────────────────────────────────────────────────────
# b0_promote_to_phase2 — dwell gate
# ─────────────────────────────────────────────────────────────────────────────

def test_promote_to_phase2_refuses_below_dwell() -> None:
    fake_now = [10.0]
    strat = SimpleNamespace(
        _b0_phase=b0.PHASE_IMMEDIATE_SAFETY,
        _b0_phase_entered_at=10.0,
    )
    # Elapsed = 0.0, min_dwell = 5.0 → refuse
    assert b0.b0_promote_to_phase2(
        strat, min_dwell_s=5.0, now_ts_fn=lambda: fake_now[0],
    ) is False
    assert strat._b0_phase == b0.PHASE_IMMEDIATE_SAFETY


def test_promote_to_phase2_promotes_at_dwell() -> None:
    fake_now = [15.0]
    strat = SimpleNamespace(
        _b0_phase=b0.PHASE_IMMEDIATE_SAFETY,
        _b0_phase_entered_at=10.0,
    )
    # Elapsed = 5.0, min_dwell = 5.0 → promote
    assert b0.b0_promote_to_phase2(
        strat, min_dwell_s=5.0, now_ts_fn=lambda: fake_now[0],
    ) is True
    assert strat._b0_phase == b0.PHASE_POSITION_CARE
    assert strat._b0_phase_entered_at == 15.0


def test_promote_to_phase2_is_idempotent() -> None:
    """Calling promote when already in phase 2 (or higher) returns
    False without side-effects."""
    strat = SimpleNamespace(
        _b0_phase=b0.PHASE_POSITION_CARE,
        _b0_phase_entered_at=20.0,
    )
    assert b0.b0_promote_to_phase2(
        strat, min_dwell_s=0.0, now_ts_fn=lambda: 100.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE
    assert strat._b0_phase_entered_at == 20.0  # untouched


# ─────────────────────────────────────────────────────────────────────────────
# b0_promote_to_phase3 — four AND-gate conditions + no-skip-phase-2
# ─────────────────────────────────────────────────────────────────────────────

def _phase2_strat(**overrides) -> SimpleNamespace:
    """Build a strategy ready for phase-3 promotion with all gates
    defaulting to PASS. Tests override individual gates to fail."""
    base = dict(
        _b0_phase=b0.PHASE_POSITION_CARE,
        _b0_phase_entered_at=0.0,
        _b0_reconciliation_clean=True,
        _b0_indicators_rebuilt=True,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_promote_to_phase3_refuses_to_skip_phase_2() -> None:
    """Loud safety: calling promote_to_phase3 on a phase-1 strategy
    must never silently fast-forward to phase 3. The strategy stays
    in phase 1 and the function returns False."""
    strat = _phase2_strat(_b0_phase=b0.PHASE_IMMEDIATE_SAFETY)
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=0.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: 1.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_IMMEDIATE_SAFETY


def test_promote_to_phase3_refuses_below_dwell() -> None:
    strat = _phase2_strat()
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=60.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 10.0,  # elapsed = 10s < 60s
        sidecar_age_fn=lambda: 1.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE


def test_promote_to_phase3_refuses_when_recon_unclean() -> None:
    strat = _phase2_strat(_b0_reconciliation_clean=False)
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=0.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: 1.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE


def test_promote_to_phase3_refuses_when_indicators_not_rebuilt() -> None:
    strat = _phase2_strat(_b0_indicators_rebuilt=False)
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=0.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: 1.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE


def test_promote_to_phase3_refuses_when_sidecar_stale() -> None:
    strat = _phase2_strat()
    # cache_age_s = 600 >= 300 → fail-closed
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=0.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: 600.0,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE


def test_promote_to_phase3_refuses_when_sidecar_age_unknown() -> None:
    """Sidecar age None (probe failed) must fail-closed, not fail-open."""
    strat = _phase2_strat()
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=0.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: None,
    ) is False
    assert strat._b0_phase == b0.PHASE_POSITION_CARE


def test_promote_to_phase3_promotes_when_all_gates_pass() -> None:
    strat = _phase2_strat()
    assert b0.b0_promote_to_phase3(
        strat, min_dwell_s=60.0, sidecar_max_age_s=300.0,
        now_ts_fn=lambda: 100.0, sidecar_age_fn=lambda: 1.0,
    ) is True
    assert strat._b0_phase == b0.PHASE_FULL_FUNCTIONALITY


# ─────────────────────────────────────────────────────────────────────────────
# b0_install_phase_promote_timer — host-environment graceful degrade
# ─────────────────────────────────────────────────────────────────────────────

def test_install_phase_promote_timer_warns_when_clock_absent(caplog) -> None:
    """Strategy with no clock (test/host env) must not crash; the
    function returns the callback so tests can drive promotions manually."""
    strat = SimpleNamespace()  # no .clock
    cb = b0.b0_install_phase_promote_timer(strat)
    assert callable(cb)
    # Calling the callback on a strategy with no _b0_phase is also safe
    cb(None)  # no-op, no exception


def test_install_phase_promote_timer_calls_clock_set_timer() -> None:
    """When clock is present, the function wires set_timer with the
    expected name + cadence."""
    captured: dict[str, object] = {}

    class _Clock:
        def set_timer(self, *, name, interval, callback):
            captured["name"] = name
            captured["interval"] = interval
            captured["callback"] = callback

    strat = SimpleNamespace(clock=_Clock())
    b0.b0_install_phase_promote_timer(strat, cadence_s=0.5)
    assert captured["name"] == "b0_phase_promote"
    assert captured["interval"].total_seconds() == pytest.approx(0.5, abs=1e-6)
    assert callable(captured["callback"])


# ─────────────────────────────────────────────────────────────────────────────
# b0_phase0_pg_health_check — no-DSN + subprocess loud-fail
# ─────────────────────────────────────────────────────────────────────────────

def test_phase0_no_dsn_exits_nonzero() -> None:
    """Empty DSN must trigger the loud-fail path. SystemExit is the
    cleanest signal — pytest can catch it."""
    with pytest.raises(SystemExit) as excinfo:
        b0.b0_phase0_pg_health_check("", retries=1, retry_delay_s=0.0)
    assert excinfo.value.code == b0.PHASE0_EXIT_CODE


def test_phase0_no_dsn_invokes_ops_alert() -> None:
    """The ops_alert hook must fire on the loud-fail path so the
    operator gets paged. Hook receives (severity, message)."""
    captured = []

    def _alert(severity, message):
        captured.append((severity, message))

    with pytest.raises(SystemExit):
        b0.b0_phase0_pg_health_check(
            "", retries=1, retry_delay_s=0.0, ops_alert=_alert,
        )
    assert captured, "ops_alert must fire on no-DSN failure"
    assert captured[0][0] == "CRITICAL"
    msg = captured[0][1]
    assert (
        "database" in msg.lower() or "connection string" in msg.lower()
    ), f"alert message should describe the database/connection problem: {msg!r}"


def test_phase0_pg_unreachable_subprocess_exit_2() -> None:
    """Behavioural subprocess test: invoking b0_phase0_pg_health_check
    against an unreachable DSN in a clean subprocess must produce a
    non-zero exit code (specifically 2 per design). Substring grep on
    `sys.exit(2)` is insufficient — only a subprocess run proves the
    exit fires at the expected path.

    The test gracefully degrades when psycopg2 is not installed on the
    host (matches the existing `test_pg_connect_timeouts.py` pattern;
    an inventory test, not an acceptance gate).
    """
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        pytest.skip(
            "psycopg2 not installed on host — Phase 0 subprocess test "
            "requires the same dep the production container has. The "
            "in-process empty-DSN test above already covers the "
            "loud-fail behaviour without psycopg2."
        )

    bad_dsn = "postgresql://nope:nope@127.0.0.1:1/none_db"
    code = (
        f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "from strategies.shared.b0_boot_phase import b0_phase0_pg_health_check; "
        f"b0_phase0_pg_health_check({bad_dsn!r}, retries=1, retry_delay_s=0.0, "
        f"connect_timeout_s=1.0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode != 0, (
        "b0_phase0_pg_health_check must exit non-zero when PG is "
        f"unreachable. Got returncode={result.returncode}, "
        f"stderr={result.stderr!r}"
    )
    assert result.returncode == b0.PHASE0_EXIT_CODE, (
        f"Expected exit code {b0.PHASE0_EXIT_CODE}, got "
        f"{result.returncode}. stderr={result.stderr!r}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Convenience marker hooks
# ─────────────────────────────────────────────────────────────────────────────

def test_mark_reconciliation_clean_is_idempotent() -> None:
    strat = SimpleNamespace()
    b0.b0_mark_reconciliation_clean(strat)
    assert strat._b0_reconciliation_clean is True
    # Second call — no-op, still True
    b0.b0_mark_reconciliation_clean(strat)
    assert strat._b0_reconciliation_clean is True


def test_mark_indicators_rebuilt_is_idempotent() -> None:
    strat = SimpleNamespace()
    b0.b0_mark_indicators_rebuilt(strat)
    assert strat._b0_indicators_rebuilt is True
    b0.b0_mark_indicators_rebuilt(strat)
    assert strat._b0_indicators_rebuilt is True
