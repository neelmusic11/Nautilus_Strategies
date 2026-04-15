"""
position_id.py — HEDGING-mode PositionId helper (G/F9.1 / K-03).

Binance futures HEDGING mode requires the PositionId string to END with
``LONG`` or ``SHORT``. NT's adapter parses this suffix at

  nautilus_trader/adapters/binance/common/enums.py:666-671
  nautilus_trader/adapters/binance/execution.py:734

to route the order to the correct logical position slot. The suffix is a
**hard adapter contract**, not a convention — a typo (`"Long"`, `"LONG "`,
``-LONGX``) silently mis-routes reduces and leaks open quantity.

Strategies minting their own PositionId for hedge mode must use this
helper. NT core does not ship an equivalent public utility — its internal
``PositionIdGenerator`` produces IDs like ``P-YYYYMMDD-NNN`` which work only
in one-way mode (suffix ``BOTH``).

Example
-------
    from nautilus_trader.model.enums import PositionSide
    from strategies.shared.position_id import build_hedging_position_id

    pid = build_hedging_position_id("V12", "BTCUSDT", 7, PositionSide.LONG)
    # PositionId("V12-BTCUSDT-7-LONG")
"""
from __future__ import annotations

from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import PositionId

_VALID: frozenset[PositionSide] = frozenset({PositionSide.LONG, PositionSide.SHORT})


def build_hedging_position_id(
    prefix: str,
    symbol: str,
    sequence: int,
    side: PositionSide,
) -> PositionId:
    """
    Build a HEDGING-mode PositionId with a Binance-adapter-parseable suffix.

    Parameters
    ----------
    prefix : str
        Strategy-owned namespace (e.g. ``"S1"``, ``"V12"``, ``"ATV11"``).
    symbol : str
        Symbol token (e.g. ``"BTCUSDT"``, ``"ETH"``) — strategy-owned shape.
    sequence : int
        Monotonic counter, typically per-strategy-per-symbol. Pair with
        ``strategies.shared.seq_recovery`` to survive container restarts.
    side : PositionSide
        Must be ``PositionSide.LONG`` or ``PositionSide.SHORT``. ``FLAT``
        and ``NO_POSITION_SIDE`` are rejected with ``ValueError``.

    Returns
    -------
    PositionId
        ``PositionId(f"{prefix}-{symbol}-{sequence}-{LONG|SHORT}")``.

    Raises
    ------
    ValueError
        If ``side`` is not LONG or SHORT.
    """
    if not isinstance(side, PositionSide) or side not in _VALID:
        raise ValueError(
            f"HEDGING PositionId requires PositionSide.LONG or SHORT; got {side!r}."
        )
    suffix = "LONG" if side == PositionSide.LONG else "SHORT"
    return PositionId(f"{prefix}-{symbol}-{sequence}-{suffix}")
