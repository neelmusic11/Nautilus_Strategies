"""
S11 regression — entry liquidity gate must not crash (PR-H01).

Bug:
  Newstrategy4dcaCTL_NT.py used an undefined name `arr` inside _check_entry(),
  causing NameError on a reachable entry path.

This test constructs a minimal strategy instance (no full NT runtime needed),
stubs indicator + signal functions, and asserts _check_entry() reaches the
liquidity gate and calls _open_position() without raising.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_s11_check_entry_does_not_reference_undefined_arr(monkeypatch):
    import user_data.strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT as s11

    sym = "BTC"

    # Make the path as small as possible for the unit test.
    monkeypatch.setattr(s11, "WARMUP_BARS", 1, raising=False)
    monkeypatch.setattr(s11, "LIQUIDITY_LOOKBACK_BARS", 1, raising=False)
    monkeypatch.setattr(s11, "STAKE_AMOUNT", 1.0, raising=False)
    monkeypatch.setattr(s11, "LIQUIDITY_MULTIPLE_CTL", 1.0, raising=False)
    monkeypatch.setattr(s11, "PARAMS", {}, raising=False)
    monkeypatch.setattr(s11, "_SIGNAL_PRIORITY", {"sig": 1}, raising=False)

    def _fake_compute_entry_signals(ind5m, _ind1h, _params):
        n = len(ind5m["close"])
        entry = s11.np.zeros(n, dtype=bool)
        entry[-1] = True
        sig = s11.np.zeros(n, dtype=bool)
        sig[-1] = True
        return {"entry": entry, "sig": sig}

    monkeypatch.setattr(s11, "compute_entry_signals", _fake_compute_entry_signals, raising=True)

    # Create an instance without calling the heavy Strategy.__init__ chain.
    strategy = s11.Newstrategy4dcaCTL_NTStrategy.__new__(s11.Newstrategy4dcaCTL_NTStrategy)
    strategy._close_buffers = {sym: [1.0]}  # len >= WARMUP_BARS
    strategy._btc_ema200_bull = True
    strategy._btc_ema200_slope_pos = True

    def _fake_get_5m_indicators(_sym: str):
        return {
            "close": s11.np.array([10.0], dtype=float),
            "volume": s11.np.array([2.0], dtype=float),
        }

    strategy._get_5m_indicators = _fake_get_5m_indicators
    strategy._compute_1h_scalars_expanded = lambda _sym, n: {}

    called = {}

    def _fake_open_position(_sym: str, price: float, tag: str):
        called["sym"] = _sym
        called["price"] = float(price)
        called["tag"] = tag

    strategy._open_position = _fake_open_position

    # Act: must not raise (regression).
    strategy._check_entry(sym)

    # Assert: entry executed.
    assert called["sym"] == sym
    assert called["price"] == 10.0
    assert called["tag"] == "sig"

