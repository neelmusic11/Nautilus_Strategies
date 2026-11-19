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
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from numbers import Number
from typing import TYPE_CHECKING, Callable, Iterable, Optional

import requests
from urllib3.util import Timeout as TransportTimeout

from strategies.shared.signing import binance_headers, sign_query
from strategies.shared.strategy_capital import (
    compare_strategy_capital_basis,
    configured_capital_reservation_mode,
)

if TYPE_CHECKING:
    from nautilus_trader.trading.strategy import Strategy


__all__ = [
    "FuturesRiskError",
    "FuturesRiskAuthError",
    "FuturesRiskRateLimited",
    "FuturesRiskSymbolError",
    "FuturesRiskServerError",
    "SymbolRiskConfig",
    "LeverageApplyResult",
    "FuturesRiskClient",
    "configure",
    "get_futures_risk_client",
    "get_symbol_configs",
    "ensure_symbol_config",
    "prove_fenced_symbol_config",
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


@dataclass(frozen=True)
class SymbolRiskConfig:
    """Authoritative Binance USD-M configuration for one symbol.

    Binance Demo reports ``leverage=0`` for symbols whose account-level
    leverage has not been initialized yet.  Requested/final leverage remains
    constrained to 1..125; zero is accepted only as an observed venue sentinel
    so ``ensure_symbol_config`` can initialize and confirm the symbol.
    """

    symbol: str
    leverage: int
    margin_type: str


@dataclass(frozen=True)
class LeverageApplyResult:
    """Outcome of an authoritative read/apply/read confirmation cycle.

    ``changed`` is true only when authoritative final state differs from the
    authoritative initial state. It remains false when final state is unknown.
    """

    symbol: str
    requested_leverage: int
    requested_margin_type: str
    observed: Optional[SymbolRiskConfig]
    confirmed: bool
    changed: bool
    error: Optional[str]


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
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("FuturesRiskClient: api_key and api_secret are required")
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url.rstrip("/")
        self._session = session if session is not None else requests.Session()
        self._timeout = float(timeout)
        self._max_retries = int(max_retries)
        self._monotonic = monotonic
        self._sleep = sleep
        # Idempotency cache: (symbol, leverage, margin_type) -> True
        self._applied: set = set()
        self._lock = threading.Lock()
        self._symbol_locks: dict[str, threading.Lock] = {}

    # -- public API -------------------------------------------------------

    def get_symbol_configs(
        self,
        symbol: Optional[str | Iterable[str]] = None,
        *,
        deadline_monotonic: Optional[float] = None,
    ) -> list[SymbolRiskConfig]:
        """Read validated symbol configuration from Binance.

        A string requests one symbol. ``None`` requests Binance's batch.
        An iterable also uses the batch endpoint and returns the requested
        symbols in venue order.
        """
        requested: Optional[set[str]] = None
        params: dict = {}
        if isinstance(symbol, str):
            normalized = _normalize_symbol(symbol, "get_symbol_configs")
            requested = {normalized}
            params["symbol"] = normalized
        elif symbol is not None:
            requested = {
                _normalize_symbol(item, "get_symbol_configs") for item in symbol
            }
            if not requested:
                return []

        def signed_read(read_params: dict) -> object:
            if deadline_monotonic is None:
                return self._get_signed("/fapi/v1/symbolConfig", read_params)
            return self._request_signed_deadline(
                "GET", "/fapi/v1/symbolConfig", read_params, deadline_monotonic
            )

        payload = signed_read(params)
        configs = _normalize_symbol_configs(payload)
        if requested is not None:
            if isinstance(symbol, str) and not configs:
                # Binance demo can list a tradable symbol in the signed batch
                # while returning an empty array for the same signed filtered
                # request (observed for PORT3USDT after an account reset).
                # Fall back only from an empty, otherwise-valid response; the
                # requested symbol must still be present in signed batch data.
                configs = _normalize_symbol_configs(signed_read({}))
            configs = [config for config in configs if config.symbol in requested]
            found = {config.symbol for config in configs}
            if found != requested:
                missing = ",".join(sorted(requested - found))
                raise FuturesRiskServerError(
                    f"GET /fapi/v1/symbolConfig: missing requested symbol(s): {missing}"
                )
        return configs

    def ensure_symbol_config(
        self,
        symbol: str,
        leverage: int,
        margin_type: str,
        *,
        deadline_monotonic: Optional[float] = None,
        should_continue: Callable[[], bool] = lambda: True,
    ) -> LeverageApplyResult:
        """Apply and confirm a symbol's risk configuration by venue readback."""
        symbol_norm = _normalize_symbol(symbol, "ensure_symbol_config")
        leverage_norm = _normalize_leverage(leverage, "ensure_symbol_config")
        margin_norm = _normalize_margin_type(margin_type, "ensure_symbol_config")
        if configured_capital_reservation_mode() == "enforce":
            try:
                observed = self.get_symbol_configs(
                    symbol_norm,
                    deadline_monotonic=deadline_monotonic,
                )[0]
            except FuturesRiskError as exc:
                return LeverageApplyResult(
                    symbol=symbol_norm,
                    requested_leverage=leverage_norm,
                    requested_margin_type=margin_norm,
                    observed=None,
                    confirmed=False,
                    changed=False,
                    error=f"enforce signed read failed: {self._safe_error(str(exc))}",
                )
            desired = SymbolRiskConfig(symbol_norm, leverage_norm, margin_norm)
            return LeverageApplyResult(
                symbol=symbol_norm,
                requested_leverage=leverage_norm,
                requested_margin_type=margin_norm,
                observed=observed,
                confirmed=observed == desired,
                changed=False,
                error=(
                    None
                    if observed == desired
                    else "enforce requires fenced foreground mutation"
                ),
            )
        symbol_lock = self._get_symbol_lock(symbol_norm)
        if deadline_monotonic is None:
            symbol_lock.acquire()
        else:
            remaining = max(0.0, deadline_monotonic - self._monotonic())
            if not symbol_lock.acquire(timeout=remaining):
                return LeverageApplyResult(
                    symbol=symbol_norm,
                    requested_leverage=leverage_norm,
                    requested_margin_type=margin_norm,
                    observed=None,
                    confirmed=False,
                    changed=False,
                    error="timeout waiting for symbol lock; state unknown",
                )
        try:
            return self._ensure_symbol_config_unlocked(
                symbol_norm,
                leverage_norm,
                margin_norm,
                deadline_monotonic=deadline_monotonic,
                should_continue=should_continue,
            )
        finally:
            symbol_lock.release()

    def _ensure_symbol_config_unlocked(
        self,
        symbol_norm: str,
        leverage_norm: int,
        margin_norm: str,
        *,
        deadline_monotonic: Optional[float],
        should_continue: Callable[[], bool],
    ) -> LeverageApplyResult:
        """Run one cycle while the caller holds the symbol-specific lock."""
        observed: Optional[SymbolRiskConfig] = None
        initial_observed: Optional[SymbolRiskConfig] = None
        changed = False

        def result(*, confirmed: bool, error: Optional[str]) -> LeverageApplyResult:
            return LeverageApplyResult(
                symbol=symbol_norm,
                requested_leverage=leverage_norm,
                requested_margin_type=margin_norm,
                observed=observed,
                confirmed=confirmed,
                changed=changed,
                error=self._safe_error(error),
            )

        try:
            observed = self.get_symbol_configs(
                symbol_norm, deadline_monotonic=deadline_monotonic
            )[0]
        except FuturesRiskError as exc:
            return result(confirmed=False, error=f"initial read failed: {exc}")
        initial_observed = observed

        if not _should_continue(should_continue):
            return result(confirmed=False, error="cancelled/stale after initial read")

        if self._deadline_expired(deadline_monotonic):
            observed = None
            return result(confirmed=False, error="timeout after initial read")

        desired = SymbolRiskConfig(symbol_norm, leverage_norm, margin_norm)
        if observed == desired:
            return result(confirmed=True, error=None)

        def finish_after_mutation(
            error: str, *, continuation_permitted: bool
        ) -> LeverageApplyResult:
            nonlocal observed, changed
            if not continuation_permitted or self._deadline_expired(deadline_monotonic):
                observed = None
                changed = False
                return result(confirmed=False, error=f"{error}; state unknown")
            if not _should_continue(should_continue):
                observed = None
                changed = False
                return result(
                    confirmed=False,
                    error=(
                        f"{error}; cancelled/stale before authoritative read; "
                        "state unknown"
                    ),
                )
            try:
                final_observed = self.get_symbol_configs(
                    symbol_norm, deadline_monotonic=deadline_monotonic
                )[0]
            except FuturesRiskError as final_exc:
                observed = None
                changed = False
                return result(
                    confirmed=False,
                    error=(
                        f"{error}; authoritative read unavailable: {final_exc}; "
                        "state unknown"
                    ),
                )
            observed = final_observed
            changed = observed != initial_observed
            if not _should_continue(should_continue):
                return result(
                    confirmed=False,
                    error=f"{error}; cancelled/stale after authoritative read",
                )
            return result(confirmed=False, error=error)

        if observed.margin_type != margin_norm:
            if not _should_continue(should_continue):
                return result(
                    confirmed=False, error="cancelled/stale before margin POST"
                )
            margin_exc: Optional[FuturesRiskError] = None
            try:
                self._post_for_ensure(
                    "/fapi/v1/marginType",
                    {"symbol": symbol_norm, "marginType": margin_norm},
                    deadline_monotonic,
                )
            except FuturesRiskSymbolError as exc:
                if _binance_code(exc) == _BINANCE_MARGIN_TYPE_NO_CHANGE:
                    pass
                else:
                    margin_exc = exc
            except FuturesRiskError as exc:
                margin_exc = exc
            continue_after_margin = _should_continue(should_continue)
            if not continue_after_margin:
                return finish_after_mutation(
                    "cancelled/stale after margin response",
                    continuation_permitted=False,
                )
            if margin_exc is not None:
                return finish_after_mutation(
                    f"margin POST failed: {margin_exc}",
                    continuation_permitted=True,
                )

        if observed.leverage != leverage_norm:
            if not _should_continue(should_continue):
                return finish_after_mutation(
                    "cancelled/stale before leverage POST",
                    continuation_permitted=False,
                )
            leverage_exc: Optional[FuturesRiskError] = None
            try:
                self._post_for_ensure(
                    "/fapi/v1/leverage",
                    {"symbol": symbol_norm, "leverage": leverage_norm},
                    deadline_monotonic,
                )
            except FuturesRiskError as exc:
                leverage_exc = exc
            continue_after_leverage = _should_continue(should_continue)
            if not continue_after_leverage:
                return finish_after_mutation(
                    "cancelled/stale after leverage response",
                    continuation_permitted=False,
                )
            if leverage_exc is not None:
                return finish_after_mutation(
                    f"leverage POST failed: {leverage_exc}",
                    continuation_permitted=True,
                )

        if not _should_continue(should_continue):
            return finish_after_mutation(
                "cancelled/stale before final read",
                continuation_permitted=False,
            )
        try:
            observed = self.get_symbol_configs(
                symbol_norm, deadline_monotonic=deadline_monotonic
            )[0]
        except FuturesRiskError as exc:
            observed = None
            changed = False
            return result(
                confirmed=False,
                error=f"final read failed: {exc}; state unknown",
            )
        changed = observed != initial_observed
        if not _should_continue(should_continue):
            return result(confirmed=False, error="cancelled/stale after final read")

        if self._deadline_expired(deadline_monotonic):
            observed = None
            changed = False
            return result(
                confirmed=False,
                error="timeout after final read; state unknown",
            )

        if observed != desired:
            return result(
                confirmed=False, error="final readback disagrees with request"
            )
        return result(confirmed=True, error=None)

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
                f"set_symbol_leverage: leverage must be in [1, 125], got {leverage!r}"
            )

        if configured_capital_reservation_mode() == "enforce":
            observed = self.get_symbol_configs(symbol)[0]
            desired = SymbolRiskConfig(
                _normalize_symbol(symbol, "set_symbol_leverage"),
                lev_int,
                margin_type_norm,
            )
            if observed != desired:
                raise FuturesRiskSymbolError(
                    "set_symbol_leverage: enforce requires fenced foreground mutation"
                )
            return

        symbol_lock_key = symbol.strip().upper()
        key = (symbol, lev_int, margin_type_norm)
        with self._get_symbol_lock(symbol_lock_key):
            with self._lock:
                if key in self._applied:
                    return
            self._set_symbol_leverage_unlocked(symbol, lev_int, margin_type_norm)

    def prove_fenced_symbol_config(
        self,
        *,
        sdk_client: object,
        lease: dict[str, object],
        owner_instance_id: str,
        instrument_id: str,
        symbol: str,
        leverage: int,
        margin_type: str,
        deadline_monotonic: Optional[float] = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Validate every signed mutation step, then return exact readback proof."""
        if configured_capital_reservation_mode() != "enforce":
            raise FuturesRiskSymbolError("fenced symbol configuration requires enforce mode")
        symbol_norm = _normalize_symbol(symbol, "prove_fenced_symbol_config")
        leverage_norm = _normalize_leverage(leverage, "prove_fenced_symbol_config")
        margin_norm = _normalize_margin_type(margin_type, "prove_fenced_symbol_config")
        owner = str(owner_instance_id).strip()
        instrument = str(instrument_id).strip()
        lease_id = lease.get("lease_id") if isinstance(lease, dict) else None
        generation = lease.get("fencing_generation") if isinstance(lease, dict) else None
        if (
            not owner
            or owner != owner_instance_id
            or not instrument
            or instrument != instrument_id
            or not isinstance(lease_id, str)
            or not lease_id
            or isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation <= 0
            or lease.get("state") != "HELD"
        ):
            raise FuturesRiskSymbolError("symbol risk lease evidence is invalid")
        validate = getattr(
            sdk_client,
            "validate_symbol_risk_configuration_mutation",
            None,
        )
        if not callable(validate):
            raise FuturesRiskSymbolError("symbol risk validator is unavailable")

        symbol_lock = self._get_symbol_lock(symbol_norm)
        if deadline_monotonic is None:
            symbol_lock.acquire()
        else:
            remaining = max(0.0, deadline_monotonic - self._monotonic())
            if not symbol_lock.acquire(timeout=remaining):
                raise FuturesRiskServerError("timeout waiting for fenced symbol lock")
        try:
            observed = self.get_symbol_configs(
                symbol_norm,
                deadline_monotonic=deadline_monotonic,
            )[0]
            steps: list[dict[str, str]] = []
            if observed.margin_type != margin_norm:
                steps.append({"kind": "MARGIN_TYPE", "value": margin_norm})
            if observed.leverage != leverage_norm:
                steps.append(
                    {
                        "kind": "LEVERAGE",
                        "value": f"{leverage_norm}.000000000000000000",
                    }
                )
            mutation_plan = {"steps": steps}
            for step_index, step in enumerate(steps, start=1):
                validation = validate(
                    lease_id=lease_id,
                    lease_generation=generation,
                    owner_instance_id=owner,
                    instrument_id=instrument,
                    mutation_plan=mutation_plan,
                    step_index=step_index,
                )
                if not isinstance(validation, dict) or validation.get("authorized") is not True:
                    reason = (
                        validation.get("block_reason")
                        if isinstance(validation, dict)
                        else None
                    )
                    raise FuturesRiskSymbolError(
                        str(reason or "symbol mutation was not authorized")
                    )
                try:
                    if step["kind"] == "MARGIN_TYPE":
                        self._post_for_ensure(
                            "/fapi/v1/marginType",
                            {"symbol": symbol_norm, "marginType": margin_norm},
                            deadline_monotonic,
                        )
                    else:
                        self._post_for_ensure(
                            "/fapi/v1/leverage",
                            {"symbol": symbol_norm, "leverage": leverage_norm},
                            deadline_monotonic,
                        )
                except FuturesRiskSymbolError as exc:
                    if (
                        step["kind"] != "MARGIN_TYPE"
                        or _binance_code(exc) != _BINANCE_MARGIN_TYPE_NO_CHANGE
                    ):
                        raise

            final = self.get_symbol_configs(
                symbol_norm,
                deadline_monotonic=deadline_monotonic,
            )[0] if steps else observed
            desired = SymbolRiskConfig(symbol_norm, leverage_norm, margin_norm)
            if final != desired:
                raise FuturesRiskSymbolError(
                    "fenced symbol configuration readback disagrees with intent"
                )
            readback_at = now or datetime.now(timezone.utc)
            if readback_at.tzinfo is None or readback_at.utcoffset() is None:
                raise FuturesRiskSymbolError("signed readback timestamp is not aware")
            return {
                "lease_id": lease_id,
                "lease_generation": generation,
                "owner_instance_id": owner,
                "instrument_id": instrument,
                "desired_leverage": leverage_norm,
                "desired_margin_type": margin_norm,
                "recovery_required": False,
                "signed_readback_at": readback_at,
            }
        finally:
            symbol_lock.release()

    def _set_symbol_leverage_unlocked(
        self,
        request_symbol: str,
        leverage: int,
        margin_type: str,
    ) -> None:
        """Apply legacy POSTs while the caller holds the symbol lock."""

        # 1. Margin type
        try:
            self._post_signed(
                "/fapi/v1/marginType",
                {"symbol": request_symbol, "marginType": margin_type},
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
            {"symbol": request_symbol, "leverage": leverage},
        )

        self._record_applied(request_symbol, leverage, margin_type)

    # -- internal ---------------------------------------------------------

    def _get_symbol_lock(self, symbol: str) -> threading.Lock:
        with self._lock:
            lock = self._symbol_locks.get(symbol)
            if lock is None:
                lock = threading.Lock()
                self._symbol_locks[symbol] = lock
            return lock

    def _record_applied(self, symbol: str, leverage: int, margin_type: str) -> None:
        with self._lock:
            self._applied.add((symbol, leverage, margin_type))

    def _deadline_expired(self, deadline_monotonic: Optional[float]) -> bool:
        return (
            deadline_monotonic is not None and self._monotonic() >= deadline_monotonic
        )

    def _post_for_ensure(
        self, path: str, params: dict, deadline_monotonic: Optional[float]
    ) -> object:
        if deadline_monotonic is None:
            return self._post_signed(path, params)
        return self._request_signed_deadline("POST", path, params, deadline_monotonic)

    def _get_signed(self, path: str, params: dict) -> object:
        url = f"{self._base_url}{path}"
        headers = binance_headers(self._api_key)
        last_exc: Optional[FuturesRiskError] = None
        for attempt in range(self._max_retries + 1):
            query = sign_query(params, self._api_secret)
            try:
                resp = self._session.get(
                    url, params=query, headers=headers, timeout=self._timeout
                )
            except requests.RequestException:
                last_exc = FuturesRiskServerError(f"GET {path}: network error")
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc
            try:
                return self._decode_signed_response("GET", path, resp)
            except (FuturesRiskRateLimited, FuturesRiskServerError) as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _request_signed_deadline(
        self, method: str, path: str, params: dict, deadline_monotonic: float
    ) -> object:
        url = f"{self._base_url}{path}"
        headers = binance_headers(self._api_key)
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        last_exc: Optional[FuturesRiskError] = None
        for attempt in range(self._max_retries + 1):
            timeout = self._deadline_timeout(deadline_monotonic, method, path)
            signed = sign_query(params, self._api_secret)
            self._require_deadline(deadline_monotonic, method, path, "after signing")
            try:
                if method == "GET":
                    resp = self._session.get(
                        url, params=signed, headers=headers, timeout=timeout
                    )
                else:
                    resp = self._session.post(
                        url, data=signed, headers=headers, timeout=timeout
                    )
                self._require_deadline(
                    deadline_monotonic, method, path, "after response"
                )
                decoded = self._decode_signed_response(method, path, resp)
                self._require_deadline(
                    deadline_monotonic, method, path, "after response decoding"
                )
                return decoded
            except (
                requests.RequestException,
                FuturesRiskRateLimited,
                FuturesRiskServerError,
            ) as exc:
                if isinstance(exc, requests.RequestException):
                    last_exc = FuturesRiskServerError(
                        f"{method} {path}: timeout or network error"
                    )
                else:
                    last_exc = exc
                if attempt >= self._max_retries:
                    raise last_exc
                delay = min(_BACKOFF_BASE_S * (2**attempt), _BACKOFF_CAP_S)
                remaining = deadline_monotonic - self._monotonic()
                if remaining <= delay + 1e-9:
                    raise FuturesRiskServerError(
                        f"{method} {path}: timeout; retry cannot fit deadline"
                    )
                self._sleep(delay)
        assert last_exc is not None
        raise last_exc

    def _deadline_timeout(
        self, deadline_monotonic: float, method: str, path: str
    ) -> TransportTimeout:
        remaining = deadline_monotonic - self._monotonic()
        if remaining <= 0.0:
            raise FuturesRiskServerError(f"{method} {path}: timeout before request")
        reserve = min(0.05, remaining * 0.20)
        request_budget = remaining - reserve
        connect = request_budget * 0.25
        read = request_budget - connect
        if connect <= 0.0 or read <= 0.0:
            raise FuturesRiskServerError(f"{method} {path}: timeout before request")
        return TransportTimeout(total=request_budget, connect=connect, read=read)

    def _require_deadline(
        self, deadline_monotonic: float, method: str, path: str, phase: str
    ) -> None:
        if self._monotonic() >= deadline_monotonic:
            raise FuturesRiskServerError(f"{method} {path}: timeout {phase}")

    def _decode_signed_response(self, method: str, path: str, resp: object) -> object:
        status = resp.status_code
        if status in (418, 429):
            raise FuturesRiskRateLimited(f"{method} {path}: HTTP {status}")
        if 500 <= status < 600:
            raise FuturesRiskServerError(f"{method} {path}: HTTP {status}")
        if status in (401, 403):
            raise FuturesRiskAuthError(f"{method} {path}: HTTP {status}")
        if 400 <= status < 500:
            try:
                body_json = resp.json()
                code = body_json.get("code") if isinstance(body_json, dict) else None
            except ValueError:
                code = None
            raise FuturesRiskSymbolError(f"{method} {path}: HTTP {status} code={code}")
        try:
            return resp.json()
        except ValueError:
            raise FuturesRiskServerError(f"{method} {path}: invalid JSON")

    def _safe_error(self, error: Optional[str]) -> Optional[str]:
        if error is None:
            return None
        safe = error.replace(self._api_key, "[redacted]")
        safe = safe.replace(self._api_secret, "[redacted]")
        return re.sub(r"(?i)(signature(?:=|%3D))[^&\s'\"]+", r"\1[redacted]", safe)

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
                    f"POST {path}: network error ({type(exc).__name__})"
                )
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            status = resp.status_code

            if status in (418, 429):
                last_exc = FuturesRiskRateLimited(f"POST {path}: HTTP {status}")
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            if 500 <= status < 600:
                last_exc = FuturesRiskServerError(f"POST {path}: HTTP {status}")
                if attempt < self._max_retries:
                    _backoff(attempt)
                    continue
                raise last_exc

            if status in (401, 403):
                raise FuturesRiskAuthError(f"POST {path}: HTTP {status}")

            if 400 <= status < 500:
                code: Optional[int]
                try:
                    body_json = resp.json()
                    code = body_json.get("code")
                except ValueError:
                    code = None
                raise FuturesRiskSymbolError(f"POST {path}: HTTP {status} code={code}")

            try:
                return resp.json()
            except ValueError:
                raise FuturesRiskServerError(f"POST {path}: invalid JSON")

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


def get_futures_risk_client() -> FuturesRiskClient:
    """Return the configured process singleton."""
    return _get_client()


def get_symbol_configs(
    symbol: Optional[str | Iterable[str]] = None,
    *,
    deadline_monotonic: Optional[float] = None,
) -> list[SymbolRiskConfig]:
    """Delegate authoritative symbol-configuration reads to the singleton."""
    return _get_client().get_symbol_configs(
        symbol, deadline_monotonic=deadline_monotonic
    )


def ensure_symbol_config(
    symbol: str,
    leverage: int,
    margin_type: str,
    *,
    deadline_monotonic: Optional[float] = None,
    should_continue: Callable[[], bool] = lambda: True,
) -> LeverageApplyResult:
    """Delegate an authoritative read/apply/read cycle to the singleton."""
    return _get_client().ensure_symbol_config(
        symbol,
        leverage,
        margin_type,
        deadline_monotonic=deadline_monotonic,
        should_continue=should_continue,
    )


def prove_fenced_symbol_config(
    *,
    sdk_client: object,
    lease: dict[str, object],
    owner_instance_id: str,
    instrument_id: str,
    symbol: str,
    leverage: int,
    margin_type: str,
    deadline_monotonic: Optional[float] = None,
    now: datetime | None = None,
) -> dict[str, object]:
    """Delegate the enforce-only validated mutation/readback sequence."""
    return _get_client().prove_fenced_symbol_config(
        sdk_client=sdk_client,
        lease=lease,
        owner_instance_id=owner_instance_id,
        instrument_id=instrument_id,
        symbol=symbol,
        leverage=leverage,
        margin_type=margin_type,
        deadline_monotonic=deadline_monotonic,
        now=now,
    )


def _legacy_strategy_equity(strategy: "Strategy") -> float:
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


def get_strategy_equity(strategy: "Strategy") -> float:
    """Preserve the public float API while observing one Decimal snapshot.

    Phase 3 keeps the existing equity as the submitted sizing basis.  In
    live/demo shadow mode the shared adapter reads and compares the frozen
    allocation, but its result cannot resize or reject the entry.
    """
    current = Decimal(str(_legacy_strategy_equity(strategy)))
    snapshot = compare_strategy_capital_basis(
        strategy,
        current_basis=current,
        current_desired_capital=current,
        shadow_multiplier=Decimal("1"),
    )
    return float(snapshot.current_basis)


def _get_client() -> FuturesRiskClient:
    with _client_lock:
        if _client is None:
            raise RuntimeError(
                "futures_risk: configure() must be called before set_symbol_leverage()"
            )
        return _client


def _normalize_symbol(symbol: object, caller: str) -> str:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"{caller}: symbol is required")
    return symbol.strip().upper()


def _normalize_leverage(leverage: object, caller: str) -> int:
    if isinstance(leverage, bool):
        raise ValueError(f"{caller}: leverage must be an integer in [1, 125]")
    try:
        normalized = int(leverage)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{caller}: leverage must be an integer in [1, 125]")
    if isinstance(leverage, Number) and leverage != normalized:
        raise ValueError(f"{caller}: leverage must be an integer in [1, 125]")
    if normalized < 1 or normalized > 125:
        raise ValueError(f"{caller}: leverage must be in [1, 125], got {leverage!r}")
    return normalized


def _normalize_margin_type(margin_type: object, caller: str) -> str:
    if not isinstance(margin_type, str):
        raise ValueError(f"{caller}: margin_type must be ISOLATED or CROSSED")
    normalized = margin_type.upper().strip()
    if normalized == "CROSS":
        normalized = "CROSSED"
    if normalized not in ("ISOLATED", "CROSSED"):
        raise ValueError(
            f"{caller}: margin_type must be ISOLATED or CROSSED, got {margin_type!r}"
        )
    return normalized


def _normalize_observed_leverage(leverage: object, caller: str) -> int:
    """Validate a venue read-back, including Binance's unconfigured zero."""

    if isinstance(leverage, bool):
        raise ValueError(f"{caller}: leverage must be an integer in [0, 125]")
    try:
        normalized = int(leverage)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{caller}: leverage must be an integer in [0, 125]") from None
    if isinstance(leverage, Number) and leverage != normalized:
        raise ValueError(f"{caller}: leverage must be an integer in [0, 125]")
    if normalized < 0 or normalized > 125:
        raise ValueError(f"{caller}: leverage must be in [0, 125], got {leverage!r}")
    return normalized


def _normalize_symbol_configs(payload: object) -> list[SymbolRiskConfig]:
    if not isinstance(payload, list):
        raise FuturesRiskServerError(
            "GET /fapi/v1/symbolConfig: response must be a list"
        )
    configs: list[SymbolRiskConfig] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            raise FuturesRiskServerError(
                "GET /fapi/v1/symbolConfig: invalid configuration entry"
            )
        try:
            symbol = _normalize_symbol(item.get("symbol"), "symbolConfig response")
            leverage = _normalize_observed_leverage(
                item.get("leverage"), "symbolConfig response"
            )
            margin_type = _normalize_margin_type(
                item.get("marginType"), "symbolConfig response"
            )
        except ValueError as exc:
            raise FuturesRiskServerError(
                f"GET /fapi/v1/symbolConfig: invalid response: {exc}"
            ) from None
        if symbol in seen:
            raise FuturesRiskServerError(
                f"GET /fapi/v1/symbolConfig: duplicate symbol {symbol}"
            )
        seen.add(symbol)
        configs.append(SymbolRiskConfig(symbol, leverage, margin_type))
    return configs


def _should_continue(predicate: Callable[[], bool]) -> bool:
    try:
        return bool(predicate())
    except Exception:
        return False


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
    tail = text[idx + len(marker) :]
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
    delay = min(_BACKOFF_BASE_S * (2**attempt), _BACKOFF_CAP_S)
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
