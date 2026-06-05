# P7-K — Systemwide multi-slice entry finalization (defer-to-final-slice)

**Status:** Design approved 2026-06-05; implementation in progress on branch `p7-k-systemwide-defer-final-slice`.

**Predecessor:** This work supersedes P7-C (NS PR #24, squash `ccb1089`). Pre-flight analysis on 2026-06-05 discovered that P7-C is **non-functional in production** for multi-slice fills because of a dispatch-chain bug at the per-strategy `on_order_filled` layer (see §2). The bug it claimed to fix (hard-floor stop sized to first-slice qty only) is still active on every multi-slice cascade across the fleet.

**Closes:**
- Original P7-CRIT-A1 (hard-floor stop undersizing on multi-slice entries) — for real this time.
- Original P7-CRIT-C2 (live_trades.qty under-recording on multi-slice entries).
- Original P7-D-2 / P7-K (cumulative-qty UPDATE story).
- NS issue #25 (R1-C2 cancel-then-resubmit atomicity) — eliminated by construction; no resubmit window exists.
- NS issue #26 (R2-M1 deploy-time dual-stop reconciler) — eliminated by construction; only one stop is ever submitted per entry.

---

## §1 The bug being fixed

When Binance fills a strategy's entry order in multiple slices (e.g. an entry for 397 units splits into 67 + 67 + 263 over ~3 seconds because top-of-book liquidity is thin), NT-core dispatches **N** `OrderFilled` events all sharing the **same** `client_order_id` (from Binance's `c` field, per [`adapters/binance/futures/schemas/user.py:553-568`](../../NT-V3/nautilus_core/nautilus_trader/adapters/binance/futures/schemas/user.py)) but each carrying a distinct `trade_id` (Binance's `t`) and a per-slice `last_qty` (NOT cumulative — verified at [`order.pyx:4541-4544`](../../NT-V3/nautilus_core/nautilus_trader/model/events/order.pyx) docstring).

The audited B trade on 2026-06-04 had a 397-unit entry produce one hard-floor stop sized to 67 units (17% protection) and one `live_trades` row at qty=67. The remaining 330 units were unprotected on the venue.

## §2 Why P7-C didn't fix it

P7-C's deployed code at [`shared/fill_handlers.py:218-262`](../strategies/shared/fill_handlers.py) does claim to cancel-then-resubmit the hard-floor stop on each fill at cumulative qty. But two filters in the dispatch chain prevent it from running on slices 2+:

**Filter 1 — per-strategy `on_order_filled` dispatch.** Every strategy that uses the shared handler gates dispatch on `coid in self._pending_entry_ctx` (e.g. [`S4 RalliV1_NT.py:400-407`](../strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py), [`S5 ElliotV5HO_30m_NT.py:614-624`](../strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py)).

**Filter 2 — shared handler pop.** `handle_entry_fill` immediately calls `strategy.pop_pending_entry_context(coid)` at [`fill_handlers.py:163`](../strategies/shared/fill_handlers.py) — which **removes** the entry from the dict.

Combined effect under a real three-slice fill (all slices sharing one coid):

| Slice | `coid in self._pending_entry_ctx`? | Reaches handle_entry_fill? | P7-C resize fires? |
|---|---|---|---|
| 1 | yes | yes → pops meta | yes (but `cache.position(pid).quantity` reflects only slice 1's qty at this moment, so the "cumulative" is actually slice-1 qty) |
| 2 | no (popped on slice 1) | no — orphan branch | no |
| 3 | no | no | no |

The P7-C test suite at [`test_fill_handlers.py:404-460`](../strategies/shared/tests/test_fill_handlers.py) passed because it called `make_order_filled(client_order_id=None)` per slice — which auto-mints a fresh ClientOrderId per call ([`_fixtures.py:86-158`](../strategies/shared/tests/_fixtures.py)) — and re-registered meta against each. That's a test fiction: it simulates three independent entry orders, not one order filled in three slices.

This is the textbook "tests verify the code does what the tests say; audits verify the tests test the right thing" failure from CLAUDE.md §1.

## §3 The v2 design

**Approach:** defer ALL side-effects (hard-floor stop submit, `live_trades` INSERT, metadata attach) to the **final** slice. Detect the final slice via NT-core's order status: `order.status == OrderStatus.FILLED` flips exactly when the order transitions PARTIALLY_FILLED → FILLED (per the FSM at [`base.pyx:117-157`](../../NT-V3/nautilus_core/nautilus_trader/model/orders/base.pyx)).

**Shared helper module** at `strategies/shared/entry_finalize.py` exposes:
- `finalize_entry(strategy, *, event, order, reduce_only=True)` — pops pending entry context, attaches metadata, submits hard-floor stop sized to `order.filled_qty` at `order.avg_px`, INSERTs one `live_trades` row at cumulative qty + avg_px. Returns pg_id or None.
- `finalize_partial_on_terminal(strategy, *, event, order, reduce_only=True)` — called from `handle_cancel_or_expire` and `handle_rejection` when `order.filled_qty > 0`. Same finalize work using the partial qty + avg_px. Distinguishes "partial fill ended" from "zero-fill terminal" so `_on_entry_rejected` is NOT called on a real partial position.

**Shared `fill_handlers.handle_entry_fill` v2** becomes a thin dispatcher:

```python
def handle_entry_fill(strategy, event):
    if getattr(event, "reconciliation", False):
        return None  # bridge handles reconciliation; not the fill handler's job
    coid = event.client_order_id.value
    order = strategy.cache.order(event.client_order_id)
    check_commission_currency_on_first_fill(strategy, event)  # sticky; ABOVE status gate
    if order is None:
        strategy.log.error(...)  # loud-fail; do not silently drop a final slice
        return None
    if order.status != OrderStatus.FILLED:
        return None  # intermediate slice — defer
    return finalize_entry(strategy, event=event, order=order)
```

**Shared `handle_cancel_or_expire` / `handle_rejection`** gain a partial-fill discrimination branch: if `order.filled_qty > 0` AND coid was a pending entry, call `finalize_partial_on_terminal` BEFORE invoking `_on_entry_rejected`. Today's `_on_entry_rejected` wipes `st.entry_price` even if a partial position exists; v2 routes the partial as a real entry first.

**Per-strategy inline patches** for the strategies that don't dispatch through shared `handle_entry_fill`:
- S6 ATV11 ([`AdaptiveTrendV11_NT.py:2190-2268`](../strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py))
- S7 VisionDonchianChand ([`VisionDonchianChand_NT.py:2094-2102`](../strategies/S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py))
- S11 NS4DCA ([`Newstrategy4dcaCTL_NT.py:1340-1399`](../strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py) + [`Newstrategy4dcaCTL_NT_Futures.py:1330+`](../strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py))

Each inline patch mirrors the shared dispatcher pattern (reconciliation gate → commission check → status gate → call shared `finalize_entry`).

S1V1 / V1_2 / V1C are NOT patched — they have no `hard_floor_pct` configured and V1/V1_2 are not live; safe to defer to Phase B.2 migration which will move them onto shared dispatch.

## §4 The 5 production scenarios under v2

### Scenario 1 — Single-slice fill
Entire entry fills in one OrderFilled event. v2 behaves identically to today: order.status=FILLED at first call, finalize runs once, single INSERT + single hard-floor stop. **No regression.**

### Scenario 2 — Multi-slice cascade (the audited B trade pattern)
3 slices share one coid. v2: slices 1+2 return early (order.status=PARTIALLY_FILLED); slice 3 runs finalize once at cumulative qty=397, avg_px=volume-weighted, single live_trades INSERT, single hard-floor stop sized to 397. **Bug fixed.**

### Scenario 3 — Partial-fill-then-cancel (IOC LIMIT)
Slice 1 fills 67, venue cancels remaining 330. v2 OrderFilled handler defers (status not FILLED). OrderCanceled then fires; v2 `handle_cancel_or_expire` sees `order.filled_qty > 0`, calls `finalize_partial_on_terminal` to register the 67 as a real entry with hard-floor stop. Position is recorded + protected. **New: today's behavior also has this bug class but partly mitigated by the slice-1 INSERT.**

### Scenario 4 — Partial-fill-then-reject (`-4131 PERCENT_PRICE` mid-cascade)
Slice 1 fills 67, slice 2 rejected. v2 `handle_rejection` sees `order.filled_qty > 0`, calls `finalize_partial_on_terminal` for the 67, does NOT invoke `_on_entry_rejected` (which would corrupt `st.entry_price` of a real position). **Closes a hybrid-state bug class that v1 introduced.**

### Scenario 5 — Reconciliation replay (post-restart)
NT-core re-emits OrderFilled events with `reconciliation=True`. v2 returns at the top guard. **No duplicate INSERT, no duplicate hard-floor stop on venue.**

### Scenario 6 — NS4DCA DCA ladder (per-rung multi-slice)
Each DCA rung is its own order with its own coid. Per-rung multi-slice handled identically to Scenario 2 by the S11 inline patch. **Most DCA fills are single-slice and behave per Scenario 1 — no regression.**

## §5 Trade-offs accepted

- **Unprotected venue window during multi-second cascades.** Today's per-fill resize (under P7-C) attempts to size the stop per slice; v2 defers the stop to the final slice, leaving the position open on the venue with no hard-floor stop for the cascade duration (typically <1s, occasionally several seconds). On test capital this is acceptable per operator direction. Future: amend-on-each-slice pattern (Binance STOP_MARKET amend) would close this window — deferred to a follow-up issue.
- **Hard-floor stop anchor shift.** Today's anchor is the per-slice `last_px` of the first slice. v2 anchor is `order.avg_px` (volume-weighted). On the audited B trade example (slices at 0.420 / 0.431 / 0.436, weights 67/67/263), the anchor moves from 0.420 to 0.432 — a ~3% tighter stop. Operator-visible behavior change to document in PR + release notes.
- **`live_trades.entry_price` semantic shift.** Same direction as the stop anchor — moves from first-slice price to volume-weighted avg. More accurate; may affect backtest-league parity if the league reads `live_trades.entry_price` (currently it reads strategy-side metadata which is unchanged). Followup: persist both fields if parity-harness drift becomes a problem.

## §6 Deferred to follow-up issues

| Item | Why deferred |
|---|---|
| Flip-on-entry (HEDGE-mode position split) handling | Un-fireable through normal fleet logic (HEDGING futures use explicit position_ids; spot can't go SHORT). Operator-manual orders are out-of-band. |
| Restart-mid-cascade orphan recovery | In-memory `_pending_entry_ctx` is lost on restart; v2 logs LOUD WARN so operators see the orphan. Persistence is Phase B+ scope. |
| S1V1/V1_2/V1C inline patches | No `hard_floor_pct` configured + V1/V1_2 not live. Move to shared dispatch as part of Phase B.2 migration. |
| amend-on-each-slice for shrinking unprotected window | Test capital tolerates the window; future enhancement for real capital. |
| MEDIUM/LOW agent findings (12 items) | Each filed as discrete follow-up issues in PR body with explicit rationale. |

## §7 Adversarial-audit-on-design log (2026-06-05)

Three parallel adversarial agents reviewed the v1 design (defer-to-final-slice with `order.is_completely_filled` as the predicate). All three returned **REWORK-NEEDED** — 36 raw findings, deduplicated to 5 CRITICAL + 9 HIGH + 12 MEDIUM/LOW.

### v1 design CRITICALs (all addressed in v2)

| # | Finding | v2 fix |
|---|---|---|
| C1 | `order.is_completely_filled` does not exist in NT-core — would AttributeError fleet-wide | Use `order.status == OrderStatus.FILLED` (canonical FSM transition) |
| C2 | NT-core event-vs-status mutation ordering needs explicit verification | Confirmed at [`engine.pyx:1310-1324`](../../NT-V3/nautilus_core/nautilus_trader/execution/engine.pyx) — order is mutated before publish; v2 reads `order.status` safely |
| C3 | S6 ATV11 inline dispatch + `hard_floor_pct > 0` NOT covered by shared change | Add S6 inline patch in v2 scope |
| C4 | S11 NS4DCA inline dispatch NOT covered | Add S11 (×2 files) inline patches in v2 scope |
| C5 | Partial-fill-then-cancel/reject creates hybrid state v1 never specified | Add `finalize_partial_on_terminal` helper + partial-fill discrimination in cancel/reject paths |

### v1 design HIGHs (all addressed in v2)

| # | Finding | v2 fix |
|---|---|---|
| H1 | Reconciliation OrderFilled events re-fire finalize → duplicate stops + INSERT | Add `if event.reconciliation: return None` at top of handler |
| H2 | Restart between slices loses in-memory `_pending_entry_ctx` | Documented as known limitation; LOUD WARN when orphan detected; persistence deferred to Phase B+ |
| H3 | `order.avg_px` as anchor is operator-visible behavior change | Document in PR body + release notes |
| H4 | Stop placement deferred = seconds-long unprotected window | Accepted for test capital; amend-on-each-slice deferred |
| H5 | `check_commission_currency_on_first_fill` shifts to final slice | Move check ABOVE the status gate so it fires on first slice as today |
| H6 | Test fixture `make_order_filled(client_order_id=None)` auto-mints unique coids → false-PASS | **NEW `make_slice_sequence` fixture** mints ONE shared coid + N events + a `StubOrder` that mutates its state across slices |
| H7 | 10+ direct `record_open` call sites outside shared path still buggy | S6/S7/S11 inline patches in v2 scope; S1 variants deferred (no hard_floor configured) |
| H8 | Currently-open positions silently inherit prior bug | One-shot startup WARN log scan for `cache.position.quantity > live_trades.qty` mismatches |
| H9 | `handle_exit_fill` between entry slices = exit cancel finds no stop; later deferred slice submits orphan | On final-slice path, gate submit + INSERT on `cache.position(pid).quantity > 0` |

## §8 Scope

| Component | LoC estimate |
|---|---|
| `strategies/shared/entry_finalize.py` (new helper module) | ~80 |
| `strategies/shared/fill_handlers.py` (rewrite `handle_entry_fill`, partial-fill discrimination in cancel/expire/reject) | ~80 delta |
| `strategies/shared/tests/_fixtures.py` (new `StubOrder` + `make_slice_sequence` + extended `StubCache`) | **~165 (DONE — committed this PR)** |
| `strategies/S6/.../AdaptiveTrendV11_NT.py` inline patch | ~40 |
| `strategies/S7/.../VisionDonchianChand_NT.py` inline patch | ~30 |
| `strategies/S11/.../Newstrategy4dcaCTL_NT.py` + `_NT_Futures.py` inline patches | ~90 |
| Startup WARN helper for currently-open drift (H8) | ~30 |
| Shared behavioural tests in `test_fill_handlers.py` (rewrites + new) | ~200 |
| Per-strategy multi-slice tests (S6/S7/S11) | ~100 |
| **Total** | **~815 LoC** (single PR; single audit cycle; single restart sequence) |

NT-V3 SDK: **no changes** (no UPDATE method needed; single INSERT per entry).

## §9 PR ceremony (per CLAUDE.md §1)

1. Implementation
2. R1 code review (self)
3. R1 adversarial audit (parallel subagents, same 3-lens framing as the design audit: NT-core lifecycle / edge cases / cross-strategy reach)
4. Operator checkpoint between R1 audit findings and applying fixes
5. R2 code review + adversarial audit
6. Operator checkpoint
7. Apply R2 fixes
8. Push branch; open PR with full audit-rounds template + follow-up issue list
9. Deploy across affected containers (S2/S3/S4/S5/S6/S7/S8/S11/Demo) sequentially via `bash scripts/fleet-restart.sh --recreate --gap 30 --rate-aware`
10. Verify in production: next multi-slice entry produces correctly-sized hard-floor stop + correct `live_trades.qty`

## §10 Pickup notes for next session

This document captures the full design as of 2026-06-05. The branch `p7-k-systemwide-defer-final-slice` contains:
- This memo
- The `make_slice_sequence` + `StubOrder` + `StubCache.order()` extensions in `strategies/shared/tests/_fixtures.py`

To resume implementation, start with step §8 row 1 (write `strategies/shared/entry_finalize.py`). The fixture is verified working (smoke-test confirmed shared-coid + distinct-trade-ids + correct status transitions + cumulative qty=397 + volume-weighted avg_px=0.4325 on the audited B trade pattern).

The 3-cycle audit hard cap applies: if R3 produces new CRITICAL/HIGH findings, surface to operator with the "defer to follow-up vs revert for redesign" decision per CLAUDE.md §1.
