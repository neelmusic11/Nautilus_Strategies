"""
shared/futures_risk.py — Liquidation-distance / margin-ratio safety gate.

Provides ``margin_ratio_ok()`` — a pre-submit check that refuses an entry
when the account's free-margin buffer after the new position is opened
would fall below an operator-configured safety cushion.

## Why

NT core's ``risk/engine.pyx`` validates quantity/notional/price against
per-instrument limits but does **not** evaluate liquidation distance or
cross-margin headroom. In futures trading, a strategy that keeps sizing
based on signal-strength alone can silently walk into the liquidation
zone if correlated adverse moves hit multiple positions at once. This
helper makes the "margin breathing room" check explicit and local to
the strategy's entry builder.

## Contract

``margin_ratio_ok(new_notional, equity, free_margin, leverage, buffer)``
returns True iff the trade can be opened while keeping
``free_margin_after_entry >= buffer * equity``.

Formula:
    required_margin     = new_notional / leverage
    free_margin_after   = free_margin - required_margin
    return free_margin_after >= buffer * equity

All units are in quote currency (USDT). ``buffer`` is a fraction of
``equity`` — 0.30 means "keep 30% of equity free after the entry".

## Edge cases

- ``new_notional <= 0``: returns True (nothing to reserve).
- ``equity <= 0``: returns False (account is broken; refuse any entry).
- ``leverage <= 0``: returns False (misconfigured; refuse).
- ``free_margin < 0``: returns False (already under-collateralised).
- ``buffer < 0``: treated as 0 (no buffer required; equivalent to
  "allow as long as required_margin <= free_margin").
- ``buffer >= 1``: always False (can't reserve the full equity and also
  pay for a new trade; indicates misconfiguration).

## Usage

At each live-mode entry builder, after quantity sizing but before
submit:
```python
from strategies.shared.futures_risk import margin_ratio_ok

if self.cfg.margin_gate_enabled:
    ok = margin_ratio_ok(
        new_notional=qty * mark_px,
        equity=self._account_equity(),
        free_margin=self._account_free_margin(),
        leverage=self.cfg.leverage,
        buffer=self.cfg.margin_buffer,
    )
    if not ok:
        self.log.error(
            f"[MARGIN] entry blocked: {sym} notional={qty * mark_px:.2f} "
            f"free={self._account_free_margin():.2f} buffer={self.cfg.margin_buffer}"
        )
        return
```

The gate is **opt-in** — strategies guard the call behind
``cfg.margin_gate_enabled`` (default ``False``). This lets ops enable
it per-strategy during canary rollout without touching strategy code.
"""
from __future__ import annotations

__all__ = ["margin_ratio_ok"]


def margin_ratio_ok(
    *,
    new_notional: float,
    equity: float,
    free_margin: float,
    leverage: float,
    buffer: float,
) -> bool:
    """Return True iff opening ``new_notional`` leaves enough free margin.

    Keyword-only on purpose — call sites should not get positional
    argument order wrong when money is at stake.

    See module docstring for contract + edge cases.
    """
    if new_notional <= 0.0:
        return True
    if equity <= 0.0:
        return False
    if leverage <= 0.0:
        return False
    if free_margin < 0.0:
        return False
    if buffer >= 1.0:
        return False
    buf = max(buffer, 0.0)

    required_margin = new_notional / leverage
    free_after = free_margin - required_margin
    min_free = buf * equity
    return free_after >= min_free
