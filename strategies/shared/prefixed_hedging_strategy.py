"""
prefixed_hedging_strategy.py — fleet-wide standardized HEDGING position-id base.

Why this exists
---------------
On a *shared* Binance futures account, every strategy's NautilusTrader cache
sees every other strategy's positions. The NUIBridge "log-truth" projector
(``strategies/shared/nui_bridge_actor.py``) only writes a cache position to the
Postgres ``live_trades`` ledger when it can attribute the position to *this*
strategy — and its primary attribution rule (rule a) is a strategy-owned prefix
on the ``PositionId`` string (e.g. ``S3-MACHETE-USUSDT-PERP-3-LONG``).

If a strategy submits an *entry* order without a ``position_id``, NT-core
auto-generates a bare id (``USUSDT-PERP.BINANCE-LONG``) at fill time. That bare
id has no strategy prefix, so the bridge skips it as a "cross-strategy phantom"
and the trade is **never written to live_trades** — no PnL, no dashboard, no
telegram. Worse, the missing stable id breaks the position lifecycle on a
HEDGING account: NT re-mints a throwaway position per fill, producing
"Received fill for closed position ... in HEDGING mode" warnings and
``allow_overfills=False`` rejections.

Historically each strategy re-implemented "mint a prefixed id and pass it to
``submit_order``" by hand (S4/S5/S8 did; **S3 silently drifted and did not**).
A per-strategy convention that isn't enforced *will* drift. This base class
removes the convention: it overrides the single method every order flows
through (``submit_order``) and makes a correct, prefixed, HEDGING-suffixed
position id **mandatory and automatic** for every entry — for every current and
future strategy that inherits it. A strategy literally cannot open an
unattributed position.

Contract
--------
* **Entry order** (not ``reduce_only``) submitted with ``position_id=None``:
  a fresh ``{PREFIX}-{SYMBOL}-{SEQ}-{LONG|SHORT}`` id is minted from
  ``cfg.position_id_prefix`` and attached automatically. The strategy body may
  keep calling a bare ``self.submit_order(order)`` — it is now correct.
* **Any order submitted with an explicit ``position_id``** (all existing close
  paths): passed through unchanged. Existing S4/S5/S8 behavior is identical.
* **Reduce-only order** (protective stop / close) with ``position_id=None``:
  auto-resolved to the single matching open position for that instrument+side.
  If exactly one match exists, its id is attached (the fix). If zero or more
  than one match exists, the order is **passed through unchanged** with a loud
  warning — a protective/reduce-only exit is a safety order and must never be
  denied (I-1). This is a no-regression fallback to the prior behavior.

Restart safety
--------------
Sequence counters are seeded lazily from the NT cache (open + closed positions)
on the first mint after (re)start via ``seq_recovery.recover_max_position_id_seq``.
Without this, a container restart would reset the in-memory counter to 0 and
re-mint a ``-1-LONG`` id that collides with a still-open position from before
the restart — silently mis-routing a venue reconciliation event. (The old
hand-rolled ``self._entry_sequence = {}`` in S8 had exactly this latent bug.)

Spot / NETTING strategies
-------------------------
The auto-mint produces a ``-LONG``/``-SHORT`` suffix that is a *hard* Binance
HEDGING adapter contract. A spot / one-way (NETTING) strategy must NOT get such
an id. Such a strategy sets the class attribute ``HEDGING_POSITION_IDS = False``
to opt out of auto-minting; explicit ``position_id`` pass-through still works.
The default is ``True`` because the entire current + planned futures fleet runs
HEDGING.
"""
from __future__ import annotations

from nautilus_trader.model.enums import OrderSide, PositionSide
from nautilus_trader.model.identifiers import ClientId, PositionId
from nautilus_trader.model.orders.base import Order
from nautilus_trader.trading.strategy import Strategy

from strategies.shared.position_id import build_hedging_position_id
from strategies.shared.seq_recovery import (
    hedging_position_id_parser,
    recover_max_position_id_seq,
)


class PrefixedHedgingStrategy(Strategy):
    """Strategy base that guarantees strategy-prefixed HEDGING position ids.

    Inherit this in place of ``nautilus_trader.trading.strategy.Strategy``.
    Requires the strategy's config to expose a non-empty ``position_id_prefix``
    (e.g. ``"S3-MACHETE-"``).
    """

    #: Set False on spot / one-way (NETTING) strategies to disable auto-minting
    #: of ``-LONG``/``-SHORT``-suffixed hedging ids. Explicit ``position_id``
    #: pass-through is unaffected.
    HEDGING_POSITION_IDS: bool = True

    # ── enforced submit override ──────────────────────────────────────────────
    def submit_order(
        self,
        order: Order,
        position_id: PositionId | None = None,
        client_id: ClientId | None = None,
        params: dict | None = None,
    ) -> None:
        position_id = self._effective_position_id(order, position_id)
        super().submit_order(order, position_id, client_id, params)

    def _effective_position_id(
        self,
        order: Order,
        position_id: PositionId | None,
    ) -> PositionId | None:
        """Resolve the position id to submit an order against.

        Pure decision logic (no ``super()`` / venue side effects) so it is
        unit-testable without a fully-registered NT ``Strategy``. Returns the
        caller's ``position_id`` untouched when one was supplied or when
        auto-minting is disabled; otherwise mints (entry) or resolves
        (reduce-only).
        """
        if position_id is not None or not self.HEDGING_POSITION_IDS:
            return position_id
        if order.is_reduce_only:
            return self._resolve_reduce_only_position_id(order)
        return self._mint_entry_position_id(order)

    # ── position-id minting ───────────────────────────────────────────────────
    def _position_id_prefix(self) -> str:
        """Strategy-owned prefix, without trailing ``-`` (fail-closed if absent)."""
        # Strategies store their config under different attribute names:
        # most use ``self.cfg`` (S3/S4/S5/S8), S6 uses ``self._cfg``, and NT's
        # own ``Strategy.config`` is the last-resort fallback.
        cfg = (
            getattr(self, "cfg", None)
            or getattr(self, "_cfg", None)
            or getattr(self, "config", None)
        )
        prefix = getattr(cfg, "position_id_prefix", None)
        if not prefix:
            raise ValueError(
                "This strategy inherits PrefixedHedgingStrategy but its config "
                "has no non-empty 'position_id_prefix'. A prefix is required so "
                "trades on the shared venue account can be attributed to this "
                "strategy and written to the live_trades ledger. Set "
                "position_id_prefix on the strategy config, or set "
                "HEDGING_POSITION_IDS = False if this is a spot/one-way strategy."
            )
        return prefix.rstrip("-")

    def _ensure_seq_seeded(self) -> None:
        """Seed per-symbol sequence counters from the cache once after (re)start.

        Scans this strategy's open + closed positions for ids matching our
        prefix so a post-restart entry never re-mints a live/used sequence.
        """
        if getattr(self, "_pfx_seq_seeded", False):
            return
        prefix = self._position_id_prefix()
        try:
            seeded = recover_max_position_id_seq(
                self, hedging_position_id_parser(prefix),
            )
        except Exception as exc:  # never block trading on a seeding failure
            self.log.warning(
                "Could not seed position-id sequence from cache "
                f"({exc!r}); starting sequence counters from zero. A restart "
                "collision is possible if a position from before restart is "
                "still open on the same symbol.",
            )
            seeded = {}
        self._pfx_seq: dict[str, int] = dict(seeded)
        self._pfx_seq_seeded = True

    def _mint_entry_position_id(self, order: Order) -> PositionId:
        """Mint ``{PREFIX}-{SYMBOL}-{SEQ}-{LONG|SHORT}`` for an entry order."""
        self._ensure_seq_seeded()
        prefix = self._position_id_prefix()
        symbol = order.instrument_id.symbol.value
        side = PositionSide.LONG if order.side == OrderSide.BUY else PositionSide.SHORT
        self._pfx_seq[symbol] = self._pfx_seq.get(symbol, 0) + 1
        return build_hedging_position_id(prefix, symbol, self._pfx_seq[symbol], side)

    # ── reduce-only resolution ────────────────────────────────────────────────
    def _resolve_reduce_only_position_id(self, order: Order) -> PositionId | None:
        """Resolve a reduce-only order to the single matching open position.

        A reduce-only SELL closes a LONG; a reduce-only BUY closes a SHORT.
        Returns the matching position id when exactly one open position exists
        for the instrument on that side. When zero or many match, returns
        ``None`` (pass-through) with a warning — never denies a safety order.
        """
        want = PositionSide.LONG if order.side == OrderSide.SELL else PositionSide.SHORT
        try:
            # MUST scope to this strategy: on the shared venue account,
            # positions_open() without strategy_id returns EVERY strategy's
            # positions on this instrument, and a lone same-side match from a
            # DIFFERENT strategy would be mis-attached to our reduce order.
            open_positions = self.cache.positions_open(
                instrument_id=order.instrument_id,
                strategy_id=self.id,
            )
        except Exception as exc:
            self.log.warning(
                f"Could not read open positions to route reduce-only order "
                f"{order.client_order_id!r} ({exc!r}); submitting without an "
                "explicit position id.",
            )
            return None
        matches = [p for p in open_positions if p.side == want]
        if len(matches) == 1:
            return matches[0].id
        self.log.warning(
            f"Reduce-only order {order.client_order_id!r} on "
            f"{order.instrument_id} (side {order.side!s}) could not be routed "
            f"to a unique {want!s} position — found {len(matches)} candidates. "
            "Submitting without an explicit position id so the protective exit "
            "is never dropped. NOTE: on a HEDGING account an id-less reduce may "
            "not target the intended long/short leg — a bidirectional strategy "
            "should pass an explicit position_id on close rather than rely on "
            "this fallback.",
        )
        return None
