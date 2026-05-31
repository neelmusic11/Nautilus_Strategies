# UNIVERSE_DISCOVERY — PG-Backed Symbol Discovery

_Last updated: 2026-05-18. Implements T0 of DYNAMIC_UNIVERSE_PLAN_2026-05-18._

## Purpose

`shared/universe_discovery.py` provides the fleet-wide symbol-discovery layer.
It replaces per-strategy inline `_discover_universe_from_db()` methods (e.g. the one
previously in S7) with a single canonical module that all futures strategies call
from `on_start`.

**Scope**: FUTURES strategies only (S2, S3, S7, S8). S11 (SPOT) cannot use
`discover_symbols_from_pg` at startup — see "Data source" note below.

---

## Data Source

The module queries `sdk.pg_marketdata.load_candles_s1`, which reads the PG candles
hypertable. That table covers **Binance FUTURES only** (`venue='BINANCE'`,
`product_type='FUTURES'`). There is no SPOT candle coverage.

Consequence: `discover_symbols_from_pg` always returns FUTURES symbols. S11 (SPOT)
keeps its explicit `universe` list in `core/config.py` — `discover_symbols_from_pg`
is not called in its `on_start`.

---

## DSN Resolution Chain

`read_pg_dsn()` resolves the DSN in priority order (universe_discovery.py:37–53):

| Priority | Source | Detail |
|---|---|---|
| 1 | Docker secret | `/run/secrets/pg_strategy_dsn` — read and stripped |
| 2 | Env file | `POSTGRES_DSN_FILE` env → file path read |
| 3 | Env var | `POSTGRES_DSN` env var value |
| fallback | `""` | caller decides whether to abort |

Same chain as the legacy `S7._read_pg_dsn()` method (replaced 2026-05-18).

---

## Hard Blacklist

```python
_HARD_BLACKLIST: frozenset[str] = frozenset({"LUNA", "LUNC", "USTC"})
# universe_discovery.py:55
```

These three symbols are removed unconditionally from every discovery result
regardless of PG contents. Rationale:

- **LUNA / LUNC**: TerraLuna collapse May 2022 — near-zero price, extreme volatility
  artefacts, delisted from most datasets.
- **USTC** (TerraClassicUSD): depegged algorithmic stablecoin; same event.

G9 volume gates would filter them in practice, but the hard blacklist is an
unconditional pre-filter that protects against stale PG rows or misconfigured G9
thresholds.

---

## Public API

### `read_pg_dsn() -> str`

**File:** `universe_discovery.py:31`

Returns the PG DSN string using the resolution chain above. Returns `""` if
nothing is configured. The caller (strategy `on_start`) is responsible for
deciding whether to abort when `""` is returned.

No parameters.

---

### `discover_symbols_from_pg(dsn, venue, timeframe) -> set[str]`

**File:** `universe_discovery.py:68`

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `dsn` | `str` | `""` | PG DSN; if empty, calls `read_pg_dsn()` internally |
| `venue` | `str` | `"BINANCE"` | Accepted for API clarity; forwarded in Phase 2 |
| `timeframe` | `str` | `"1h"` | Accepted for API clarity; forwarded in Phase 2 |

**Returns:** `set[str]` of base-currency symbols (e.g. `{"BTC", "ETH", "SOL"}`).

**Fail-open:** returns `empty set` on `ImportError` (sdk not bind-mounted) or any
PG exception. The caller is expected to raise `RuntimeError` if an empty set is
unacceptable (see integration pattern below).

**Implementation notes:**
- Calls `sdk.pg_marketdata.load_candles_s1(dsn, "", max_bars=0)` to get distinct
  symbols without fetching bar data (`universe_discovery.py:95`).
- sdk import is guarded `try/except ImportError → None` at module level
  (`universe_discovery.py:57–60`) — same pattern as `pg_cold_start_preload.py`.
  Tests monkeypatch `_load_candles_s1` at module level.

---

### `filter_by_rc1(dsn, symbols, min_history_months, ...) -> list[str]`

**File:** `universe_discovery.py:112`

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `dsn` | `str` | — | PG DSN |
| `symbols` | `list[str]` | — | Input symbol list |
| `min_history_months` | `int` | — | 0 = no-op; >0 = filter by first-bar date |
| `now_dt` | optional | `None` | Override current time (for testing) |
| `venue` | `str` | `"BINANCE"` | Passed to `_load_first_bar` |
| `timeframe` | `str` | `"1h"` | Passed to `_load_first_bar` |
| `futures_symbol_map` | optional dict | `None` | Maps strategy symbol keys to PG symbol keys |

**Returns:** `list[str]` — filtered subset of `symbols`.

**Fail-open semantics:** any PG exception returns the full input list unchanged with
a `WARNING` log. Better to over-subscribe than blank the universe.
(`universe_discovery.py:176–181`)

---

## RC1 Stub Status (Phase 2)

`filter_by_rc1` is a **Phase 2 stub**:

- `min_history_months <= 0`: no-op, returns input list unchanged
  (`universe_discovery.py:133`).
- `min_history_months > 0`: reads `instrument_listing_dates` PG table via
  `sdk.pg_marketdata.load_first_bar_per_symbol_s1` and filters symbols whose
  `first_bar` is newer than `now - min_history_months`.

**Fleet-wide setting: `rc1_enabled: false`** (all four YAML configs).

**Blocker for Phase 2:** The `instrument_listing_dates` PG table does not yet
exist. After the 2026-04-11 cold archive restore, all PG symbols show
`first_bar=2025-05-01`; the real Binance listing dates (from
`/fapi/v1/exchangeInfo?onboardDate`) must be backfilled before RC1 can filter
meaningfully.

---

## Per-Strategy G9 Calibration

G9 (`min_daily_notional_usdt`) is the runtime entry-gate threshold. The startup
PG discovery threshold is determined by `min_daily_notional_usdt` configured in
each strategy's YAML (applied per-entry at bar time, not at startup).

| Strategy | Slot | Timeframe | Account | G9 threshold | PG universe at calibration |
|---|---|---|---|---|---|
| VisionDonchianChand | S7 | 1h | FUTURES | **$2M/day** | ~291 symbols |
| MacheteV8b | S3 | 15m+1h | FUTURES | **$5M/day** | ~185 symbols |
| ZvwapStrategy | S2 | 5m | FUTURES | **$5M/day** | ~185 symbols |
| ElliotV5HO-5m | S8 | 5m | FUTURES | **$5M/day** | ~185 symbols |
| ns4dca CTL | S11 | 5m | **SPOT** | $1M/day (runtime only) | explicit list (no PG discovery) |

Calibration date: 2026-05-18. Universe counts are informational — PG discovery
returns all distinct futures symbols; the G9 filter eliminates low-volume symbols
per-entry at bar time.

S7 uses a $2M threshold (wider universe) because 1h bars tolerate more symbols
without latency penalty. S2/S3/S8 use $5M (narrower) because 5m/15m bars per
large universes require more compute per bar.

---

## Integration Pattern

All futures strategies call `discover_symbols_from_pg` near the top of `on_start`,
before subscribing to bar data. Pattern (from S2 `ZvwapStrategy_NT.py:356–360` and
S3 `MacheteV8b_NT.py:357–361` — identical shape):

```python
# on_start — universe resolution block
if not self.cfg.universe:
    from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1
    _raw = discover_symbols_from_pg()
    if not _raw:
        raise RuntimeError("[SX] Universe discovery returned 0 symbols — aborting on_start")
    if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
        syms = filter_by_rc1(dsn, sorted(_raw), self.cfg.min_history_months)
    else:
        syms = sorted(_raw)
else:
    syms = list(self.cfg.universe)  # explicit list from config YAML
```

The `if not self.cfg.universe:` guard means a non-empty YAML `universe:` list
bypasses PG discovery entirely — useful for debugging or forced-subset deployments.
An empty `universe: []` in the YAML triggers full PG discovery.

S7 uses the same pattern at `VisionDonchianChand_NT.py:631–636` with an additional
`_read_pg_dsn()` call to pass the DSN explicitly.

---

## G9 Fail-Open During Warmup

All strategies that gate entries with G9 (`min_daily_notional_usdt`) return `True`
(allow entry) when the per-symbol volume buffer has fewer than 1 full day of bars.
This prevents the universe from going blank immediately after startup while bars are
accumulating. References:

- S2: `ZvwapStrategy_NT.py:785–790` — `volume_lookback_days * 288` 5m bars/day
- S3: `MacheteV8b_NT.py:1114–1119` — `volume_lookback_days * 96` 15m bars/day
- S7: `VisionDonchianChand_NT.py:1445` — `volume_lookback_days * 24` 1h bars/day
- S8: `ElliotV5HO_5m_NT.py:571–576` — `volume_lookback_days * 288` 5m bars/day

---

## Test Coverage

**File:** `shared/tests/test_universe_discovery.py` — 5 tests, all pass.

| Test | What it covers |
|---|---|
| `test_discover_returns_empty_set_when_sdk_unavailable` | `_load_candles_s1 is None` → returns `set()` |
| `test_discover_removes_hard_blacklist` | LUNA/LUNC/USTC removed regardless of PG contents |
| `test_filter_by_rc1_noop_when_months_zero` | `min_history_months=0` → input returned unchanged |
| `test_filter_by_rc1_drops_new_keeps_old` | symbols newer than cutoff are dropped |
| `test_filter_by_rc1_returns_input_on_pg_failure` | PG exception → fail-open, returns all symbols |

Tests use `monkeypatch.setattr(ud, "_load_candles_s1", ...)` to stub the sdk
without a real PG connection — same monkeypatch pattern as `pg_cold_start_preload`
tests.

---

## See Also

- [`pg_cold_start_preload.py`](pg_cold_start_preload.py) — bar-level PG warmup; same sdk import pattern
- [`sl_gate_mixin.py`](sl_gate_mixin.py) — G1/G9/G7/REG-V11 gate implementations
- `WIKI/deployment/DYNAMIC_UNIVERSE_PLAN_2026-05-18.md` — full implementation plan + calibration data
