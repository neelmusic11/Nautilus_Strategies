"""Phase 3a PG-2 — verify _run_cold_start_preload branches correctly
between the PG variant (live) and the SQLite variant (point-in-time
backtest replay).

PG-2 swaps the warmup path from SQLite-only to PG-primary with SQLite
fallback for backtest mode. The branch is `cfg.preload_end_ts_ns`:
  - 0 (default) -> preload_indicators_from_pg with cfg.pg_marketdata_dsn
  - > 0          -> preload_indicators_from_sqlite with cfg.db_path

Rationale: sdk.pg_marketdata.load_candles_warmup does not yet accept a
point-in-time cutoff (see pg_cold_start_preload.py:99-106). The PG
helper raises ValueError if end_ts_ns is supplied. So backtest replay
with a fixed end timestamp falls back to the SQLite variant which DOES
support end_ts_ns. Live containers always use the PG path.
"""
from __future__ import annotations

from strategies.shared.indicator_health import IndicatorRegistry

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
    _SymState,
)


def _build_preload_stub(**cfg_overrides):
    """Minimal strategy stub for _run_cold_start_preload only.

    Bypasses NT engine init via __new__ + sets just the attributes the
    method touches: cfg, _states, _registry, _preloading, _btc_inds (so
    _required_preload_bar_specs returns a usable mapping), and the bound
    _preload_bar_callback for the bar-replay dispatch (the mocked
    preload functions don't actually invoke it, but the callback ref
    must be valid)."""
    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-pg-test",
        universe=("BTC",),
        dry_run=True,
        paper_mode=True,
        **cfg_overrides,
    )
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    s._registry = IndicatorRegistry()
    s._states = {"BTC": _SymState()}
    s._btc_inds = {}
    s._preloading = False
    return s


def test_run_cold_start_preload_uses_pg_variant_in_live_mode(monkeypatch):
    """preload_end_ts_ns=0 (the live/paper default) -> PG variant called
    with cfg.pg_marketdata_dsn; SQLite variant must not be called."""
    from strategies.shared import pg_cold_start_preload, cold_start_preload

    pg_calls: list = []
    sqlite_calls: list = []

    def fake_pg(*, dsn, bar_specs, bar_callback, **kwargs):
        pg_calls.append({"dsn": dsn, "bar_specs": dict(bar_specs), **kwargs})
        return {k: 0 for k in bar_specs}

    def fake_sqlite(*, db_path, bar_specs, bar_callback, **kwargs):
        sqlite_calls.append({"db_path": db_path, **kwargs})
        return {}

    monkeypatch.setattr(
        pg_cold_start_preload, "preload_indicators_from_pg", fake_pg,
    )
    monkeypatch.setattr(
        cold_start_preload, "preload_indicators_from_sqlite", fake_sqlite,
    )
    # verify_all_initialized would otherwise raise (registry has no
    # indicators); stub it out as a no-op for this branching test.
    monkeypatch.setattr(
        "strategies.shared.indicator_health.verify_all_initialized",
        lambda *a, **kw: None,
    )

    s = _build_preload_stub(
        pg_marketdata_dsn="postgresql://primary:5432/marketdata",
        preload_end_ts_ns=0,
        db_path="",  # explicit empty so SQLite would fail if reached
    )

    s._run_cold_start_preload()

    assert len(pg_calls) == 1, (
        f"PG variant must be called exactly once in live mode; "
        f"got {len(pg_calls)} calls. SQLite calls: {len(sqlite_calls)}"
    )
    assert pg_calls[0]["dsn"] == "postgresql://primary:5432/marketdata", (
        "PG variant must receive cfg.pg_marketdata_dsn"
    )
    assert len(sqlite_calls) == 0, (
        "SQLite variant must NOT be called in live mode"
    )


def test_run_cold_start_preload_falls_back_to_sqlite_for_point_in_time_replay(
    monkeypatch,
):
    """preload_end_ts_ns > 0 (backtest with point-in-time cutoff) ->
    SQLite variant called with cfg.db_path + end_ts_ns; PG variant must
    not be called (it would raise ValueError per its contract)."""
    from strategies.shared import pg_cold_start_preload, cold_start_preload

    pg_calls: list = []
    sqlite_calls: list = []

    def fake_pg(*, dsn, bar_specs, bar_callback, **kwargs):
        pg_calls.append({"dsn": dsn, **kwargs})
        return {}

    def fake_sqlite(*, db_path, bar_specs, bar_callback, end_ts_ns=None, **kwargs):
        sqlite_calls.append({
            "db_path": db_path,
            "end_ts_ns": end_ts_ns,
            **kwargs,
        })
        return {k: 0 for k in bar_specs}

    monkeypatch.setattr(
        pg_cold_start_preload, "preload_indicators_from_pg", fake_pg,
    )
    monkeypatch.setattr(
        cold_start_preload, "preload_indicators_from_sqlite", fake_sqlite,
    )
    monkeypatch.setattr(
        "strategies.shared.indicator_health.verify_all_initialized",
        lambda *a, **kw: None,
    )

    pit_ns = 1_700_000_000_000_000_000  # 2023-11-14 UTC, just an example
    s = _build_preload_stub(
        db_path="/tmp/master_data.sqlite",
        preload_end_ts_ns=pit_ns,
        pg_marketdata_dsn="",  # explicit empty: PG would no-op even if called
    )

    s._run_cold_start_preload()

    assert len(sqlite_calls) == 1, (
        f"SQLite variant must be called exactly once for point-in-time "
        f"replay; got {len(sqlite_calls)} calls. PG calls: {len(pg_calls)}"
    )
    assert sqlite_calls[0]["db_path"] == "/tmp/master_data.sqlite"
    assert sqlite_calls[0]["end_ts_ns"] == pit_ns, (
        "SQLite variant must receive cfg.preload_end_ts_ns so the SDK "
        "boundary applies the point-in-time cutoff"
    )
    assert len(pg_calls) == 0, (
        "PG variant must NOT be called when preload_end_ts_ns is set "
        "(it raises ValueError per pg_cold_start_preload.py:146-148)"
    )
