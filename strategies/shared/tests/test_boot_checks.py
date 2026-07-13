"""Tests for strategies.shared.boot_checks (Phase 1.4 of SLBT Gate-3
Remediation — see docs/SLBT_GATE3_REMEDIATION_2026-05-15.md §4.7).

Covers HI-5 commission-currency boot check (defense in depth):
  - assert_bnb_burn_disabled — preflight check on Binance account state
  - check_commission_currency_on_first_fill — one-shot first-fill verification
  - BootCheckError — raised on preflight violation

12 tests total.
"""
from __future__ import annotations

import logging
import types

import pytest

from nautilus_trader.model.enums import OrderSide

from strategies.shared import boot_checks
from strategies.shared.boot_checks import (
    BootCheckError,
    assert_bnb_burn_disabled,
    check_commission_currency_on_first_fill,
)
from strategies.shared.tests._fixtures import (
    USDT,
    make_order_filled,
    make_strategy_stub,
)


# -----------------------------------------------------------------------------
# BootCheckError
# -----------------------------------------------------------------------------

def test_boot_check_error_is_exception_subclass():
    assert issubclass(BootCheckError, Exception)


# -----------------------------------------------------------------------------
# assert_bnb_burn_disabled
# -----------------------------------------------------------------------------

def test_assert_bnb_burn_disabled_passes_when_both_disabled():
    """Happy path: both spot and interest BNB burn disabled -> no raise."""
    fetch = lambda: {"spotBNBBurn": False, "interestBNBBurn": False}
    # Should not raise.
    assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_raises_when_spot_enrolled():
    """Spot BNB burn enrolled -> BootCheckError with allow_override default False."""
    fetch = lambda: {"spotBNBBurn": True, "interestBNBBurn": False}
    with pytest.raises(BootCheckError, match="BNB burn enrolled"):
        assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_raises_when_interest_enrolled():
    """Interest BNB burn enrolled -> BootCheckError (either flag triggers)."""
    fetch = lambda: {"spotBNBBurn": False, "interestBNBBurn": True}
    with pytest.raises(BootCheckError, match="BNB burn enrolled"):
        assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_allow_override_logs_warning_no_raise(caplog):
    """With allow_override=True, enrolled state logs warning but does not raise."""
    fetch = lambda: {"spotBNBBurn": True, "interestBNBBurn": False}
    with caplog.at_level(logging.WARNING, logger="strategies.shared.boot_checks"):
        assert_bnb_burn_disabled(fetch, allow_override=True)
    assert any("BNB burn enrolled" in rec.message for rec in caplog.records)


def test_assert_bnb_burn_disabled_propagates_fetch_exceptions():
    """If the fetch callable raises (HTTP 5xx, network), the exception propagates
    — the caller decides whether to retry or treat as fatal."""
    def raising_fetch():
        raise RuntimeError("Binance API timeout")
    with pytest.raises(RuntimeError, match="timeout"):
        assert_bnb_burn_disabled(raising_fetch)


def test_assert_bnb_burn_disabled_handles_missing_fields_as_false():
    """Defensive: a malformed response missing the flags defaults to False
    (not enrolled). This is a forward-compat hedge — if Binance renames or
    removes the fields, we don't false-positive on every startup."""
    fetch = lambda: {}  # empty response
    assert_bnb_burn_disabled(fetch)  # no raise


# -----------------------------------------------------------------------------
# check_commission_currency_on_first_fill
# -----------------------------------------------------------------------------

def _make_cfg(**overrides):
    """Tiny SimpleNamespace cfg for these tests (different defaults from
    _StrategyStubCfg — includes settlement_currency)."""
    defaults = dict(settlement_currency="USDT")
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


def test_check_commission_currency_no_op_on_match():
    """commission.currency == settlement -> no log, sets _commission_ccy_checked."""
    strategy = make_strategy_stub()
    strategy.config = _make_cfg(settlement_currency="USDT")
    event = make_order_filled(order_side=OrderSide.BUY, currency=USDT)

    check_commission_currency_on_first_fill(strategy, event)

    assert getattr(strategy, "_commission_ccy_checked") is True


def test_check_commission_currency_logs_error_on_mismatch(caplog):
    """commission.currency != settlement -> ERROR log, still marks checked."""
    strategy = make_strategy_stub()
    strategy.config = _make_cfg(settlement_currency="USDT")
    # BNB-denominated commission simulates BNB-burn discount mismatch
    from nautilus_trader.model.objects import Currency
    bnb = Currency.from_internal_map("BNB")
    event = make_order_filled(order_side=OrderSide.BUY, currency=bnb)

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        check_commission_currency_on_first_fill(strategy, event)

    assert any("COMMISSION CURRENCY MISMATCH" in rec.message for rec in caplog.records)
    assert any("commission=BNB" in rec.message for rec in caplog.records)
    assert any("settlement=USDT" in rec.message for rec in caplog.records)
    assert strategy._commission_ccy_checked is True


def test_check_commission_currency_is_one_shot(caplog):
    """Second call is a no-op even on mismatch — _commission_ccy_checked
    short-circuits."""
    strategy = make_strategy_stub()
    strategy.config = _make_cfg(settlement_currency="USDT")
    from nautilus_trader.model.objects import Currency
    bnb = Currency.from_internal_map("BNB")
    event1 = make_order_filled(order_side=OrderSide.BUY, currency=bnb)
    event2 = make_order_filled(order_side=OrderSide.BUY, currency=bnb)

    # First call: logs ERROR
    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        check_commission_currency_on_first_fill(strategy, event1)
    first_count = sum("COMMISSION CURRENCY MISMATCH" in r.message for r in caplog.records)
    assert first_count == 1

    # Second call: short-circuits, no new log
    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        check_commission_currency_on_first_fill(strategy, event2)
    after_count = sum("COMMISSION CURRENCY MISMATCH" in r.message for r in caplog.records)
    assert after_count == first_count, "second call must not re-log"


def test_check_commission_currency_defaults_settlement_to_usdt_when_cfg_missing():
    """cfg without settlement_currency attr -> defaults to USDT (the SLBT
    fleet's standard settlement currency for Binance USDT-M perps)."""
    strategy = make_strategy_stub()
    strategy.config = types.SimpleNamespace()  # no settlement_currency attr at all
    event = make_order_filled(order_side=OrderSide.BUY, currency=USDT)  # match the default

    # Should not raise and should not log error.
    check_commission_currency_on_first_fill(strategy, event)
    assert strategy._commission_ccy_checked is True


def test_check_commission_currency_reads_config_not_cfg_alias(caplog):
    """Regression (at-v11/S6, 2026-07-13): the helper must read the canonical
    NT-base ``strategy.config``, NOT the ``strategy.cfg`` alias. S6/at-v11 names
    its config ``self._cfg`` and has no ``.cfg`` — reading ``strategy.cfg`` here
    raised AttributeError and crashed on_order_filled on the FIRST fill, so the
    position was never finalized/persisted. Use a distinctive non-USDT
    settlement so a pass cannot come from the "USDT" default."""
    strategy = make_strategy_stub()
    # Simulate at-v11: config lives ONLY on ``.config``; no ``.cfg`` attribute.
    strategy.config = _make_cfg(settlement_currency="BUSD")
    if hasattr(strategy, "cfg"):
        del strategy.cfg
    event = make_order_filled(order_side=OrderSide.BUY, currency=USDT)  # != BUSD

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        check_commission_currency_on_first_fill(strategy, event)  # must NOT raise

    assert any("settlement=BUSD" in rec.message for rec in caplog.records), \
        "settlement must be read from strategy.config, not the USDT default"
    assert strategy._commission_ccy_checked is True


# -----------------------------------------------------------------------------
# Audit-driven additions (Lens B CRITICAL + Lens C HIGH gaps)
# -----------------------------------------------------------------------------

def test_assert_bnb_burn_disabled_raises_on_binance_error_response():
    """Lens B CRITICAL: Binance error responses ({"code": int, "msg": str})
    must NOT be silently treated as "not enrolled". Without explicit
    detection, response.get("spotBNBBurn", False) returns False on an error
    response → strategy would proceed with unverified BNB-burn state. Pin
    that the impl raises a descriptive BootCheckError instead."""
    fetch = lambda: {"code": -1022, "msg": "Invalid signature"}
    with pytest.raises(BootCheckError, match="Binance API error"):
        assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_raises_on_rate_limit_error():
    """Lens B CRITICAL parametrization: -1003 "Too many requests" must also
    raise (not silently mask)."""
    fetch = lambda: {"code": -1003, "msg": "Too many requests; current limit is 1200 per minute"}
    with pytest.raises(BootCheckError, match="-1003"):
        assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_non_dict_response_pins_attribute_error():
    """Lens C CRITICAL: non-dict response (e.g., list from a malformed HTTP
    client) must crash loudly with AttributeError, not silently coerce to a
    passing path. This test PINS the behavior so a future refactor that
    silently handles non-dict responses fails the test."""
    fetch = lambda: ["spotBNBBurn", True]
    with pytest.raises(AttributeError, match="'list' object has no attribute"):
        assert_bnb_burn_disabled(fetch)


def test_assert_bnb_burn_disabled_allow_override_with_both_enrolled(caplog):
    """Lens C HIGH: explicitly cover allow_override=True with BOTH spot
    AND interest enrolled — should log a single WARNING and return without
    raising. Previously only the spot-only override case was tested."""
    fetch = lambda: {"spotBNBBurn": True, "interestBNBBurn": True}
    with caplog.at_level(logging.WARNING, logger="strategies.shared.boot_checks"):
        assert_bnb_burn_disabled(fetch, allow_override=True)
    matches = [r for r in caplog.records if "BNB burn enrolled" in r.message]
    assert len(matches) == 1, "should log exactly once under override"
    assert "spot=True" in matches[0].message
    assert "interest=True" in matches[0].message


def test_check_commission_currency_handles_cfg_none_defaults_to_usdt():
    """Lens C HIGH: strategy.cfg=None (extreme but possible during
    test-stub construction) should default settlement_currency to USDT
    via getattr without crashing."""
    strategy = make_strategy_stub()
    strategy.cfg = None  # explicit None, not just missing attr
    event = make_order_filled(order_side=OrderSide.BUY, currency=USDT)

    check_commission_currency_on_first_fill(strategy, event)

    assert strategy._commission_ccy_checked is True


def test_check_commission_currency_handles_none_commission_gracefully(caplog):
    """If event.commission is somehow None (defensive — NT-core OrderFilled
    enforces not None at construction, but be safe), no crash, no spurious
    error log."""
    strategy = make_strategy_stub()
    strategy.cfg = _make_cfg(settlement_currency="USDT")
    event = make_order_filled(order_side=OrderSide.BUY)
    # Simulate post-construction commission deletion (NT-core wouldn't, but be safe).
    # The check should detect this and mark checked without logging.
    object.__setattr__(event, "commission", None) if False else None
    # Instead, use a different approach: pass a mock event with commission=None
    class _Evt:
        commission = None
    fake_event = _Evt()

    with caplog.at_level(logging.ERROR, logger="strategy_stub"):
        check_commission_currency_on_first_fill(strategy, fake_event)

    assert strategy._commission_ccy_checked is True
    # No spurious "COMMISSION CURRENCY MISMATCH" log — None commission means
    # we can't determine currency, so we skip rather than fabricate a mismatch.
    assert not any("COMMISSION CURRENCY MISMATCH" in r.message for r in caplog.records)
