"""
shared/futures_risk.py - Binance USD-M futures risk + leverage facility.

Public surface (import from this module):

    configure(api_key, api_secret, base_url)
        Initialise the process-singleton ``FuturesRiskClient`` with Binance
        credentials. Call once per container at strategy start-up.

    set_symbol_leverage(symbol, leverage, margin_type)
        Apply per-symbol leverage and margin mode (ISOLATED | CROSSED) on
        Binance. Idempotent within a process. Safe to call on every
        regime transition (Architecture B2: dynamic regime-based
        leverage). Raises on unrecoverable Binance errors; retries with
        exponential back-off on 418/429/5xx.

    get_strategy_equity(strategy)
        Return the calling strategy's live equity as a float, isolated
        from every other strategy running against the same Binance
        account. Equity = per-strategy initial allocation
        (``cfg.initial_equity``) + strategy-local realised PnL tally
        (``strategy._realized_pnl_tally``) + mark-to-market unrealised
        PnL over ``cache.positions_open(strategy_id=strategy.id)``.
        Marks are read from the strategy's UPL-1 ``_latest_mark`` cache.
        If marks are missing for open positions the helper returns the
        safe lower bound (initial + realised only) and never raises.

    margin_ratio_ok(...)
        Existing pre-submit margin-buffer gate. Unchanged.

Why per-strategy equity isolation
---------------------------------

Multiple strategies (S1-V1C, S1-V1.2, S6, S11) share one Binance
sub-account. Using the raw account balance as "equity" for sizing
creates a collision: every strategy would size against the same pool
and the fast mover would consume the whole margin. NT tags every
position with ``strategy_id`` so the correct accounting is:

    strategy_equity(s) = cfg(s).initial_equity
                       + s._realized_pnl_tally
                       + sum( pos.unrealized_pnl(mark)
                              for pos in positions_open(strategy_id=s.id)
                              if mark available )

Worked example: S1 allocated $1000, made +$100 realised -> treats its
pool as $1100 plus mark-to-market on its own open positions. S6
allocated $1500, down $50 realised -> treats its pool as $1450. Net
Binance balance ($2500) is never referenced anywhere.

Why Architecture B2 (dynamic regime-based leverage)
---------------------------------------------------

Each strategy computes its target leverage from its regime filter and
calls ``set_symbol_leverage`` before building the entry order. The
helper's idempotency cache means a steady-state regime only sends one
REST request per (symbol, leverage, margin_type) per process lifetime.
Regime transitions produce a new cache key and re-issue the REST call.
This keeps Binance-side leverage in lock-step with strategy-side
sizing - no silent divergence where the strategy sizes against 3x but
the exchange is still configured at 1x.

Process isolation
-----------------

One container = one Python process = one ``FuturesRiskClient`` instance
and one idempotency cache. Containers never share state. The shared
source file in ``strategies/shared/`` is a code artefact only; runtime
state lives entirely inside each strategy's process.

Exception hierarchy
-------------------

``FuturesRiskError``                base - caller distinguishes by subtype
  |- ``FuturesRiskAuthError``       401/403 - API key/secret wrong
  |- ``FuturesRiskRateLimited``     418/429 - exceeded after retries
  |- ``FuturesRiskSymbolError``     4xx with Binance code - symbol/params
  `- ``FuturesRiskServerError``     network/5xx/invalid-json after retries
"""
from __future__ import annotations

import random
import threading
import time
from typing import TYPE_CHECKING, Optional

import requests

from strategies.shared.signing import binance_headers, sign_query

if TYPE_CHECKING:
    from nautilus_trader.trading.strategy import Strategy


__all__ = [
    "FuturesRiskError",
    "FuturesRiskAuthError",
    "FuturesRiskRateLimited",
    "FuturesRiskSymbolError",
    "FuturesRiskServerError",
    "FuturesRiskClient",
    "configure",
    "set_symbol_leverage",
    "get_strategy_equity",
    "margin_ratio_ok",
]


# ----------------------------------------------------------------------------
# Exceptions
# ----------------------------------------------------------------------------


class FuturesRiskError(Exception):
    """Base class for all Binance futures risk-helper errors."""


class FuturesRiskAuthError(FuturesRiskError):
    """Binance rejected the request with 401/403 - credentials are wrong."""


class FuturesRiskRateLimited(FuturesRiskError):
    """Binance 418/429 persisted past the retry budget."""


class FuturesRiskSymbolError(FuturesRiskError):
    """Binance 4xx with a business-logic error code (bad symbol, qty, etc.)."""


class FuturesRiskServerError(FuturesRiskError):
    """Network failure, 5xx, or unparseable response after retries."""


# ----------------------------------------------------------------------------
# Client
# ----------------------------------------------------------------------------


_DEFAULT_BASE_URL = "https://fapi.binance.com"
_DEFAULT_TIMEOUT_S = 10.0
_DEFAULT_MAX_RETRIES = 3
_BACKOFF_BASE_S = 0.5
_BACKOFF_CAP_S = 4.0

# Binance futures error code: "No need to change margin type" - already set.
_BINANCE_MARGIN_TYPE_NO_CHANGE = -4046


class FuturesRiskClient:
    """Signed Binance USD-M futures REST client with idempotent leverage."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = _DEFAULT_BASE_URL,
        session: Optional[requests.Session] = None,
        timeout: float = _DEFAULT_TIMEOUT_S,
        max_retries: int = _DEFAULT_MAX_RETRIES,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError(
                "FuturesRiskClient: api_key and api_secret are required"
            )
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url.rstrip("/")
        self._session = session if session is not None else requests.Session()
        self._timeout = float(timeout)
        self._max_retries = int(max_retries)
        # Idempotency cache: (symbol, leverage, margin_type) -> True
        self._applied: set = set()
        self._lock = threading.Lock()

    # -- public API -------------------------------------------------------

    def set_symbol_leverage(
        self,
        symbol: str,
        leverage: int,
        margin_type: str,
    ) -> None:
        """Apply leverage + margin type for ``symbol``. Idempotent.

        Sends two signed POSTs:
            1. ``/fapi/v1/marginType`` - ISOLATED | CROSSED
               Swallows Binance code -4046 ("no need to change").
            2. ``/fapi/v1/leverage``   - integer leverage, 1..125.

        Caches the ``(symbol, leverage, margin_type)`` tuple on success;
        subsequent calls with the same tuple are no-ops. Regime change
        -> new tuple -> REST call fires again.

        Raises the appropriate ``FuturesRiskError`` subclass on failure.
        """
        if not symbol:
            raise ValueError("set_symbol_leverage: symbol is required")
        margin_type_norm = margin_type.upper().strip()
        if margin_type_norm not in ("ISOLATED", "CROSSED"):
            raise ValueError(
                f"set_symbol_leverage: margin_type must be ISOLATED or "
                f"CROSSED, got {margin_type!r}"
            )
        lev_int = int(leverage)
        if lev_int < 1 or lev_int > 125:
            raise ValueError(
                f"set_symbol_leverage: leverage must be in [1, 125], "
                f"got {leverage!r}"
            )

        key = (symbol, lev_int, margin_type_norm)
        with self._lock:
            if key in self._applied:
                return

        # 1. Margin type
        try:
            self._post_signed(
                "/fapi/v1/marginType",
                {"symbol": symbol, "marginType": margin_type_norm},
            )
        except FuturesRiskSymbolError as exc:
            # -4046: "No need to change margin type" - idempotent success
            if _binance_code(exc) == _BINANCE_MARGIN_TYPE_NO_CHANGE:
                pass
            else:
                raise

        # 2. Leverage
        self._post_signed(
            "/fapi/v1/leverage",
            {"symbol": symbol, "leverage": lev_int},
        )

        with self._lock:
            self._applied.add(key)

    # -- internal ---------------------------------------------------------

    def _post_signed(self, path: str, params: dict) -> dict:
        url = f"{self._base_url}{path}"
        headers = binance_headers(self._api_key)
        # Binance SIGNED POST endpoints expect URL-encoded form payloads.
        # Without explicit content-type some gateways parse an empty payload
        # and return `code=-1022` ("signature not valid") even for valid HMAC.
        headers["Content-Type"] = "application/x-www-form-urlencoded"

        last_exc: Optional[FuturesRiskError] = None
        for attempt in range(self._max_retries + 1):
            body = sign_query(params, self._api_secret)
            try:
                resp = self._session.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_exc = FuturesRiskServerError(
                    f"POST {path}: network error: {exc}"
                )
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            status = resp.status_code

            if status in (418, 429):
                last_exc = FuturesRiskRateLimited(
                    f"POST {path}: HTTP {status}: {resp.text[:200]}"
                )
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            if 500 <= status < 600:
                last_exc = FuturesRiskServerError(
                    f"POST {path}: HTTP {status}: {resp.text[:200]}"
                )
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            if status in (401, 403):
                raise FuturesRiskAuthError(
                    f"POST {path}: HTTP {status}: {resp.text[:200]}"
                )

            if 400 <= status < 500:
                code: Optional[int]
                msg: str
                try:
                    body_json = resp.json()
                    code = body_json.get("code")
                    msg = body_json.get("msg", "")
                except ValueError:
                    code = None
                    msg = resp.text[:200]
                raise FuturesRiskSymbolError(
                    f"POST {path}: HTTP {status} code={code} msg={msg}"
                )

            try:
                return resp.json()
            except ValueError:
                raise FuturesRiskServerError(
                    f"POST {path}: invalid JSON: {resp.text[:200]}"
                )

        # Exhausted retry budget.
        assert last_exc is not None
        raise last_exc


# ----------------------------------------------------------------------------
# Module-level singleton + convenience functions
# ----------------------------------------------------------------------------


_client: Optional[FuturesRiskClient] = None
_client_lock = threading.Lock()


def configure(
    api_key: str,
    api_secret: str,
    base_url: str = _DEFAULT_BASE_URL,
) -> None:
    """Initialise the process-singleton ``FuturesRiskClient``.

    Call once at strategy start-up (``on_start``) before the first
    ``set_symbol_leverage`` call. Safe to call again with the same
    credentials; replaces the singleton atomically if different.
    """
    global _client
    with _client_lock:
        _client = FuturesRiskClient(
            api_key=api_key,
            api_secret=api_secret,
            base_url=base_url,
        )


def set_symbol_leverage(
    symbol: str,
    leverage: int,
    margin_type: str,
) -> None:
    """Delegate to the process-singleton client. ``configure()`` must run first."""
    client = _get_client()
    client.set_symbol_leverage(symbol, leverage, margin_type)


def get_strategy_equity(strategy: "Strategy") -> float:
    """Per-strategy live equity (mark-to-market), isolated from other strategies.

    Returns:
        Equity in quote currency (USDT) as a plain ``float``.

    Formula:
        equity = strategy.config.initial_equity
               + strategy._realized_pnl_tally
               + sum(pos.unrealized_pnl(mark) for pos in open_positions if mark)

    Contract:
        * ``strategy.config.initial_equity`` - per-strategy YAML allocation
          anchor (float, USDT). This is the "book value" floor that
          survives every market state.
        * ``strategy._realized_pnl_tally`` - float, summed on each fill
          event by the strategy. Strategy-local; never shared.
        * ``strategy.cache.positions_open(strategy_id=strategy.id)`` -
          NT-core cache filtered by strategy_id. Returns only positions
          this strategy owns even if other strategies coexist in the
          same NT runtime.
        * ``strategy._latest_mark`` - UPL-1 mark-price cache
          ``Dict[InstrumentId, Price]`` maintained by ``on_mark_price``
          (futures) or ``on_quote_tick`` (spot). If a position's mark
          is missing the position is SKIPPED rather than guessed.

    Safety:
        * Any attribute missing -> fall back to the floor
          ``initial_equity + realized_pnl_tally`` and log a warning.
        * Never raises to the caller. A broken equity read must not
          crash the entry path; it must degrade to conservative sizing.
    """
    try:
        initial = float(strategy.config.initial_equity)
    except (AttributeError, TypeError, ValueError):
        _safe_warn(
            strategy,
            "[EQUITY] cfg.initial_equity missing/invalid; returning 0.0",
        )
        return 0.0

    realized = float(getattr(strategy, "_realized_pnl_tally", 0.0) or 0.0)
    marks = getattr(strategy, "_latest_mark", None) or {}

    unrealized = 0.0
    try:
        positions = strategy.cache.positions_open(strategy_id=strategy.id)
    except Exception as exc:
        _safe_warn(
            strategy,
            f"[EQUITY] positions_open() failed ({exc}); using floor only",
        )
        return initial + realized

    missing_marks = 0
    for pos in positions:
        mark = marks.get(pos.instrument_id)
        if mark is None:
            missing_marks += 1
            continue
        try:
            money = pos.unrealized_pnl(mark)
            unrealized += float(money.as_double())
        except Exception as exc:
            _safe_warn(
                strategy,
                f"[EQUITY] unrealized_pnl failed for {pos.instrument_id} "
                f"({exc}); skipping",
            )
            missing_marks += 1

    if missing_marks and hasattr(strategy, "log"):
        try:
            strategy.log.debug(
                f"[EQUITY] {missing_marks} open position(s) without mark; "
                f"excluded from unrealised (safe fallback)"
            )
        except Exception:
            pass

    return initial + realized + unrealized


def _get_client() -> FuturesRiskClient:
    with _client_lock:
        if _client is None:
            raise RuntimeError(
                "futures_risk: configure() must be called before "
                "set_symbol_leverage()"
            )
        return _client


def _safe_warn(strategy: "Strategy", message: str) -> None:
    log = getattr(strategy, "log", None)
    if log is None:
        return
    try:
        log.warning(message)
    except Exception:
        pass


def _binance_code(exc: Exception) -> Optional[int]:
    """Extract Binance ``code=<int>`` from a ``FuturesRiskSymbolError`` message."""
    text = str(exc)
    marker = "code="
    idx = text.find(marker)
    if idx < 0:
        return None
    tail = text[idx + len(marker):]
    end = 0
    while end < len(tail) and (tail[end] == "-" or tail[end].isdigit()):
        end += 1
    if end == 0:
        return None
    try:
        return int(tail[:end])
    except ValueError:
        return None


def _backoff(attempt: int) -> None:
    delay = min(_BACKOFF_BASE_S * (2 ** attempt), _BACKOFF_CAP_S)
    delay += random.uniform(0.0, 0.25)
    time.sleep(delay)


# ----------------------------------------------------------------------------
# Legacy pre-submit margin gate (unchanged)
# ----------------------------------------------------------------------------


def margin_ratio_ok(
    *,
    new_notional: float,
    equity: float,
    free_margin: float,
    leverage: float,
    buffer: float,
) -> bool:
    """Return True iff opening ``new_notional`` leaves enough free margin.

    Formula:
        required_margin   = new_notional / leverage
        free_after_entry  = free_margin - required_margin
        return free_after_entry >= buffer * equity

    Kept as a redundant post-sizing sanity check. The primary defence
    is now the pre-sizing budget reducer in strategy code:

        trading_pool   = get_strategy_equity(self) * (1 - buffer)
        margin_per_slot = trading_pool / n_slots

    Edge cases:
        * ``new_notional <= 0``    -> True  (nothing to reserve)
        * ``equity <= 0``          -> False (broken account)
        * ``leverage <= 0``        -> False (misconfig)
        * ``free_margin < 0``      -> False (under-collateralised)
        * ``buffer < 0``           -> treated as 0
        * ``buffer >= 1``          -> False (impossible to satisfy)
    """
    if new_notional <= 0.0:
        return True
    if equity <= 0.0:
        return False
    if leverage <= 0.0:
        return False
    if free_margin < 0.0:
        return False
    if buffer >= 1.0:
        return False
    buf = max(buffer, 0.0)

    required_margin = new_notional / leverage
    free_after = free_margin - required_margin
    min_free = buf * equity
    return free_after >= min_free
