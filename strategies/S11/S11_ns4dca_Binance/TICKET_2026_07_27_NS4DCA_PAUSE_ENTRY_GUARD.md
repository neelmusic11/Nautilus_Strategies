# Ticket: S11 ns4dca operator pause must block entries only

Date: 2026-07-27
Strategy: S11 ns4dca CTL (`ns4dca_ctl_binance_nt`)
Status: Fixed

## Problem

Fleet pause behavior is designed to pause new entries while allowing exit
management to continue. S11 ns4dca did not have the same entry-level NUI pause
guard as the other live strategies, so an operator pause could leave `_check_entry`
eligible to continue signal evaluation and order submission.

## Root cause

`Newstrategy4dcaCTL_NT.py` had no `_entries_paused()` helper and no early return
at the start of `_check_entry`. Pause state was available from the NUI client,
but S11 was not consulting it before opening new positions.

## Fix

Added an entry-only pause guard:

- `_check_entry(sym)` now returns immediately when `self._entries_paused()` is
  true.
- `_entries_paused()` reads `self._nui_client.is_paused`.
- Exit logic was not changed. `_check_exit`, hard stop, trailing exits, managed
  spot sells, and operator force-exit handling remain active while paused.

## Validation

Regression test added in `tests/test_strategy_pause_entry_guards.py`:

- asserts S11 defines `_entries_paused`
- asserts `_check_entry` checks pause before `_open_position`
- confirms existing S3/S5/S8 pause-entry contracts still pass

Command:

```bash
pytest -q tests/test_strategy_pause_entry_guards.py
```

Result: passing.

## Deployment note

Restart the S11/ns4dca strategy container after this code is pushed so the
running process loads the new pause-entry guard.
