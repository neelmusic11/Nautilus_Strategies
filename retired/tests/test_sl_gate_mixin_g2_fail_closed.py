"""P06 / F15.1 regression — G2 funding-gate must fail-closed on DB errors.

Week 1 audit P06 (Development/audits/week1_critical_path/phase3_solutions/
refactorings/P06_F15_1_g2_db_error.md): previously a SQLite load failure
silently left the funding curve empty and ``_sl_g2_ok`` returned True for
any symbol — a fail-open at the risk boundary. The fix records the error,
blocks entries for symbols with a calibrated threshold, and exposes
counters so ops can see the block rate.

These tests construct a minimal object with the ``SLGateMixin`` and the
subset of config attributes the init path reads. They do not import NT —
the mixin is intentionally decoupled from ``nautilus_trader`` so this
runs in any environment.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
MIXIN_PY = ROOT / "strategies" / "shared" / "sl_gate_mixin.py"


def _load_mixin_module():
    """Load the mixin module from the strategies/ tree."""
    spec = importlib.util.spec_from_file_location("sl_gate_mixin_under_test", MIXIN_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules["sl_gate_mixin_under_test"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mixin_mod():
    return _load_mixin_module()


def _make_cfg(**overrides) -> SimpleNamespace:
    base = dict(
        g2_enabled=True,
        g2_ho_enabled=False,
        s13_enabled=False,
        s14_enabled=False,
        reg_v11_enabled=False,
        g9_liq_enabled=False,
        vscore_enabled=False,
        gamma_enabled=False,
        btc_sma_bars=4800,
        g2_thresholds={"BTCUSDT": 0.0001, "ETHUSDT": 0.0001},
        universe=("BTCUSDT", "ETHUSDT"),
        db_path="",
        g2_fail_mode="closed",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_strategy(mixin_mod, cfg):
    """Build a lightweight instance that satisfies the mixin's duck-typing."""
    cls = type("FakeStrategy", (mixin_mod.SLGateMixin,), {})
    obj = cls()
    obj.cfg = cfg
    # BTC buffer contract — real strategies pass a deque; _sl_gates_init
    # reads .maxlen on it. Empty is fine because the G2 path does not
    # inspect BTC closes.
    obj._btc_closes = deque(maxlen=14_000)
    return obj


def test_no_db_path_records_failure_and_fails_closed(mixin_mod):
    obj = _make_strategy(mixin_mod, _make_cfg(db_path=""))
    obj._sl_gates_init()

    assert obj._sl_funding_loaded is False
    assert obj._sl_funding_load_error == "no db_path configured"
    assert obj._sl_g2_load_failures == 1

    # Threshold is calibrated for BTCUSDT → blocked in fail-closed mode.
    assert obj._sl_g2_ok("BTCUSDT") is False
    assert obj._sl_g2_fail_closed_count == 1


def test_sqlite_load_error_records_repr_and_fails_closed(mixin_mod, tmp_path):
    # Point db_path at a non-existent file and make the universe non-empty;
    # sqlite3.connect itself will succeed against a missing file, but the
    # SELECT against the (nonexistent) table raises OperationalError.
    db_file = tmp_path / "nonexistent.sqlite"
    obj = _make_strategy(mixin_mod, _make_cfg(db_path=str(db_file)))
    obj._sl_gates_init()

    assert obj._sl_funding_loaded is False
    assert obj._sl_funding_load_error is not None
    assert "OperationalError" in obj._sl_funding_load_error
    assert obj._sl_g2_load_failures == 1

    assert obj._sl_g2_ok("BTCUSDT") is False
    assert obj._sl_g2_fail_closed_count == 1


def _seed_funding_db(db_file: Path, symbol: str, rates: list[float]) -> None:
    con = sqlite3.connect(str(db_file))
    con.execute(
        "CREATE TABLE funding_rates "
        "(symbol TEXT NOT NULL, ts_ns INTEGER NOT NULL, rate REAL NOT NULL)"
    )
    base_ts = 1_700_000_000_000_000_000
    con.executemany(
        "INSERT INTO funding_rates(symbol, ts_ns, rate) VALUES (?, ?, ?)",
        [(symbol, base_ts + i * 1_000, r) for i, r in enumerate(rates)],
    )
    con.commit()
    con.close()


def test_healthy_load_passes_when_rate_under_threshold(mixin_mod, tmp_path):
    db_file = tmp_path / "funding.sqlite"
    _seed_funding_db(db_file, "BTCUSDT", [0.00005])  # under 0.0001 threshold
    _seed_funding_db.__dict__  # keep flake8 quiet about unused return

    obj = _make_strategy(mixin_mod, _make_cfg(db_path=str(db_file)))
    obj._sl_gates_init()

    assert obj._sl_funding_loaded is True
    assert obj._sl_funding_load_error is None
    assert obj._sl_funding_loaded_at > 0.0

    assert obj._sl_g2_ok("BTCUSDT") is True
    assert obj._sl_g2_fail_closed_count == 0


def test_healthy_load_blocks_when_rate_over_threshold(mixin_mod, tmp_path):
    db_file = tmp_path / "funding.sqlite"
    _seed_funding_db(db_file, "BTCUSDT", [0.00050])  # over 0.0001 threshold

    obj = _make_strategy(mixin_mod, _make_cfg(db_path=str(db_file)))
    obj._sl_gates_init()

    # Blocked by the regime check (funding > threshold) — NOT by fail-closed.
    assert obj._sl_g2_ok("BTCUSDT") is False
    # The fail-closed counter MUST NOT increment on a healthy-path block.
    assert obj._sl_g2_fail_closed_count == 0


def test_stale_curve_flips_to_fail_closed(mixin_mod, tmp_path, monkeypatch):
    db_file = tmp_path / "funding.sqlite"
    _seed_funding_db(db_file, "BTCUSDT", [0.00005])

    obj = _make_strategy(mixin_mod, _make_cfg(db_path=str(db_file)))
    obj._sl_gates_init()
    assert obj._sl_funding_loaded is True

    # Simulate wall-clock advancing past the 24h TTL by monkey-patching the
    # time source the mixin uses.
    load_ts = obj._sl_funding_loaded_at
    monkeypatch.setattr(
        mixin_mod.time,
        "monotonic",
        lambda: load_ts + mixin_mod._SL_FUNDING_TTL_SECONDS + 1,
    )

    assert obj._sl_funding_stale() is True
    assert obj._sl_g2_ok("BTCUSDT") is False
    assert obj._sl_g2_fail_closed_count == 1


def test_unknown_symbol_without_threshold_still_allowed(mixin_mod, tmp_path):
    # P06 must only fail-closed when a threshold is calibrated for the
    # symbol. Symbols with no calibration keep the "gate N/A → allow" branch.
    db_file = tmp_path / "funding.sqlite"
    _seed_funding_db(db_file, "BTCUSDT", [0.00005])

    cfg = _make_cfg(db_path=str(db_file), g2_thresholds={"BTCUSDT": 0.0001})
    obj = _make_strategy(mixin_mod, cfg)
    obj._sl_gates_init()

    # SOLUSDT has no calibration → allowed regardless of data state.
    assert obj._sl_g2_ok("SOLUSDT") is True
    assert obj._sl_g2_fail_closed_count == 0


def test_fail_mode_open_restores_pre_p06_behaviour(mixin_mod, tmp_path):
    # Rollback contract: setting g2_fail_mode="open" must pass entries even
    # when the curve is missing. No counter increment in rollback mode.
    obj = _make_strategy(
        mixin_mod, _make_cfg(db_path="", g2_fail_mode="open"),
    )
    obj._sl_gates_init()

    assert obj._sl_funding_loaded is False
    assert obj._sl_g2_ok("BTCUSDT") is True
    assert obj._sl_g2_fail_closed_count == 0


def test_reload_helper_recovers_from_transient_failure(mixin_mod, tmp_path):
    # Boot with a broken db_path → gate fails-closed. Then repair the path
    # and call the opt-in reload helper. Subsequent checks must pass.
    bad = tmp_path / "missing.sqlite"
    good = tmp_path / "funding.sqlite"
    _seed_funding_db(good, "BTCUSDT", [0.00005])

    cfg = _make_cfg(db_path=str(bad))
    obj = _make_strategy(mixin_mod, cfg)
    obj._sl_gates_init()
    assert obj._sl_g2_ok("BTCUSDT") is False

    # Simulate the operator restoring the DB: point the live cfg at it and
    # invoke the reload helper the strategy would call from its timer.
    obj.cfg.db_path = str(good)
    assert obj._sl_reload_funding() is True
    assert obj._sl_g2_ok("BTCUSDT") is True


def test_universe_empty_is_neutral_not_failure(mixin_mod, tmp_path):
    # Startup path where no universe is configured yet (e.g. backtest harness
    # bootstrap) must not poison the load-error field — otherwise every
    # subsequent call with a populated universe would still fail-closed.
    db_file = tmp_path / "funding.sqlite"
    _seed_funding_db(db_file, "BTCUSDT", [0.00005])

    cfg = _make_cfg(db_path=str(db_file), universe=())
    obj = _make_strategy(mixin_mod, cfg)
    obj._sl_gates_init()

    assert obj._sl_funding_load_error is None
    assert obj._sl_funding_loaded is True
    # Unknown symbol w/ no threshold still allowed — no regression.
    assert obj._sl_g2_ok("ANYUSDT") is True
