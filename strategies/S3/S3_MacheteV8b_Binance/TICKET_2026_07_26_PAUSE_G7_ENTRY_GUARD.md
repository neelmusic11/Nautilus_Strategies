# Ticket: S3 pause guard and G7 stale-entry hardening

Date: 2026-07-26
Strategy: `s3_machete_v8b_binance_nt`
Container: `nt-v3-s3-machete-v8b`
Severity: High

## Problem

S3 acknowledged operator/kill-switch pause commands but continued to queue and
submit new long entries. In the last seven days, DB correlation found 17 S3
entries whose `entry_ts` fell inside pause intervals.

The most visible symptom was repeated kill-switch pause alerts, followed by
additional S3 trade entries. Recent losing trades included RIF, LA, INJ, 1INCH,
ALGO, and ME.

## Evidence

- S3 logs show repeated `[CMD] Done: pause ... success=True paused`.
- Later logs still show `[SL-05] ... ENTRY`, `G7 flush`, and `submitting BUY`.
- `MacheteV8b_NT.py` did not check `_nui_client.is_paused` before direct entry,
  G7 queue append, or G7 queue flush.
- `INJ` showed a stale-queue failure mode: queued entry submitted at 14:00 UTC
  while the same bar logged `EXIT_1H`, then closed at 14:15 UTC for a loss.

## Root Cause

S3 implemented the signal/filter engine but did not enforce the SDK pause flag
inside the entry path. G7 also submitted queued signals without rechecking pause
state immediately before order submission.

## Fix Plan

- Add `_entries_paused()` helper reading `_nui_client.is_paused`.
- Block new entry queueing when paused.
- Drop stale queued G7 signals when paused.
- Recheck pause inside the G7 submission loop.
- Revalidate current 1h entry filter, current 1h exit signal, daily-kill,
  SLGate, G9, G1, RC1, capacity, and open/pending state before submitting a
  queued G7 signal.
- Keep exit and protective order paths active while paused.

## Validation

- Add regression coverage in `tests/test_strategy_pause_entry_guards.py`.
- Run targeted S3/S4/S5 pause-guard tests.
- Restart S3 after deployment so bind-mounted strategy code is reloaded.
