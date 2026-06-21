"""
position_metadata_mixin.py -- Metadata overlay keyed by NT PositionId.

RR-W1-001: Replaces shadow position dicts (_open_positions: dict[str, OpenPosition])
across all production strategies. NT cache/portfolio is the canonical truth for
position state (qty, side, pnl, instrument_id). This mixin stores ONLY strategy-
specific metadata (entry_tag, weight, regime, peak_price, etc.) that NT doesn't
track natively.

Design principles:
  1. NT cache is the single source of truth for position existence and state.
  2. Metadata is keyed by PositionId (not symbol string) -- avoids AP-8.
  3. Strategies define their own EntryMetadata dataclass via _metadata_class().
  4. Mixin provides on_save/on_load integration for state persistence.
  5. Entry gating uses self.portfolio.is_flat(iid) -- not shadow dict length.
  6. Position enumeration uses self.cache.positions_open() -- not shadow dict.

NT core references:
  - Position:              model/position.pyx:38
  - PositionEvent:         model/events/position.pyx:42
  - PositionOpened:        model/events/position.pyx:261
  - PositionClosed:        model/events/position.pyx:770
  - cache.positions_open:  cache/cache.pyx:5362
  - portfolio.is_flat:     portfolio/portfolio.pyx:1640
  - Actor.on_save:         common/actor.pyx:205  -> dict[str, bytes]
  - Actor.on_load:         common/actor.pyx:223  -> void

Usage::

    from strategies.shared.position_metadata_mixin import PositionMetadataMixin

    @dataclass
    class MyEntryMetadata:
        entry_tag: str = ""
        peak_price: float = 0.0
        weight: float = 0.0

    class MyStrategy(PositionMetadataMixin, Strategy):
        def _metadata_class(self) -> type:
            return MyEntryMetadata

        def on_position_opened(self, event):
            # Called by NT when a position opens.
            # Attach metadata from pending context.
            ctx = self._pop_pending_entry_context(event)
            if ctx is not None:
                self.attach_metadata(event.position_id, ctx)

        def on_position_closed(self, event):
            # Called by NT when a position closes.
            meta = self.detach_metadata(event.position_id)
            # ... log trade, compute custom pnl, etc.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, fields
from typing import Any

log = logging.getLogger(__name__)

# Sentinel for metadata class type hint
_METADATA_SAVE_KEY = "position_metadata"


@dataclass
class BaseEntryMetadata:
    """Minimal metadata every strategy gets for free.

    Strategies extend this with their own fields by subclassing or by
    defining a completely separate dataclass and returning it from
    _metadata_class().
    """
    entry_tag: str = ""


class PositionMetadataMixin:
    """Metadata overlay for NT-managed positions.

    Provides a thin dict[PositionId, EntryMetadata] keyed by NT PositionId.
    The mixin never queries position state (qty, side, pnl) -- that comes
    from self.cache / self.portfolio. It only stores strategy-specific
    metadata that NT doesn't track.

    Subclasses MUST override _metadata_class() to return their EntryMetadata
    dataclass type.

    Lifecycle:
      1. Strategy submits order, stores pending context via _register_pending_entry()
      2. NT fires on_position_opened -> strategy calls attach_metadata()
      3. Strategy reads metadata via get_metadata() during bar processing
      4. NT fires on_position_closed -> strategy calls detach_metadata()
      5. on_save/on_load serializes metadata dict to/from bytes
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    # ── Subclass hooks ───────────────────────────────────────────────────

    def _metadata_class(self) -> type:
        """Return the dataclass type for per-position metadata.

        Override in each strategy to return strategy-specific metadata.
        Default returns BaseEntryMetadata (entry_tag only).
        """
        return BaseEntryMetadata

    # ── Internal state ───────────────────────────────────────────────────

    def _init_metadata_mixin(self) -> None:
        """Call from strategy __init__ to initialize mixin state.

        We use an explicit init method rather than __init__ to avoid
        MRO conflicts with Strategy.__init__.
        """
        # Active metadata: PositionId.value (str) -> EntryMetadata instance
        self._position_metadata: dict[str, Any] = {}

        # Pending entry context: client_order_id.value (str) -> EntryMetadata
        # Populated when order is submitted, consumed when position opens.
        self._pending_entry_ctx: dict[str, Any] = {}

        # Pending exit context: client_order_id.value (str) -> str (symbol)
        # Tracks which exits are in-flight to prevent duplicates.
        self._pending_exit_ctx: dict[str, str] = {}

    # ── Entry context management ─────────────────────────────────────────

    def register_pending_entry(self, client_order_id_value: str, metadata) -> None:
        """Register metadata for a pending entry order.

        Call this right after self.submit_order(order) with the metadata
        you want attached to the position once it opens.

        Parameters
        ----------
        client_order_id_value : str
            order.client_order_id.value
        metadata : EntryMetadata
            Strategy-specific metadata dataclass instance.
        """
        self._pending_entry_ctx[client_order_id_value] = metadata

    def register_pending_exit(self, client_order_id_value: str, symbol: str) -> None:
        """Register a pending exit order.

        Parameters
        ----------
        client_order_id_value : str
            order.client_order_id.value
        symbol : str
            The symbol being exited.
        """
        self._pending_exit_ctx[client_order_id_value] = symbol

    def pop_pending_entry_context(self, client_order_id_value: str):
        """Pop and return the pending entry metadata for a filled order.

        Returns None if no pending context found (e.g., for exit fills).
        """
        return self._pending_entry_ctx.pop(client_order_id_value, None)

    def pop_pending_exit_context(self, client_order_id_value: str) -> str | None:
        """Pop and return the pending exit symbol for a filled order."""
        return self._pending_exit_ctx.pop(client_order_id_value, None)

    def clear_pending_order(self, client_order_id_value: str) -> None:
        """Clear a pending order from both entry and exit maps.

        Use for canceled/rejected/denied orders that never filled.
        """
        self._pending_entry_ctx.pop(client_order_id_value, None)
        self._pending_exit_ctx.pop(client_order_id_value, None)

    # ── Metadata CRUD ────────────────────────────────────────────────────

    def attach_metadata(self, position_id_value: str, metadata) -> None:
        """Attach metadata to an open position.

        Parameters
        ----------
        position_id_value : str
            position.id.value or event.position_id.value
        metadata : EntryMetadata
            Strategy-specific metadata dataclass instance.
        """
        self._position_metadata[position_id_value] = metadata

    def detach_metadata(self, position_id_value: str):
        """Detach and return metadata for a closing position.

        Returns None if no metadata found.
        """
        return self._position_metadata.pop(position_id_value, None)

    def get_metadata(self, position_id_value: str):
        """Get metadata for an open position (non-destructive).

        Returns None if no metadata found.
        """
        return self._position_metadata.get(position_id_value)

    def has_metadata(self, position_id_value: str) -> bool:
        """Check if metadata exists for a position."""
        return position_id_value in self._position_metadata

    @property
    def open_metadata_count(self) -> int:
        """Number of positions with attached metadata."""
        return len(self._position_metadata)

    def all_metadata(self) -> dict[str, Any]:
        """Return a shallow copy of all position metadata."""
        return dict(self._position_metadata)

    # ── Position queries (delegates to NT cache) ─────────────────────────

    def open_position_count(self) -> int:
        """Count open positions from NT cache (canonical).

        Uses cache.positions_open() which returns list[Position].
        """
        return len(self.cache.positions_open(strategy_id=self.id))

    def is_flat_for(self, instrument_id) -> bool:
        """Check if flat for an instrument via NT portfolio (canonical).

        Replaces: `sym not in self._open_positions`
        """
        return self.portfolio.is_flat(instrument_id)

    def get_open_position_for(self, instrument_id):
        """Get the open position for an instrument from NT cache.

        Returns the first open position or None. For HEDGING mode
        (futures), there may be multiple positions per instrument.
        """
        positions = self.cache.positions_open(
            strategy_id=self.id,
            instrument_id=instrument_id,
        )
        return positions[0] if positions else None

    def iter_open_positions(self):
        """Iterate open positions from NT cache.

        Yields (Position, EntryMetadata | None) tuples.
        """
        for pos in self.cache.positions_open(strategy_id=self.id):
            meta = self._position_metadata.get(pos.id.value)
            yield pos, meta

    # ── State persistence (on_save / on_load integration) ────────────────

    def _save_metadata_state(self) -> dict[str, bytes]:
        """Serialize metadata dict for on_save().

        Returns a dict suitable for merging into the strategy's on_save()
        return value. Keys are strings, values are bytes (JSON-encoded).

        Usage in strategy::

            def on_save(self) -> dict[str, bytes]:
                state = {}
                state.update(self._save_metadata_state())
                # ... add other state ...
                return state
        """
        if not self._position_metadata:
            return {}

        # Serialize each metadata entry to a dict
        serialized = {}
        for pid_value, meta in self._position_metadata.items():
            serialized[pid_value] = asdict(meta)

        payload = json.dumps(serialized, default=str).encode("utf-8")
        return {_METADATA_SAVE_KEY: payload}

    def _load_metadata_state(self, state: dict[str, bytes]) -> int:
        """Deserialize metadata dict from on_load() state.

        Parameters
        ----------
        state : dict[str, bytes]
            The state dict from on_load().

        Returns
        -------
        int
            Number of metadata entries restored.

        Usage in strategy::

            def on_load(self, state: dict[str, bytes]) -> None:
                count = self._load_metadata_state(state)
                log.info(f"Restored {count} position metadata entries")
        """
        raw = state.get(_METADATA_SAVE_KEY)
        if raw is None:
            return 0

        try:
            serialized = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("[metadata mixin] failed to decode saved state: %s", exc)
            return 0

        meta_cls = self._metadata_class()
        meta_fields = {f.name for f in fields(meta_cls)}
        count = 0

        for pid_value, meta_dict in serialized.items():
            # Filter to only known fields (forward compat for schema changes)
            filtered = {k: v for k, v in meta_dict.items() if k in meta_fields}
            try:
                meta = meta_cls(**filtered)
                self._position_metadata[pid_value] = meta
                count += 1
            except (TypeError, ValueError) as exc:
                log.warning(
                    "[metadata mixin] skipped position %s: %s", pid_value, exc
                )

        return count

    # ── Recovery helper ──────────────────────────────────────────────────

    def reconcile_metadata_with_cache(self) -> tuple[int, int]:
        """Reconcile metadata dict against NT cache positions.

        Removes metadata entries for positions that are no longer open
        in NT cache (stale). Logs positions that are open in cache but
        have no metadata (orphans -- may need re-attachment).

        Returns
        -------
        tuple[int, int]
            (stale_removed, orphan_count)
        """
        cache_positions = self.cache.positions_open(strategy_id=self.id)
        cache_pids = {pos.id.value for pos in cache_positions}
        meta_pids = set(self._position_metadata.keys())

        # Remove stale metadata (position closed but metadata lingered)
        stale = meta_pids - cache_pids
        for pid in stale:
            self._position_metadata.pop(pid, None)
            log.info("[metadata mixin] removed stale metadata for %s", pid)

        # Log orphan positions (open in cache but no metadata)
        orphans = cache_pids - meta_pids
        for pid in orphans:
            log.warning(
                "[metadata mixin] position %s is open in cache but has "
                "no metadata -- strategy may need to reconstruct context",
                pid,
            )

        return len(stale), len(orphans)
