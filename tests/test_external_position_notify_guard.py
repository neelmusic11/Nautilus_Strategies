"""AL-P1-SAFE-008 — shared-account echo guard on _on_position_event.

On a commingled venue account (all futures strategies share one Binance demo
key) every strategy's ExecEngine sees every account fill on the account-wide
userDataStream, so a fill submitted by one strategy surfaces as an EXTERNAL
PositionOpened/Closed on the events.position.* topic of every OTHER strategy's
engine. Before this guard each of those echoes re-emitted a per-strategy
TRADE_ENTRY/TRADE_EXIT (relabelled with self._strategy_id) → N telegram
messages for ONE real trade.

Behavioural contract (mirrors the _on_order_event AL-P1-SAFE-007 filter):
  * event.strategy_id.is_external() is True  → NO TRADE_ENTRY / TRADE_EXIT / any
    NOTIFY, and no downstream write (early return).
  * event.strategy_id.is_external() is False → the position is owned (own-submit
    or claimed via external_order_claims) → TRADE_ENTRY / TRADE_EXIT emitted.

The bridge module imports many nautilus_trader symbols; this test stubs them so
the behaviour can be exercised in a plain venv. isinstance(event, PositionOpened)
resolves against the stub class the module imported, so events are constructed
from ``m.PositionOpened`` / ``m.PositionClosed``.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

SHARED = Path(__file__).resolve().parents[1] / "strategies" / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))


# ── nautilus_trader stub so `import nui_bridge_actor` succeeds ────────────────
class _AutoMeta(type):
    """Auto-vivify any class attribute (covers `SomeEnum.MEMBER` at import)."""

    def __getattr__(cls, item):
        if item.startswith("__"):
            raise AttributeError(item)
        v = object()
        setattr(cls, item, v)
        return v


class _AutoModule(types.ModuleType):
    """Auto-vivify any module attribute as a distinct stable class."""

    def __init__(self, name):
        super().__init__(name)
        self.__dict__["_cache"] = {}

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        cache = self.__dict__["_cache"]
        c = cache.get(item)
        if c is None:
            c = _AutoMeta(item, (), {})
            cache[item] = c
        return c


def _install_nt_stub():
    mods = [
        "nautilus_trader",
        "nautilus_trader.common",
        "nautilus_trader.common.actor",
        "nautilus_trader.common.config",
        "nautilus_trader.common.enums",
        "nautilus_trader.execution",
        "nautilus_trader.execution.messages",
        "nautilus_trader.execution.reports",
        "nautilus_trader.model",
        "nautilus_trader.model.events",
        "nautilus_trader.model.events.order",
        "nautilus_trader.model.events.position",
        "nautilus_trader.core",
        "nautilus_trader.core.uuid",
        "nautilus_trader.model.enums",
        "nautilus_trader.model.identifiers",
        "nautilus_trader.model.objects",
        "nautilus_trader.model.position",
    ]
    for name in mods:
        if name not in sys.modules:
            sys.modules[name] = _AutoModule(name)

    # ActorConfig is subclassed with class kwargs (frozen=/forbid_unknown_fields=)
    # — a plain stub base rejects those, so provide one that swallows them.
    class _ActorConfig:
        def __init_subclass__(cls, **kwargs):
            return

    sys.modules["nautilus_trader.common.config"].__dict__["ActorConfig"] = _ActorConfig


@pytest.fixture(scope="module")
def m():
    _install_nt_stub()
    import nui_bridge_actor as mod
    return mod


# ── fakes ────────────────────────────────────────────────────────────────────
class _StrategyId:
    def __init__(self, name, external=False):
        self._name = name
        self._external = external

    def is_external(self):
        return self._external

    def __str__(self):
        return self._name


class _Val:
    """Stringifiable stand-in for InstrumentId / PositionId / etc."""

    def __init__(self, v):
        self._v = v

    def __str__(self):
        return str(self._v)


class _Side:
    def __init__(self, name):
        self.name = name


def _make_self(m):
    """Minimal actor stand-in; captures _pg_notify + funding writes, and binds
    the REAL _note_external_position_echo so the suppression counter is exercised."""
    notifies = []
    funding = []
    s = types.SimpleNamespace(
        _strategy_id="s3_machete_v8b_binance_nt",
        _pg_available=False,           # skip the opening_order_id UPDATE cursor path
        _external_position_echo_count=0,
        _capture_nt_strategy_id=lambda e: None,
        _pg_notify=lambda etype, payload: notifies.append((etype, payload)),
        _subscribe_instrument_data=lambda iid: None,
        _update_live_trade_position=lambda e: None,
        _update_live_trade_close_fields=lambda e: "Position closed",
        _maybe_unsubscribe_instrument_data=lambda iid: None,
        _request_native_execution_reconciliation=lambda **k: None,
        _insert_funding_adjustment=lambda row: funding.append(row),
        _command_projection=None,
        log=types.SimpleNamespace(info=lambda *a, **k: None,
                                  warning=lambda *a, **k: None,
                                  debug=lambda *a, **k: None),
    )
    s._note_external_position_echo = types.MethodType(
        m.NUIBridgeActor._note_external_position_echo, s
    )
    return s, notifies, funding


def _adjusted(m, strategy_id, adj_type=2):
    e = m.PositionAdjusted.__new__(m.PositionAdjusted)
    e.strategy_id = strategy_id
    e.instrument_id = _Val("SAHARAUSDT.BINANCE")
    e.position_id = _Val("P-1")
    e.adjustment_type = adj_type            # 2 = FUNDING
    e.pnl_change = None
    e.ts_event = 1_000_000
    e.ts_init = 1_000_000
    return e


def _opened(m, strategy_id):
    e = m.PositionOpened.__new__(m.PositionOpened)
    e.strategy_id = strategy_id
    e.instrument_id = _Val("SAHARAUSDT.BINANCE")
    e.position_id = _Val("P-1")
    e.opening_order_id = _Val("O-1")
    e.side = _Side("LONG")
    e.entry = _Side("BUY")
    e.quantity = _Val("1")
    e.avg_px_open = 0.5
    e.last_px = 0.5
    return e


def _closed(m, strategy_id):
    e = m.PositionClosed.__new__(m.PositionClosed)
    e.strategy_id = strategy_id
    e.instrument_id = _Val("SAHARAUSDT.BINANCE")
    e.position_id = _Val("P-1")
    e.entry = _Side("BUY")
    e.avg_px_open = 0.5
    e.avg_px_close = 0.6
    e.realized_pnl = None
    e.realized_return = 0.2
    e.duration_ns = 1_000
    e.ts_event = 1_000_000
    return e


def _entry_types(notifies):
    return [t for (t, _p) in notifies]


# ── behavioural assertions ───────────────────────────────────────────────────
def test_external_position_open_emits_no_trade_entry(m):
    s, notifies, _funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _opened(m, _StrategyId("EXTERNAL", external=True)))
    assert "TRADE_ENTRY" not in _entry_types(notifies), (
        "shared-account EXTERNAL echo must not emit a per-strategy TRADE_ENTRY"
    )
    assert notifies == [], "external position event must early-return with no NOTIFY at all"
    # F3: suppression is observable, not silent.
    assert s._external_position_echo_count == 1


def test_external_position_close_emits_no_trade_exit(m):
    s, notifies, _funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _closed(m, _StrategyId("EXTERNAL", external=True)))
    assert "TRADE_EXIT" not in _entry_types(notifies)
    assert notifies == []
    assert s._external_position_echo_count == 1


def test_external_funding_is_fully_suppressed(m):
    # R2-audit: an EXTERNAL PositionAdjusted must write NO funding_adjustments row
    # and emit NO POSITION_ADJUSTED. The funding position_id embeds the owning
    # strategy id while the echo's is `…-EXTERNAL`, so the uniq index (which omits
    # strategy_id) would NOT dedup them → writing the echo double-counts funding
    # PnL (the exact bug migration 44 prevents). The owner's own engine records
    # its own funding on the non-external path, so nothing is lost.
    s, notifies, funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _adjusted(m, _StrategyId("EXTERNAL", external=True)))
    assert funding == [], "external funding echo must NOT be persisted (avoids double-count)"
    assert "POSITION_ADJUSTED" not in _entry_types(notifies)
    assert notifies == []
    assert s._external_position_echo_count == 1


def test_owned_position_open_emits_trade_entry(m):
    s, notifies, _funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _opened(m, _StrategyId("Machete_V8b_NT-000", external=False)))
    assert "TRADE_ENTRY" in _entry_types(notifies), (
        "an owned (non-external) position must still emit TRADE_ENTRY"
    )
    # and it carries the canonical strategy id, not the raw NT id
    entry = next(p for (t, p) in notifies if t == "TRADE_ENTRY")
    assert entry["strategy_id"] == "s3_machete_v8b_binance_nt"
    assert s._external_position_echo_count == 0, "owned position must not be counted as suppressed"


def test_owned_position_close_emits_trade_exit(m):
    s, notifies, _funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _closed(m, _StrategyId("Machete_V8b_NT-000", external=False)))
    assert "TRADE_EXIT" in _entry_types(notifies), (
        "an owned (non-external) position close must still emit TRADE_EXIT"
    )
    assert s._external_position_echo_count == 0


def test_owned_funding_emits_position_adjusted(m):
    s, notifies, funding = _make_self(m)
    m.NUIBridgeActor._on_position_event(s, _adjusted(m, _StrategyId("Machete_V8b_NT-000", external=False)))
    assert len(funding) == 1, "owned funding row is persisted"
    assert "POSITION_ADJUSTED" in _entry_types(notifies), "owned funding still emits POSITION_ADJUSTED"
