# ruff: noqa: PLR0913
# G10 — PLR0913 waived: A/B-test Arm records carry the full per-arm
# observation tuple (ids, symbol, arm, seed, entry/exit timestamps, pnl,
# size_mult). Each field is a first-class column of the exported frame.
"""
ab_test.py — Trade-level A/B test framework for S7 EKF sizing overlay.

Two arms:
  P1_baseline — standard P1 carry strategy, size_mult = 1.0
  P5_ml       — EKF-adaptive sizing overlay (from Phase 5 research)

Arm assignment is deterministic per trade_id using random.Random(trade_id),
ensuring reproducibility and ~50% balance across all trade IDs.
"""
from __future__ import annotations

import random
from typing import Tuple


class ABTestResult:
    """Record of one completed A/B trade.

    Plain class (not @dataclass) for compatibility with importlib dynamic loading.
    """

    __slots__ = (
        "test_id", "strategy_id", "symbol", "arm", "seed",
        "entry_ts", "exit_ts", "pnl", "size_mult",
    )

    def __init__(
        self,
        test_id:     str,
        strategy_id: str,
        symbol:      str,
        arm:         str,
        seed:        int,
        entry_ts:    str,
        exit_ts:     str,
        pnl:         float,
        size_mult:   float,
    ) -> None:
        self.test_id     = test_id
        self.strategy_id = strategy_id
        self.symbol      = symbol
        self.arm         = arm
        self.seed        = seed
        self.entry_ts    = entry_ts
        self.exit_ts     = exit_ts
        self.pnl         = pnl
        self.size_mult   = size_mult


def get_test_arm(trade_id: int) -> Tuple[str, int]:
    """Return (arm, seed) for a given trade_id.

    Contract:
      - seed == trade_id  (reproducibility guarantee)
      - same trade_id always returns the same arm  (determinism)
      - ~50% P1_baseline / ~50% P5_ml across trade IDs  (balance)
    """
    rng = random.Random(trade_id)
    arm = "P1_baseline" if rng.random() < 0.5 else "P5_ml"
    return arm, trade_id


def log_ab_result(pg_conn, result: ABTestResult) -> None:
    """Persist A/B test outcome to Postgres. No-op when pg_conn is None."""
    if pg_conn is None:
        return
    cur = pg_conn.cursor()
    cur.execute(
        """
        INSERT INTO ab_test_results
          (test_id, strategy_id, symbol, arm, seed,
           entry_ts, exit_ts, pnl, size_mult)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            result.test_id, result.strategy_id, result.symbol,
            result.arm, result.seed, result.entry_ts, result.exit_ts,
            result.pnl, result.size_mult,
        ),
    )
