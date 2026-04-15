"""Regression coverage for strategies/shared/risk_state.py (P02 / G4).

The helper persists ``_peak_equity`` and ``_halted`` to Redis so strategy
restarts don't lose drawdown-gate state. These tests stub the Redis client
with an in-memory dict so behaviour is deterministic and offline.

Covered:
  - round-trip (save / load) for peak and halted
  - fallback when no client is configured (REDIS_URL unset)
  - fallback when GET raises (simulated connection error)
  - fallback when the stored value is unparseable
  - empty strategy_id is rejected without hitting Redis
  - save returns False when client unavailable; True on success
  - halted serialisation uses "1" / "0" and round-trips correctly
  - client invalidation on error so the next call reconnects
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def risk_state(monkeypatch):
    """Reimport the module with a clean module-level client cache."""
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL_FILE", raising=False)
    import importlib
    import strategies.shared.risk_state as mod
    importlib.reload(mod)
    yield mod
    mod._set_client_for_test(None)


class _FakeRedis:
    """Minimal Redis stand-in supporting GET / SET / ping."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self.get_calls = 0
        self.set_calls = 0
        self.fail_get = False
        self.fail_set = False

    def get(self, key: str) -> str | None:
        self.get_calls += 1
        if self.fail_get:
            raise ConnectionError("simulated GET failure")
        return self._store.get(key)

    def set(self, key: str, value: str) -> bool:
        self.set_calls += 1
        if self.fail_set:
            raise ConnectionError("simulated SET failure")
        self._store[key] = value
        return True

    def ping(self) -> bool:
        return True


# ── round-trip ────────────────────────────────────────────────────────────────

def test_peak_round_trip(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.save_peak("s6", 12_345.67) is True
    assert risk_state.load_peak("s6", fallback=10_000.0) == 12_345.67


def test_halted_round_trip_true(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.save_halted("s6", True) is True
    assert risk_state.load_halted("s6", fallback=False) is True


def test_halted_round_trip_false(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.save_halted("s6", False) is True
    assert risk_state.load_halted("s6", fallback=True) is False


def test_halted_is_serialised_as_one_or_zero(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    risk_state.save_halted("s6", True)
    assert fake._store["risk:s6:halted"] == "1"

    risk_state.save_halted("s6", False)
    assert fake._store["risk:s6:halted"] == "0"


def test_peak_key_format(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    risk_state.save_peak("at_v11_ho", 9_500.0)
    assert "risk:at_v11_ho:peak" in fake._store


# ── fallback paths ────────────────────────────────────────────────────────────

def test_load_peak_fallback_when_no_client(risk_state):
    risk_state._set_client_for_test(None)
    # No REDIS_URL in env → _get_client returns None → fallback
    assert risk_state.load_peak("s6", fallback=10_000.0) == 10_000.0


def test_load_halted_fallback_when_no_client(risk_state):
    risk_state._set_client_for_test(None)
    assert risk_state.load_halted("s6", fallback=False) is False
    assert risk_state.load_halted("s6", fallback=True) is True


def test_save_peak_noop_when_no_client(risk_state):
    risk_state._set_client_for_test(None)
    assert risk_state.save_peak("s6", 12_345.67) is False


def test_save_halted_noop_when_no_client(risk_state):
    risk_state._set_client_for_test(None)
    assert risk_state.save_halted("s6", True) is False


def test_load_peak_fallback_on_get_error(risk_state):
    fake = _FakeRedis()
    fake.fail_get = True
    risk_state._set_client_for_test(fake)

    assert risk_state.load_peak("s6", fallback=10_000.0) == 10_000.0
    # Error path should invalidate the cached client so the next call
    # reconnects instead of reusing a broken connection.
    assert risk_state._client is None


def test_load_halted_fallback_on_get_error(risk_state):
    fake = _FakeRedis()
    fake.fail_get = True
    risk_state._set_client_for_test(fake)

    assert risk_state.load_halted("s6", fallback=False) is False
    assert risk_state._client is None


def test_save_peak_returns_false_on_set_error(risk_state):
    fake = _FakeRedis()
    fake.fail_set = True
    risk_state._set_client_for_test(fake)

    assert risk_state.save_peak("s6", 12_345.67) is False
    assert risk_state._client is None


def test_save_halted_returns_false_on_set_error(risk_state):
    fake = _FakeRedis()
    fake.fail_set = True
    risk_state._set_client_for_test(fake)

    assert risk_state.save_halted("s6", True) is False
    assert risk_state._client is None


def test_load_peak_fallback_on_unparseable_value(risk_state):
    fake = _FakeRedis()
    fake._store["risk:s6:peak"] = "not-a-float"
    risk_state._set_client_for_test(fake)

    assert risk_state.load_peak("s6", fallback=10_000.0) == 10_000.0


def test_load_peak_fallback_on_missing_key(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.load_peak("brand_new_strategy", fallback=5_000.0) == 5_000.0


def test_load_halted_fallback_on_missing_key(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.load_halted("brand_new_strategy", fallback=False) is False


# ── input validation ─────────────────────────────────────────────────────────

def test_empty_strategy_id_rejected_without_touching_redis(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    assert risk_state.load_peak("", fallback=10_000.0) == 10_000.0
    assert risk_state.save_peak("", 12_345.67) is False
    assert risk_state.load_halted("", fallback=False) is False
    assert risk_state.save_halted("", True) is False
    assert fake.get_calls == 0
    assert fake.set_calls == 0


# ── fallback contract: save-then-load round-trips even with float precision ──

def test_peak_precision_preserved(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    # repr() is used to preserve float precision exactly.
    value = 12_345.678_901_234_5
    risk_state.save_peak("s6", value)
    assert risk_state.load_peak("s6", fallback=0.0) == value


# ── multi-strategy isolation ─────────────────────────────────────────────────

def test_strategies_are_isolated_by_key(risk_state):
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    risk_state.save_peak("s1_vd", 1_000.0)
    risk_state.save_peak("s6_at", 2_000.0)
    risk_state.save_peak("s11_dca", 3_000.0)

    assert risk_state.load_peak("s1_vd",   fallback=0.0) == 1_000.0
    assert risk_state.load_peak("s6_at",   fallback=0.0) == 2_000.0
    assert risk_state.load_peak("s11_dca", fallback=0.0) == 3_000.0


# ── drawdown-gate scenario (the actual bug P02 fixes) ────────────────────────

def test_drawdown_scenario_restart_preserves_peak(risk_state):
    """Reproduction of the S6 drawdown-gate failure mode.

    Before: ``__init__`` resets _peak_equity to initial_equity; intra-session
    HWM is lost; drawdown check measures from the wrong baseline.
    After: load_peak restores the true HWM, circuit breaker fires correctly.
    """
    fake = _FakeRedis()
    risk_state._set_client_for_test(fake)

    initial_equity = 10_000.0
    # Session high before restart
    risk_state.save_peak("s6", 12_500.0)

    # Simulate container restart — __init__ would set _peak_equity=initial_equity.
    # With persistence enabled, on_start restores the true HWM from Redis.
    restored = risk_state.load_peak("s6", fallback=initial_equity)
    assert restored == 12_500.0

    # Equity dips to 9,500 — a 24% drawdown from the true HWM.
    equity_now = 9_500.0
    drawdown = (equity_now - restored) / restored
    assert drawdown < -0.20, "drawdown from true HWM must exceed circuit-breaker threshold"
