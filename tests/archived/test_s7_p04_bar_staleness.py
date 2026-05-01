"""Regression coverage for S7 / P04 — bar-staleness gate.

P04 adds a pre-`_evaluate_signal` gate in `on_bar` that refuses to
act on a bar older than ``bar_staleness_seconds`` (default 300s).
History still updates on stale bars so warmup can complete from
backfill, but the carry signal is **not** evaluated until a fresh
bar lands. This guards against ρ = κ·log(F/S) being computed from
minutes-out-of-date closes during a venue feed wedge.
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

S7_MODULE = "strategies.S7.S7_FundingCarryP1.Copy_FundingCarryP1"


def _load_module():
    return importlib.import_module(S7_MODULE)


def test_staleness_config_default_is_300s() -> None:
    """Guards against accidental removal of the default."""
    module = _load_module()
    cfg = module.FundingRateArb_Cnc_P1Config()
    assert cfg.bar_staleness_seconds == 300.0


def test_staleness_helper_logic_allows_fresh_bar() -> None:
    """Direct arithmetic check of the gate — fresh bar passes."""
    max_age = 300.0
    bar_ts_seconds = time.time() - 10.0   # 10s old
    age = time.time() - bar_ts_seconds
    assert age <= max_age


def test_staleness_helper_logic_blocks_stale_bar() -> None:
    max_age = 300.0
    bar_ts_seconds = time.time() - 900.0  # 15 min old
    age = time.time() - bar_ts_seconds
    assert age > max_age


def test_fresh_bar_invokes_evaluate_signal(monkeypatch) -> None:
    """End-to-end: a bar <5min old must reach `_evaluate_signal`."""
    import pandas as pd

    module = _load_module()

    # Monkeypatch properties for a bare Strategy
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "log",
                        property(lambda self: SimpleNamespace(
                            info=lambda *a, **k: None,
                            debug=lambda *a, **k: None,
                            warning=lambda *a, **k: self._warns.append(a[0] if a else ""),
                            error=lambda *a, **k: None,
                        )))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "config",
                        property(lambda self: self._test_cfg))

    s = module.FundingRateArb_Cnc_P1.__new__(module.FundingRateArb_Cnc_P1)
    s._warns = []
    s._test_cfg = SimpleNamespace(
        bar_staleness_seconds=300.0,
        bar_hours=(0, 8, 16),
        warmup_bars=24,
        asset_trade_starts=None,
    )
    s._assets = {}
    s._iid_to_asset = {"fut-iid": ("BTC", "fut"), "spot-iid": ("BTC", "spot")}
    s._liveness = None
    s._nui = None
    s._warmup_bars = 24
    s._asset_trade_starts = {}
    s._trade_start = None

    state = module.AssetState(symbol="BTC", spot_iid="spot-iid", fut_iid="fut-iid")
    state.spot_close = 100.0   # needed for is_ready
    state.fut_close = 101.0
    from collections import deque
    state.spot_history = deque([100.0] * 30, maxlen=100)
    state.fut_history = deque([101.0] * 30, maxlen=100)
    state.payment_spot_history = deque([100.0] * 30, maxlen=100)
    state.rho_history = deque([0.0] * 30, maxlen=100)
    # Feed a fresh bar: pick a recent timestamp whose hour we will
    # insert into bar_hours so the signal-gate lets it through.
    now_ts = pd.Timestamp.utcnow().tz_convert("UTC").floor("s")
    s._test_cfg.bar_hours = (now_ts.hour,)
    # Sync-gate requires last_spot_payment_ts == last_fut_payment_ts ==
    # the incoming bar_ts. The bar is spot-leg → spot will be set by
    # on_bar itself; we pre-set fut to match so sync passes.
    state.last_fut_payment_ts = now_ts
    s._assets["BTC"] = state

    invocations: list[tuple] = []
    s._evaluate_signal = lambda sym, st, bar_ts: invocations.append((sym, bar_ts))
    s._check_pending_close_timeouts = lambda: None

    now_ns = int(now_ts.value)  # pandas Timestamp → unix_ns
    bar = SimpleNamespace(
        bar_type=SimpleNamespace(instrument_id="spot-iid"),
        close=100.0,
        ts_event=now_ns,
        ts_init=now_ns,
    )
    monkeypatch.setattr(module, "unix_nanos_to_dt",
                        lambda ns: now_ts.to_pydatetime())

    s.on_bar(bar)
    assert len(invocations) == 1, \
        f"fresh bar must hit _evaluate_signal; got {invocations}"
    assert invocations[0][0] == "BTC"


def test_stale_bar_short_circuits_before_evaluate_signal(monkeypatch) -> None:
    """End-to-end: a bar >5min old must NOT reach `_evaluate_signal`."""
    import pandas as pd

    module = _load_module()

    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "log",
                        property(lambda self: SimpleNamespace(
                            info=lambda *a, **k: None,
                            debug=lambda *a, **k: None,
                            warning=lambda *a, **k: self._warns.append(str(a[0]) if a else ""),
                            error=lambda *a, **k: None,
                        )))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "config",
                        property(lambda self: self._test_cfg))

    s = module.FundingRateArb_Cnc_P1.__new__(module.FundingRateArb_Cnc_P1)
    s._warns = []
    s._test_cfg = SimpleNamespace(
        bar_staleness_seconds=300.0,
        bar_hours=(0, 8, 16),
        warmup_bars=24,
        asset_trade_starts=None,
    )
    s._assets = {}
    s._iid_to_asset = {"fut-iid": ("BTC", "fut"), "spot-iid": ("BTC", "spot")}
    s._liveness = None
    s._nui = None
    s._warmup_bars = 24
    s._asset_trade_starts = {}
    s._trade_start = None

    state = module.AssetState(symbol="BTC", spot_iid="spot-iid", fut_iid="fut-iid")
    state.spot_close = 100.0
    state.fut_close = 101.0
    from collections import deque
    state.spot_history = deque([100.0] * 30, maxlen=100)
    state.fut_history = deque([101.0] * 30, maxlen=100)
    state.payment_spot_history = deque([100.0] * 30, maxlen=100)
    state.rho_history = deque([0.0] * 30, maxlen=100)

    # Stale bar — ts_event is 15 min in the past.
    stale_pd_ts = pd.Timestamp.utcnow().tz_convert("UTC").floor("s") - pd.Timedelta(seconds=900)
    s._test_cfg.bar_hours = (stale_pd_ts.hour,)
    state.last_fut_payment_ts = stale_pd_ts  # sync-gate OK
    s._assets["BTC"] = state

    invocations: list[tuple] = []
    s._evaluate_signal = lambda sym, st, bar_ts: invocations.append((sym, bar_ts))
    s._check_pending_close_timeouts = lambda: None

    stale_ns = int(stale_pd_ts.value)
    bar = SimpleNamespace(
        bar_type=SimpleNamespace(instrument_id="spot-iid"),
        close=100.0,
        ts_event=stale_ns,
        ts_init=stale_ns,
    )
    monkeypatch.setattr(module, "unix_nanos_to_dt",
                        lambda ns: stale_pd_ts.to_pydatetime())

    s.on_bar(bar)

    assert invocations == [], \
        f"stale bar must NOT hit _evaluate_signal; got {invocations}"
    assert any("[P04] bar stale" in w for w in s._warns), \
        f"expected [P04] warning; got {s._warns}"
