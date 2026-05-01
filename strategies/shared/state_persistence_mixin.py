"""RR-W1-005: StatePersistenceMixin — standardized on_save/on_load framework.

Provides a thin envelope around NT's on_save/on_load dict[str, bytes]
contract with schema versioning, key validation, corruption detection,
and integration with PositionMetadataMixin.

Each strategy overrides two hooks:
  - _serialize_custom_state() -> dict[str, bytes]   (what to save)
  - _deserialize_custom_state(state, version)        (how to restore)

The mixin handles the rest: schema version tag, key validation,
metadata mixin integration, and deterministic JSON encoding.

Design principles:
  1. Strategies declare their schema version and allowed keys.
  2. on_save produces deterministic output (sorted JSON keys).
  3. on_load validates keys (fail-closed) and schema version.
  4. PositionMetadataMixin integration is automatic if the strategy
     inherits from both mixins.
  5. Strategy-specific serialization stays in strategy code — the
     mixin doesn't know about OpenPosition, entry_price, etc.

Usage::

    class MyStrategy(StatePersistenceMixin, PositionMetadataMixin, Strategy):

        def _schema_version(self) -> int:
            return 2

        def _allowed_state_keys(self) -> frozenset[str]:
            return frozenset({
                "equity_snapshot", "pid_sequence", "entered_this_month",
            })

        def _serialize_custom_state(self) -> dict[str, bytes]:
            return {
                "equity_snapshot": str(self._equity).encode(),
            }

        def _deserialize_custom_state(
            self, state: dict[str, bytes], schema_version: int,
        ) -> None:
            raw = state.get("equity_snapshot")
            if raw:
                self._equity = float(raw.decode())

NT core references:
  - Actor.on_save:  common/actor.pyx:205 -> dict[str, bytes]
  - Actor.on_load:  common/actor.pyx:223 -> void
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

log = logging.getLogger(__name__)

# Reserved keys managed by the mixin — strategies must not use these.
_MIXIN_RESERVED_KEYS = frozenset({
    "state_schema_version",
    "position_metadata",
    "state_checksum",
})


class StatePersistenceMixin:
    """Standardized on_save/on_load envelope for NT strategies.

    Subclasses MUST override:
      - _schema_version() -> int
      - _allowed_state_keys() -> frozenset[str]
      - _serialize_custom_state() -> dict[str, bytes]
      - _deserialize_custom_state(state, schema_version) -> None

    The mixin provides on_save() and on_load() which call the hooks
    and handle schema versioning, key validation, and metadata integration.
    """

    # ── Subclass hooks ───────────────────────────────────────────────────

    def _schema_version(self) -> int:
        """Return the current state schema version.

        Bump this when you add/remove/rename persisted fields.
        on_load receives the stored version so it can migrate.
        """
        return 1

    def _allowed_state_keys(self) -> frozenset[str]:
        """Return the set of valid custom state key names.

        Used for fail-closed validation on load. Does NOT need to
        include the mixin-reserved keys (state_schema_version,
        position_metadata, state_checksum).
        """
        return frozenset()

    def _serialize_custom_state(self) -> dict[str, bytes]:
        """Serialize strategy-specific fields for persistence.

        Called from on_save(). Return a dict of string keys to bytes
        values. For complex types, use json.dumps(...).encode().

        The mixin adds schema_version, metadata, and checksum
        automatically — do not include those in your return value.
        """
        return {}

    def _deserialize_custom_state(
        self,
        state: dict[str, bytes],
        schema_version: int,
    ) -> None:
        """Deserialize strategy-specific fields from loaded state.

        Called from on_load() after schema version and key validation.
        Use schema_version to handle migration (e.g., rename/remove fields).
        Extract values from state using state.get(key) and decode.
        """

    def _accepted_schema_versions(self) -> set[int]:
        """Return the set of schema versions this strategy can load.

        Default: current version and one version back.
        Override if you need wider backward compatibility.
        """
        current = self._schema_version()
        return {current, current - 1} if current > 1 else {current}

    def _on_load_schema_mismatch(self, stored_version: int) -> None:
        """Called when stored version is outside accepted range.

        Default: log warning and skip restore. Override for custom
        handling (e.g., raise RuntimeError for fail-closed).
        """
        log.warning(
            "[state_persistence] Schema version %d not in accepted set %s — "
            "skipping state restore (strategy: %s)",
            stored_version,
            self._accepted_schema_versions(),
            type(self).__name__,
        )

    # ── on_save implementation ───────────────────────────────────────────

    def on_save(self) -> dict[str, bytes]:
        """Persist strategy state with schema versioning and checksum.

        Composes: schema version + custom fields + metadata mixin + checksum.
        """
        state: dict[str, bytes] = {
            "state_schema_version": str(self._schema_version()).encode(),
        }

        # Strategy-specific fields
        custom = self._serialize_custom_state()
        state.update(custom)

        # PositionMetadataMixin integration
        if hasattr(self, "_save_metadata_state"):
            state.update(self._save_metadata_state())

        # Integrity checksum (sha256 of sorted key-value pairs, excl checksum itself)
        state["state_checksum"] = _compute_checksum(state)

        return state

    # ── on_load implementation ───────────────────────────────────────────

    def on_load(self, state: dict[str, bytes]) -> None:
        """Restore strategy state with validation and corruption detection."""
        if not state:
            return

        # 1. Parse schema version
        version_raw = state.get("state_schema_version")
        if version_raw is None:
            log.warning(
                "[state_persistence] Missing schema version in saved state — "
                "skipping restore (strategy: %s)",
                type(self).__name__,
            )
            return

        try:
            stored_version = int(version_raw.decode())
        except (ValueError, UnicodeDecodeError):
            log.warning(
                "[state_persistence] Unparseable schema version — skipping restore"
            )
            return

        # 2. Check version compatibility
        if stored_version not in self._accepted_schema_versions():
            self._on_load_schema_mismatch(stored_version)
            return

        # 3. Validate checksum (if present — old v1 states may lack it)
        stored_checksum = state.get("state_checksum")
        if stored_checksum is not None:
            expected = _compute_checksum(
                {k: v for k, v in state.items() if k != "state_checksum"}
            )
            if stored_checksum != expected:
                log.warning(
                    "[state_persistence] Checksum mismatch — saved state may be "
                    "corrupt. Expected %s, got %s. Skipping restore.",
                    expected.decode()[:16],
                    stored_checksum.decode()[:16],
                )
                return

        # 4. Validate keys (fail-closed)
        all_allowed = self._allowed_state_keys() | _MIXIN_RESERVED_KEYS
        unknown = set(state.keys()) - all_allowed
        if unknown:
            log.warning(
                "[state_persistence] Unknown keys in saved state: %s — "
                "skipping restore (strategy: %s)",
                sorted(unknown),
                type(self).__name__,
            )
            return

        # 5. Deserialize custom fields
        self._deserialize_custom_state(state, stored_version)

        # 6. Restore position metadata (PositionMetadataMixin integration)
        if hasattr(self, "_load_metadata_state"):
            meta_count = self._load_metadata_state(state)
            if meta_count:
                log.info(
                    "[state_persistence] Restored %d position metadata entries "
                    "(schema v%d)",
                    meta_count,
                    stored_version,
                )

    # ── JSON helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _encode_json(obj: Any) -> bytes:
        """Encode a Python object to deterministic JSON bytes.

        Keys are sorted. Datetimes and Decimals are converted to strings.
        """
        return json.dumps(obj, sort_keys=True, default=str).encode("utf-8")

    @staticmethod
    def _decode_json(raw: bytes) -> Any:
        """Decode JSON bytes to a Python object. Returns None on failure."""
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("[state_persistence] JSON decode failed: %s", exc)
            return None


def _compute_checksum(state: dict[str, bytes]) -> bytes:
    """Compute SHA-256 checksum of sorted state key-value pairs."""
    h = hashlib.sha256()
    for key in sorted(state.keys()):
        h.update(key.encode("utf-8"))
        h.update(state[key])
    return h.hexdigest().encode("utf-8")
