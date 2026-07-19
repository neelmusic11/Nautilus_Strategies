"""
Behavioural tests for the durable orphan-close venue-flat gate (2026-07-02).

A PG orphan row is closed ONLY when the venue is observed EXPLICITLY flat (qty=0)
for its instrument within the max-age window — never on cache-absence alone (a
swallowed venue error makes an account-with-positions look empty). These tests cover
the per-instrument confirmation logic in isolation, matching the unbound-method +
SimpleNamespace stub pattern used by test_shared_reconciliation_regressions.py.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_bridge():
    return importlib.import_module("strategies.shared.nui_bridge_actor")


SEC_NS = 1_000_000_000


def _clock(now_ns: list[int]):
    return SimpleNamespace(timestamp_ns=lambda: now_ns[0])


def _flat_recent_stub(bridge, now_ns: list[int], *, max_age_secs: int = 120):
    stub = SimpleNamespace(
        _venue_flat_confirmed_ns={},
        clock=_clock(now_ns),
        config=SimpleNamespace(orphan_close_flat_max_age_secs=max_age_secs),
    )
    stub._orphan_flat_max_age_ns = lambda: bridge.NUIBridgeActor._orphan_flat_max_age_ns(stub)
    return stub


# -- _venue_confirmed_flat_recent -----------------------------------------------------

def test_flat_recent_true_for_fresh_explicit_flat():
    bridge = _load_bridge()
    now = [10 * SEC_NS]
    stub = _flat_recent_stub(bridge, now)
    stub._venue_flat_confirmed_ns["ETHUSDT-PERP.BINANCE"] = 10 * SEC_NS  # just confirmed

    assert bridge.NUIBridgeActor._venue_confirmed_flat_recent(stub, "ETHUSDT-PERP.BINANCE")


def test_flat_recent_false_when_no_confirmation():
    bridge = _load_bridge()
    now = [10 * SEC_NS]
    stub = _flat_recent_stub(bridge, now)

    # Absence of a confirmation is UNKNOWN, not flat — must never close.
    assert not bridge.NUIBridgeActor._venue_confirmed_flat_recent(stub, "ETHUSDT-PERP.BINANCE")


def test_flat_recent_false_when_confirmation_is_stale():
    bridge = _load_bridge()
    now = [1000 * SEC_NS]
    stub = _flat_recent_stub(bridge, now, max_age_secs=120)
    stub._venue_flat_confirmed_ns["ETHUSDT-PERP.BINANCE"] = 1000 * SEC_NS - 121 * SEC_NS  # >120s old

    assert not bridge.NUIBridgeActor._venue_confirmed_flat_recent(stub, "ETHUSDT-PERP.BINANCE")


# -- _capture_native_position_report FLAT/OPEN tracking -------------------------------

def _capture_stub(bridge, now_ns: list[int], row: dict):
    stub = SimpleNamespace(
        _native_position_reports={},
        _venue_flat_confirmed_ns={},
        _venue_present_confirmed_ns={},
        clock=_clock(now_ns),
    )
    stub._position_status_report_to_row = lambda report: row
    return stub


def test_flat_report_records_confirmation():
    bridge = _load_bridge()
    now = [50 * SEC_NS]
    row = {
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "logical_symbol": "ETH",
        "quantity": "0",
        "direction": "flat",
    }
    stub = _capture_stub(bridge, now, row)

    bridge.NUIBridgeActor._capture_native_position_report(stub, object())

    assert stub._venue_flat_confirmed_ns["ETHUSDT-PERP.BINANCE"] == 50 * SEC_NS


def test_open_report_clears_flat_confirmation():
    bridge = _load_bridge()
    now = [50 * SEC_NS]
    row = {
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "logical_symbol": "ETH",
        "quantity": "1.5",
        "direction": "long",
    }
    stub = _capture_stub(bridge, now, row)
    stub._venue_flat_confirmed_ns["ETHUSDT-PERP.BINANCE"] = 10 * SEC_NS  # was flat earlier

    bridge.NUIBridgeActor._capture_native_position_report(stub, object())

    # An OPEN position must drop any stale flat confirmation → never orphan-close it.
    assert "ETHUSDT-PERP.BINANCE" not in stub._venue_flat_confirmed_ns
    assert ("ETHUSDT-PERP.BINANCE", "long") in stub._native_position_reports


# -- _request_venue_position_report ---------------------------------------------------

def _request_stub(bridge, now_ns: list[int], sent: list):
    return SimpleNamespace(
        clock=_clock(now_ns),
        config=SimpleNamespace(recon_native_trigger_cooldown_ms=3000),
        _last_flat_report_request_ns={},
        trader_id="TRADER-001",
        _msgbus=SimpleNamespace(send=lambda endpoint, msg: sent.append((endpoint, msg))),
        log=SimpleNamespace(warning=lambda *a, **k: None),
    )


def test_request_sends_to_generate_position_report_endpoint():
    bridge = _load_bridge()
    from nautilus_trader.model.identifiers import InstrumentId

    now = [100 * SEC_NS]
    sent: list = []
    stub = _request_stub(bridge, now, sent)
    iid = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")

    bridge.NUIBridgeActor._request_venue_position_report(stub, iid)

    assert len(sent) == 1
    endpoint, msg = sent[0]
    assert endpoint == "ExecEngine.generate_position_report"
    assert msg.instrument_id == iid


def test_request_throttled_by_cooldown():
    bridge = _load_bridge()
    from nautilus_trader.model.identifiers import InstrumentId

    now = [100 * SEC_NS]
    sent: list = []
    stub = _request_stub(bridge, now, sent)
    iid = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")

    bridge.NUIBridgeActor._request_venue_position_report(stub, iid)
    now[0] += 1 * SEC_NS  # 1s later, within the 3s cooldown
    bridge.NUIBridgeActor._request_venue_position_report(stub, iid)

    assert len(sent) == 1  # second request throttled

    now[0] += 5 * SEC_NS  # past cooldown
    bridge.NUIBridgeActor._request_venue_position_report(stub, iid)
    assert len(sent) == 2


# -- _resolve_instrument_id_for_symbol ------------------------------------------------

def test_resolve_prefers_usdt_perp():
    bridge = _load_bridge()

    def _inst(iid_str):
        return SimpleNamespace(id=SimpleNamespace(__str__=lambda self=None, s=iid_str: s))

    # Build instruments whose str(id) yields the venue ids; prefer USDT-PERP.
    class _Iid:
        def __init__(self, s):
            self._s = s

        def __str__(self):
            return self._s

    instruments = [
        SimpleNamespace(id=_Iid("ETHUSDT.BINANCE")),
        SimpleNamespace(id=_Iid("ETHUSDT-PERP.BINANCE")),
        SimpleNamespace(id=_Iid("BTCUSDT-PERP.BINANCE")),
    ]
    stub = SimpleNamespace(
        cache=SimpleNamespace(instruments=lambda: instruments),
        config=SimpleNamespace(account_type="usdt_futures"),
        log=SimpleNamespace(warning=lambda *a, **k: None),
    )

    resolved = bridge.NUIBridgeActor._resolve_instrument_id_for_symbol(stub, "ETHUSDT")
    assert str(resolved) == "ETHUSDT-PERP.BINANCE"


def test_resolve_spot_container_avoids_perp_leg():
    # F2: a SPOT container must NOT resolve a spot orphan to the futures (-PERP) leg,
    # even when both are cached — a wrong-leg FLAT could release a still-open position.
    bridge = _load_bridge()

    class _Iid:
        def __init__(self, s):
            self._s = s

        def __str__(self):
            return self._s

    instruments = [
        SimpleNamespace(id=_Iid("ETHUSDT-PERP.BINANCE")),
        SimpleNamespace(id=_Iid("ETHUSDT.BINANCE")),
    ]
    stub = SimpleNamespace(
        cache=SimpleNamespace(instruments=lambda: instruments),
        config=SimpleNamespace(account_type="spot"),
        log=SimpleNamespace(warning=lambda *a, **k: None),
    )

    resolved = bridge.NUIBridgeActor._resolve_instrument_id_for_symbol(stub, "ETHUSDT")
    assert str(resolved) == "ETHUSDT.BINANCE"  # spot leg, not -PERP


def test_resolve_futures_container_prefers_perp_leg():
    bridge = _load_bridge()

    class _Iid:
        def __init__(self, s):
            self._s = s

        def __str__(self):
            return self._s

    instruments = [
        SimpleNamespace(id=_Iid("ETHUSDT.BINANCE")),
        SimpleNamespace(id=_Iid("ETHUSDT-PERP.BINANCE")),
    ]
    stub = SimpleNamespace(
        cache=SimpleNamespace(instruments=lambda: instruments),
        config=SimpleNamespace(account_type="usdt_futures"),
        log=SimpleNamespace(warning=lambda *a, **k: None),
    )

    resolved = bridge.NUIBridgeActor._resolve_instrument_id_for_symbol(stub, "ETHUSDT")
    assert str(resolved) == "ETHUSDT-PERP.BINANCE"


# -- _maybe_trigger_orphan_close_on_flat (event-driven close, F1) ----------------------

def _trigger_stub(bridge, now_ns: list[int], *, requested_ns: int, confirmed: bool, ran: list):
    stub = SimpleNamespace(
        clock=_clock(now_ns),
        config=SimpleNamespace(orphan_close_flat_max_age_secs=30),
        _venue_flat_confirmed_ns=({"ETHUSDT-PERP.BINANCE": now_ns[0]} if confirmed else {}),
        _last_flat_report_request_ns=({"ETHUSDT-PERP.BINANCE": requested_ns} if requested_ns else {}),
        log=SimpleNamespace(warning=lambda *a, **k: None),
        _run_reconciliation_cycle=lambda: ran.append(True),
    )
    stub._orphan_flat_max_age_ns = lambda: bridge.NUIBridgeActor._orphan_flat_max_age_ns(stub)
    return stub


def test_solicited_flat_triggers_reconciliation_cycle():
    bridge = _load_bridge()
    now = [100 * SEC_NS]
    ran: list = []
    stub = _trigger_stub(bridge, now, requested_ns=99 * SEC_NS, confirmed=True, ran=ran)
    report = SimpleNamespace(instrument_id="ETHUSDT-PERP.BINANCE")

    bridge.NUIBridgeActor._maybe_trigger_orphan_close_on_flat(stub, report)

    assert ran == [True]  # close cycle triggered promptly on the solicited FLAT
    # Solicitation consumed so a duplicate FLAT can't re-trigger.
    assert "ETHUSDT-PERP.BINANCE" not in stub._last_flat_report_request_ns


def test_unsolicited_flat_does_not_trigger():
    bridge = _load_bridge()
    now = [100 * SEC_NS]
    ran: list = []
    # confirmed flat but never requested via orphan path → routine flat, no trigger.
    stub = _trigger_stub(bridge, now, requested_ns=0, confirmed=True, ran=ran)
    report = SimpleNamespace(instrument_id="ETHUSDT-PERP.BINANCE")

    bridge.NUIBridgeActor._maybe_trigger_orphan_close_on_flat(stub, report)

    assert ran == []


def test_resolve_returns_none_when_no_match():
    bridge = _load_bridge()

    class _Iid:
        def __init__(self, s):
            self._s = s

        def __str__(self):
            return self._s

    stub = SimpleNamespace(
        cache=SimpleNamespace(instruments=lambda: [SimpleNamespace(id=_Iid("BTCUSDT-PERP.BINANCE"))]),
        config=SimpleNamespace(account_type="usdt_futures"),
        log=SimpleNamespace(warning=lambda *a, **k: None),
    )

    # No cached instrument for this symbol → None → caller skips (never closes blind).
    assert bridge.NUIBridgeActor._resolve_instrument_id_for_symbol(stub, "DOGEUSDT") is None
