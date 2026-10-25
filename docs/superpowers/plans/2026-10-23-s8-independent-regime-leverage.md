# S8 Independent Regime Leverage Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give S8 independently refreshed, S6-compatible BTC 6-hour regime leverage with isolated 3x/3x/2x/1x venue settings, authoritative read-back, and fail-safe entry blocking.

**Architecture:** Extract only S6's pure classifier into a shared module while preserving S6's wrapper and cadence byte-for-byte at its public boundary. Add deadline-aware authoritative symbol-configuration APIs to the shared Binance futures-risk client. Keep S8-specific candle validation, target generations, background reconciliation, metadata, and entry gating in focused modules under S8's existing `core/` package, then wire those modules into the existing startup, heartbeat, and `_open_position` paths.

**Tech Stack:** Python 3.11, pandas, psycopg2, requests, NautilusTrader, pytest, YAML.

**Source specification:** `docs/superpowers/specs/2026-10-23-s8-independent-regime-leverage-design.md`

---

## Chunk 1: Test-first implementation and verification

### File map

- Create `strategies/shared/btc_regime.py`: pure S6-compatible constants and classifier.
- Modify `strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py`: retain exported constants and compatibility wrapper; delegate only the classifier body.
- Create `tests/test_btc_regime.py`: characterization, boundary, log, and wrapper-parity tests.
- Modify `strategies/shared/futures_risk.py`: authoritative read-back/result types and deadline-aware ensure APIs; preserve old API defaults.
- Modify `tests/test_futures_risk.py`: fake-session tests for read-back, drift, partial failure, deadlines, and secret-safe results.
- Create `strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_tracker.py`: PostgreSQL loader, strict completed-candle validation, grace behavior, fail-safe snapshot.
- Create `strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_leverage.py`: desired generations, per-symbol serialization, confirmation state, and bounded single-worker reconciliation.
- Create `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_tracker.py`: tracker and loader unit tests.
- Create `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_leverage.py`: controller, race, and worker tests with fake clients only.
- Modify `strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py`: config, startup, heartbeat, metadata, ownership scan, pre-entry gate, and shutdown.
- Modify `strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml`: explicitly opt deployed S8 into the feature.
- Create `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_integration.py`: strategy wiring and unchanged-sizing regression tests.
- Modify `strategies/S8/S8_ElliotV5HO_5m_Binance/STRATEGY.md`: document independent cadence, mapping, shared-account scope, and rollout boundary.
- Modify `strategies/S8/S8_ElliotV5HO_5m_Binance/S8_ELLIOT_V5HO_5M_ARCHITECTURE.md`: record data/control flow and failure behavior.
- Modify `INITIAL_EXECUTION_CHECKLIST.md`: record plan approval and failing-test observation only when each gate is actually met.

### Task 1: Characterize and extract the S6 classifier

**Files:**
- Create: `tests/test_btc_regime.py`
- Create: `strategies/shared/btc_regime.py`
- Modify: `strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:666-680,944-1048`

- [ ] **Step 1: Write characterization tests against the current S6 implementation**

Build deterministic pandas fixtures for A/B/C/D and attach a dedicated capture handler directly to `s6.log` to pin logger identity, level, order, and exact message text. Also cover the existing `compute_atr` output, fewer than 219 rows, an ATR tail under 20 rows, `close == SMA200` selecting bear, `ATR rank == 0.40` selecting chaotic, and malformed frames raising exactly as they do today. Add a cadence regression around S6 startup and month-transition call sites proving no new per-bar classifier call is introduced.

```python
@pytest.mark.parametrize("expected", ["A", "B", "C", "D"])
def test_shared_classifier_matches_s6_fixture(expected, regime_frame_factory):
    frame = regime_frame_factory(expected)
    assert s6.compute_regime_state(frame) == EXPECTED_TUPLES[expected]

def test_s6_exports_existing_regime_constants():
    assert s6.REGIME_SMA_BARS == 200
    assert s6.REGIME_ATR_BARS == 168
    assert s6.REGIME_VOL_THRESHOLD == 0.40
    assert s6.REGIME_D_SHORT_MULT == 0.50
    assert s6._REGIME_MIN_BARS == 219
```

- [ ] **Step 2: Run the characterization suite before extraction**

Run: `pytest -q tests/test_btc_regime.py`

Expected: PASS against the untouched S6 code; record the output as the behavioral baseline.

- [ ] **Step 3: Add shared-module contract tests and observe failure**

Add imports and direct parity assertions for `strategies.shared.btc_regime.compute_atr`, constants, and `compute_regime_state`, while retaining the passing S6 characterization tests.

Run: `pytest -q tests/test_btc_regime.py`

Expected: FAIL with `ModuleNotFoundError: strategies.shared.btc_regime`; the existing S6-only characterization cases still pass.

- [ ] **Step 4: Add the shared pure classifier**

Move the constants, exact `compute_atr` implementation, and classifier body without changing comparisons, formatting, or return values. Accept a logger explicitly so S6 retains its logger identity.

```python
def compute_regime_state(
    btc_df: pd.DataFrame,
    *,
    logger: logging.Logger,
) -> tuple[str, float, float]:
    # Exact characterized S6 body; no S8 validation belongs here.
```

- [ ] **Step 5: Replace S6's body with a compatibility wrapper**

Import/re-export shared `compute_atr` and the same constants so all existing S6 call sites retain their module-level symbols. Keep this public classifier signature:

```python
def compute_regime_state(btc_df: pd.DataFrame) -> tuple[str, float, float]:
    return _compute_shared_regime_state(
        btc_df,
        logger=log,
    )
```

- [ ] **Step 6: Run parity and S6 regression tests**

Run: `pytest -q tests/test_btc_regime.py tests/test_s6_module_pointer_regressions.py tests/test_s6_calibration_fail_closed_regressions.py tests/test_s6_symbol_mapping_regressions.py`

Expected: PASS with identical tuples/logs and unchanged S6 cadence.

- [ ] **Step 7: Commit the extraction**

```bash
git add strategies/shared/btc_regime.py strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py tests/test_btc_regime.py
git commit -m "refactor: share S6 BTC regime classifier"
```

### Task 2: Add authoritative, deadline-aware futures-risk confirmation

**Files:**
- Modify: `strategies/shared/futures_risk.py:88-355`
- Modify: `tests/test_futures_risk.py`

- [ ] **Step 1: Write failing fake-session tests for the new contract**

Cover a matching read-back (zero POSTs), external drift (margin/leverage POST followed by matching read-back), Binance `-4046`, margin success plus leverage failure, post-success disagreement, batched symbol-config reads, cancellation before each margin/leverage mutation, timeout capping, retry suppression at deadline, connect-plus-read phase allocation, total elapsed time, and result/error text containing neither API key nor signature.

```python
def test_ensure_symbol_config_corrects_external_drift(fake_session, fake_clock):
    fake_session.queue_get([{"symbol": "ETHUSDT", "marginType": "CROSSED", "leverage": 1}])
    fake_session.queue_post({"code": -4046}, {"leverage": 3})
    fake_session.queue_get([{"symbol": "ETHUSDT", "marginType": "ISOLATED", "leverage": 3}])
    result = client.ensure_symbol_config(
        "ETHUSDT", 3, "ISOLATED",
        deadline_monotonic=fake_clock.monotonic() + 3.0,
        should_continue=lambda: True,
    )
    assert result.confirmed is True
    assert result.observed.leverage == 3
    assert result.observed.margin_type == "ISOLATED"
```

- [ ] **Step 2: Run the focused tests and observe failure**

Run: `pytest -q tests/test_futures_risk.py`

Expected: FAIL because `SymbolRiskConfig`, `LeverageApplyResult`, `get_symbol_configs`, and `ensure_symbol_config` do not exist.

- [ ] **Step 3: Add immutable public result types and exports**

```python
@dataclass(frozen=True)
class SymbolRiskConfig:
    symbol: str
    leverage: int
    margin_type: str

@dataclass(frozen=True)
class LeverageApplyResult:
    symbol: str
    requested_leverage: int
    requested_margin_type: str
    observed: SymbolRiskConfig | None
    confirmed: bool
    changed: bool
    error: str | None
```

- [ ] **Step 4: Generalize signed requests without changing old defaults**

Implement `_request_signed(method, path, params, *, deadline_monotonic=None)` and preserve `_post_signed` as a compatibility adapter. Inject `monotonic` and `sleep` in the client constructor for deterministic tests. With a deadline, recompute `remaining = deadline_monotonic - monotonic()` before every attempt and backoff. Pass requests a `(connect_timeout, read_timeout)` tuple whose two positive phase budgets plus a small local-processing reserve are no greater than `remaining`; skip any retry/backoff that cannot fit. The deadline-aware path is synchronous and creates no request thread. Add a fake transport/clock test where connect and read each consume their assigned budget and assert total elapsed time is at most the caller budget.

- [ ] **Step 5: Implement authoritative read-back and ensure**

Use signed `GET /fapi/v1/symbolConfig`, normalize `CROSS` to `CROSSED`, and support one-symbol or batched reads. `ensure_symbol_config` accepts `deadline_monotonic` and `should_continue: Callable[[], bool]`; it invokes the predicate after initial read-back, immediately before the margin POST, after its response, immediately before the leverage POST, after its response, and before/following final read-back. A false predicate returns an unconfirmed stale/cancelled result and performs no subsequent mutation. It bypasses `_applied` on drift and returns an unconfirmed result on partial success or mismatch. Do not change `set_symbol_leverage` behavior for existing callers.

- [ ] **Step 6: Add singleton wrappers**

Export `get_futures_risk_client()`, `get_symbol_configs(...)`, and `ensure_symbol_config(...)`; keep `configure(...)` and `set_symbol_leverage(...)` signatures unchanged.

- [ ] **Step 7: Run focused and signing tests**

Run: `pytest -q tests/test_futures_risk.py tests/test_signing.py`

Expected: PASS; fake sessions are the only HTTP transport used.

- [ ] **Step 8: Commit the risk-client extension**

```bash
git add strategies/shared/futures_risk.py tests/test_futures_risk.py
git commit -m "feat: confirm futures leverage by venue readback"
```

### Task 3: Implement the strict S8 BTC 6-hour tracker

**Files:**
- Create: `strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_tracker.py`
- Create: `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_tracker.py`

- [ ] **Step 1: Write failing snapshot, validation, and grace tests**

Use an injected UTC clock and loader. Cover exactly 500 rows, every invalid structural case from the spec, expected-open computation at all UTC boundaries, query cutoff propagation, one-interval grace with/without a prior healthy snapshot, immediate stale for two missing intervals, grace expiry, classifier exception, and invalid classifier state.

```python
def test_one_interval_late_retains_prior_healthy_target_during_grace():
    tracker = tracker_with_healthy_state("B", leverage=3)
    snapshot = tracker.refresh(now=datetime(2026, 10, 23, 6, 10, tzinfo=UTC))
    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == ("B", 3, "grace")

def test_two_intervals_late_is_immediately_fail_safe():
    snapshot = tracker.refresh(now=datetime(2026, 10, 23, 6, 1, tzinfo=UTC))
    assert (snapshot.state, snapshot.target_leverage, snapshot.data_status) == ("D", 1, "stale")
```

- [ ] **Step 2: Run the tracker tests and observe failure**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_tracker.py`

Expected: FAIL because the module does not exist.

- [ ] **Step 3: Implement snapshot, mapping, and clock math**

```python
REGIME_LEVERAGE = MappingProxyType({"A": 3, "B": 3, "C": 2, "D": 1})

@dataclass(frozen=True)
class RegimeSnapshot:
    state: str
    target_leverage: int
    source_open_ts: datetime | None
    calculated_at: datetime
    data_status: str
    detail: str
```

Validate `60 <= stale_grace_s <= 3600`. Compute the expected completed open as `floor_6h(now) - timedelta(hours=6)`.

- [ ] **Step 4: Implement the PostgreSQL loader with one hard two-second budget**

Resolve DSN outside the module and inject it. Query `candles` for Binance BTC/6h with `ts <= expected_open`, newest 500 in a subquery, returned ascending. Compute one absolute `monotonic() + 2.0` deadline, connect with `connect_timeout=1`, then set PostgreSQL `statement_timeout` to the positive milliseconds remaining before executing the query. Check the deadline again after fetch, always close/rollback the read connection, and return a timeout failure if the total budget expired. Inject monotonic/connect in tests and prove connect plus query never receives more than the same two-second budget. Return timezone-aware UTC datetimes and OHLC floats.

- [ ] **Step 5: Implement strict refresh behavior**

Reject wrong count/order/duplicates/gaps, returned future or incomplete rows, non-finite/non-positive OHLC, inverted ranges, and open/close outside the range. Call `strategies.shared.btc_regime.compute_regime_state`; accept only A/B/C/D. On missing/invalid/stale/exception return D/1x without raising into the strategy.

- [ ] **Step 6: Run tracker tests**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_tracker.py tests/test_btc_regime.py`

Expected: PASS.

- [ ] **Step 7: Commit the tracker**

```bash
git add strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_tracker.py strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_tracker.py
git commit -m "feat: add strict S8 BTC regime tracker"
```

### Task 4: Implement target generations and bounded reconciliation

**Files:**
- Create: `strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_leverage.py`
- Create: `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_leverage.py`

- [ ] **Step 1: Write failing state, retry, worker, and race tests**

Cover distinct desired/attempted/confirmed records, unchanged-target retry after failure, authoritative drift correction, deduplication, at-most-ten work items, single-flight submission, unfinished carry-over, worker isolation from Nautilus objects, and the specified old-3x/new-1x race.

```python
def test_stale_worker_cannot_overwrite_latest_pre_entry_confirmation():
    old = controller.set_target(3)
    client.pause_in_apply("ETHUSDT", generation=old)
    controller.enqueue_open_symbols(["ETHUSDT"])
    client.wait_until_apply_is_in_flight()
    new = controller.set_target(1)
    entry_future = pool.submit(controller.confirm_before_entry, "ETHUSDT", 3)
    client.release_background()
    assert entry_future.result(timeout=3).confirmed
    assert client.current("ETHUSDT").leverage == 1
```

- [ ] **Step 2: Run controller tests and observe failure**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_leverage.py`

Expected: FAIL because the controller does not exist.

- [ ] **Step 3: Implement immutable records and desired generations**

```python
@dataclass(frozen=True)
class LeverageWorkItem:
    symbol: str
    leverage: int
    margin_type: str
    generation: int

@dataclass(frozen=True)
class ConfirmationRecord:
    item: LeverageWorkItem
    attempted_at: datetime
    confirmed_at: datetime | None
    confirmed: bool
    error: str | None
```

`set_target` increments the generation only when the desired target changes. Keep `desired`, `last_attempted`, and `last_confirmed` separate per symbol.

- [ ] **Step 4: Implement serialized synchronous confirmation**

Use a per-symbol mutex and a priority/generation registry. Record latest priority before lock acquisition. Pass an absolute three-second monotonic deadline and a `should_continue` predicate into the futures-risk client. The predicate checks that the work item still matches the latest generation and that no newer pre-entry request has priority. The client invokes it at every read/mutation boundary; the controller also checks after each returned response/result. Timeout or stale work returns unconfirmed and blocks entry.

- [ ] **Step 5: Implement the single background worker**

Use one `ThreadPoolExecutor(max_workers=1)`. Submit only when no job is running. Feed immutable work items only; obtain a batched initial read-back, process no more than ten symbols or ten seconds, and return structured results plus remaining symbols. Never pass the strategy/cache/clock/order factory into the worker. Add `close()` to stop accepting jobs and join the executor without cancelling an in-flight signed request.

- [ ] **Step 6: Implement deterministic metadata projection**

Return a dict containing the eight specified keys. Serialize timestamps as UTC ISO-8601 with `Z`, unconfirmed venue symbols as sorted compact JSON, and clear `regime_last_error` only when the tracker is healthy and all owned symbols are confirmed.

- [ ] **Step 7: Run controller and futures-risk tests**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_leverage.py tests/test_futures_risk.py`

Expected: PASS, including the deterministic concurrency test.

- [ ] **Step 8: Commit the controller**

```bash
git add strategies/S8/S8_ElliotV5HO_5m_Binance/core/regime_leverage.py strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_leverage.py
git commit -m "feat: add S8 leverage confirmation controller"
```

### Task 5: Wire the feature into S8 without changing sizing or signals

**Files:**
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py:51-70,143-227,280-380,381-445,774-823,900-910`
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml:68-145`
- Create: `strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_integration.py`

- [ ] **Step 1: Write failing config and disabled-mode tests**

Assert dataclass defaults are `regime_leverage_enabled=False` and grace 900, while deployed YAML explicitly sets enabled true. A strategy constructed with the default must create no tracker/client/worker, perform no regime I/O, and add no entry block.

- [ ] **Step 2: Write failing startup, heartbeat, ownership, and entry tests**

Use `object.__new__(ElliotV5HO_NT)` plus fakes, following current regression-test style. Cover invalid/unset/CROSS margin precondition, missing client, startup refresh, immediate owned-position enqueue, heartbeat recovery, late restored positions, deduplication, metadata writes, pre-entry confirmation success/failure, and exits remaining callable under failures.

- [ ] **Step 3: Pin unchanged order quantity and signal behavior**

Capture the existing `_open_position` quantity formula and assert leverage is not multiplied into it. Assert confirmation occurs after adopted-position/instrument guards but before quantity/order creation, and that a failed confirmation causes no `register_pending_entry` or `submit_order` call.

- [ ] **Step 4: Run integration tests and observe failure**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_integration.py`

Expected: FAIL because the config and wiring are absent.

- [ ] **Step 5: Add config and initialize disabled-safe fields**

Add:

```python
regime_leverage_enabled: bool = False
regime_leverage_stale_grace_s: int = 900
```

Only when enabled: validate grace, check `FUTURES_DEFAULT_MARGIN_TYPE == 'ISOLATED'`, obtain the configured shared client, create tracker/controller, refresh, and publish metadata. Missing preconditions create a D/1x error snapshot and block entries, but do not abort position management.

- [ ] **Step 6: Add startup and heartbeat reconciliation**

After current startup reconciliation, scan `cache.positions_open(strategy_id=self.id)`, convert instrument IDs to Binance venue symbols, sort/deduplicate, and enqueue. In `_nui_heartbeat`, harvest worker results, refresh PostgreSQL, update desired target/generation, enqueue owned symbols, publish metadata, then preserve the existing NUI `poll` call. Catch and log each new subsystem boundary without swallowing existing exit/health work.

- [ ] **Step 7: Add the mandatory pre-entry gate**

At the start of a genuinely new entry, refresh if the snapshot is not current for the expected completed interval, then call `confirm_before_entry`. On failure, log a structured warning and return before quantity calculation. Leave these existing lines unchanged:

```python
qty_raw = (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)) \
    * (1 - self.cfg.fee) / float(bar.close)
qty_raw *= self._sl_size_mult(canon)
```

- [ ] **Step 8: Publish metadata and shut down cleanly**

Call `self._nui_client.set_metadata(key, value)` for all eight keys after startup/refresh/attempt transitions. In `on_stop`, close the controller before clearing the existing signal queue. Never include API keys, signed query bodies, or secrets in logs.

- [ ] **Step 9: Opt in the deployed YAML**

Add under S8 strategy runtime fields:

```yaml
regime_leverage_enabled: true
regime_leverage_stale_grace_s: 900
```

Do not change `reg_v11_enabled`, signals, stop settings, initial equity, or position count.

- [ ] **Step 10: Run S8 focused regression tests**

Run: `pytest -q strategies/S8/S8_ElliotV5HO_5m_Binance/tests tests/test_s8_health_startup_regression.py tests/test_s8_pause_entry_guard_regressions.py tests/test_order_sizing.py`

Expected: PASS.

- [ ] **Step 11: Commit S8 integration**

```bash
git add strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml strategies/S8/S8_ElliotV5HO_5m_Binance/tests/test_regime_integration.py
git commit -m "feat: enable independent regime leverage for S8"
```

### Task 6: Document and verify the finished implementation

**Files:**
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/STRATEGY.md`
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/S8_ELLIOT_V5HO_5M_ARCHITECTURE.md`
- Modify: `INITIAL_EXECUTION_CHECKLIST.md`

- [ ] **Step 1: Update S8 documentation**

Document that S8 and S6 share classifier math but not refresh cadence/state; S8 polls the latest completed 6-hour candle independently. Include A/B/C/D mapping, isolated-margin precondition, venue-level account-symbol scope, proceed-and-warn overlap policy, metadata fields, fail-safe D/1x, and the fact that leverage does not multiply order notional.

- [ ] **Step 2: Run formatting/static checks**

Run: `python -m compileall -q strategies/shared strategies/S6/S6_AdaptiveTrend_V11_HO_Binance strategies/S8/S8_ElliotV5HO_5m_Binance`

Expected: exit 0.

Run: `git diff --check`

Expected: exit 0.

- [ ] **Step 3: Run the full relevant test set**

Run: `pytest -q tests/test_btc_regime.py tests/test_futures_risk.py tests/test_signing.py tests/test_s6_module_pointer_regressions.py tests/test_s6_calibration_fail_closed_regressions.py tests/test_s6_symbol_mapping_regressions.py strategies/S8/S8_ElliotV5HO_5m_Binance/tests tests/test_s8_health_startup_regression.py tests/test_s8_pause_entry_guard_regressions.py tests/test_order_sizing.py`

Expected: PASS.

- [ ] **Step 4: Run the repository regression suite**

Run: `pytest -q`

Expected: PASS. If unrelated pre-existing failures exist, record the exact command/output and prove the focused suites remain green; do not conceal or "fix" unrelated user changes.

- [ ] **Step 5: Perform the allowed read-only fresh calculation**

Use the tracker loader against canonical PostgreSQL with no Binance client invocation. Record expected completed candle open, source candle open, state, and target. Confirm logs/output contain no DSN credentials.

- [ ] **Step 6: Prove no real Binance mutation occurred**

Show that verification used only fake/mock HTTP sessions and that no container was rebuilt/restarted. Do not call signed Binance GET or POST endpoints without separate operator authorization.

- [ ] **Step 7: Update the checklist and commit documentation**

Mark failing-test observation only if captured, and plan approval only if the user has approved this plan.

```bash
git add strategies/S8/S8_ElliotV5HO_5m_Binance/STRATEGY.md strategies/S8/S8_ElliotV5HO_5m_Binance/S8_ELLIOT_V5HO_5M_ARCHITECTURE.md INITIAL_EXECUTION_CHECKLIST.md
git commit -m "docs: describe S8 regime leverage operations"
```

- [ ] **Step 8: Stop at the rollout boundary**

Report implementation and test evidence. Do not rebuild, restart, deploy, or send a signed venue request. Ask for separate authorization before operational rollout and the prescribed `live_trades`/Binance overlap verification.
