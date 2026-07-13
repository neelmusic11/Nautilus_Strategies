"""strategies/shared/boot_checks.py — L2 commission-currency boot checks.

Phase 1.4 of SLBT Gate-3 Remediation
(see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.7, HI-5).

Defense-in-depth for the BNB-burn / commission-currency hazard:

  * **assert_bnb_burn_disabled** — preflight check (call from on_start).
    Issues GET /sapi/v1/bnbBurn/status via a caller-supplied fetch
    callable. Raises BootCheckError when either ``spotBNBBurn`` or
    ``interestBNBBurn`` is true and ``allow_override=False``.

  * **check_commission_currency_on_first_fill** — one-shot first-fill
    fallback (call from L2 handle_entry_fill or L1 on_order_filled).
    Logs ERROR (not raise) when ``event.commission.currency`` differs
    from ``strategy.cfg.settlement_currency``. Sets a sticky
    ``strategy._commission_ccy_checked`` flag so subsequent fills
    short-circuit.

Why both? The preflight catches the configuration BEFORE any orders;
the first-fill check catches drift that happens AFTER startup (e.g.,
operator toggles BNB burn while the strategy is running).

The hazard: BNB burn enrollment means Binance pays commission in BNB
at a discount. NT-core's ``Position.realized_pnl`` (position.pyx:889-957)
only deducts commission when ``commission.currency == settlement.currency``.
Mismatch -> realized_pnl silently overstates profitability.

The fetch callable abstraction decouples L2 from any specific HTTP
client (legacy strategies/shared/signing.py vs NT-core
BinanceHttpClient vs ccxt vs Phase 3.1.17 unified client). Strategies
wrap their client of choice:

    def _fetch_bnb_burn_status():
        return self._binance_http_client.sign_request(
            "GET", "/sapi/v1/bnbBurn/status", {}
        )
    assert_bnb_burn_disabled(_fetch_bnb_burn_status)
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Mapping

log = logging.getLogger(__name__)


class BootCheckError(Exception):
    """Raised by preflight checks (assert_*) when the account state is
    incompatible with strategy assumptions and no operator override has
    been granted. Fatal at on_start by design — the strategy should not
    proceed to live trading with a broken commission-currency contract.
    """


def assert_bnb_burn_disabled(
    fetch_bnb_burn_status: Callable[[], Mapping[str, Any]],
    *,
    allow_override: bool = False,
) -> None:
    """Assert that the Binance account is NOT enrolled in BNB-burn fee discount.

    Parameters
    ----------
    fetch_bnb_burn_status
        Zero-arg callable returning the JSON response from
        ``GET /sapi/v1/bnbBurn/status``. Expected dict shape::

            {"spotBNBBurn": bool, "interestBNBBurn": bool}

        The caller is responsible for HTTP + signing (HMAC or Ed25519,
        timestamp, recvWindow, X-MBX-APIKEY header). Exceptions from
        the callable propagate uncaught — the on_start caller decides
        retry vs fatal.
    allow_override
        When True, log a WARNING but do not raise even if BNB burn is
        enrolled. Use only when the operator has explicitly opted-in
        knowing the PnL-accounting implications. Defaults to False.

    Raises
    ------
    BootCheckError
        BNB burn enrolled and ``allow_override`` is False.

    Notes
    -----
    Missing fields in the response are treated as False (not enrolled).
    Forward-compat hedge — if Binance renames or deprecates these flags
    we don't false-positive on every startup. The preflight remains
    defense-in-depth: the first-fill check
    (``check_commission_currency_on_first_fill``) catches actual
    mismatches.

    Binance error responses (``{"code": int, "msg": str}``) are detected
    and raised as BootCheckError — NOT silently passed. Without this
    detection a -1022 "Invalid signature" or -1003 "Too many requests"
    would be silently treated as "no BNB burn" since ``.get("spotBNBBurn",
    False)`` returns False. The error reveals auth/rate-limit problems
    at boot time rather than letting the strategy proceed with an
    unverified BNB-burn state.

    Booleans must arrive as Python ``True``/``False`` (Python's json
    module produces these from JSON ``true``/``false``). String values
    like ``"false"`` would be coerced to ``True`` by Python's ``bool()``
    — the caller is responsible for using a JSON parser, not a raw text
    response.
    """
    response = fetch_bnb_burn_status()

    # Detect Binance error response shape. Binance returns errors as
    # {"code": <int>, "msg": <str>} per
    # https://binance-docs.github.io/apidocs/spot/en/#error-codes
    # If we see this shape, raise loudly — silent pass would leave us
    # in an unverified BNB-burn state for the rest of the session.
    if isinstance(response, dict) and "code" in response and "msg" in response:
        raise BootCheckError(
            f"Binance API error on bnbBurn/status: code={response.get('code')!r} "
            f"msg={response.get('msg')!r}. Cannot verify BNB-burn state — fix the "
            f"auth/rate-limit issue before continuing."
        )

    spot_enrolled = bool(response.get("spotBNBBurn", False))
    interest_enrolled = bool(response.get("interestBNBBurn", False))

    if not (spot_enrolled or interest_enrolled):
        return  # happy path — neither enrolled

    msg = (
        f"BNB burn enrolled (spot={spot_enrolled}, interest={interest_enrolled}). "
        f"This corrupts NT-core realized_pnl which assumes "
        f"commission.currency == settlement.currency (see Position.realized_pnl "
        f"at position.pyx:889-957). Disable on the Binance account or pass "
        f"allow_override=True to acknowledge."
    )
    if allow_override:
        log.warning(msg + " — proceeding under operator override.")
        return
    raise BootCheckError(msg)


def check_commission_currency_on_first_fill(strategy, event) -> None:
    """One-shot first-fill check that commission.currency matches settlement.

    Designed to catch BNB-burn drift that happens AFTER on_start (e.g.,
    operator enables BNB discount on the Binance account mid-session).
    Logs ERROR on mismatch (does NOT raise — mid-trade crash would be
    worse than silently-wrong commission accounting). Operator visibility
    via the structured log is the recovery path.

    Idempotent: sets ``strategy._commission_ccy_checked = True`` after the
    first call so subsequent invocations short-circuit. Wire from L2
    ``handle_entry_fill`` (covers all SLBT ports automatically) or from
    L1 ``on_order_filled`` (per-strategy explicit).

    Parameters
    ----------
    strategy : object
        Must expose ``config.settlement_currency`` (the canonical NT-base
        config; defaults to "USDT" if the field is absent) and ``log``.
        ``_commission_ccy_checked`` attr will be created if not present.
    event : OrderFilled
        NT-core fill event. If ``event.commission`` is None (defensive
        guard — NT-core enforces not None at construction), the check
        marks as completed without logging since the currency cannot be
        determined.
    """
    if getattr(strategy, "_commission_ccy_checked", False):
        return
    # Mark BEFORE any branching so an exception in the check still
    # short-circuits future calls (prevents log spam under bad state).
    strategy._commission_ccy_checked = True

    commission = getattr(event, "commission", None)
    if commission is None:
        return  # can't determine — skip silently

    commission_ccy = str(commission.currency)
    # Use the canonical NT-base ``strategy.config`` (always present, holds the
    # same config object) rather than the per-strategy ``self.cfg`` alias —
    # S6/at-v11 names it ``self._cfg``, so ``strategy.cfg`` AttributeError'd and
    # crashed on_order_filled on the FIRST fill (position never finalized /
    # persisted). ``entry_finalize`` already uses ``strategy.config`` for the
    # same reason.
    settlement_ccy = str(getattr(strategy.config, "settlement_currency", "USDT"))

    if commission_ccy == settlement_ccy:
        return  # happy path

    strategy.log.error(
        f"COMMISSION CURRENCY MISMATCH: commission={commission_ccy} "
        f"settlement={settlement_ccy} — realized_pnl will silently exclude "
        f"commission. Check BNB fee discount enrollment on Binance account."
    )
