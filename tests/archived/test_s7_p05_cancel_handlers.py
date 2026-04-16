"""Regression coverage for S7 / P05 — order-cancel lifecycle handlers.

P05 adds `on_order_canceled`, `on_order_expired`, and
`on_order_cancel_rejected` handlers so venue-side cancels don't
silently drop pending shadow state. Entry cancels route through
`_abort_pending_entry`; close cancels route through
`_submit_close_fallback`. `on_order_cancel_rejected` must NOT mutate
shadow state because the original order may still be live/filled.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

S7_MODULE = "strategies.S7.S7_FundingCarryP1.Copy_FundingCarryP1"


def _load_module():
    return importlib.import_module(S7_MODULE)


def _make_logger(sink: list[str]):
    return SimpleNamespace(
        info=lambda *a, **k: sink.append(("INFO", str(a[0]) if a else "")),
        debug=lambda *a, **k: None,
        warning=lambda *a, **k: sink.append(("WARN", str(a[0]) if a else "")),
        error=lambda *a, **k: sink.append(("ERR", str(a[0]) if a else "")),
    )


def _wire(monkeypatch, module):
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "log",
                        property(lambda self: self._test_log))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "cache",
                        property(lambda self: self._test_cache))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "config",
                        property(lambda self: self._test_cfg))


def _make_strategy(monkeypatch):
    module = _load_module()
    _wire(monkeypatch, module)

    s = module.FundingRateArb_Cnc_P1.__new__(module.FundingRateArb_Cnc_P1)
    s._log_sink: list[str] = []
    s._test_log = _make_logger(s._log_sink)
    s._test_cache = SimpleNamespace(
        order=lambda cid: None,
        instrument=lambda iid: None,
    )
    s._test_cfg = SimpleNamespace(
        notional_usdt=100.0,
        min_size=0.10,
    )
    s._assets = {}
    s._iid_to_asset = {"fut-iid": ("BTC", "fut"), "spot-iid": ("BTC", "spot")}
    s._pending_entries = {}
    s._order_to_pending = {}
    s._pending_closes = {}
    s._close_order_to_sym = {}

    s._abort_calls: list[tuple[str, str]] = []
    s._fallback_calls: list[tuple[str, str, str]] = []
    s._abort_pending_entry = lambda sym, reason: s._abort_calls.append((sym, reason))
    s._submit_close_fallback = lambda sym, pending, leg, reason: \
        s._fallback_calls.append((sym, leg, reason))

    return module, s


def _event(cid: str, reason: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        client_order_id=SimpleNamespace(value=cid, __str__=lambda self=None, c=cid: c),
        reason=reason,
    )


def test_entry_cancel_triggers_abort(monkeypatch) -> None:
    module, s = _make_strategy(monkeypatch)

    s._pending_entries["BTC"] = object()
    s._order_to_pending["cid-entry-1"] = "BTC"

    # Wrap event so str(event.client_order_id) returns our cid.
    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("cid-entry-1"), reason="TIF")

    s.on_order_canceled(evt)

    assert s._abort_calls == [("BTC", "CANCELED")]
    assert s._fallback_calls == []
    # Warning was logged
    assert any("Entry order CANCELED" in msg for _, msg in s._log_sink)


def test_close_cancel_routes_to_fallback(monkeypatch) -> None:
    module, s = _make_strategy(monkeypatch)

    pending = SimpleNamespace(
        fut_client_id="cid-close-fut",
        spot_client_id="cid-close-spot",
    )
    s._pending_closes["BTC"] = pending
    s._close_order_to_sym["cid-close-fut"] = "BTC"

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("cid-close-fut"))

    s.on_order_canceled(evt)

    assert s._fallback_calls == [("BTC", "fut", "CANCELED")]
    assert s._abort_calls == []


def test_unknown_cid_cancel_logs_via_cache(monkeypatch) -> None:
    """Cancels for pre-restart orders we never registered — fall back to
    the NT cache to at least get the sym in the log line."""
    module, s = _make_strategy(monkeypatch)

    class _FakeOrder:
        instrument_id = "spot-iid"
    s._test_cache = SimpleNamespace(order=lambda cid: _FakeOrder(), instrument=lambda iid: None)

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("unknown-cid"))

    s.on_order_canceled(evt)

    assert s._abort_calls == []
    assert s._fallback_calls == []
    assert any("Unknown-cid cancel" in msg for _, msg in s._log_sink)


def test_entry_expired_triggers_abort(monkeypatch) -> None:
    """TIF expiry shares the same cleanup path as a cancel."""
    module, s = _make_strategy(monkeypatch)

    s._pending_entries["BTC"] = object()
    s._order_to_pending["cid-expired-entry"] = "BTC"

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("cid-expired-entry"))

    s.on_order_expired(evt)

    assert s._abort_calls == [("BTC", "EXPIRED")]


def test_close_expired_triggers_fallback(monkeypatch) -> None:
    module, s = _make_strategy(monkeypatch)

    pending = SimpleNamespace(
        fut_client_id="cid-close-fut-exp",
        spot_client_id="cid-close-spot-exp",
    )
    s._pending_closes["BTC"] = pending
    s._close_order_to_sym["cid-close-spot-exp"] = "BTC"

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("cid-close-spot-exp"))

    s.on_order_expired(evt)

    assert s._fallback_calls == [("BTC", "spot", "EXPIRED")]


def test_cancel_rejected_does_not_mutate_shadow_state(monkeypatch) -> None:
    """Cancel-rejected = the original order is still in whatever state
    it was in. We must NOT clean shadow state; log only."""
    module, s = _make_strategy(monkeypatch)

    s._pending_entries["BTC"] = "sentinel-entry"
    s._order_to_pending["cid-x"] = "BTC"
    s._pending_closes["BTC"] = "sentinel-close"
    s._close_order_to_sym["cid-x"] = "BTC"

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("cid-x"), reason="ORDER_ALREADY_FILLED")

    s.on_order_cancel_rejected(evt)

    # Shadow state preserved
    assert s._pending_entries["BTC"] == "sentinel-entry"
    assert s._order_to_pending["cid-x"] == "BTC"
    assert s._pending_closes["BTC"] == "sentinel-close"
    assert s._close_order_to_sym["cid-x"] == "BTC"
    # No fallback/abort was triggered
    assert s._abort_calls == []
    assert s._fallback_calls == []
    # But an ERROR was logged
    assert any("Cancel REJECTED by venue" in msg for kind, msg in s._log_sink if kind == "ERR")


def test_cancel_for_unregistered_entry_is_noop(monkeypatch) -> None:
    module, s = _make_strategy(monkeypatch)
    s._test_cache = SimpleNamespace(order=lambda cid: None, instrument=lambda iid: None)

    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    evt = SimpleNamespace(client_order_id=_Cid("totally-unknown"))

    s.on_order_canceled(evt)   # should return cleanly

    assert s._abort_calls == []
    assert s._fallback_calls == []
