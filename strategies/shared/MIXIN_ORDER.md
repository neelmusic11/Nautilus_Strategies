# MIXIN_ORDER — Canonical Strategy MRO

_Last updated: 2026-06-20 (BP-003 service-binding forwarders). Prior: 2026-05-22 (A1.T6 / AUD-006 + AUD-047 PR1)._

## BP-003 (Phase B+) — service-binding forwarder mixins (2026-06-20 →)

The B-006/B-007 composed-service migrations left every migrated strategy carrying
an identical, copy-pasted block of *delegating shims* — the ~24-member
position-metadata surface + the 12 uniformly-thin order-event log handlers (+ the
SL-gate / daily-kill surface for the strategies that use those services).
BP-003 (net-deletion, Phase B+) relocates those shim bodies once into shared
**forwarder mixins** in `strategies/shared/services/forwarders.py`:

- `PositionMetadataForwarder` — the 24-member metadata surface (universal).
- `OrderEventLogForwarder` — the 12 uniformly-thin order-event handlers
  (9 informational + 3 denial-class; each `log + super()`). It deliberately omits
  filled/rejected/canceled/expired, which strategies hand-handle or keep as their
  own thin shims, so the `super()` chain logs each exactly once.
- `RiskGateForwarder` — the SL-gate + daily-PnL-kill surface (only the SL-gate
  subset: S3/S4/S5/S8).

These are **bindings, not behaviour mixins**: they forward to the composed
services the strategy still constructs itself (the per-strategy `EntryMetadata`
class is a constructor arg). They are the OPPOSITE of the deprecated v1 mixins
(`*_mixin.py`, which the migration deleted and BP-004 deprecates): the v1 mixins
held the logic in the MRO; the forwarders only forward to a service that owns it.

So a migrated strategy's filtered MRO is no longer `[Strategy]` — it is now e.g.
`[PositionMetadataForwarder, OrderEventLogForwarder, RiskGateForwarder, PrefixedHedgingStrategy, Strategy]`
(S5) or `[PositionMetadataForwarder, OrderEventLogForwarder, PrefixedHedgingStrategy, Strategy]`
(S11, no risk services). The forwarders sit before `PrefixedHedgingStrategy`
exactly where the v1 mixins did, a shape NT has always supported. The runtime
check #3 (`check_canonical_mro`) is unaffected — it only forbids the 4
*deprecated* mixin names, which neither the forwarders nor
`PrefixedHedgingStrategy` are.

**`PrefixedHedgingStrategy` (fleet-standardized position-id base).** Every live
strategy now inherits `strategies/shared/prefixed_hedging_strategy.py`'s
`PrefixedHedgingStrategy` (a subclass of NT's `Strategy`) in place of `Strategy`
directly. It overrides `submit_order` to guarantee a strategy-prefixed HEDGING
position id on every entry (attribution on the shared venue account); it is the
tail of the canonical MRO just above `Strategy`. Enforced by
`strategies/shared/tests/test_prefixed_position_id_fleet_gate.py` (no strategy
may subclass `Strategy` directly). Spot/one-way strategies (S11) set
`HEDGING_POSITION_IDS = False` to opt out of auto-minting while still inheriting
the base.

**Order-event coverage.** `OrderEventLogForwarder` provides the **11** uniformly-thin
events (9 informational + `cancel_rejected` + `modify_rejected`). It does NOT
provide `on_order_denied` — that is the one event strategies customize (S4 adds
`_dispatch_order_failure` after `super()`; S6 fully shadows it) — nor the 4 terminal
events (filled/rejected/canceled/expired). Keeping `denied` strategy-local is a
STRUCTURAL no-double-log guarantee, because the LD-22 parity harness compares
trades, not log lines, and would not catch a double-log.

**Rollout status (2026-06-20):** all 6 composed-service strategies now inherit the
forwarders, each LD-22-parity-proven byte-identical:

| strategy | forwarders inherited | strategy-local extras kept |
|---|---|---|
| S5 ElliotV5HO_30m | PositionMetadata + OrderEventLog + RiskGate | thin denied; 4 terminal |
| S11 ns4dca | PositionMetadata + OrderEventLog | thin denied; 4 thin terminal |
| S3 MacheteV8b | PositionMetadata + OrderEventLog + RiskGate | `_sl_observe_close`; thin denied; 4 terminal |
| S8 ElliotV5HO_5m | PositionMetadata + OrderEventLog + RiskGate | `_sl_observe_close`; thin denied; 4 terminal |
| S4 RalliV1 | PositionMetadata + OrderEventLog + RiskGate | `_today_baseline_equity`; CUSTOM denied; 4 terminal |
| S6 AdaptiveTrendV11 | PositionMetadata + OrderEventLog | CUSTOM denied (shadows); 4 custom terminal |

`EXPECTED_MROS` in `tests/test_mixin_mro.py` is updated per strategy. The
`demo_strategy` scaffold template (`DemoStrategy_NT.py`) + its parity-fixture
mirror (NT-V3 `tests/migration/_demo_parity_strategy.py`) are ALSO migrated onto
the forwarders (2026-06-20), so `ntv3 strategy new` emits forwarder-based code —
v1-vs-v2 LD-22 gate `test_demo_forwarder_parity.py` (byte-identical) + frozen
`_demo_parity_strategy_v1_frozen.py`. The deprecated v1 `*_mixin.py` modules now
have no fleet consumers except the frozen reference → **BP-004 unblocked.**

## B-006 (M5) / B-007 (M6) — composed-service migration (2026-06-12 →)

**S6 / AdaptiveTrendV11_NTStrategy (B-006, M5 first deletion), S1V1C /
VisionDonchianV1C_NTStrategy (B-007, M6 2nd deletion), S11 /
Newstrategy4dcaCTL_NTStrategy (B-007, M6 3rd deletion), S5 /
ElliotV5HO_30m_NTStrategy (B-007, 4th deletion), S1V12 /
VisionDonchianV1_2_NTStrategy (B-007, 5th deletion), S4 /
RalliV1_NTStrategy (B-007, 6th deletion), S3 /
MacheteV8b_NT (B-007, 7th deletion), and S8 /
ElliotV5HO_NT (the 5m ElliotV5HO, B-007, 8th deletion) have migrated OFF the
4-mixin chain** to composed services (`OrderLogService` + `PositionMetadataService`,
in `strategies/shared/services/`). Their base order is now just `Strategy`; each
declares `_NTV3_COMPOSED_SERVICES` and keeps thin delegating shims for the
metadata surface (and, for S6 + S11 + S5, the fleet-wide `fill_handlers.py`/`entry_finalize.py`
callers — S1V1C and S1V12 use inline order handlers and their own pending-context
dicts, so they need only the metadata/order-log shims). For S11 and S1V12,
`SLGateMixin` + `DailyPnLKillMixin` were DORMANT (zero call sites; all gates
default false) and are dropped entirely; their config fields stay on the Config
for NUI schema parity. (S1V12 is the bidirectional sibling of S1V1C; the
migrated order/metadata machinery is direction-agnostic, shared by its long and
short legs.) **S5 is different: it ACTIVELY used SLGateMixin (`_sl_gates_init` /
`_sl_on_btc_bar` / `_sl_entry_blocked`) + DailyPnLKillMixin
(`_daily_pnl_kill_reset_baseline` / `_check_reset` / `_blocks_entry`), so B-007
BUILT the two remaining composed services `SLGateService` + `DailyPnLKillService`
(in `strategies/shared/services/`) as faithful 1:1 extractions; S5 holds all
four composed services + thin shims under the exact `_sl_*` / `_daily_pnl_kill_*`
names. S4 is the same shape as S5 — it ACTIVELY used SLGate + DailyKill (BTC-bar
observe, entry-block, daily-PnL baseline/check/block) so it likewise holds all
four composed services + shims; it additionally exposes a read-only
`_today_baseline_equity` property shim because its on_bar reads that mixin attr
directly on the F-002 day-rollover persist path. S3 + S8 are the same shape as
S5 — both ACTIVELY used SLGate + DailyKill, so they hold all four composed
services + the `_sl_*` / `_daily_pnl_kill_*` shims (S8 adds `_sl_observe_close`,
which S3 also uses). Like S3, S8 never overrode `_metadata_class()`, so its
`PositionMetadataService` is constructed with the mixin default `BaseEntryMetadata`
(S8 only registers `_EntryMeta` into the pending-entry dict; it never round-trips
via attach/save/load). S8 + S3 both carry the LD-RD-2 "fix + record" daily-kill
threshold correction: their v1 never wired `self.daily_kill_threshold` from
config, so the config field was DEAD (the mixin class default 0.08 was used);
v2 RESPECTS `config.daily_kill_threshold` — no behavior change at the deployed
0.08, asserted intentionally at a non-default threshold in the parity test.**
Behavior preservation is proven by the per-strategy LD-22 parity gates
`NT-V3/tests/migration/test_s6_at_v11_parity.py`,
`NT-V3/tests/migration/test_s1_vd_parity.py`,
`NT-V3/tests/migration/test_s11_ns4dca_parity.py`,
`NT-V3/tests/migration/test_s5_elliot_parity.py`,
`NT-V3/tests/migration/test_s1_vd_v12_parity.py`,
`NT-V3/tests/migration/test_s4_ralli_parity.py`,
`NT-V3/tests/migration/test_s3_machete_parity.py`, and
`NT-V3/tests/migration/test_s8_elliot_5m_parity.py`. The deprecated mixin **files
stay** here as shims until all 10 strategies migrate. Both MRO gates treat a
strategy declaring `_NTV3_COMPOSED_SERVICES` as composed (no canonical-4-mixin
assertion; they instead assert it inherits no deprecated mixin). The remaining
strategies still follow the canonical order below.

## Purpose

NautilusTrader Strategy classes accept mixins via multiple inheritance. The
order of mixins in the inheritance list determines the Method Resolution
Order (MRO) via Python's C3 linearization. Mixins that override event hooks
(`on_order_filled`, `on_position_*`, etc.) and use `super()` to chain rely
on this order being correct.

This document is the **single source of truth** for the canonical mixin
order across the strategy fleet. Two complementary regression tests
enforce it:

- `strategies/shared/tests/test_mixin_mro.py` (this repo) — "no regression
  from the per-strategy MRO recorded today." Accepts the 4 outliers as
  current state; flags accidental drift.
- `NT-V3/tests/test_mixin_mro_canonical.py` (A1.T6 PR1) — **strict canonical
  check**: every strategy must match the full 4-mixin chain
  `OrderLifecycleMixin + PositionMetadataMixin + SLGateMixin +
  DailyPnLKillMixin + Strategy`. The 4 outliers (S1V1C / S1V12 / S6 / S11)
  are in an explicit `PR2_RETROFIT_ALLOWLIST` documenting the pending
  retrofit; PR2 progressively empties the allowlist.
- `NT-V3/tests/test_shared_mixin_signatures.py` (A1.T6 PR1) — snapshot
  of every contract method's signature on every shared mixin
  (`_sl_*`, `_pnl_*`, `_olm_*`, `_pmm_*`, `_daily_pnl_kill_*` prefixes
  plus undecorated public methods). Catches the FM-11 class of bug at
  write-time — see `docs/lifecycle_complexity_2026_05_20/02_failure_modes_history.md` L287.

## Canonical order

```python
from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.order_lifecycle_mixin import OrderLifecycleMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin
from nautilus_trader.trading.strategy import Strategy


class MyNTStrategy(
    OrderLifecycleMixin,    # 1. event-hook chain (super() requires front)
    PositionMetadataMixin,  # 2. metadata helpers (attach/detach keyed by PositionId)
    SLGateMixin,            # 3. SL gate-stack helpers (G1/S13/S14/etc.)
    DailyPnLKillMixin,      # 4. daily-kill arithmetic
    Strategy,               # 5. NT-core base — always last
):
    ...
```

## Why this order

### `OrderLifecycleMixin` first
- Overrides all 16 NT order-event hooks (`on_order_filled`, `on_order_rejected`,
  etc.) and calls `super().on_order_*(event)` at the end of each.
- Must appear before `Strategy` so `super()` walks to the next mixin (or to
  the NT base's no-op default). If placed after another mixin that also
  overrides these hooks, the override chain breaks silently.
- Today only `OrderLifecycleMixin` overrides these hooks; this position
  reserves the front slot for future event-chain mixins.

### `PositionMetadataMixin` second
- Provides `attach_metadata` / `detach_metadata` helpers; **does not**
  override any NT event hooks (verified at
  [`position_metadata_mixin.py`](position_metadata_mixin.py); the only
  `on_position_*` references inside it are docstring examples).
- Many strategies depend on its helpers; placing it second keeps it close
  to the front and avoids the bottom-of-MRO surprise where `super()` calls
  might bypass it.

### `SLGateMixin` third
- Provides gate-stack helpers (G1 / S13 / S14 / G9-LIQ / GAMMA / G9 / RC1).
- No event hook overrides today.
- Position-relative to `PositionMetadataMixin` does not matter because
  neither overrides event hooks; ordering is for consistency.

### `DailyPnLKillMixin` fourth
- Provides daily-PnL kill arithmetic.
- No event hook overrides today.
- Placed last among mixins because the daily-kill check typically fires
  from a timer or `on_bar` body, not from event hooks.

### `Strategy` last
- NT-core base. Always last in MRO.

## Per-strategy MRO (registry)

The regression test enforces these expected MROs. Update this table AND the
test together when adding/removing mixins.

### SLBT ports (new — full stack including OLM)

| Class | File | Expected MRO |
|---|---|---|
| `RalliV1_NTStrategy` | `S4/S4_RalliV1_Binance/RalliV1_NT.py` | **MIGRATED (B-007): `[Strategy]` + all four composed services** |
| `ElliotV5HO_30m_NTStrategy` | `S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py` | `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` |
| `MacheteV8b_NT` (S3 / SL-05) | `S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py` | **MIGRATED (B-007, 7th): `[Strategy]` + all four composed services** |
| `ElliotV5HO_NT` (S8 / SL-04, 5m) | `S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py` | **MIGRATED (B-007, 8th): `[Strategy]` + all four composed services** |
| `S2 (SL-06 port — TBD)` | `S2/...` | _Same as above when ported._ |
| `S7 (SL-16 port — TBD)` | `S7/...` | _Same as above when ported._ |

### Live strategies (canonical 4-mixin chain — A1.T6 PR2 retrofit complete 2026-05-23)

All 4 previously-outlying strategies (S1V1C, S1V12, S6, S11) were
retrofitted with `SLGateMixin` + `DailyPnLKillMixin` per the LD-36 sweep
in A1.T6 PR2. They now match the canonical 4-mixin chain. Zero behavior
change because:

1. All gate toggles default to `false` (LD-36).
2. The mixin methods are dormant until the strategy explicitly invokes
   `_sl_gates_init()` (SLGateMixin) or `_daily_pnl_kill_reset_baseline()`
   (DailyPnLKillMixin) — neither is called by the 4 retrofitted
   strategies.
3. Collision audit returned 0 hits across all `_sl_*` and
   `_daily_pnl_kill_*` method names.

| Class | File | Current MRO |
|---|---|---|
| `VisionDonchianV1C_NTStrategy` | `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py` | **MIGRATED (B-007): `[Strategy]` + composed services** |
| `VisionDonchianV1_2_NTStrategy` | `S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py` | **MIGRATED (B-007): `[Strategy]` + composed services** |
| `AdaptiveTrendV11_NTStrategy` | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py` | **MIGRATED (B-006): `[Strategy]` + composed services** |
| `Newstrategy4dcaCTL_NTStrategy` | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py` | **MIGRATED (B-007): `[Strategy]` + composed services** |

The NT-V3 CI gate `tests/test_mixin_mro_canonical.py` now reports
**10/10 strategies conforming**; the PR2 progress tracker xfail flipped
to xpass on 2026-05-23, signalling A1.T6 closure.

**To activate** the gates in any of the 4 retrofitted strategies (operator
opt-in): flip the relevant `*_enabled` toggle in the strategy YAML, add
the `self._sl_gates_init()` call to `on_start()` (and/or
`self._daily_pnl_kill_reset_baseline(initial_equity)` if using the kill
mixin), and add the call sites that consult the gates in `on_bar` /
entry-flow. Same PR must run a backtest parity check per
`feedback_backtest_before_indicator_swap.md`.

## Adding a new mixin

1. Decide whether the new mixin overrides NT event hooks.
   - **If yes**: it joins `OrderLifecycleMixin` at the front of the MRO
     and must call `super().on_*(event)` at the end of each overridden
     method.
   - **If no**: it joins the helper-mixin block (positions 2-4) — order
     within that block is cosmetic.
2. Update this document's canonical order and the per-strategy registry.
3. Update [`tests/test_mixin_mro.py`](tests/test_mixin_mro.py).
4. Commit the doc + test together with the mixin code.

## Anti-patterns

- **Placing `Strategy` not last** — breaks the C3 linearization; runtime
  `MRO conflict` error.
- **Forgetting `super().on_*(event)` in an event-hook override** — the
  chain terminates at your method and downstream mixins (e.g. `OrderLifecycleMixin`'s
  structured logging) never run.
- **Adding the same mixin twice** — `MRO conflict` at class definition.
- **Duck-typed `is_strategy_like` checks** — never gate on `isinstance(x, Strategy)`
  inside mixin methods; rely on the mixin's documented helper APIs.

## See also

- [`order_lifecycle_mixin.py`](order_lifecycle_mixin.py) — the event-chain
  mixin and its MRO contract comment.
- [`position_metadata_mixin.py`](position_metadata_mixin.py) — helper
  mixin; no event hook overrides.
- [`sl_gate_mixin.py`](sl_gate_mixin.py) — helper mixin; no event hook overrides.
- [`daily_pnl_kill_mixin.py`](daily_pnl_kill_mixin.py) — helper mixin; no event hook overrides.
- [`tests/test_mixin_mro.py`](tests/test_mixin_mro.py) — regression guard.
- `docs/SLBT_GATE3_REMEDIATION_2026-05-15.md` §12.4 (HI-10) — origin of this doc.
