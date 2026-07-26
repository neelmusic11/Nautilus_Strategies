# Ticket: S4 pause entry guard

Date: 2026-07-26
Strategy: `s4_ralli_v1_binance_nt`
Container: `nt-v3-s4-ralli-v1`
Severity: Medium

## Problem

S4 has the same source-level pause-control gap as S5: entry evaluation can lead
directly to `_open_position()` without first checking the SDK pause flag.

No S4 entries during paused intervals were observed in the checked seven-day DB
window, so this is a preventive fix for a live-control vulnerability.

## Evidence

- `_process_5m_bar()` performs entry gates, calls `evaluate_entry()`, and then
  calls `_open_position()` on a tag.
- No `_entries_paused()` helper or `_nui_client.is_paused` entry guard was found.

## Root Cause

S4 advertises and receives NUI controls, but its strategy-specific entry path
does not enforce the pause state before evaluating/submitting new entries.

## Fix Plan

- Add `_entries_paused()` helper reading `_nui_client.is_paused`.
- Return before `evaluate_entry()` when paused.
- Preserve exit handling while paused.

## Validation

- Add static regression coverage in `tests/test_strategy_pause_entry_guards.py`.
- Restart S4 after deployment so bind-mounted strategy code is reloaded.
