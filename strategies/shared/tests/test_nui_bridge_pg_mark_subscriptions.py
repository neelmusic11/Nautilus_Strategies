from __future__ import annotations

import inspect

from strategies.shared.nui_bridge_actor import NUIBridgeActor

def test_seed_mark_subscriptions_pg_scan_not_gated_by_empty_cache():
    """A non-empty NT cache must not suppress PG-open mark subscriptions.

    Live failure: S3/S8 had one bridge-cache position each, so the old code
    skipped the PG fallback entirely and left the remaining PG-open rows with
    no bridge mark/uPnL updates.
    """
    src = inspect.getsource(NUIBridgeActor._seed_mark_price_subscriptions)

    assert "if not seen_iids and self._pg_available" not in src
    assert "supplemental_pg_subs" in src
