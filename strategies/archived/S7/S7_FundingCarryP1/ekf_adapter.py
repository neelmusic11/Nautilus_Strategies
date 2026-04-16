# ruff: noqa: PLR0913
# G10 — PLR0913 waived: the picklable state snapshot carries the full
# EKF posterior (W_out, P, n_updates, last_sr, fallback flag, asset tag).
# Each field is required for restart-from-snapshot semantics.
"""
ekf_adapter.py — Online EKF adapter for S7 ESN W_out weights.

Wraps a frozen ESN reservoir and maintains per-asset EKF state for online
sizing multiplier adaptation via RLS with Joseph-form covariance update.

Guards:
  - Size multiplier hard-clipped to [EKF_SIZE_MIN_MULT, EKF_SIZE_MAX_MULT].
  - Fallback to 1.0 (P1 baseline) when P trace exceeds EKF_DIVERGE_THRESHOLD.
  - Fallback state is sticky — no further weight updates until manually cleared.
"""
from __future__ import annotations

import json
import pickle
from typing import Dict

import numpy as np

# ── Public constants (imported by tests) ─────────────────────────────────────

EKF_SIZE_MIN_MULT     = 0.70   # minimum allowed size multiplier
EKF_SIZE_MAX_MULT     = 1.30   # maximum allowed size multiplier
EKF_DIVERGE_THRESHOLD = 1e6    # P covariance trace above this → fallback

_P0 = 1.0   # initial diagonal value for P matrix (small → cautious prior)


# ── State container ───────────────────────────────────────────────────────────

class EKFState:
    """Per-asset EKF state. Stored as Python lists for cheap JSON serialisation.

    Uses a plain class (not @dataclass) to stay compatible with importlib
    dynamic loading where sys.modules[__module__] may be None.
    """

    __slots__ = ("W_out", "P", "n_updates", "last_sr", "fallback", "asset")

    def __init__(
        self,
        W_out:     list,
        P:         list,
        n_updates: int,
        last_sr:   float,
        fallback:  bool,
        asset:     str,
    ) -> None:
        self.W_out     = W_out
        self.P         = P
        self.n_updates = n_updates
        self.last_sr   = last_sr
        self.fallback  = fallback
        self.asset     = asset

    def to_json(self) -> str:
        return json.dumps({
            "W_out":     self.W_out,
            "P":         self.P,
            "n_updates": self.n_updates,
            "last_sr":   self.last_sr,
            "fallback":  self.fallback,
            "asset":     self.asset,
        })

    @classmethod
    def from_json(cls, blob: str) -> "EKFState":
        d = json.loads(blob)
        return cls(
            W_out     = d["W_out"],
            P         = d["P"],
            n_updates = d["n_updates"],
            last_sr   = d["last_sr"],
            fallback  = d["fallback"],
            asset     = d["asset"],
        )


# ── Adapter ───────────────────────────────────────────────────────────────────

class LiveEKFAdapter:
    """Online EKF adapter wrapping a frozen ESN reservoir.

    Normal usage::

        adapter = LiveEKFAdapter("fra_cnc_p1", "/path/to/reservoir.pkl", pg)
        # on each fill:
        adapter.update_on_fill(symbol, reservoir_state, realized_pnl, target)
        # on each entry signal:
        mult = adapter.compute_size_multiplier(symbol, reservoir_state)
    """

    def __init__(
        self,
        strategy_id: str,
        reservoir_path: str,
        pg_conn=None,
    ):
        self._sid:        str              = strategy_id
        self._pg                           = pg_conn
        self._states: Dict[str, EKFState] = {}
        with open(reservoir_path, "rb") as fh:
            self._reservoir: np.ndarray = pickle.load(fh)

    # ── Core update ───────────────────────────────────────────────────────────

    def update_on_fill(
        self,
        asset:          str,
        reservoir_state: np.ndarray,
        realized_pnl:   float,
        target:         float,
    ) -> None:
        """RLS Kalman weight update (Joseph-form covariance propagation).

        No-op when the asset is already in fallback mode.
        Initialises state on first call for an unseen asset.
        """
        x = np.asarray(reservoir_state, dtype=float)
        n = len(x)

        # Initialise state for new asset
        if asset not in self._states:
            self._states[asset] = EKFState(
                W_out     = np.zeros(n).tolist(),
                P         = (np.eye(n) * _P0).flatten().tolist(),
                n_updates = 0,
                last_sr   = 0.0,
                fallback  = False,
                asset     = asset,
            )

        state = self._states[asset]
        if state.fallback:
            return  # sticky — no further weight changes

        W = np.array(state.W_out)
        P = np.array(state.P).reshape(n, n)

        # Kalman gain
        Px    = P @ x
        denom = 1.0 + x.dot(Px)          # lambda=1 (no forgetting factor)
        K     = Px / denom

        # Weight update
        W_new = W + K * (target - W.dot(x))

        # Covariance update — Joseph form for numerical stability
        I_Kx  = np.eye(n) - np.outer(K, x)
        P_new = I_Kx @ P @ I_Kx.T

        state.n_updates += 1

        # Divergence guard: if P_new trace explodes, enter fallback
        if np.trace(P_new) > EKF_DIVERGE_THRESHOLD:
            state.fallback = True
            # Persist W_new even in fallback so state is auditable
            state.W_out = W_new.tolist()
            state.P     = P_new.flatten().tolist()
            return

        state.W_out = W_new.tolist()
        state.P     = P_new.flatten().tolist()

    # ── Multiplier query ──────────────────────────────────────────────────────

    def compute_size_multiplier(
        self,
        asset:          str,
        reservoir_state: np.ndarray,
    ) -> float:
        """Return EKF-based size multiplier clipped to [MIN, MAX].

        Returns 1.0 for:
          - assets with no EKF state yet (first bar before any fill)
          - assets currently in fallback mode
        """
        state = self._states.get(asset)
        if state is None or state.fallback:
            return 1.0

        W   = np.array(state.W_out)
        x   = np.asarray(reservoir_state, dtype=float)
        raw = float(W.dot(x))
        return float(np.clip(raw, EKF_SIZE_MIN_MULT, EKF_SIZE_MAX_MULT))
