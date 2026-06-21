"""Unit tests for strategies/shared/log_truth.py (WS-2.1 Stage 3b).

Validates the rule (a) ownership-marker check, the (logical, direction)
extraction, the rule (b) PG-driven log-truth fetch, and the combined
admit_cache_position gate. Mirrors the bridge L3 admission logic.
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared.log_truth import (  # noqa: E402
    STRATEGY_PREFIX_TOKENS,
    admit_cache_position,
    fetch_log_truth_keys,
    is_strategy_owned_position,
    position_sym_dir,
)


def _pos(id_value: str, sym_value: str = "DOGEUSDT-PERP", side: str = "LONG"):
    return SimpleNamespace(
        id=SimpleNamespace(value=id_value),
        instrument_id=SimpleNamespace(
            value=f"{sym_value}.BINANCE",
            symbol=SimpleNamespace(value=sym_value),
        ),
        side=side,
    )


# ── is_strategy_owned_position ─────────────────────────────────────────────


def test_is_owned_atv11_prefix_match():
    assert is_strategy_owned_position(_pos("ATV11-DOGE-1-LONG")) is True


def test_is_owned_newstrategy_substring_match():
    pos = _pos("AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_external_suffix_match():
    pos = _pos("AXLUSDT.BINANCE-EXTERNAL", sym_value="AXLUSDT")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_vision_substring_match():
    pos = _pos("BTCUSDT-PERP.BINANCE-VisionDonchianV1Strategy-000")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_adaptive_substring_match():
    pos = _pos("DOGEUSDT-PERP.BINANCE-AdaptiveTrendV11Strategy-000")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_s8_elliot_prefix_match():
    """2026-06-21 S8 incident regression. S8's position_id_prefix is
    'S8-ELLIOT-' (config + ElliotV5HO_5m_NT). It was missing from
    STRATEGY_PREFIX_TOKENS, so S8's OWN positions were classified
    not-owned -> mislabelled cross_strategy_orphan by the bridge orphan-close
    pass -> phantom-closed in PG and dropped from the kill-switch. This MUST
    return True. (The NT-internal-id token 'ELLIOTV5HO' does not match the
    truncated 'S8-ELLIOT-' venue PositionId, so a dedicated token is required.)"""
    pos = _pos("S8-ELLIOT-LAUSDT-PERP-1-LONG", sym_value="LAUSDT-PERP")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_s3_machete_prefix_match():
    """S3's position_id_prefix is 'S3-MACHETE-' (config + MacheteV8b_NT). Same
    latent omission as S8; added in the same fix so S3 is correct when it
    returns to live trading."""
    pos = _pos("S3-MACHETE-BTCUSDT-PERP-1-LONG", sym_value="BTCUSDT-PERP")
    assert is_strategy_owned_position(pos) is True


def test_is_owned_netting_default_long_rejected():
    """The exact attack surface: NETTING-default `<INSTRUMENT>-LONG`.
    Must NOT be classified as owned."""
    pos = _pos("DOGEUSDT-PERP.BINANCE-LONG")
    assert is_strategy_owned_position(pos) is False


def test_is_owned_netting_default_short_rejected():
    pos = _pos("DOGEUSDT-PERP.BINANCE-SHORT", side="SHORT")
    assert is_strategy_owned_position(pos) is False


def test_is_owned_empty_id_rejected():
    pos = SimpleNamespace(id=SimpleNamespace(value=""), side="LONG")
    assert is_strategy_owned_position(pos) is False


def test_is_owned_missing_id_rejected():
    pos = SimpleNamespace(side="LONG")
    assert is_strategy_owned_position(pos) is False


def test_is_owned_case_insensitive():
    """Substring match must be case-insensitive."""
    pos = _pos("aaveusdt.binance-newstrategy4dcactl_ntstrategy-000")
    assert is_strategy_owned_position(pos) is True


# ── position_sym_dir ──────────────────────────────────────────────────────


def test_sym_dir_strips_usdt_suffix():
    pos = _pos("X", sym_value="AAVEUSDT", side="LONG")
    assert position_sym_dir(pos) == ("AAVE", "long")


def test_sym_dir_short_side():
    pos = _pos("X", sym_value="ETHUSDT", side="SHORT")
    assert position_sym_dir(pos) == ("ETH", "short")


def test_sym_dir_perp_keeps_perp_suffix():
    """`-PERP` is part of the symbol; only USDT trailing is stripped."""
    pos = _pos("X", sym_value="DOGEUSDT-PERP", side="LONG")
    assert position_sym_dir(pos) == ("DOGEUSDT-PERP", "long")


# ── fetch_log_truth_keys ──────────────────────────────────────────────────


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.last_sql = None
        self.last_params = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.last_sql = sql
        self.last_params = params

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows
        # Track tx-lifecycle calls so tests can assert the connection is
        # not left in `idle in transaction` after a read (incident
        # 2026-05-16: 8.5d-old idle-in-tx sessions from s1_vd starved
        # the Phase 2 NEW-1 migration for 4h).
        self.commit_calls = 0
        self.rollback_calls = 0

    def cursor(self):
        return _FakeCursor(self._rows)

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1


class _FakePg:
    def __init__(self, rows, connected=True):
        self.connected = connected
        self._conn = _FakeConn(rows)


def test_fetch_keys_returns_open_set():
    pg = _FakePg([("AAVE", 1), ("DOGE", -1)])
    keys = fetch_log_truth_keys(pg, "ns4dca_ctl_binance_nt")
    assert keys == {("AAVE", "long"), ("DOGE", "short")}


def test_fetch_keys_empty_for_disconnected_pg():
    pg = _FakePg([("AAVE", 1)], connected=False)
    assert fetch_log_truth_keys(pg, "ns4dca") == set()


def test_fetch_keys_empty_for_none_pg():
    assert fetch_log_truth_keys(None, "ns4dca") == set()


def test_fetch_keys_empty_for_blank_strategy_id():
    pg = _FakePg([("AAVE", 1)])
    assert fetch_log_truth_keys(pg, "") == set()


def test_fetch_keys_swallows_query_errors():
    """fetch_log_truth_keys must NEVER raise — strategies need to keep
    running even if PG hiccups."""
    class _BoomConn:
        def cursor(self):
            raise RuntimeError("simulated PG hiccup")
        def rollback(self):
            pass
    pg = SimpleNamespace(connected=True, _conn=_BoomConn())
    assert fetch_log_truth_keys(pg, "ns4dca") == set()


def test_fetch_keys_releases_tx_on_success_path():
    """REGRESSION (incident 2026-05-16): fetch_log_truth_keys must
    release the connection's implicit transaction (commit or rollback)
    on the success path. Without this, psycopg2 leaves the conn in
    `idle in transaction` state (PgTradeWriter sets `autocommit=False`
    at nui/sdk/pg_trade_writer.py:113), which accumulates
    AccessShareLocks on live_trades and silently starves future DDL.

    Production fingerprint: two s1_vd strategy containers held the tx
    open for 8.5 days, blocking the Phase 2 NEW-1 migration (CREATE
    UNIQUE INDEX uniq_live_trades_open) for 4h, with manager healthz
    failing every 5s on lock-timeout."""
    pg = _FakePg([("AAVE", 1), ("DOGE", -1)])

    keys = fetch_log_truth_keys(pg, "ns4dca_ctl_binance_nt")

    assert keys == {("AAVE", "long"), ("DOGE", "short")}, (
        "function must continue to return correct results"
    )
    conn = pg._conn
    total_releases = conn.commit_calls + conn.rollback_calls
    assert total_releases >= 1, (
        "After fetch_log_truth_keys returns, the conn's implicit tx "
        "must be released (commit or rollback). Either is acceptable "
        "for a read-only query. Got commit_calls=%d rollback_calls=%d "
        "— a missing release is the 2026-05-16 8.5d-idle-in-tx bug."
        % (conn.commit_calls, conn.rollback_calls)
    )


def test_fetch_keys_releases_tx_on_exception_path():
    """Same release guarantee on the failure path. The existing
    exception handler already rolls back (good); this test pins that
    behavior so a future edit can't accidentally drop the rollback."""
    class _RaisingCursor:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, params):
            raise RuntimeError("simulated query-time failure")
        def fetchall(self):
            return []

    class _RaisingConn:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0
        def cursor(self):
            return _RaisingCursor()
        def commit(self):
            self.commit_calls += 1
        def rollback(self):
            self.rollback_calls += 1

    conn = _RaisingConn()
    pg = SimpleNamespace(connected=True, _conn=conn)

    keys = fetch_log_truth_keys(pg, "ns4dca_ctl_binance_nt")

    assert keys == set(), "exception path must return empty set"
    total_releases = conn.commit_calls + conn.rollback_calls
    assert total_releases >= 1, (
        "Exception path must also release the tx. Got commit_calls=%d "
        "rollback_calls=%d." % (conn.commit_calls, conn.rollback_calls)
    )


# ── admit_cache_position (combined gate) ───────────────────────────────────


def test_admit_rule_a_passes_independently_of_log():
    """Strategy-prefix id is admitted even when log is empty."""
    pos = _pos("ATV11-DOGE-1-LONG")
    assert admit_cache_position(pos, log_truth_keys=set()) is True


def test_admit_rule_b_passes_for_netting_default_with_log_match():
    """Post-restart rediscovery: cache id is NETTING-default but log row
    exists for THIS strategy — must admit."""
    pos = _pos("DOGEUSDT-PERP.BINANCE-LONG", sym_value="DOGEUSDT-PERP")
    keys = {("DOGEUSDT-PERP", "long")}
    assert admit_cache_position(pos, log_truth_keys=keys) is True


def test_admit_rejects_netting_default_without_log():
    """The DOGE-PERP cross-strategy phantom: rule (a) AND rule (b) both
    fail — must reject."""
    pos = _pos("DOGEUSDT-PERP.BINANCE-LONG", sym_value="DOGEUSDT-PERP")
    assert admit_cache_position(pos, log_truth_keys=set()) is False


def test_admit_rejects_netting_default_with_only_other_strategy_log():
    """Belt-and-suspenders: even if some OTHER (sym, dir) is in the log,
    a phantom whose key is not in the log must still be rejected."""
    pos = _pos("DOGEUSDT-PERP.BINANCE-LONG", sym_value="DOGEUSDT-PERP")
    keys = {("AAVE", "long"), ("BTC", "long")}  # log has these, not DOGE-PERP
    assert admit_cache_position(pos, log_truth_keys=keys) is False


def test_admit_external_suffix_via_rule_a_no_log_needed():
    """ns4dca's 5 -EXTERNAL spot positions: rule (a) admits without PG."""
    pos = _pos("AXLUSDT.BINANCE-EXTERNAL", sym_value="AXLUSDT")
    assert admit_cache_position(pos, log_truth_keys=set()) is True


def test_admit_short_direction_log_match():
    pos = _pos("ETHUSDT-PERP.BINANCE-SHORT", sym_value="ETHUSDT-PERP", side="SHORT")
    keys = {("ETHUSDT-PERP", "short")}
    assert admit_cache_position(pos, log_truth_keys=keys) is True


def test_admit_short_direction_log_match_against_long_log_rejects():
    """Direction must match exactly — long log entry doesn't admit short cache."""
    pos = _pos("ETHUSDT-PERP.BINANCE-SHORT", sym_value="ETHUSDT-PERP", side="SHORT")
    keys = {("ETHUSDT-PERP", "long")}  # only LONG in log
    assert admit_cache_position(pos, log_truth_keys=keys) is False


# ── Token set integrity (regression guard) ─────────────────────────────────


def test_strategy_prefix_tokens_includes_all_live_fleet_markers():
    """Lock the production token set: any future addition must be intentional.
    If you're adding a new strategy, also add its prefix to the bridge's
    nui_bridge_actor._STRATEGY_PREFIX_TOKENS to keep L3 and L4 aligned."""
    assert "ATV11-" in STRATEGY_PREFIX_TOKENS
    assert "S1-" in STRATEGY_PREFIX_TOKENS
    assert "S1V12-" in STRATEGY_PREFIX_TOKENS
    assert "NS4DCA-" in STRATEGY_PREFIX_TOKENS
    assert "NEWSTRATEGY" in STRATEGY_PREFIX_TOKENS
    assert "VISION" in STRATEGY_PREFIX_TOKENS
    assert "ADAPTIVE" in STRATEGY_PREFIX_TOKENS
    assert "-EXTERNAL" in STRATEGY_PREFIX_TOKENS
    # Every live strategy's position_id_prefix MUST be a token, else its OWN
    # positions are mislabelled cross_strategy_orphan (2026-06-21 S8 incident).
    # These four are the slot ports' venue PositionId prefixes.
    assert "S4-RALLI-" in STRATEGY_PREFIX_TOKENS
    assert "S5-E5HO30-" in STRATEGY_PREFIX_TOKENS
    assert "S8-ELLIOT-" in STRATEGY_PREFIX_TOKENS    # was missing -> the bug
    assert "S3-MACHETE-" in STRATEGY_PREFIX_TOKENS   # was missing (S3 held)


def test_pg_fail_closed_semantics_no_keys_admits_only_rule_a():
    """Audit H3: when PG is unavailable, fetch_log_truth_keys returns
    set(). Combined with admit_cache_position, that means rule (b) admits
    nothing. NETTING-default cache positions are rejected; only
    rule-(a)-passing (own-prefix) positions are admitted.

    This locks in the PG-FAIL-CLOSED semantics so a future refactor
    cannot silently flip to fail-open behavior (which would re-introduce
    cross-strategy phantom risk during PG outages)."""
    netting_default_pos = _pos("DOGEUSDT-PERP.BINANCE-LONG", sym_value="DOGEUSDT-PERP")
    own_pos = _pos("ATV11-DOGE-1-LONG")

    # Simulate PG outage: empty key set
    keys_during_outage: set[tuple[str, str]] = set()

    assert admit_cache_position(netting_default_pos, keys_during_outage) is False, (
        "PG fail-closed: NETTING-default position must be REJECTED when PG "
        "is down (would otherwise re-introduce cross-strategy phantom risk)"
    )
    assert admit_cache_position(own_pos, keys_during_outage) is True, (
        "PG fail-closed: rule (a) own-prefix positions must STILL be admitted "
        "during PG outage so the strategy can manage its own positions"
    )


def test_pg_fetch_failure_returns_empty_not_none():
    """Audit H3 invariant: fetch_log_truth_keys must NEVER return None
    or raise. Strategy code unconditionally calls admit_cache_position(
    pos, log_keys) and would TypeError on None. The contract is
    'always returns a set, possibly empty'."""
    # Various failure modes
    assert fetch_log_truth_keys(None, "x") == set()
    assert fetch_log_truth_keys(None, "") == set()
    assert isinstance(fetch_log_truth_keys(None, "x"), set)


def test_strategy_prefix_tokens_imported_by_bridge_not_duplicated():
    """L3 (bridge) and L4 (strategy log_truth) must use the SAME ownership
    token set. Pre-fix the bridge had its own copy and a brittle text-grep
    sync test caught drift after the fact. Post-fix the bridge imports
    `STRATEGY_PREFIX_TOKENS` from log_truth so duplication is impossible.

    This test verifies the import lives in nui_bridge_actor.py and the
    file does NOT contain a redefinition of the tokens (a future revert
    that re-introduced a local copy would fail this check)."""
    src = (REPO_ROOT / "strategies" / "shared" / "nui_bridge_actor.py").read_text()
    # MUST import the canonical set
    assert "from strategies.shared.log_truth import STRATEGY_PREFIX_TOKENS" in src, (
        "nui_bridge_actor.py MUST import STRATEGY_PREFIX_TOKENS from "
        "strategies.shared.log_truth -- this is the canonical source. "
        "A future change that drops the import would re-introduce drift "
        "between L3 (bridge) and L4 (strategy filters). See "
        "docs/RECONCILIATION_ARCHITECTURE.md section 13."
    )
    # MUST NOT redefine the tokens locally as a tuple/list/set/frozenset
    # (drift hazard). This is a heuristic pattern-match -- any future
    # local definition would be caught by the absence of the canonical
    # tokens (since they're now under one of the markers in log_truth).
    for redefinition_marker in (
        '"ATV11-",\n            "S1-",',
        '"ATV11-", "S1-"',
    ):
        assert redefinition_marker not in src, (
            f"nui_bridge_actor.py appears to contain a LOCAL redefinition "
            f"of STRATEGY_PREFIX_TOKENS (matched pattern {redefinition_marker!r}). "
            f"Use the canonical import from strategies.shared.log_truth instead."
        )
