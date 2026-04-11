---
name: Strategy League NT Port — Mandatory Patterns & Bug Checklist
description: Universal bugs found during SL-01/02/03 smoke testing (2026-04-08). Apply to EVERY new SL strategy before running any test.
type: feedback
---

# SL NT Port — Mandatory Patterns

Every new Strategy League NT strategy MUST comply with all items below before smoke tests are run.
Found and verified during SL-01/02/03 smoke test session (2026-04-08). 9/9 tests pass when applied.

---

## ⚠️ BUG-1: Instrument ID must use `-PERP` suffix

**Rule:** All `InstrumentId`, `BarType`, and subscription calls must use `{sym}USDT-PERP.{venue}`, NOT `{sym}USDT.{venue}`.

**Why:** The ParquetDataCatalog stores `CryptoPerpetual` instruments with symbol `ETHUSDT-PERP.BINANCE`. Subscribing to `ETHUSDT.BINANCE` silently fails — no error is raised, bars are never delivered to `on_bar()`, 0 trades fire. Passes `iterations > 0` but fails `n_trades > 0`.

**How to apply:** In every strategy file, check all three locations:
```python
# on_start — subscription
BarType.from_str(f"{canon}USDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL")
BarType.from_str(f"BTCUSDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL")   # BTC for G1

# _open_position / _close_position — InstrumentId
InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
```

---

## ⚠️ BUG-2: on_bar symbol parsing must strip `-PERP`

**Rule:** `bar.bar_type.instrument_id.symbol.value` returns `"ETHUSDT-PERP"`, not `"ETHUSDT"`. Strip before extracting canon.

**Why:** Without stripping, `symbol.endswith("USDT")` returns False → `on_bar` returns early for every bar → 0 trades.

**How to apply:**
```python
def on_bar(self, bar: Bar) -> None:
    symbol_str = bar.bar_type.instrument_id.symbol.value  # "ETHUSDT-PERP"
    sym = symbol_str.replace("-PERP", "")                 # "ETHUSDT"
    if not sym.endswith("USDT"):
        return
    canon = sym[:-4]  # "ETH"
```

---

## ⚠️ BUG-3: HEDGING-mode position accumulation

**Rule:** In HEDGING OmsType, each BUY order creates a NEW open position. If a SELL is rate-limited/denied, `self._positions.pop()` still runs but the NT position stays open. Next best-day the strategy re-enters without closing → N positions accumulate → N SELL orders on exit → `MAX_ORDER_SUBMIT_RATE` flood → timeout.

**Why:** Applies to any strategy that uses a strategy-side dict (`self._positions`) for position tracking AND submits one SELL per NT open position.

**How to apply — three guards required:**

**1. Open guard: check NT cache first**
```python
def _open_position(self, canon: str, bar: Bar) -> None:
    inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
    # GUARD: never re-enter if NT cache already has open position
    if self.cache.positions_open(instrument_id=inst_id):
        self._positions[canon] = float(bar.close)  # re-sync dict
        return
    # ... rest of open logic
```

**2. Close: submit ONE net-quantity order, not one per position**
```python
def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
    open_positions = self.cache.positions_open(instrument_id=inst_id)
    if not open_positions:
        self._positions.pop(canon, None)
        return
    net_qty_raw = sum(float(pos.quantity) for pos in open_positions)
    net_qty = instrument.make_qty(net_qty_raw)
    # submit ONE close order for net_qty
    self.submit_order(self.order_factory.market(
        instrument_id=inst_id, order_side=OrderSide.SELL,
        quantity=net_qty, time_in_force=TimeInForce.IOC,
    ))
    self._positions.pop(canon, None)
```

**3. on_bar: sync dict from NT cache before entry/exit decision**
```python
# At top of signal section in on_bar:
nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id_c))
if nt_has_pos and canon not in self._positions:
    self._positions[canon] = close  # re-sync after denied SELL

# Entry guard: check BOTH
if signal_entry and canon not in self._positions and not nt_has_pos:
    self._open_position(canon, bar)
```

---

## ⚠️ BUG-4: NT resolve_path requires dotted module paths, NOT file paths

**Rule:** `ImportableStrategyConfig(strategy_path=..., config_path=...)` requires `"module.submodule:ClassName"`, not `"/abs/path/file.py:ClassName"`.

**Why:** NT's `resolve_path()` calls `importlib.import_module(module)` — absolute file paths with `/` are invalid module names and raise `ModuleNotFoundError`.

**How to apply:**
1. Add `"strategy_class"` field to every entry in `STRATEGY_REGISTRY` in `sl_backtest_run.py`:
   ```python
   "strategy_class": "strategy_league.VigorTrendStrategy_NT:VigorTrendStrategy_NT",
   "config_class":   "strategy_league.VigorTrendStrategy_NT:VigorTrendStrategyConfig",
   ```
2. In `run_strategy_window`, use `strategy_meta["strategy_class"]` not a file path.
3. The runner adds `user_data/strategies/` to `sys.path` at module level — dotted paths resolve correctly.
4. In tests: use `"strategy_league.ModuleName:ClassName"` format directly.

---

## ✅ Smoke Test Infrastructure

**Location:** `Development/tests/custom_layer/test_sl_smoke_backtest.py`

**Pattern for each new strategy (3 tests):**
1. `test_slXX_runs_without_error` — assert `iterations > 0`
2. `test_slXX_non_negative_trades` — assert `n_trades >= 0`
3. `test_slXX_signals_fire_in_<window>` — assert `n_trades > 0` over a longer window

**Fixture:** `smoke_catalog` (module-scoped) — builds Parquet catalog from real `binance_master_data.sqlite` into `tmp_path` once for all tests. Universe: BTC + ETH + SOL, 1d timeframe.

**Gates:** All OFF for smoke (`g1_enabled=False, g9_enabled=False, rc1_enabled=False`) — avoids false failures from warmup/filter timing in short windows.

**Window selection:**
- 1d strategies: signal-fire test needs ≥1 full year (warmup + enough signal bars)
- SL-03 (calendar/61-bar warmup): use 2-year window (2021-2022)
- SL-01 (RVGI trend): 2022 full year works
- SL-02 (MACD momentum): 2021 bull year works
- SL-05 (15m/500-bar warmup): full 2022 year works

---

## ⚠️ BUG-5: Multi-TF catalog precision conflict

**Rule:** When building a catalog with 2 timeframes (e.g. 15m + 1h for the same symbols), call
`build_catalog_for_symbols` for the FIRST timeframe first. The second call must not write bars with
a different `size_precision` than the existing instrument. `sl_backtest_run.py` now handles this
automatically: when `inst_exists=True`, it reads the instrument's precision from the catalog and
uses it for the new bar wrangler.

**Why:** NT BacktestEngine validates `bar.volume.precision == instrument.size_precision` when
processing each bar. 15m and 1h volume data may have different natural precisions (e.g. 3 vs 6).
If the instrument was written from 15m with size_precision=3 but 1h bars were wrangled with
size_precision=6, engine raises `RuntimeError: invalid bar.volume.precision=6 did not match
instrument.size_precision=3`.

**How to apply:** Fixed in `build_catalog_for_symbols` — reads existing instrument precision via
`catalog.instruments(instrument_type=CryptoPerpetual)` when `inst_exists=True`. No action needed
in strategy code; just ensure the runner is up to date.

**For smoke tests with multi-TF strategies:**
```python
# Build primary TF first (instrument written from this)
module.build_catalog_for_symbols(db, catalog_dir, syms, "15m", "-15-MINUTE-LAST-EXTERNAL")
# Build informative TF second (uses existing instrument precision)
module.build_catalog_for_symbols(db, catalog_dir, syms, "1h", "-1-HOUR-LAST-EXTERNAL")
# Pass both bar_types to run_backtest_engine
bar_types = bar_types_15m + bar_types_1h
```

---

## ✅ Pre-Port Checklist (apply before writing any new SL strategy)

- [ ] Bar type string: `{sym}USDT-PERP.{venue}-TF-LAST-EXTERNAL`
- [ ] BTC G1 bar type: `BTCUSDT-PERP.{venue}-TF-LAST-EXTERNAL`
- [ ] `on_bar` strips `-PERP` from symbol before canon extraction
- [ ] `_open_position` guard: `self.cache.positions_open(instrument_id=inst_id)`
- [ ] `_close_position` submits ONE net-qty order
- [ ] `on_bar` re-syncs dict from NT cache before entry/exit
- [ ] `STRATEGY_REGISTRY` entry has `strategy_class` dotted path
- [ ] Smoke test added to `test_sl_smoke_backtest.py` (3 tests)
- [ ] Dev log at `Development/research/strategy_league/logs/SL-XX_Name.md`
- [ ] **Multi-TF only**: build primary TF catalog first, then informative TF into same dir (BUG-5)
- [ ] **Multi-TF only**: smoke fixture builds both TF catalogs; passes combined bar_types list
- [ ] **Multi-TF only**: subscribe both TF bar types in `on_start`; route in `on_bar` by `spec.aggregation`
