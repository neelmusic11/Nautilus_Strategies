# S1V12 (VisionDonchian V1.2 bidir) — Short-Leg Corrections: Intentional Drift Note

Branch: `s1-vd-v12-short-leg-corrections` (Nautilus_Strategies). **Uncommitted** —
pending R1/R2 human review. FULL TRADING BLACKOUT in force; nothing deployed.

This note records every INTENTIONAL behavioral divergence of the corrected live
strategy (`VisionDonchianV1_2_NT.py`) from the frozen B-007 parity anchor
(`_visiondonchian_v1_2_v1_frozen.py`). The corrected behavior is also captured
verbatim in the reference snapshot `_visiondonchian_v1_2_v2_fixed.py`.

## Parity discipline

- **Frozen anchor** (`_visiondonchian_v1_2_v1_frozen.py`) — UNCHANGED historical
  anchor (pre-fix behavior). Not edited.
- **v2-fixed reference** (`_visiondonchian_v1_2_v2_fixed.py`) — NEW; verbatim copy
  of the corrected class, classes renamed so both can be imported together.
- **LONG-leg golden parity** — NT-V3 `tests/migration/test_s1_vd_v12_parity.py`
  (LD-22) forces a fixed BULL regime (`fixed_regime_state="A"`) and exercises
  ONLY the long leg end-to-end (`dry_run=False`). It asserts v1-frozen == live.
  **It still passes after all 6 fixes** → the long leg is byte-equivalent. None
  of the 6 fixes alter long-leg signal math, entry/exit, or sizing.
- The 6 fixes touch ONLY the short leg (fixes 2/4/5/6 + short-side fix-1) and a
  short-only / default-off long-side native stop (fix-1). The LD-22 parity
  assertion against the frozen anchor therefore (correctly) no longer holds for
  the SHORT-leg paths; those paths are anchored against the v2-fixed reference.

## The 6 intentional divergences from the frozen anchor

| # | Area | Frozen behavior | Corrected behavior | Long-leg parity impact |
|---|------|-----------------|--------------------|------------------------|
| 1 | Native exchange stop | Only `MarketOrder(IOC)` on entry; all stops in-memory | On SHORT entry fill, also submit a reduce-only `StopMarketOrder` (BUY) at `entry×(1+0.20)` via the shared `hard_floor_stop` helper; canceled on close. Long side same mechanism but **gated OFF** by default (`long_native_stop_enabled=False`). | NONE (long native stop default-off; short path not exercised by LD-22) |
| 2 | Per-pair short EMA | `_pair_ema` in-memory only → ~100-day short blackout after every restart | EMA seeded from warmup history in `_load_historical_data` (mirrors BTC-SMA seeding) → no restart blackout; 200-day trend intent preserved | NONE (`_load_historical_data` is stubbed no-op in LD-22) |
| 3 | Short leverage (YAML) | `short_leverage_c: 3.0 / short_leverage_d: 1.0` (inverted vs spec) | `short_leverage_c: 1.5 / short_leverage_d: 3.0` (spec/dataclass = truth; operator decision) | NONE (YAML-only; longs unaffected) |
| 4 | Funding persistence counter | ONE shared `persist_counter` (long drives +, short drives −) → cross-leg leak | Split `long_persist_counter` / `short_persist_counter`; each leg counts its own consecutive-bars-beyond-median run | NONE (funding not loaded in LD-22; long threshold semantics preserved) |
| 5 | Adopted-position direction | `on_position_opened` defaulted to `"long"` when no pending context | Inferred from venue PositionSide / cache position / opening OrderSide / V12 PositionId suffix; `"long"` only as last-resort fallback + WARN | NONE (LD-22 entries always carry pending context; helper not reached) |
| 6 | Short-exit dispatch | Short-exit logic GATED inside the bear branch (only when `not _btc_is_bull`) → a short held into a bull flip could get stuck | Regime-independent dispatcher at top of `on_bar` calls `_check_short_exit` every bar for any open SHORT and returns (handles trough-trailing, Donchian-mid, max-hold, UNCONDITIONAL bull-flip force-exit, stale-watchdog). Ported from the league SLBT twin (SL-13). | NONE (no short opens under forced bull; dispatcher never entered) |

## Judgment calls flagged for the R1/R2 reviewer / operator

1. **Long-side native stop is OFF by default** (`long_native_stop_enabled=False`).
   Adding a long native stop changes long-leg order flow and would break the
   LD-22 long-leg golden-parity gate. Per the task instruction, it is implemented
   but gated off pending an explicit operator decision + a re-baselined long-leg
   parity artifact. Flip `long_native_stop_enabled=True` only after that.

2. **Native short stop is a FIXED catastrophic floor, not a continuously
   re-pegged trailing stop.** This matches the established fleet pattern
   (`strategies/shared/hard_floor_stop.py`, reduce-only `StopMarketOrder`). The
   in-memory software trailing stop in `_check_short_exit` remains the PRIMARY,
   tighter exit and DOES re-peg on the trough every bar. The native stop exists
   only to survive a container death between bars (the gap the task identified).
   Continuous cancel+replace re-pegging of the venue stop was intentionally NOT
   done — it adds order-rate pressure (relevant given the live `-1003` history)
   and venue round-trips for marginal benefit over the software trail. If the
   reviewer wants a re-pegged native trailing stop instead, that is a larger
   change (TrailingStopMarketOrder + per-bar modify) and should be a separate
   decision.

3. **Fix-4 short-counter reset semantics.** The frozen short check decremented a
   shared counter and tested `abs(counter) >= funding_persist`. The corrected
   short check counts consecutive below-median bars and resets to 0 when not
   below median (cleaner, slightly stricter reset). The block thresholds
   (`< pct1` hard block; `>= funding_persist` persistent + `< pct5` tighten) are
   preserved. Confirm this reset semantics is acceptable.

4. **Fix-5 inference order.** Direction is resolved venue-side → cache position →
   opening OrderSide → PositionId suffix → WARN+long. Confirm the venue-side
   PositionSide lookup is the right authority for this account's reconciliation
   model.

5. **Dataclass `direction="long"` defaults** on `PendingEntryContext` /
   `_V12EntryMetadata.from_dict` were left as-is (always constructed with an
   explicit direction in real code paths; changing the default risked the
   frozen-constructor / on_load contract and long-leg parity). The exploitable
   adopted-position path (`on_position_opened`, no pending) is the one fixed.

## SLBT twin (backtest)

The league backtest twin `research_NTC/strategy_league/strategies/VisionDonchianV12Bidir_SLBT.py`
already carried fix-6 (the regime-independent `_check_short_exit` dispatcher) and
the structure for fixes 2/4/5. The short-leg signal/exit fixes (2/4/5) were
ported into the twin so the re-backtest reflects the corrected live short leg.
Fix-1 (native stop) and fix-3 (live leverage) are not representable / not
material in the league sizing+fill model and were not ported. (G2 funding is
disabled in the FINAL-CFG0 backtest env — no pg_marketdata — so fix-4 has no
numeric effect on these rows; it is ported for fidelity.)

### SL-13 re-backtest results (FINAL-CFG0, all windows)

Re-run: `cd research_NTC/strategy_league && python3 scripts/sl_isoos_final.py
--strategy SL-13 --window all`. New rows are tagged `config='FINAL-CFG0'`,
timestamp `2026-06-14T04:4x–04:56`. The prior baseline was preserved in the same
DB under a distinct config tag `FINAL-CFG0-PRE-SHORTFIX` (the league DB's
`UNIQUE(strategy,config,wf_window)` does INSERT-OR-REPLACE, so the old
`FINAL-CFG0` rows had to be re-homed under a new tag to keep both for comparison;
distinguish by `config` tag and by timestamp 06-13 vs 06-14).

| Window | OLD Sharpe | NEW Sharpe | OLD tr | NEW tr | OLD MDD | NEW MDD |
|--------|-----------:|-----------:|-------:|-------:|--------:|--------:|
| W1 | 0.87 | 0.78 | 188 | 202 | -0.61 | -0.78 |
| W2 | 1.85 | 0.69 | 73 | 123 | -0.68 | -0.84 |
| W3 | 2.85 | 0.28 | 65 | 116 | -0.18 | -0.49 |
| W4 | -0.61 | -1.08 | 201 | 200 | -1.03 | -1.33 |
| W5 | -2.60 | -2.86 | 288 | 300 | -3.03 | -3.40 |
| W6 | -0.42 | 0.16 | 267 | 264 | -1.75 | -1.60 |
| W7 | 1.45 | 1.45 | 249 | 248 | -0.97 | -1.08 |
| W8 | -2.38 | -2.05 | 154 | 152 | -2.04 | -2.19 |
| W9 | 1.07 | 0.67 | 671 | 680 | -3.88 | -4.29 |
| HOLDOUT | 0.39 | 0.39 | 733 | 728 | -2.33 | -2.34 |
| FULL | 1.55 | 1.57 | 691 | 691 | -1.36 | -1.29 |

- OLD mean OOS Sharpe (W1-9) = 0.231, 56% positive.
- NEW mean OOS Sharpe (W1-9) = -0.219, 67% positive.
- FULL essentially unchanged (Sharpe 1.55→1.57, MDD -1.36→-1.29 improved,
  691 trades identical). HOLDOUT unchanged (0.39).
- **No "positions open at window end" pathology**: every window reports
  `open=0` (closed==total). The original SL-13 smoke had flagged 336 positions
  open at window end; the fix-6 regime-independent dispatcher + bull-flip
  force-exit removes that.
- **Reviewer caveat**: the per-window OOS mean DROPS (0.23 → -0.22) while
  %positive RISES (56% → 67%) and FULL/HOLDOUT hold. The mean is dragged by
  bigger negatives in a couple of trending-bull windows (W2/W3 give back the
  outsized old short profits that came from shorts that previously got stuck and
  were force-flushed favorably; W4/W9 deeper). This is the corrected behavior
  (shorts now exit on the bull flip instead of riding a recovery), but whether
  the per-window OOS profile is acceptable for re-arm is an OPERATOR call — the
  short leg is now mechanically correct, not necessarily more profitable on this
  altcoin universe. A short-leg parameter re-tune (e.g. tighter max-hold, or the
  Chand variant SL-16 which was built specifically for the W1 trending-bull
  failure mode) may be the right follow-up.
