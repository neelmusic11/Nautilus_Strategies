"""PositionMetadataService — composed-service extraction of PositionMetadataMixin.

Faithful 1:1 extraction of ``strategies/shared/position_metadata_mixin.py``
(RR-W1-001). Stores ONLY strategy-specific metadata keyed by NT ``PositionId``;
NT cache/portfolio remain the canonical source of position existence/state.

Composed form: the strategy holds ``self._pos_meta = PositionMetadataService(
strategy=self, metadata_cls=_S6EntryMetadata)``. The service needs the strategy
reference because the position-query helpers read ``self.cache`` / ``self.portfolio``
/ ``self.id`` (NT base attributes) — parity hazard H6. The metadata class is passed
in to the constructor, replacing the mixin's ``_metadata_class()`` subclass hook
(H4).

Parity-critical invariants preserved exactly:
  * ``get_metadata`` returns the LIVE mutable reference (callers mutate in place) — H2.
  * ``save_state`` serialises under the byte key ``"position_metadata"`` — H3.
  * field-filtered, forward-compatible ``load_state`` (unknown fields dropped).

Because ``fill_handlers.py`` / ``entry_finalize.py`` call ``attach_metadata`` /
``pop_pending_entry_context`` / ``detach_metadata`` on the strategy ``self``
fleet-wide, a migrated strategy keeps thin delegating shims for those methods
(H10) — so the shared modules stay unchanged and the migration is strategy-local.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, fields
from typing import Any

log = logging.getLogger("strategies.shared.position_metadata_mixin")
# NB: keep the mixin's logger name so emitted lines are byte-identical to v1.

_METADATA_SAVE_KEY = "position_metadata"


class PositionMetadataService:
    """Metadata overlay for NT-managed positions, held by composition.

    Mirrors ``PositionMetadataMixin`` method-for-method. ``strategy`` is the
    owning Strategy instance (for ``cache`` / ``portfolio`` / ``id``);
    ``metadata_cls`` is the strategy's per-position metadata dataclass type.
    """

    def __init__(self, strategy: Any, metadata_cls: type) -> None:
        self._s = strategy
        self._metadata_cls = metadata_cls
        # Active metadata: PositionId.value (str) -> EntryMetadata instance
        self._position_metadata: dict[str, Any] = {}
        # Pending entry context: client_order_id.value (str) -> EntryMetadata
        self._pending_entry_ctx: dict[str, Any] = {}
        # Pending exit context: client_order_id.value (str) -> str (symbol)
        self._pending_exit_ctx: dict[str, str] = {}

    # ── Entry/exit context management ────────────────────────────────────
    def register_pending_entry(self, client_order_id_value: str, metadata) -> None:
        self._pending_entry_ctx[client_order_id_value] = metadata

    def register_pending_exit(self, client_order_id_value: str, symbol: str) -> None:
        self._pending_exit_ctx[client_order_id_value] = symbol

    def pop_pending_entry_context(self, client_order_id_value: str):
        return self._pending_entry_ctx.pop(client_order_id_value, None)

    def pop_pending_exit_context(self, client_order_id_value: str) -> str | None:
        return self._pending_exit_ctx.pop(client_order_id_value, None)

    def clear_pending_order(self, client_order_id_value: str) -> None:
        self._pending_entry_ctx.pop(client_order_id_value, None)
        self._pending_exit_ctx.pop(client_order_id_value, None)

    # ── Metadata CRUD ────────────────────────────────────────────────────
    def attach_metadata(self, position_id_value: str, metadata) -> None:
        self._position_metadata[position_id_value] = metadata

    def detach_metadata(self, position_id_value: str):
        return self._position_metadata.pop(position_id_value, None)

    def get_metadata(self, position_id_value: str):
        # Returns the LIVE mutable reference (H2): callers mutate entry_price etc.
        return self._position_metadata.get(position_id_value)

    def has_metadata(self, position_id_value: str) -> bool:
        return position_id_value in self._position_metadata

    @property
    def open_metadata_count(self) -> int:
        return len(self._position_metadata)

    def all_metadata(self) -> dict[str, Any]:
        return dict(self._position_metadata)

    # ── Position queries (delegate to NT cache via the strategy) ─────────
    def open_position_count(self) -> int:
        return len(self._s.cache.positions_open(strategy_id=self._s.id))

    def is_flat_for(self, instrument_id) -> bool:
        return self._s.portfolio.is_flat(instrument_id)

    def get_open_position_for(self, instrument_id):
        positions = self._s.cache.positions_open(
            strategy_id=self._s.id,
            instrument_id=instrument_id,
        )
        return positions[0] if positions else None

    def iter_open_positions(self):
        for pos in self._s.cache.positions_open(strategy_id=self._s.id):
            meta = self._position_metadata.get(pos.id.value)
            yield pos, meta

    # ── State persistence ────────────────────────────────────────────────
    def save_state(self) -> dict[str, bytes]:
        """Mirror of ``_save_metadata_state`` — key ``"position_metadata"`` (H3)."""
        if not self._position_metadata:
            return {}
        serialized = {}
        for pid_value, meta in self._position_metadata.items():
            serialized[pid_value] = asdict(meta)
        payload = json.dumps(serialized, default=str).encode("utf-8")
        return {_METADATA_SAVE_KEY: payload}

    def load_state(self, state: dict[str, bytes]) -> int:
        """Mirror of ``_load_metadata_state`` — field-filtered, forward-compat."""
        raw = state.get(_METADATA_SAVE_KEY)
        if raw is None:
            return 0
        try:
            serialized = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("[metadata mixin] failed to decode saved state: %s", exc)
            return 0
        meta_cls = self._metadata_cls
        meta_fields = {f.name for f in fields(meta_cls)}
        count = 0
        for pid_value, meta_dict in serialized.items():
            filtered = {k: v for k, v in meta_dict.items() if k in meta_fields}
            try:
                meta = meta_cls(**filtered)
                self._position_metadata[pid_value] = meta
                count += 1
            except (TypeError, ValueError) as exc:
                log.warning("[metadata mixin] skipped position %s: %s", pid_value, exc)
        return count

    # ── Recovery helper ──────────────────────────────────────────────────
    def reconcile_metadata_with_cache(self) -> tuple[int, int]:
        cache_positions = self._s.cache.positions_open(strategy_id=self._s.id)
        cache_pids = {pos.id.value for pos in cache_positions}
        meta_pids = set(self._position_metadata.keys())
        stale = meta_pids - cache_pids
        for pid in stale:
            self._position_metadata.pop(pid, None)
            log.info("[metadata mixin] removed stale metadata for %s", pid)
        orphans = cache_pids - meta_pids
        for pid in orphans:
            log.warning(
                "[metadata mixin] position %s is open in cache but has "
                "no metadata -- strategy may need to reconstruct context",
                pid,
            )
        return len(stale), len(orphans)
