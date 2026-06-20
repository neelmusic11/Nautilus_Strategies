"""
entry_metadata.py -- Canonical (live) home for the BaseEntryMetadata dataclass.

BP-004 (v1 mixin retirement): ``BaseEntryMetadata`` was historically defined
inside ``strategies/shared/position_metadata_mixin.py``. That v1 mixin module
was RETIRED to ``Nautilus_Strategies/retired/`` (the migrated fleet uses
``strategies/shared/services/`` + the forwarder mixins instead). The migrated
strategies (S3/S8 + the demo parity fixture) still use this minimal metadata
dataclass, so it is hoisted here into a live, non-deprecated module.

Note: the retired ``position_metadata_mixin`` keeps its OWN inline copy of
``BaseEntryMetadata`` (it was moved verbatim, off the live import path). So the
retired class object and this live one are DISTINCT classes. That is safe at
runtime because position metadata is (de)serialised by FIELD VALUES
(``dataclasses.asdict`` / ``fields`` in PositionMetadataService.on_save/on_load),
never by class identity, pickle, or ``__qualname__`` -- and the fields here
match the original exactly (``entry_tag: str = ""``). The retired copy is only
referenced by retired (off-CI) code, never compared against this one at runtime.

This module is intentionally dependency-free (stdlib only) so importing it can
never create an import cycle or pull in the services package.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BaseEntryMetadata:
    """Minimal metadata every strategy gets for free.

    Strategies extend this with their own fields by subclassing or by
    defining a completely separate dataclass and returning it from
    _metadata_class().
    """
    entry_tag: str = ""
