"""T-P2-06 — recon-after-crash acceptance: "Binance is source of truth" for live_trades.

Phase acceptance (mission domain b): after a simulated crash/restart, the bridge
reconciliation must converge PG `live_trades` to the live-engine (venue-derived)
truth — an open PG row the engine no longer holds is CLOSED, and a still-held row
is kept. The single write path is `NUIBridgeActor._project_cache_to_pg`.

This drives that REAL method behaviourally with a fake `self` (fake NT Cache, fake
PG cursor). It does NOT bypass the WS-2.1 admitted-cache cold-start guard
(nui_bridge_actor.py :3399-3525): the convergence scenarios seed a genuinely
ADMITTED cache position so the guard releases the way it does in production; the
restart scenario re-runs with a FRESH actor (`_has_observed_populated_cache`
reset) to prove convergence still holds after `on_start` re-executes.

`_empty_venue_does_not_close_pg_rows` pins the Phase-4 boundary: a `-1003`-induced
EMPTY venue response must NOT be treated as "flat" and close live rows. That is
NOT true today (the adapter swallows the error — execution.py:548-550,619-621) so
the row IS wrongly closed; the test is `xfail(strict=True)` and flips green when
Phase 4 makes an errored/empty venue response distinguishable. strict (never
`skip`) per feedback_skip_in_acceptance_gates_is_silent_failure.

The bridge module imports nautilus_trader; the host test env has none, so we
install a minimal NT stub (real base class for Actor/ActorConfig, MagicMock for
the rest) IFF real NT is absent. In a strategy container (real NT) the stub is
skipped and the real package is used.
"""
from __future__ import annotations

import sys
import threading
import types
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _load_bridge_module():
    """Import strategies.shared.nui_bridge_actor, stubbing NT only if absent.

    Any NT stub modules installed for the import are REMOVED from sys.modules
    afterwards so this test module has NO global side effect on sibling test
    modules (which may import real NT submodules). The bridge module stays
    cached and we keep our own reference; the exercised recon path does no lazy
    NT imports, so tearing the stubs down post-import is safe.
    """
    added: list[str] = []
    try:  # real NT (e.g. inside a strategy container) — prefer it, install nothing
        import nautilus_trader  # noqa: F401
    except Exception:
        added = _install_nt_stub()
    import importlib
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    for p in (str(repo), str(repo / "strategies")):
        if p not in sys.path:
            sys.path.insert(0, p)
    try:
        return importlib.import_module("strategies.shared.nui_bridge_actor")
    finally:
        for name in added:  # remove ONLY the stubs we added; leave the rest intact
            sys.modules.pop(name, None)


def _install_nt_stub() -> list[str]:
    class _StubBase:
        def __init__(self, *a, **k):
            pass

        def __init_subclass__(cls, **kwargs):  # swallow frozen=/forbid_unknown_fields=
            pass

    _REAL = {"Actor", "ActorConfig"}
    _NT_MODS = [
        "nautilus_trader", "nautilus_trader.common", "nautilus_trader.common.actor",
        "nautilus_trader.common.config", "nautilus_trader.common.enums",
        "nautilus_trader.execution", "nautilus_trader.execution.messages",
        "nautilus_trader.execution.reports", "nautilus_trader.model",
        "nautilus_trader.model.events", "nautilus_trader.model.events.order",
        "nautilus_trader.model.events.position", "nautilus_trader.core",
        "nautilus_trader.core.uuid", "nautilus_trader.model.enums",
        "nautilus_trader.model.identifiers", "nautilus_trader.model.objects",
        "nautilus_trader.model.position",
    ]
    added: list[str] = []
    for name in _NT_MODS:
        if name in sys.modules:
            continue
        mod = types.ModuleType(name)
        mod.__path__ = []  # mark as package

        def __getattr__(attr, _real=_REAL, _base=_StubBase):
            return _base if attr in _real else MagicMock()

        mod.__getattr__ = __getattr__
        sys.modules[name] = mod
        added.append(name)
    return added


_BRIDGE = _load_bridge_module()
NUIBridgeActor = _BRIDGE.NUIBridgeActor


# ── fake PG / cache infrastructure ──────────────────────────────────────────

class _FakeCursor:
    """Records executed SQL; reports rowcount=1 for a close/qty UPDATE so the
    method's `if cur.rowcount > 0` counters fire, else 0."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, object]] = []
        self._last_sql = ""

    def execute(self, sql, params=None):
        self._last_sql = sql
        self.executed.append((sql, params))

    def fetchone(self):
        return None  # INSERT branch is not exercised in these scenarios

    @property
    def rowcount(self) -> int:
        s = self._last_sql
        if "status = 'closed'" in s or "cache_qty_synced" in s:
            return 1
        return 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass


class _FakePgConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.autocommit = True
        self.committed = 0
        self.rolled_back = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1


class _FakeCache:
    def __init__(self, positions):
        self._positions = list(positions)

    def positions_open(self, strategy_id=None):
        return list(self._positions)


def _fake_position(symbol: str, direction: str, nt_id: str, qty: str = "1", px: str = "100"):
    """A duck-typed NT Position sufficient for _project_cache_to_pg._pos_key()."""
    side = "LONG" if direction == "long" else "SHORT"
    iid = SimpleNamespace(
        symbol=SimpleNamespace(value=f"{symbol}USDT"),
        value=f"{symbol}USDT-PERP.BINANCE",
    )
    return SimpleNamespace(
        instrument_id=iid,
        side=side,
        signed_decimal_qty=lambda: Decimal(qty) if direction == "long" else -Decimal(qty),
        avg_px_open=px,
        id=nt_id,
        quantity=qty,
    )


def _pg_row(row_id: int, symbol: str, pos_dir: int, nt_id: str, qty: str = "1") -> dict:
    return {
        "id": row_id, "symbol": symbol, "pos_dir": pos_dir,
        "nt_position_id": nt_id, "qty": qty,
    }


def _make_bridge(cache_positions, pg_open_rows, *, observed: bool):
    """Assemble a fake `self` carrying exactly the attributes
    _project_cache_to_pg touches."""
    cur = _FakeCursor()
    conn = _FakePgConn(cur)
    bridge = SimpleNamespace(
        _pg_available=True,
        _last_seen_nt_strategy_id=None,     # -> cache.positions_open() unfiltered
        cache=_FakeCache(cache_positions),
        log=MagicMock(),
        _strategy_id="s8",
        _pg_lock=threading.Lock(),
        _pg_conn=conn,
        _reconnect_pg=lambda: None,
        _has_observed_populated_cache=observed,
        _prepare_reconciliation_open_rows=lambda sid: None,   # dedupe no-op
        _fetch_pg_open_trades=lambda sid: list(pg_open_rows),
        _resolve_instrument_id_for_symbol=lambda symbol: f"{symbol}USDT-PERP.BINANCE",
        _venue_confirmed_flat_recent=lambda iid: True,
        _venue_present_confirmed_recent=lambda iid, direction: False,
        _request_venue_position_report=lambda iid: None,
        # cold-start time-escape inputs (only consulted when admit-set is empty)
        clock=SimpleNamespace(timestamp_ns=lambda: 10_000_000_000),
        _actor_start_ns=0,
        _heartbeat_grace_ns=0,
        _native_mass_status_ts_ns=1,
    )
    return bridge, cur


def _closed_ids(cur: _FakeCursor) -> list:
    """ids targeted by a `status = 'closed'` UPDATE (params[-1] is the id)."""
    out = []
    for sql, params in cur.executed:
        if "status = 'closed'" in sql and params:
            out.append(params[-1])
    return out


# ── behavioural acceptance ──────────────────────────────────────────────────

def test_pg_converges_to_venue_after_restart():
    """An admitted cache holds AAA (still open); PG holds AAA + BBB. Recon must
    CLOSE BBB (engine no longer holds it) and KEEP AAA — and it must do the same
    on a FRESH actor (post-restart, `_has_observed_populated_cache` reset), the
    admitted AAA position releasing the cold-start guard both times."""
    for observed in (True, False):   # False == fresh actor after a restart
        cache = [_fake_position("AAA", "long", nt_id="AAA-pos-1")]
        pg = [
            _pg_row(1, "AAA", 1, nt_id="AAA-pos-1"),          # in cache -> kept
            _pg_row(2, "BBB", 1, nt_id="bbb-recon-1"),        # orphan   -> closed
        ]
        bridge, cur = _make_bridge(cache, pg, observed=observed)

        summary = NUIBridgeActor._project_cache_to_pg(bridge)

        assert summary["closed"] == 1, (observed, summary)
        closed = _closed_ids(cur)
        assert closed == [2], f"only the orphan BBB (id=2) must close, got {closed}"
        # the still-held AAA row (id=1) must never be closed
        assert 1 not in closed
        # the guard was RELEASED via the admitted position, not bypassed
        assert bridge._has_observed_populated_cache is True
        # the orphan closed as an engine-flat close, not a cross-strategy orphan
        close_sql = [s for s, _ in cur.executed if "status = 'closed'" in s][0]
        assert "cache_says_closed" in close_sql


@pytest.mark.xfail(
    strict=True,
    reason="Phase 4: adapter error propagation — a -1003/empty venue response is "
           "swallowed (execution.py:548-550) and looks like 'flat', so the row is "
           "wrongly closed. Flips green when an errored/empty venue response is "
           "made distinguishable and the recon skips the close.",
)
def test_empty_venue_does_not_close_pg_rows():
    """A -1003-induced EMPTY venue response (cache flat) must NOT close a live PG
    row. Today, once the cache has been observed populated, an empty admit-set is
    treated as genuine flat and the row is closed — the Phase-4 gap."""
    cache: list = []                                          # venue returned empty (-1003)
    pg = [_pg_row(2, "BBB", 1, nt_id="bbb-recon-1")]          # a real open position
    bridge, cur = _make_bridge(cache, pg, observed=True)      # already past cold-start

    NUIBridgeActor._project_cache_to_pg(bridge)

    assert _closed_ids(cur) == [], (
        "an empty/-1003 venue response must not close live PG rows"
    )
