# Ticket: S5 pause entry guard

Date: 2026-07-26
Strategy: `s5_elliotv5ho_30m_binance_nt`
Container: `nt-v3-s5-elliot-v5ho-30m`
Severity: High

## Problem

S5 opened new entries during operator pause intervals. DB correlation found five
S5 entries while paused in the last seven days.

## Evidence

- Affected rows included TRUMP, LA, and XTZ entries during pause windows.
- `_process_30m_bar()` checks normal entry gates, calls `evaluate_entry()`, and
  calls `_open_position()` without consulting `_nui_client.is_paused`.

## Root Cause

S5 receives NUI pause/resume commands through the shared SDK, but its entry path
does not enforce the SDK pause state before opening positions.

## Fix Plan

- Add `_entries_paused()` helper reading `_nui_client.is_paused`.
- Return before entry snapshot/evaluation when paused.
- Preserve open-position exit management while paused.

## Validation

- Add static regression coverage in `tests/test_strategy_pause_entry_guards.py`.
- Restart S5 after deployment so bind-mounted strategy code is reloaded.
