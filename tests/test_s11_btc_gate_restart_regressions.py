from __future__ import annotations

import importlib.util
import sys
import types
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
S11_PY = ROOT / "strategies" / "S11" / "S11_ns4dca_Binance" / "Newstrategy4dcaCTL_NT.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _stub_error_classifier() -> None:
    stub = types.ModuleType("strategies._binance_error_classifier")
    stub.notify_rejection = lambda *_args, **_kwargs: None
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S11_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _gate_strategy(*, btc_closes: list[float], g1_enabled: bool = True, btc_sma_bars: int = 4800):
    return SimpleNamespace(
        _btc_1h_close=deque(btc_closes, maxlen=5000),
        _cfg=SimpleNamespace(g1_enabled=g1_enabled, btc_sma_bars=btc_sma_bars),
        _btc_ema200_bull=True,
        _btc_ema200_slope_pos=True,
        _btc_g1_bull=True,
        _btc_sma200d=float("nan"),
    )


def test_btc_gates_fail_closed_until_ema200_history_loaded():
    module = _load_module("s11_btc_gate_short_history")
    strategy = _gate_strategy(btc_closes=[50_000.0] * 209)

    module.Newstrategy4dcaCTL_NTStrategy._update_btc_gates(strategy)

    assert strategy._btc_ema200_bull is False
    assert strategy._btc_ema200_slope_pos is False
    assert strategy._btc_g1_bull is False


def test_g1_fails_closed_until_configured_btc_sma_history_loaded():
    module = _load_module("s11_btc_gate_g1_short_history")
    strategy = _gate_strategy(
        btc_closes=[50_000.0 + i for i in range(300)],
        g1_enabled=True,
        btc_sma_bars=4800,
    )

    module.Newstrategy4dcaCTL_NTStrategy._update_btc_gates(strategy)

    assert strategy._btc_ema200_bull is True
    assert strategy._btc_ema200_slope_pos is True
    assert strategy._btc_g1_bull is False


def test_historical_loader_uses_marketdata_dsn(monkeypatch):
    module = _load_module("s11_marketdata_dsn")
    calls: list[str] = []

    sdk_module = types.ModuleType("sdk")
    dsn_module = types.ModuleType("sdk.dsn")

    def resolve_dsn_or_none(kind: str):
        calls.append(kind)
        return "postgres://marketdata"

    dsn_module.resolve_dsn_or_none = resolve_dsn_or_none
    monkeypatch.setitem(sys.modules, "sdk", sdk_module)
    monkeypatch.setitem(sys.modules, "sdk.dsn", dsn_module)

    assert module._read_pg_marketdata_dsn() == "postgres://marketdata"
    assert calls == ["marketdata"]


def test_1h_indicator_cache_key_uses_timestamp_not_close_price(monkeypatch):
    module = _load_module("s11_1h_cache_timestamp")
    strategy = SimpleNamespace(
        _1H_WARMUP=2,
        _1h_open_buffers={"BTC": deque([1.0, 1.0], maxlen=520)},
        _1h_high_buffers={"BTC": deque([2.0, 2.0], maxlen=520)},
        _1h_low_buffers={"BTC": deque([0.5, 0.5], maxlen=520)},
        _1h_close_buffers={"BTC": deque([1.5, 1.5], maxlen=520)},
        _1h_volume_buffers={"BTC": deque([10.0, 11.0], maxlen=520)},
        _1h_ts_buffers={"BTC": deque([100, 200], maxlen=520)},
        _ind1h_cache={},
    )
    calls = 0

    def fake_compute_all_1h(_o, _h, _l, _c, _v):
        nonlocal calls
        calls += 1
        return {"roc_1h": module.np.array([1.0, float(calls)])}

    monkeypatch.setattr(module, "compute_all_1h", fake_compute_all_1h)

    first = module.Newstrategy4dcaCTL_NTStrategy._compute_1h_scalars_expanded(strategy, "BTC", 1)
    strategy._1h_ts_buffers["BTC"].append(300)
    strategy._1h_open_buffers["BTC"].append(1.0)
    strategy._1h_high_buffers["BTC"].append(2.0)
    strategy._1h_low_buffers["BTC"].append(0.5)
    strategy._1h_close_buffers["BTC"].append(1.5)
    strategy._1h_volume_buffers["BTC"].append(12.0)
    second = module.Newstrategy4dcaCTL_NTStrategy._compute_1h_scalars_expanded(strategy, "BTC", 1)

    assert calls == 2
    assert first["roc_1h"][0] == pytest.approx(1.0)
    assert second["roc_1h"][0] == pytest.approx(2.0)
