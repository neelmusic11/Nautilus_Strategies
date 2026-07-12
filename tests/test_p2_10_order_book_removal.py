"""T-P2-10 — order_book_snapshots removal guard (NS side).

The `on_order_book_deltas` handler + its `_upsert_order_book_snapshot` writer +
the `_book_snapshot_ns` / `_book_last_push_ns` throttle state + the
`book_snapshot_interval_ms` config field were DEAD CODE: the actor never calls
`subscribe_order_book_deltas` (grep-verified across NS), so nautilus never
invokes the handler and the table stayed empty since inception. T-P2-10 removes
all of it (NT-V3 alembic 007 drops the table). This guard fences against
re-introduction and proves the symbols are gone.

Run in the nautilus runner image (imports nautilus_trader):
    docker run --rm -v $PWD:/work -w /work -e PYTHONPATH=/work \
        --entrypoint python nt-v3-nautilus-runner-test:latest \
        -m pytest tests/test_p2_10_order_book_removal.py -q
"""
from __future__ import annotations

import inspect


def test_dead_order_book_handler_and_writer_removed():
    from strategies.shared.nui_bridge_actor import NUIBridgeActor
    # on_order_book_deltas is a nautilus Actor base-class hook (a no-op unless
    # subscribed). We deleted OUR override — the inherited base hook remains
    # (hasattr stays True via the base), so assert our override is gone from the
    # subclass __dict__, not that the name is absent entirely.
    assert "on_order_book_deltas" not in NUIBridgeActor.__dict__, (
        "the NUIBridgeActor override of on_order_book_deltas must be removed "
        "(dead — the actor never subscribes to order-book deltas)."
    )
    # _upsert_order_book_snapshot is our private helper (no base equivalent).
    assert "_upsert_order_book_snapshot" not in NUIBridgeActor.__dict__, (
        "_upsert_order_book_snapshot must be removed with its dead caller."
    )
    assert not hasattr(NUIBridgeActor, "_upsert_order_book_snapshot"), (
        "_upsert_order_book_snapshot must not resolve anywhere (not a base method)."
    )


def test_book_snapshot_config_field_removed():
    """The now-unused config field must be gone (its only reader was the throttle
    state in __init__, removed with the handler)."""
    import strategies.shared.nui_bridge_actor as mod
    src = inspect.getsource(mod)
    assert "book_snapshot_interval_ms" not in src, (
        "book_snapshot_interval_ms config field must be removed (dead — only read "
        "to build the deleted _book_snapshot_ns throttle)."
    )
    assert "_book_last_push_ns" not in src and "_book_snapshot_ns" not in src, (
        "the order-book throttle state must be removed with the dead handler."
    )


def test_config_constructs_without_book_field():
    """NUIBridgeConfig is frozen + forbid_unknown_fields — prove it still builds
    after the field removal (a stray kwarg would hard-crash at boot, but no config
    sets book_snapshot_interval_ms; this fences the construction path itself)."""
    from strategies.shared.nui_bridge_actor import NUIBridgeConfig
    cfg = NUIBridgeConfig(strategy_id="t-p2-10-test")
    assert not hasattr(cfg, "book_snapshot_interval_ms")
