# NT-V3 Exit Error Hardening Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Harden NT-V3 live strategy exit behavior so strategies do not submit reduce-only closes against foreign/stale cached positions and do not trigger known unsupported mark-price unsubscribe errors.

**Architecture:** Keep strategy exits scoped to strategy-owned NT positions, suppress unsupported mark-price unsubscribe calls in the bridge while retaining subscription tracking, and document the operator reconciliation/deployment flow. Do not mutate live DB rows or restart live containers until venue truth is checked and the operator approves.

**Tech Stack:** Python, NautilusTrader strategies, pytest, Docker Compose, PostgreSQL.

---

### Task 1: Strategy-Owned Exit Selection

**Files:**
- Modify: `strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py`
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py`
- Test: `tests/test_ntv3_exit_error_hardening.py`

- [x] Write failing tests proving S3/S8 close paths ignore foreign positions for the same instrument.
- [x] Run targeted tests and verify they fail before implementation.
- [x] Change S3/S8 close paths to query `cache.positions_open(strategy_id=self.id, instrument_id=inst_id)`.
- [x] Run targeted tests and verify they pass.

### Task 2: Mark-Price Unsubscribe Suppression

**Files:**
- Modify: `strategies/shared/nui_bridge_actor.py`
- Test: `tests/test_ntv3_exit_error_hardening.py`

- [x] Write a failing test proving `_maybe_unsubscribe_instrument_data` does not call unsupported `unsubscribe_mark_prices`.
- [x] Run targeted test and verify it fails before implementation.
- [x] Skip mark-price unsubscribe while keeping `_mark_subscribed` intact so duplicate resubscribe attempts remain suppressed.
- [x] Run targeted test and verify it passes.

### Task 3: Cancel-Reject Handler Coverage

**Files:**
- Modify: `strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py`
- Modify: `strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py`
- Modify: `strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py`
- Modify: `strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py`
- Test: existing lifecycle preflight tests or targeted import/preflight command

- [x] Add minimal `on_order_cancel_rejected` hooks that log and delegate to the forwarder/super implementation.
- [x] Run lifecycle/preflight tests and verify warnings are gone for the touched strategies.

### Task 4: Documentation

**Files:**
- Modify: `/home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md`
- Modify: `/home/neelesh/NT-V3/docs/OPERATOR_GUIDE.md`
- Modify: `/home/neelesh/NT-V3/docs/STRATEGY_AUTHORING_GUIDE.md`

- [x] Document strategy-owned position selection as the required exit contract.
- [x] Document the reduce-only rejection reconciliation runbook.
- [x] Document that mark-price unsubscribe is intentionally suppressed until the Binance adapter supports it.

### Task 5: Verification and Deployment Checkpoint

**Files:**
- No code files.

- [x] Run 2x2 testing: two targeted test passes and two broader validation passes.
- [x] Inspect git diffs in both repos.
- [ ] Prepare venue/PG reconciliation commands for operator review.
- [ ] Ask operator before DB reconciliation, git push, rebuild, or live restart.
