"""
shared/position_recovery.py — NT-native + PG-backed open position recovery
for Nautilus strategies.

Background
----------
On container restart, NT's LiveExecutionEngine reconciles open positions
against the venue via ``generate_position_status_reports``. When a
reconciled fill lacks a matching local order, NT looks up
``get_external_order_claim(instrument_id)``; if no strategy has claimed
the instrument, the fill is tagged with ``StrategyId("EXTERNAL")`` (see
``nautilus_trader/live/execution_engine.py:3415-3426``). The resulting
``Position`` object is then saved with ``strategy_id="EXTERNAL"``
(``position.pyx:77``), so ``cache.positions_open(strategy_id=self.id)``
misses it forever.

The NT-native remedy is ``StrategyConfig.external_order_claims`` — a list
of ``InstrumentId`` that the strategy registers at boot, before
reconciliation runs (``trader.py:435``). Any venue position for a claimed
instrument is tagged with the claiming strategy's id and thereafter
appears in ``cache.positions_open(strategy_id=self.id)``.

This module provides:

* ``futures_claims_for_symbols`` — build the claim list for a static
  futures universe (S6, template-configured strategies).
* ``spot_claims_for_symbols`` — ditto for spot venues (S11).
* ``query_binance_open_futures_symbols`` — dynamic claim source for
  strategies whose universe is only known at runtime (V1C, V1.2). This
  hits Binance ``/fapi/v2/positionRisk`` at boot and returns the set of
  instruments that currently hold a non-zero position, which is the
  minimum claim set needed to re-tag them on reconciliation.
* ``load_open_positions_from_pg`` — safety-net fallback that reads
  ``live_trades WHERE status='open' AND qty > 0 AND strategy_id=?`` for
  cases where an NT claim miss leaves a position stranded as EXTERNAL.
  Strategies call this only when the NT cache path returns empty.

All helpers are side-effect-free (no logging, no exceptions on empty
inputs) so tests can exercise them without mocking NT or PG.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Optional

try:
    from nautilus_trader.model.identifiers import InstrumentId
except ImportError:  # pragma: no cover — only hit outside the NT container
    InstrumentId = None  # type: ignore


# ---------------------------------------------------------------------------
# Claim-list builders for known universes
# ---------------------------------------------------------------------------


def _futures_base(sym: str, futures_symbol_map: dict[str, str] | None = None) -> str:
    """Apply the strategy's logical->Binance base mapping (e.g. PEPE->1000PEPE)."""
    if not futures_symbol_map:
        return sym
    return futures_symbol_map.get(sym, sym)


def futures_claims_for_symbols(
    symbols: Iterable[str],
    *,
    futures_symbol_map: dict[str, str] | None = None,
) -> list:
    """Return a list of ``InstrumentId`` for a Binance USDT-M futures universe.

    ``futures_symbol_map`` is the strategy's logical->venue-base mapping
    (e.g. ``{"PEPE": "1000PEPE"}``). Pass ``None`` when logical names
    already equal venue bases.
    """
    if InstrumentId is None:
        return []
    out = []
    seen: set[str] = set()
    for sym in symbols:
        if not sym:
            continue
        base = _futures_base(sym, futures_symbol_map)
        raw = f"{base}USDT-PERP.BINANCE"
        if raw in seen:
            continue
        seen.add(raw)
        out.append(InstrumentId.from_str(raw))
    return out


def spot_claims_for_symbols(symbols: Iterable[str]) -> list:
    """Return a list of ``InstrumentId`` for a Binance USDT spot universe."""
    if InstrumentId is None:
        return []
    out = []
    seen: set[str] = set()
    for sym in symbols:
        if not sym:
            continue
        raw = f"{sym}USDT.BINANCE"
        if raw in seen:
            continue
        seen.add(raw)
        out.append(InstrumentId.from_str(raw))
    return out


# ---------------------------------------------------------------------------
# Dynamic universe -- query Binance for currently-open futures positions
# ---------------------------------------------------------------------------


def query_binance_open_futures_symbols(
    api_key: str,
    api_secret: str,
    base_url: str,
    *,
    timeout: float = 5.0,
    recv_window_ms: int = 10000,
) -> list[str]:
    """Return the list of Binance futures symbols with a non-zero position.

    Used by strategies whose instrument universe is only known at runtime
    (V1C, V1.2 -- dynamic G9 volume filter). Calling this before
    ``node.start()`` lets the runner pass the result as
    ``external_order_claims`` so that NT reconciliation can tag the
    existing positions with the correct strategy_id.

    Returns raw venue symbols (e.g. ``"BTCUSDT"``, ``"1000PEPEUSDT"``).
    The caller is responsible for turning them into
    ``InstrumentId("...USDT-PERP.BINANCE")``.

    Failures return an empty list -- callers treat that as "no claims"
    and fall back to PG-backed recovery for any missed positions.
    """
    if not api_key or not api_secret or not base_url:
        return []

    ts = int(time.time() * 1000)
    query = urllib.parse.urlencode(
        {"timestamp": ts, "recvWindow": recv_window_ms},
    )
    sig = hmac.new(
        api_secret.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    url = f"{base_url.rstrip('/')}/fapi/v2/positionRisk?{query}&signature={sig}"
    req = urllib.request.Request(
        url,
        headers={"X-MBX-APIKEY": api_key},
        method="GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            body = resp.read().decode("utf-8")
    except Exception:
        return []

    try:
        records = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(records, list):
        return []

    out: list[str] = []
    seen: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        try:
            amt = float(rec.get("positionAmt", 0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt == 0.0:
            continue
        symbol = rec.get("symbol")
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        out.append(symbol)
    return out


def futures_claims_from_venue_symbols(venue_symbols: Iterable[str]) -> list:
    """Convert Binance raw futures symbols to ``InstrumentId`` claims.

    Accepts the output of ``query_binance_open_futures_symbols`` (e.g.
    ``"BTCUSDT"``, ``"1000PEPEUSDT"``) and returns ``InstrumentId`` for
    ``BTCUSDT-PERP.BINANCE`` etc. Strategies can hand this directly to
    ``StrategyConfig.external_order_claims``.
    """
    if InstrumentId is None:
        return []
    out = []
    seen: set[str] = set()
    for raw in venue_symbols:
        if not raw:
            continue
        base = raw.replace("USDT-PERP", "").replace("USDT", "")
        iid_str = f"{base}USDT-PERP.BINANCE"
        if iid_str in seen:
            continue
        seen.add(iid_str)
        out.append(InstrumentId.from_str(iid_str))
    return out


# ---------------------------------------------------------------------------
# PG-backed recovery fallback (live_trades)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveredOpenTrade:
    """Subset of ``live_trades`` needed to rebuild a strategy's open position.

    Fields mirror ``live_trades`` columns that exist on every strategy
    dual-writing to PG. ``pos_dir`` is 1 for long, -1 for short (NT's
    sign convention); ``side`` is the Binance fill side text ("buy"/"sell").
    """

    symbol: str
    side: str
    pos_dir: int
    qty: float
    entry_price: float
    entry_ts_ns: int
    nt_position_id: Optional[str]


def load_open_positions_from_pg(
    pg_conn,
    strategy_id: str,
    *,
    min_qty: float = 0.0,
) -> list[RecoveredOpenTrade]:
    """Return rows from ``live_trades`` that represent currently-open
    positions for the given strategy.

    Parameters
    ----------
    pg_conn : psycopg / psycopg2 connection
        The strategy's PG handle (``self._pg.conn`` or equivalent).
    strategy_id : str
        The NT strategy id (``strategy.id.value``).
    min_qty : float, default 0.0
        Skip rows whose ``qty`` is ``NULL`` or ``<= min_qty``. Defaults to
        ``0.0`` which filters stale intent rows that never got filled.

    Returns
    -------
    list[RecoveredOpenTrade]
        Empty list on query failure or no open rows.
    """
    if pg_conn is None or not strategy_id:
        return []

    sql = (
        "SELECT symbol, side, pos_dir, qty, entry_price, "
        "EXTRACT(EPOCH FROM entry_ts) * 1e9 AS entry_ts_ns, "
        "nt_position_id "
        "FROM live_trades "
        "WHERE strategy_id = %s AND status = 'open' "
        "AND qty IS NOT NULL AND qty > %s "
        "ORDER BY entry_ts DESC"
    )

    try:
        with pg_conn.cursor() as cur:
            cur.execute(sql, (strategy_id, min_qty))
            rows = cur.fetchall()
    except Exception:
        return []

    out: list[RecoveredOpenTrade] = []
    for row in rows:
        try:
            symbol, side, pos_dir, qty, entry_price, entry_ts_ns, nt_pos_id = row
        except (TypeError, ValueError):
            continue
        out.append(
            RecoveredOpenTrade(
                symbol=str(symbol),
                side=str(side or ""),
                pos_dir=int(pos_dir or 0),
                qty=float(qty or 0.0),
                entry_price=float(entry_price or 0.0),
                entry_ts_ns=int(entry_ts_ns or 0),
                nt_position_id=str(nt_pos_id) if nt_pos_id else None,
            )
        )
    return out
