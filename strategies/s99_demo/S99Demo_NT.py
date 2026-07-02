"""S99Demo_NT — offline dev-playground strategy for ``ntv3 dev`` (Phase B+ BP-005).

WHAT THIS IS
============
The smallest strategy that produces *bar-by-bar gate decisions + entry/exit
signals* when driven by ``ntv3 dev s99-demo`` against a synthetic in-memory
market feed. It runs entirely offline: no Postgres, no NUI/manager, no bind
mount, no ``init_nui_and_pg``. That is the whole point — a developer edits the
signal logic below and immediately replays it against the same synthetic stream
(``ntv3 dev s99-demo`` hot-reloads on save).

WHAT THIS IS NOT
================
This is NOT a deployable strategy and must never go in ``strategies.d/``. The
production *template* is ``strategies/demo_strategy/DemoStrategy_NT.py`` — it
carries the full machinery (the four composed services + all three forwarders,
the SL-gate stack, B.0 safety-first boot, NUI/PG wiring, preload). S99Demo keeps
ONE composed service (``OrderLogService`` via ``OrderEventLogForwarder``) so the
dev example still shows the v2 composition pattern, and replaces the heavy gate
stack with three tiny inline demo gates whose decisions print every signal bar.

THE EDITABLE PART (hot-reload target)
=====================================
Everything under the ``# ── SIGNAL (edit me) ──`` banner is yours to change:
``_update_indicators`` / ``_entry_signal`` / ``_exit_signal``. Edit, save, and
``ntv3 dev`` re-imports this module and replays the synthetic stream so you see
the new decisions instantly.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

# BP-003 composition: OrderEventLogForwarder forwards the 11 universally-thin
# order-event handlers to a composed OrderLogService (self._order_log). This is
# the v2 pattern — see DemoStrategy_NT.py / forwarders.py for the full set.
from strategies.shared.services import OrderEventLogForwarder, OrderLogService

# Canonical symbol → NT bar-aggregation token. The dev runner builds the
# synthetic feed from the same map, so keep it in sync if you add a timeframe.
_TF_TO_NT = {
    "1m": "1-MINUTE",
    "5m": "5-MINUTE",
    "15m": "15-MINUTE",
    "1h": "1-HOUR",
}


def timeframe_to_nt(timeframe: str) -> str:
    """Map a config timeframe (e.g. ``5m``) to the NT bar token (``5-MINUTE``)."""
    try:
        return _TF_TO_NT[timeframe]
    except KeyError:
        raise ValueError(
            f"Unsupported timeframe {timeframe!r}. Supported: {sorted(_TF_TO_NT)}"
        )


class S99DemoConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """Config for the dev-playground strategy. All fields have safe defaults so
    ``ntv3 dev s99-demo`` works with zero arguments.
    """

    # ── Market shape (the dev runner reads these to size the synthetic feed) ──
    universe: tuple[str, ...] = ("BTC",)
    venue: str = "BINANCE"
    timeframe: str = "5m"

    # ── Sizing ────────────────────────────────────────────────────────────────
    initial_equity: float = 10_000.0
    max_open_trades: int = 3
    fee: float = 0.0005

    # ── SIGNAL params (edit these to experiment) ──────────────────────────────
    fast_n: int = 3
    slow_n: int = 8
    warmup_bars: int = 8
    stop_loss_pct: float = 0.05
    cooldown_bars: int = 2

    # ── Identity (display only; unused offline) ───────────────────────────────
    # Deliberately NON-deployable sentinels: if this dev example is ever copied
    # into strategies.d/ by mistake, these values do NOT collide with any real
    # strategy's namespace (nui_strategy_id / position_id_prefix route real
    # positions + feed the kill-switch — see the 2026-06-21 prefix-token
    # incident). The production template keeps real identity fields.
    position_id_prefix: str = "DO-NOT-DEPLOY-S99-"
    nui_strategy_id: str = "DO-NOT-DEPLOY-s99-demo"
    nui_display_name: str = "S99 Dev Demo (DO NOT DEPLOY)"


@dataclass
class _SymState:
    """Per-symbol indicator buffers + bookkeeping."""

    fast_buf: deque = field(default_factory=lambda: deque(maxlen=1))
    slow_buf: deque = field(default_factory=lambda: deque(maxlen=1))
    fast_sma: Optional[float] = None
    slow_sma: Optional[float] = None
    # True/False once the first crossover state is known; used to detect a *new*
    # cross (fast crossing from below to above the slow SMA) rather than a
    # persistent above-state firing every bar.
    fast_above: Optional[bool] = None
    bars_seen: int = 0
    entry_price: Optional[float] = None
    cooldown_until_bar: int = 0  # block new entries until bars_seen reaches this


class S99Demo_NT(OrderEventLogForwarder, Strategy):
    """A 3-bar / 8-bar SMA-crossover demo with three tiny inline gates.

    MRO (v2 composition order — forwarders before the NT Strategy base):
        OrderEventLogForwarder  → self._order_log (OrderLogService)
        Strategy                → NT base class (always last)
    """

    def __init__(self, config: S99DemoConfig) -> None:
        super().__init__(config)
        self.cfg = config
        # OrderLogService is rebuilt in on_start once self.id is valid, but seed
        # it here so an order event arriving before on_start degrades gracefully
        # instead of raising AttributeError (same pattern as DemoStrategy_NT).
        self._order_log = OrderLogService(strategy_id="")
        self._st: dict[str, _SymState] = {}
        # NT instrument-symbol (e.g. "BTCUSDT-PERP") → canon ("BTC"), built in
        # on_start so on_bar can map a Bar back to its config symbol.
        self._sym_by_raw: dict[str, str] = {}

    # ═══════════════════════════════════════════════════════════════════════
    # Lifecycle
    # ═══════════════════════════════════════════════════════════════════════
    def on_start(self) -> None:
        super().on_start()
        # Composed service now that self.id is valid (v2 OrderLogService init).
        self._order_log = OrderLogService(strategy_id=str(self.id))

        nt_tf = timeframe_to_nt(self.cfg.timeframe)
        for canon in self.cfg.universe:
            raw = f"{canon}USDT-PERP"
            self._sym_by_raw[raw] = canon
            self._st[canon] = _SymState(
                fast_buf=deque(maxlen=self.cfg.fast_n),
                slow_buf=deque(maxlen=self.cfg.slow_n),
            )
            bt = BarType.from_str(
                f"{raw}.{self.cfg.venue}-{nt_tf}-LAST-EXTERNAL"
            )
            self.subscribe_bars(bt)
        self.log.info(
            f"[S99] dev-demo started — universe={list(self.cfg.universe)} "
            f"tf={self.cfg.timeframe} fast={self.cfg.fast_n} slow={self.cfg.slow_n} "
            f"warmup={self.cfg.warmup_bars} stop={self.cfg.stop_loss_pct:.0%} "
            f"max_open={self.cfg.max_open_trades}"
        )

    def on_bar(self, bar: Bar) -> None:
        raw = bar.bar_type.instrument_id.symbol.value
        canon = self._sym_by_raw.get(raw)
        if canon is None:
            return
        st = self._st[canon]
        st.bars_seen += 1
        close = float(bar.close)

        self._update_indicators(st, close)

        inst_id = bar.bar_type.instrument_id
        have_pos = bool(self.cache.positions_open(instrument_id=inst_id))

        # ── Exit first (a hard stop / exit signal can fire any bar) ──────────
        if have_pos:
            reason = self._exit_reason(st, close)
            if reason:
                self._close(canon, inst_id, close, reason)
            return

        # ── Entry: only act on a *fresh* signal, and print the gate verdict ──
        if self._entry_signal(st):
            ok, why = self._gates_pass(canon, st)
            verdict = "PASS" if ok else f"BLOCK[{why}]"
            self.log.info(
                f"[S99] {canon} bar#{st.bars_seen} close={close:.2f} "
                f"fast={st.fast_sma:.2f} slow={st.slow_sma:.2f} "
                f"ENTRY-SIGNAL gate={verdict}"
            )
            if ok:
                self._open(canon, inst_id, close)

    # ═══════════════════════════════════════════════════════════════════════
    # ── SIGNAL (edit me) ── hot-reload target for `ntv3 dev` ────────────────
    # Change anything in this block, save, and the runner replays the same
    # synthetic stream against your new logic.
    # ═══════════════════════════════════════════════════════════════════════
    def _update_indicators(self, st: _SymState, close: float) -> None:
        """Maintain the fast/slow simple moving averages."""
        st.fast_buf.append(close)
        st.slow_buf.append(close)
        if len(st.fast_buf) == st.fast_buf.maxlen:
            st.fast_sma = sum(st.fast_buf) / len(st.fast_buf)
        if len(st.slow_buf) == st.slow_buf.maxlen:
            st.slow_sma = sum(st.slow_buf) / len(st.slow_buf)

    def _entry_signal(self, st: _SymState) -> bool:
        """True on a fresh fast-over-slow bullish crossover (not while it stays
        above). Returns False until both SMAs are warm.

        The FIRST warm bar (``fast_above is None``) counts as a cross if fast is
        already above slow — otherwise a series that is already trending up at
        warmup (fast above slow the whole time) would never signal at all. So a
        cross = "fast is above slow AND it was not already-above last bar".
        """
        if st.fast_sma is None or st.slow_sma is None:
            return False
        above = st.fast_sma > st.slow_sma
        crossed_up = above and (st.fast_above is not True)
        st.fast_above = above
        return crossed_up

    def _exit_reason(self, st: _SymState, close: float) -> str:
        """Return a non-empty exit reason, or '' to hold."""
        if st.entry_price is not None and close <= st.entry_price * (
            1.0 - self.cfg.stop_loss_pct
        ):
            return "hard_stop"
        if st.fast_sma is not None and st.slow_sma is not None and (
            st.fast_sma < st.slow_sma
        ):
            return "signal"
        return ""

    # ═══════════════════════════════════════════════════════════════════════
    # ── GATES ── tiny inline demo gates (the production stack lives in the
    #             SLGateService — see DemoStrategy_NT.py). Decisions print on
    #             every entry-signal bar so you can watch them fire.
    # ═══════════════════════════════════════════════════════════════════════
    def _gates_pass(self, canon: str, st: _SymState) -> tuple[bool, str]:
        if st.bars_seen < self.cfg.warmup_bars:
            return False, "warmup"
        if st.bars_seen < st.cooldown_until_bar:
            return False, "cooldown"
        if self.cache.positions_open_count() >= self.cfg.max_open_trades:
            return False, "max_open_trades"
        return True, ""

    # ═══════════════════════════════════════════════════════════════════════
    # Order plumbing
    # ═══════════════════════════════════════════════════════════════════════
    # NOTE for anyone copying this: the demo updates per-symbol state (entry_price,
    # cooldown) at SUBMIT time because the offline IOC market orders always fill
    # immediately. A LIVE strategy must key position state off the FILL
    # (on_order_filled / on_position_opened|closed), never the submit — an
    # unfilled or rejected order would otherwise leave state lying. The
    # production template (DemoStrategy_NT.py) shows the fill-keyed pattern.
    def _open(self, canon: str, inst_id: InstrumentId, close: float) -> None:
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            self.log.warning(f"[S99] {canon} no instrument in cache — skip open")
            return
        notional = (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)) * (
            1.0 - self.cfg.fee
        )
        try:
            qty = instrument.make_qty(notional / close)
        except ValueError:
            self.log.warning(f"[S99] {canon} size rounds to 0 — skip open")
            return
        if qty.as_double() <= 0:
            self.log.warning(f"[S99] {canon} size rounds to 0 — skip open")
            return
        order = self.order_factory.market(
            instrument_id=inst_id,
            order_side=OrderSide.BUY,
            quantity=qty,
            time_in_force=TimeInForce.IOC,
        )
        self.submit_order(order)
        st = self._st[canon]
        st.entry_price = close
        st.cooldown_until_bar = st.bars_seen + self.cfg.cooldown_bars
        self.log.info(f"[S99] OPEN  {canon} @ {close:.2f} qty={qty}")

    def _close(self, canon: str, inst_id: InstrumentId, close: float, reason: str) -> None:
        positions = self.cache.positions_open(instrument_id=inst_id)
        st = self._st[canon]
        for pos in positions:
            close_order = self.order_factory.market(
                instrument_id=inst_id,
                order_side=OrderSide.SELL,
                quantity=pos.quantity,
                time_in_force=TimeInForce.IOC,
                reduce_only=True,
            )
            self.submit_order(close_order, position_id=pos.id)
        st.entry_price = None
        st.cooldown_until_bar = st.bars_seen + self.cfg.cooldown_bars
        self.log.info(f"[S99] CLOSE {canon} @ {close:.2f} reason={reason}")

    # OrderEventLogForwarder covers the 11 thin order events (submitted/accepted/
    # …). `filled` is intentionally NOT on the forwarder (it varies per strategy),
    # so we log it locally — this is the canonical v2 "filled stays local" shape.
    def on_order_filled(self, event) -> None:
        self._order_log.log_event(event, "filled")
