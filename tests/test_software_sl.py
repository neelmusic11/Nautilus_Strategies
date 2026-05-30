"""
test_software_sl.py — OBSOLETE pre-v3.0.0 unit tests for SoftwareSLMonitor.

Status: MODULE-LEVEL SKIP. The `SoftwareSLMonitor` v13 unit (and the
`run.strategy_runtime` / `run.runtime_config` modules this test imports)
do not exist anywhere in the current NS tree — they were a fragment of an
earlier project layout that pre-dates the v3.0.0 cutover. The
functionality covered (price-trigger SL monitors, retry placement,
db-resident recovery) is now folded into the per-strategy bridge actor
+ NT-core's native SL handling.

Per `~/.claude/projects/-home-neelesh/memory/project_state_audit_2026_05_30.md`
§3.A this test was the lone NS-side blocker for full Phase A cancel-gate
sign-off (pytest baseline parity). NT-V3 closed the equivalent
`tests/test_sdk_smoke.py` problem in PR #26 (`chore/pytest-baseline-cleanup`,
commit `6d32563`) via the same module-level skip pattern.

To revive: locate the modern equivalents of the imports below in the
post-v3.0.0 tree (most likely paths: `strategies/shared/`,
`strategies/<S*>/`, or NT-core's `live/order_management`), rewrite the
tests against those modules, then drop the skip.
"""
from __future__ import annotations

import pytest

pytest.skip(
    "Obsolete pre-v3.0.0 test: SoftwareSLMonitor + run.strategy_runtime + "
    "run.runtime_config modules do not exist in the current tree. "
    "See module docstring for revival instructions.",
    allow_module_level=True,
)

# --- Original imports retained below as documentation of what the test
# --- expected — kept so a future revival commit can grep for the names.

import sqlite3  # noqa: E402, F401
import types  # noqa: E402, F401
from datetime import datetime, timedelta  # noqa: E402, F401
from pathlib import Path  # noqa: E402, F401
from unittest.mock import MagicMock  # noqa: E402, F401

import pandas as pd  # noqa: E402, F401

import run.strategy_runtime as _sr  # noqa: E402, F401  # MISSING MODULE
from run.strategy_runtime import _ensure_trades_db, _db  # noqa: E402, F401  # MISSING MODULE
from run.runtime_config import RuntimeConfig  # noqa: E402, F401  # MISSING MODULE

# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_trades_db(tmp_path: Path) -> Path:
    db = tmp_path / "trades.sqlite"
    _ensure_trades_db(db)
    return db


def _make_stub(db: Path, ssl_cfg: dict | None = None) -> types.SimpleNamespace:
    """
    Minimal stub for SoftwareSLMonitor methods.
    Provides all attributes accessed by _arm_software_sl, _check_software_sl_monitors,
    _fire_software_sl, _retry_sl_placement, _clear_software_sl, _recover_software_sl_monitors.
    """
    import dataclasses
    cfg = dataclasses.replace(
        RuntimeConfig(),
        strategy_id   = "test_ssl",
        dry_run       = True,
        software_sl   = ssl_cfg or {
            "enabled":             True,
            "retry_interval_secs": 300,
            "max_retries":         3,
            "alert_on_activation": False,   # suppress Telegram in tests
            "alert_on_trigger":    False,
        },
    )

    class _Strategy:
        def on_position_closed(self, *a, **kw): pass

    stub = types.SimpleNamespace(
        trades_db_path          = db,
        config                  = cfg,
        _equity                 = 10_000.0,
        _peak_equity            = 10_000.0,
        _halted                 = False,
        _open_positions         = {},
        _last_exit              = {},
        strategy                = _Strategy(),
        _ui                     = None,
        _redis                  = _sr._RedisClient(),
        _capital_pool           = None,
        _pool_reserved          = {},
        dry_run                 = True,
        _software_sl_monitors   = {},
        _exchange_sl_orders     = {},
        _exchange               = MagicMock(),
        _ensure_exchange        = lambda: None,
        _bar_buffers            = {},
    )

    # Wire all SoftwareSLMonitor methods from StrategyRuntime
    stub._arm_software_sl              = types.MethodType(_sr.StrategyRuntime._arm_software_sl, stub)
    stub._check_software_sl_monitors   = types.MethodType(_sr.StrategyRuntime._check_software_sl_monitors, stub)
    stub._fire_software_sl             = types.MethodType(_sr.StrategyRuntime._fire_software_sl, stub)
    stub._retry_sl_placement           = types.MethodType(_sr.StrategyRuntime._retry_sl_placement, stub)
    stub._update_sl_db                 = types.MethodType(_sr.StrategyRuntime._update_sl_db, stub)
    stub._clear_software_sl            = types.MethodType(_sr.StrategyRuntime._clear_software_sl, stub)
    stub._recover_software_sl_monitors = types.MethodType(_sr.StrategyRuntime._recover_software_sl_monitors, stub)
    if hasattr(_sr.StrategyRuntime, "_pending_exit_orders_store"):
        stub._pending_exit_orders_store = types.MethodType(
            _sr.StrategyRuntime._pending_exit_orders_store, stub
        )
    if hasattr(_sr.StrategyRuntime, "_require_exchange"):
        stub._require_exchange = types.MethodType(_sr.StrategyRuntime._require_exchange, stub)

    # _fire_software_sl calls _close_position — intercept it with no-op
    stub._safe_call                    = types.MethodType(_sr.StrategyRuntime._safe_call, stub)
    stub._close_position               = MagicMock()
    stub._send_telegram                = lambda *a, **kw: None

    return stub


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestSoftwareSLSchema:
    """DB table creation is idempotent and has required columns."""

    def test_table_created_by_ensure_trades_db(self, tmp_path):
        db = _make_trades_db(tmp_path)
        con = sqlite3.connect(db)
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(software_sl_monitors)").fetchall()}
        finally:
            con.close()
        assert "symbol"      in cols
        assert "sl_price"    in cols
        assert "sl_state"    in cols
        assert "side"        in cols
        assert "quantity"    in cols
        assert "retry_count" in cols
        assert "max_retries" in cols

    def test_table_idempotent(self, tmp_path):
        """Calling _ensure_trades_db twice must not raise."""
        db = _make_trades_db(tmp_path)
        _ensure_trades_db(db)   # second call — must be idempotent


class TestArmSoftwareSL:
    """_arm_software_sl registers monitor in DB + in-memory cache."""

    def test_arm_populates_in_memory_cache(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._arm_software_sl("BTC", "long", 40_000.0, 0.01, 45_000.0, "rate_limit")

        assert "BTC" in stub._software_sl_monitors
        m = stub._software_sl_monitors["BTC"]
        assert m["state"]      == "SL_RETRY_PENDING"
        assert m["sl_price"]   == 40_000.0
        assert m["side"]       == "long"
        assert m["retry_count"] == 0

    def test_arm_writes_to_db(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._arm_software_sl("ETH", "short", 3_000.0, 0.1, 3_200.0, "exchange_error")

        con = sqlite3.connect(db)
        try:
            row = con.execute(
                "SELECT symbol, side, sl_price, sl_state FROM software_sl_monitors "
                "WHERE strategy_id = 'test_ssl' AND symbol = 'ETH'"
            ).fetchone()
        finally:
            con.close()
        assert row is not None
        assert row[0] == "ETH"
        assert row[1] == "short"
        assert row[2] == 3_000.0
        assert row[3] == "SL_RETRY_PENDING"

    def test_arm_disabled_when_feature_off(self, tmp_path):
        """When software_sl.enabled=False, _arm_software_sl must be a no-op."""
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db, ssl_cfg={"enabled": False})
        stub._arm_software_sl("BTC", "long", 40_000.0, 0.01, 45_000.0, "err")

        assert "BTC" not in stub._software_sl_monitors


class TestSoftwareSLPriceCheck:
    """_check_software_sl_monitors triggers exit when price hits SL."""

    def test_long_sl_triggered_when_price_drops_to_sl(self, tmp_path):
        from run.abstract_strategy import OpenPosition
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        # Add open position so _fire_software_sl can call _close_position
        stub._open_positions["BTC"] = OpenPosition(
            symbol="BTC", direction="long", theta=0.02, alpha=2.0,
            L=20, is_sharpe=1.2, weight=0.1, month_key="2026-03",
            entry_time=pd.Timestamp("2026-03-01"), entry_price=45_000.0, stop_level=40_000.0,
        )
        # Seed in-memory monitor (skip DB write for speed)
        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 0, "max_retries": 3, "next_retry_ts": None,
        }

        stub._check_software_sl_monitors({"BTC": 39_500.0})   # price at 39_500 < sl 40_000

        # _close_position must have been called (via _fire_software_sl)
        stub._close_position.assert_called_once()
        assert stub._software_sl_monitors.get("BTC", {}).get("state") == "SL_TRIGGERED"

    def test_short_sl_triggered_when_price_rises_above_sl(self, tmp_path):
        from run.abstract_strategy import OpenPosition
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._open_positions["ETH"] = OpenPosition(
            symbol="ETH", direction="short", theta=0.02, alpha=2.0,
            L=20, is_sharpe=1.2, weight=0.1, month_key="2026-03",
            entry_time=pd.Timestamp("2026-03-01"), entry_price=3_000.0, stop_level=3_100.0,
        )
        stub._software_sl_monitors["ETH"] = {
            "side": "short", "sl_price": 3_100.0, "quantity": 0.05,
            "entry_price": 3_000.0, "state": "SL_SOFTWARE",
            "retry_count": 3, "max_retries": 3, "next_retry_ts": None,
        }

        stub._check_software_sl_monitors({"ETH": 3_150.0})   # price 3_150 > sl 3_100

        stub._close_position.assert_called_once()

    def test_no_trigger_when_price_not_at_sl(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 0, "max_retries": 3, "next_retry_ts": None,
        }

        stub._check_software_sl_monitors({"BTC": 42_000.0})   # price above SL — safe

        stub._close_position.assert_not_called()

    def test_already_triggered_state_is_skipped(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_TRIGGERED",
            "retry_count": 0, "max_retries": 3, "next_retry_ts": None,
        }

        stub._check_software_sl_monitors({"BTC": 30_000.0})   # deep below SL but state=TRIGGERED

        stub._close_position.assert_not_called()


class TestRetrySlPlacement:
    """_retry_sl_placement state transitions on success and failure."""

    def test_success_clears_monitor(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        # Seed DB row so _update_sl_db UPDATE finds a row
        con = _db(db)
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity, sl_state)
            VALUES ('test_ssl', 'BTC', 'long', 45000, 40000, 0.01, 'SL_RETRY_PENDING')
        """)
        con.commit()
        con.close()

        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 0, "max_retries": 3,
            "next_retry_ts": datetime.utcnow() - timedelta(seconds=1),
        }
        # Exchange returns success
        stub._exchange.create_order.return_value = {"id": "ord123"}

        stub._retry_sl_placement("BTC", stub._software_sl_monitors["BTC"])

        assert "BTC" not in stub._software_sl_monitors   # removed from active

    def test_failure_increments_retry_count(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        con = _db(db)
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity, sl_state)
            VALUES ('test_ssl', 'BTC', 'long', 45000, 40000, 0.01, 'SL_RETRY_PENDING')
        """)
        con.commit()
        con.close()

        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 0, "max_retries": 3,
            "next_retry_ts": datetime.utcnow() - timedelta(seconds=1),
        }
        stub._exchange.create_order.side_effect = Exception("rate_limit")

        stub._retry_sl_placement("BTC", stub._software_sl_monitors["BTC"])

        m = stub._software_sl_monitors["BTC"]
        assert m["retry_count"] == 1
        assert m["state"] == "SL_RETRY_PENDING"

    def test_max_retries_moves_to_final(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        con = _db(db)
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity, sl_state)
            VALUES ('test_ssl', 'BTC', 'long', 45000, 40000, 0.01, 'SL_RETRY_PENDING')
        """)
        con.commit()
        con.close()

        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 2,   # one more will hit max_retries=3
            "max_retries": 3,
            "next_retry_ts": datetime.utcnow() - timedelta(seconds=1),
        }
        stub._exchange.create_order.side_effect = Exception("persistent_error")

        stub._retry_sl_placement("BTC", stub._software_sl_monitors["BTC"])

        m = stub._software_sl_monitors["BTC"]
        assert m["state"] == "SL_SOFTWARE_FINAL"
        assert m["retry_count"] == 3


class TestClearSoftwareSL:
    """_clear_software_sl removes monitor and marks DB as SL_CLOSED."""

    def test_clear_removes_from_memory(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        stub._software_sl_monitors["BTC"] = {
            "side": "long", "sl_price": 40_000.0, "quantity": 0.01,
            "entry_price": 45_000.0, "state": "SL_RETRY_PENDING",
            "retry_count": 0, "max_retries": 3, "next_retry_ts": None,
        }
        stub._clear_software_sl("BTC")

        assert "BTC" not in stub._software_sl_monitors

    def test_clear_no_op_when_no_monitor(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)
        # Should not raise even if no monitor exists
        stub._clear_software_sl("BTC")


class TestRecoverSoftwareSLMonitors:
    """_recover_software_sl_monitors loads active monitors from DB at startup."""

    def test_recovery_populates_in_memory_cache(self, tmp_path):
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)

        # Pre-populate DB with a row in SL_RETRY_PENDING state
        con = _db(db)
        next_retry = (datetime.utcnow() + timedelta(minutes=5)).isoformat()
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity,
               sl_state, retry_count, max_retries, next_retry_ts)
            VALUES ('test_ssl', 'BTC', 'long', 45000, 40000, 0.01,
                    'SL_RETRY_PENDING', 1, 3, ?)
        """, (next_retry,))
        con.commit()
        con.close()

        stub._recover_software_sl_monitors()

        assert "BTC" in stub._software_sl_monitors
        m = stub._software_sl_monitors["BTC"]
        assert m["state"]       == "SL_RETRY_PENDING"
        assert m["sl_price"]    == 40_000.0
        assert m["retry_count"] == 1

    def test_recovery_excludes_closed_rows(self, tmp_path):
        """SL_CLOSED rows must not be recovered (position already exited)."""
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)

        con = _db(db)
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity, sl_state)
            VALUES ('test_ssl', 'ETH', 'short', 3200, 3100, 0.05, 'SL_CLOSED')
        """)
        con.commit()
        con.close()

        stub._recover_software_sl_monitors()

        assert "ETH" not in stub._software_sl_monitors

    def test_recovery_excludes_other_strategy_rows(self, tmp_path):
        """Monitors belonging to other strategies must not be loaded."""
        db   = _make_trades_db(tmp_path)
        stub = _make_stub(db)

        con = _db(db)
        con.execute("""
            INSERT INTO software_sl_monitors
              (strategy_id, symbol, side, entry_price, sl_price, quantity, sl_state)
            VALUES ('other_strategy', 'SOL', 'long', 100, 90, 1.0, 'SL_RETRY_PENDING')
        """)
        con.commit()
        con.close()

        stub._recover_software_sl_monitors()

        assert "SOL" not in stub._software_sl_monitors
