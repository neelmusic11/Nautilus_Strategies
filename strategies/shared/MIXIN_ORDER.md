# MIXIN_ORDER — Canonical Strategy MRO

_Last updated: 2026-05-15. Addresses SLBT remediation findings HI-10 + HI-11._

## Purpose

NautilusTrader Strategy classes accept mixins via multiple inheritance. The
order of mixins in the inheritance list determines the Method Resolution
Order (MRO) via Python's C3 linearization. Mixins that override event hooks
(`on_order_filled`, `on_position_*`, etc.) and use `super()` to chain rely
on this order being correct.

This document is the **single source of truth** for the canonical mixin
order across the strategy fleet. A regression test at
`strategies/shared/tests/test_mixin_mro.py` enforces it.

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
| `RalliV1_NTStrategy` | `S4/S4_RalliV1_Binance/RalliV1_NT.py` | `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` |
| `ElliotV5HO_30m_NTStrategy` | `S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py` | `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` |
| `S3 (SL-05 port — TBD)` | `S3/...` | _Same as above when ported._ |
| `S2 (SL-06 port — TBD)` | `S2/...` | _Same as above when ported._ |
| `S7 (SL-16 port — TBD)` | `S7/...` | _Same as above when ported._ |

### Live strategies (existing — OLM pending G7 workstream)

The 4 live strategies do NOT yet include `OrderLifecycleMixin`. Adding it
requires paper-mode verification per the operating-standards "rebuild /
restart containers before pushing" rule, so the retrofit is scoped under
the G7 existing-strategies workstream — NOT in the SLBT port path.

| Class | File | Current MRO | Target MRO (G7) |
|---|---|---|---|
| `VisionDonchianV1C_NTStrategy` | `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py` | `[PositionMetadataMixin, Strategy]` | `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` |
| `VisionDonchianV1_2_NTStrategy` | `S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py` | `[Strategy]` | `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` _(also gains PMM)_ |
| `AdaptiveTrendV11_NTStrategy` | `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py` | `[PositionMetadataMixin, Strategy]` | `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` |
| `Newstrategy4dcaCTL_NTStrategy` | `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py` | `[PositionMetadataMixin, Strategy]` | `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` |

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
