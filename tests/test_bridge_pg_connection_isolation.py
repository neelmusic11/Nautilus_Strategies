"""Bridge PG connection thread-safety (2026-06-21 fleet lock-contention incident).

NautilusTrader dispatches the NUIBridgeActor's two PG write paths on DIFFERENT OS
threads: data/event handlers (on_quote_tick / order+position events) run inline on
the asyncio event-loop thread, while ``clock.set_timer`` callbacks (recon,
command-poll) run on NT-core's multi-threaded Tokio runtime (verified in NT-core
source: crates/common/src/live/timer.rs:192,220-293). They are serialised only by
the GIL — which psycopg2 RELEASES during blocking socket I/O — so two of these
methods could use the single non-thread-safe ``self._pg_conn`` at the same moment.
The recon path toggles that connection's ``autocommit`` flag, so a concurrent tick
write could land inside recon's open transaction -> stuck ``idle in transaction``
holding ``quote_snapshots`` locks -> fleet-wide lock-timeout cascade ->
``cursor already closed`` -> reconciliation failure -> external/unmanaged spam.

The fix makes ``self._pg_conn`` a thread-safe ``_LockedPgConn`` wrapper around the
raw psycopg2 connection + a re-entrant ``_pg_lock``, so every existing
``self._pg_conn.cursor()/.commit()/.autocommit=`` call serialises with NO call-site
changes; and each recon transaction holds ``_pg_lock`` across its whole
multi-statement ``autocommit=False`` block so no concurrent write can land inside it.

  1. Behavioural concurrency: ``_LockedPgConn.cursor()`` holds the lock for its whole
     block, so a second thread's cursor blocks until release (no cursor opens on the
     connection mid-transaction). autocommit/commit/rollback/close are lock-guarded;
     attrs delegate to the raw conn; the RLock lets the recon path nest cursors.
  2. Structural regression: ``_pg_conn`` is wrapped in the proxy by ``_connect_pg``;
     the 3 recon autocommit-transaction blocks each acquire AND release the lock
     (balanced); imports present. A future edit that drops the wrapper or unbalances
     the lock fails immediately.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

import pytest

SHARED = Path(__file__).resolve().parents[1] / "strategies" / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

SRC = (SHARED / "nui_bridge_actor.py").read_text(encoding="utf-8")


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.closed = False

    def execute(self, *a, **k):
        self._conn.ops.append("execute")

    def close(self):
        self.closed = True


class _FakeRaw:
    def __init__(self):
        self.autocommit = True
        self.ops = []
        self.closed = 0

    def cursor(self, *a, **k):
        self.ops.append("cursor")
        return _FakeCursor(self)

    def commit(self):
        self.ops.append("commit")

    def rollback(self):
        self.ops.append("rollback")

    def close(self):
        self.closed += 1


def _mod():
    import nui_bridge_actor as m
    return m


# ── 1. behavioural ─────────────────────────────────────────────────────────


def test_proxy_cursor_serialises_against_a_held_recon_section():
    """While thread A holds _pg_lock (a recon transaction), thread B's proxy cursor
    MUST NOT open until A releases — no tick write executes on the connection inside
    recon's open transaction."""
    m = _mod()
    lock = threading.RLock()
    conn = m._LockedPgConn(lock, _FakeRaw())

    b_opened, a_released = [], []
    a_holding, release_a = threading.Event(), threading.Event()

    def thread_a():  # the recon path: hold the lock across a "transaction"
        lock.acquire()
        try:
            a_holding.set()
            release_a.wait(2.0)
        finally:
            a_released.append(time.monotonic())
            lock.release()

    def thread_b():
        a_holding.wait(2.0)
        with conn.cursor() as cur:  # must BLOCK until A releases
            b_opened.append(time.monotonic())
            cur.execute("SELECT 1")

    ta, tb = threading.Thread(target=thread_a), threading.Thread(target=thread_b)
    ta.start(); tb.start()
    a_holding.wait(2.0)
    time.sleep(0.2)
    assert not b_opened, "proxy cursor opened while recon held the lock (race!)"
    release_a.set()
    ta.join(2.0); tb.join(2.0)
    assert b_opened and b_opened[0] >= a_released[0]


def test_proxy_lock_is_reentrant_so_recon_can_nest_cursors():
    """Recon acquires _pg_lock then opens cursors via the proxy (re-acquires). A
    plain Lock would deadlock; the fix uses RLock."""
    m = _mod()
    lock = threading.RLock()
    raw = _FakeRaw()
    conn = m._LockedPgConn(lock, raw)
    lock.acquire()  # recon holds it
    try:
        with conn.cursor() as cur:  # nested acquire — must not deadlock
            cur.execute("x")
        assert raw.ops[-2:] == ["cursor", "execute"]
    finally:
        lock.release()


def test_proxy_cursor_releases_lock_on_exception_no_leak():
    m = _mod()
    lock = threading.RLock()
    conn = m._LockedPgConn(lock, _FakeRaw())
    with pytest.raises(ValueError):
        with conn.cursor():
            raise ValueError("boom")
    assert lock.acquire(blocking=False) is True  # fully released
    lock.release()


def test_proxy_autocommit_commit_rollback_close_delegate_and_lock():
    m = _mod()
    lock = threading.RLock()
    raw = _FakeRaw()
    conn = m._LockedPgConn(lock, raw)
    # autocommit get/set delegate to raw
    assert conn.autocommit is True
    conn.autocommit = False
    assert raw.autocommit is False
    conn.commit(); assert raw.ops[-1] == "commit"
    conn.rollback(); assert raw.ops[-1] == "rollback"
    conn.close(); assert raw.closed == 1
    # __getattr__ delegation for arbitrary read attrs
    raw.notices = ["x"]
    assert conn.notices == ["x"]


# ── 2. structural regression ───────────────────────────────────────────────


def test_connect_pg_installs_the_locked_proxy():
    assert "_LockedPgConn(self._pg_lock, raw_conn)" in SRC, "_pg_conn must be the proxy"
    # The raw psycopg2 connection is kept local, not assigned straight to _pg_conn.
    assert "raw_conn = psycopg2.connect(" in SRC


def test_recon_blocks_acquire_and_release_lock_balanced():
    acq = SRC.count("self._pg_lock.acquire()")
    rel = SRC.count("self._pg_lock.release()")
    assert acq == rel, f"_pg_lock acquire/release unbalanced ({acq} vs {rel}) — lock leak risk"
    assert acq >= 3, "expected >=3 explicit lock acquisitions (the 3 recon transactions)"


def test_lock_and_proxy_present():
    assert "self._pg_lock = threading.RLock()" in SRC
    assert "class _LockedPgConn:" in SRC
    assert "import threading" in SRC
    assert "from contextlib import contextmanager" in SRC
    assert "conn_getter=lambda: self._pg_conn" in SRC  # projection uses the proxy


def test_reconnect_holds_the_lock():
    body = SRC[SRC.index("def _reconnect_pg(self)"): SRC.index("def _reconnect_pg(self)") + 600]
    assert "with self._pg_lock:" in body
    assert "self._close_pg()" in body and "self._connect_pg()" in body
