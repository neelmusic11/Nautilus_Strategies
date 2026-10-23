# Project Startup Record

## Project

- Name: S8 independent regime-based futures leverage
- Date: 2026-10-23
- Requested by: Operator

## Startup Decision

- Gate mode: hard-gate
- Project type: feature
- Risk level: critical
- Repo state: known clean repository; inspect-first runtime behavior
- Selected workflow: brainstorming -> writing-plans -> test-driven-development -> verification-before-completion
- Implementation allowed: after the written specification and implementation plan are approved; no deployment, container restart, or live-account mutation without separate operator authorization

## Scope Snapshot

- Requested outcome: give S8 independent A/B/C/D regime-driven Binance futures leverage.
- In scope: extracting S6's existing BTC 6-hour classifier into shared code without behavioral change, independent S8 refresh, 3x/3x/2x/1x leverage mapping, isolated margin, fail-safe application before entry, tests, and operator-visible logging.
- Out of scope: changing S8 signal rules, position quantities, REG-V11 entry sizing, S6 refresh behavior, production deployment, and centralized cross-strategy leverage coordination.

## Startup Assumptions

- Assumption 1: PostgreSQL `candles` is the canonical cold-start source and contains at least 500 contiguous BTC 6-hour bars.
- Assumption 2: S6 and S8 use the same shared classifier but may hold different states because S8 refreshes every completed 6-hour candle while S6 retains its existing startup/month-boundary cadence.

## Immediate Next Step

- Next action: review and approve the written design, then create the TDD implementation plan.
- Owner: Codex
