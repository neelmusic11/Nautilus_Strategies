"""A-6 follow-up: sidecar-backed Binance instrument providers.

Subclasses NT-core's ``BinanceSpotInstrumentProvider`` /
``BinanceFuturesInstrumentProvider`` and overrides ``load_all_async``
to consume instrument metadata from the NT-V3 instrument-provider
sidecar (over mTLS) instead of calling Binance's ``/exchangeInfo``
directly. Per canonical §4.5.2: this is the load-bearing change that
satisfies the ``≤24/24h /exchangeInfo`` budget acceptance criterion
for Phase A A-6.

Architecture
============

The sidecar (NT-V3 ``ops/instrument-provider/``) maintains an in-memory
cache of Binance ``/exchangeInfo`` for both spot and futures venues,
refreshing on a configurable interval (default 1h). Strategy
containers query the sidecar over mTLS at startup; their
``InstrumentProvider`` populates from the cache, NOT from Binance.

Failure modes
=============

When the sidecar is unreachable (network partition, container down,
mTLS misconfig) the subclass delegates to the upstream
``load_all_async()`` so Binance is called directly. This preserves the
pre-A-6 "always works" guarantee — strategies start even when the
shared cache is down; only the rate budget gets temporarily violated
during the sidecar outage. The fallback is loud at WARNING level so
operators can see it in the standard log scan.

Wiring
======

NS ``strategies/run.py`` monkeypatches the two ``@lru_cache``-d factory
functions in ``nautilus_trader.adapters.binance.factories`` before
``TradingNode.build()`` so NT-core's data + exec client factories pick
up the subclass without code changes inside NT-core.
"""

from __future__ import annotations

import functools
import logging
import time
from typing import Any

import msgspec

log = logging.getLogger("sidecar_provider")


def _get_sidecar_client() -> Any:
    """Return the sidecar client singleton, or None if unavailable."""
    try:
        from ops.instrument_provider.client import get_default_client  # type: ignore
        return get_default_client()
    except ImportError:
        try:
            import sys
            if "/app/ops" not in sys.path:
                sys.path.insert(0, "/app/ops")
            from instrument_provider.client import get_default_client  # type: ignore
            return get_default_client()
        except ImportError:
            return None


def _build_sidecar_provider_classes() -> tuple[type, type] | None:
    """Lazy-build the two subclasses inside a function so this module
    can be imported even when ``nautilus_trader`` is not on the path
    (e.g. lint runs / unit tests in tools that don't pull the wheel).

    Returns ``(SpotSubclass, FuturesSubclass)`` or ``None`` if NT-core
    isn't importable.
    """
    try:
        from nautilus_trader.adapters.binance.http.error import BinanceClientError
        from nautilus_trader.adapters.binance.spot.providers import (
            BinanceSpotInstrumentProvider,
        )
        from nautilus_trader.adapters.binance.spot.schemas.market import (
            BinanceSpotExchangeInfo,
        )
        from nautilus_trader.adapters.binance.futures.providers import (
            BinanceFuturesInstrumentProvider,
        )
        from nautilus_trader.adapters.binance.futures.schemas.market import (
            BinanceFuturesExchangeInfo,
        )
        from nautilus_trader.adapters.binance.futures.schemas.wallet import (
            BinanceFuturesCommissionRate,
        )
        from nautilus_trader.core.datetime import millis_to_nanos
    except ImportError:
        return None

    class SidecarBackedSpotInstrumentProvider(BinanceSpotInstrumentProvider):
        """Pulls Binance Spot ``/exchangeInfo`` from the NT-V3 sidecar.

        Account-specific data (trade fees) still comes from Binance —
        the sidecar caches the **shared** ``/exchangeInfo`` only, not
        per-account fee tiers (C1 fix, 2026-05-31 audit).
        """

        async def load_all_async(self, filters: dict | None = None) -> None:
            # HIGH follow-up (2026-07-02 sidecar-connect audit): guard the whole
            # sidecar fast-path. ANY failure (fee-query non-BinanceClientError,
            # get_instruments raise, parse-loop error, unknown-status convert)
            # must fall back to the vendored direct /exchangeInfo path, NEVER
            # propagate out of _connect and freeze the node in degraded RUNNING
            # (the 2026-07-02 futures-fleet freeze class). The explicit
            # decline-fallbacks inside _load_all_via_sidecar handle the graceful
            # cases; this wrapper is the backstop for the UNEXPECTED raises.
            try:
                await self._load_all_via_sidecar(filters=filters)
            except Exception as e:
                self._log.exception(
                    "[sidecar-provider] sidecar fast-path raised; falling back "
                    "to direct /exchangeInfo",
                    e,
                )
                await super().load_all_async(filters=filters)

        async def _load_all_via_sidecar(self, filters: dict | None = None) -> None:
            sidecar = _get_sidecar_client()
            if sidecar is None:
                self._log.warning(
                    "[sidecar-provider] sidecar client unavailable — "
                    "falling back to direct Binance /exchangeInfo "
                    "(violates A-6 ≤24/24h budget; investigate)"
                )
                return await super().load_all_async(filters=filters)

            # C1 (2026-05-31 audit): trade fees are account-specific and
            # not part of the sidecar cache. Query Binance once for fees
            # so spot instrument PnL accounting reflects real costs.
            # Mirrors upstream spot/providers.py:124-144.
            fees_dict: dict = {}
            try:
                if self._environment.is_sandbox:
                    self._log.warning(
                        f"[sidecar-provider] sandbox env "
                        f"({self._environment.value}); spot fees will be zero"
                    )
                elif self._client.api_key is None or self._client._secret is None:
                    self._log.info(
                        "[sidecar-provider] no API key; spot fees will be zero"
                    )
                else:
                    fees_response = await self._http_wallet.query_spot_trade_fees()
                    fees_dict = {fee.symbol: fee for fee in fees_response}
            except BinanceClientError as exc:
                # Do NOT bare-return (leaves the engine with ZERO instruments);
                # fall back to the vendored path which fetches its own fees.
                self._log.error(
                    f"[sidecar-provider] spot trade-fee query failed "
                    f"(auth issue): {exc.message}; falling back to direct "
                    f"/exchangeInfo."
                )
                return await super().load_all_async(filters=filters)

            t0 = time.time()
            instruments = sidecar.get_instruments(ids=(), venue="spot")
            if instruments is None:
                self._log.warning(
                    "[sidecar-provider] spot sidecar unreachable — "
                    "delegating to upstream /exchangeInfo (A-6 budget violated)"
                )
                return await super().load_all_async(filters=filters)

            self._log.info(
                f"[sidecar-provider] loaded {len(instruments)} spot symbols "
                f"in {time.time() - t0:.3f}s from sidecar; "
                f"applying {len(fees_dict)} per-symbol fee entries"
            )

            envelope = {
                "timezone":   "UTC",
                "serverTime": int(time.time() * 1000),
                "symbols":    instruments,
                "rateLimits": [],
                "exchangeFilters": [],
            }
            try:
                exchange_info = msgspec.convert(envelope, BinanceSpotExchangeInfo)
            except Exception as e:
                self._log.exception(
                    "[sidecar-provider] spot exchangeInfo convert failed; "
                    "falling back to direct /exchangeInfo",
                    e,
                )
                return await super().load_all_async(filters=filters)

            for symbol_info in exchange_info.symbols:
                self._parse_instrument(
                    symbol_info=symbol_info,
                    fee=fees_dict.get(symbol_info.symbol),
                    ts_event=millis_to_nanos(exchange_info.serverTime),
                )

        async def load_ids_async(self, instrument_ids, filters=None):  # type: ignore[override]
            """Load all then filter by ID. Upstream contract: idempotent
            populate of self._instruments for the requested IDs."""
            await self.load_all_async(filters=filters)

    class SidecarBackedFuturesInstrumentProvider(BinanceFuturesInstrumentProvider):
        """Pulls Binance Futures ``/exchangeInfo`` from the NT-V3 sidecar.

        Account-specific fee tier still comes from Binance via
        ``query_futures_account_info()`` — sidecar carries only the
        shared ``/exchangeInfo`` (C2 fix, 2026-05-31 audit).
        """

        async def _query_fee_tier_with_retry(self, max_attempts: int = 4):
            """Query the account fee tier with exponential backoff.

            Why: when the fleet cold-starts, all 10 strategy containers
            call ``query_futures_account_info()`` simultaneously. Binance
            returns -1003 (per-IP 6000/min limit). The limit clears in
            60s. We retry up to ``max_attempts`` times with backoff +
            jitter so each strategy individually waits out the limit
            instead of silently falling back to tier-0 fees.

            Returns the matched ``BinanceFuturesFeeRates`` on success,
            or ``None`` after exhausting retries.
            """
            import asyncio
            import random

            backoff_base = 15.0  # seconds
            for attempt in range(1, max_attempts + 1):
                try:
                    account_info = await self._http_account.query_futures_account_info()
                    fee_rates = self._fee_rates[account_info.feeTier]
                    self._log.info(
                        f"[sidecar-provider] using fee tier {account_info.feeTier} "
                        f"(maker={fee_rates.maker}, taker={fee_rates.taker}) "
                        f"on attempt {attempt}/{max_attempts}"
                    )
                    return fee_rates
                except Exception as exc:
                    msg = str(exc)
                    # -1003 is the per-IP rate-limit cold-start scenario.
                    # Other errors (auth, network) are also retried but
                    # we log the kind so operators can distinguish.
                    is_rate_limit = "-1003" in msg or "Too many requests" in msg
                    if attempt >= max_attempts:
                        self._log.warning(
                            f"[sidecar-provider] futures fee-tier lookup "
                            f"failed on final attempt {attempt}/{max_attempts}: "
                            f"{exc}"
                        )
                        return None
                    # Exponential backoff + jitter: 15s, 30s, 60s with up
                    # to ±5s jitter. Spreads the fleet across the recovery
                    # window so the next attempts don't all collide again.
                    delay = backoff_base * (2 ** (attempt - 1))
                    delay += random.uniform(-5.0, 5.0)
                    delay = max(5.0, delay)
                    kind = "rate-limit" if is_rate_limit else "error"
                    self._log.info(
                        f"[sidecar-provider] futures fee-tier lookup "
                        f"{kind} on attempt {attempt}/{max_attempts}: {exc}; "
                        f"backing off {delay:.1f}s before retry"
                    )
                    await asyncio.sleep(delay)
            return None

        async def load_all_async(self, filters: dict | None = None) -> None:
            # HIGH follow-up (2026-07-02 sidecar-connect audit): guard the whole
            # sidecar fast-path. ANY failure (fee-query non-BinanceClientError,
            # get_instruments raise, parse-loop error, unknown-status convert)
            # must fall back to the vendored direct /exchangeInfo path, NEVER
            # propagate out of _connect and freeze the node in degraded RUNNING
            # (the 2026-07-02 futures-fleet freeze class). The explicit
            # decline-fallbacks inside _load_all_via_sidecar handle the graceful
            # cases; this wrapper is the backstop for the UNEXPECTED raises.
            try:
                await self._load_all_via_sidecar(filters=filters)
            except Exception as e:
                self._log.exception(
                    "[sidecar-provider] sidecar fast-path raised; falling back "
                    "to direct /exchangeInfo",
                    e,
                )
                await super().load_all_async(filters=filters)

        async def _load_all_via_sidecar(self, filters: dict | None = None) -> None:
            sidecar = _get_sidecar_client()
            if sidecar is None:
                self._log.warning(
                    "[sidecar-provider] sidecar client unavailable — "
                    "falling back to direct Binance /exchangeInfo "
                    "(violates A-6 ≤24/24h budget; investigate)"
                )
                return await super().load_all_async(filters=filters)

            # C2 (2026-05-31 audit): per-account fee tier must come from
            # Binance, not be hardcoded to tier 0. Mirrors upstream
            # futures/providers.py:158-165.
            #
            # Cold-start storm mitigation (2026-05-31 ~10:10 operator smoke):
            # When all 10 strategy containers boot together they collectively
            # blow the 6000/min IP limit on `query_futures_account_info()` —
            # Binance returns -1003. Without retry we'd silently fall back to
            # tier-0 fees, defeating the C2 fix. We retry up to 4 times with
            # exponential backoff (jittered to spread the fleet); the IP
            # limit clears in 60s so 4×30s covers two full cycles.
            if self._client.api_key is None or self._client._secret is None:
                self._log.info(
                    "[sidecar-provider] no API credentials; using tier 0 fees"
                )
                fee_rates = self._fee_rates[0]
            else:
                fee_rates = await self._query_fee_tier_with_retry()
                if fee_rates is None:
                    self._log.warning(
                        "[sidecar-provider] futures fee-tier lookup failed "
                        "after all retries; falling back to tier 0"
                    )
                    fee_rates = self._fee_rates[0]

            t0 = time.time()
            instruments = sidecar.get_instruments(ids=(), venue="futures")
            if instruments is None:
                self._log.warning(
                    "[sidecar-provider] futures sidecar unreachable — "
                    "delegating to upstream /exchangeInfo (A-6 budget violated)"
                )
                return await super().load_all_async(filters=filters)

            self._log.info(
                f"[sidecar-provider] loaded {len(instruments)} futures symbols "
                f"in {time.time() - t0:.3f}s from sidecar"
            )

            envelope = {
                "timezone":   "UTC",
                "serverTime": int(time.time() * 1000),
                "symbols":    instruments,
                "rateLimits": [],
                "exchangeFilters": [],
                "assets":     [],
            }
            try:
                exchange_info = msgspec.convert(envelope, BinanceFuturesExchangeInfo)
            except Exception as e:
                self._log.exception(
                    "[sidecar-provider] futures exchangeInfo convert failed; "
                    "falling back to direct /exchangeInfo",
                    e,
                )
                return await super().load_all_async(filters=filters)

            # Apply the actual account fee tier per symbol so PnL is correct.
            for symbol_info in exchange_info.symbols:
                fee = BinanceFuturesCommissionRate(
                    symbol=symbol_info.symbol,
                    makerCommissionRate=fee_rates.maker,
                    takerCommissionRate=fee_rates.taker,
                )
                self._parse_instrument(
                    symbol_info=symbol_info,
                    fee=fee,
                    ts_event=millis_to_nanos(exchange_info.serverTime),
                )

        async def load_ids_async(self, instrument_ids, filters=None):  # type: ignore[override]
            await self.load_all_async(filters=filters)

    return SidecarBackedSpotInstrumentProvider, SidecarBackedFuturesInstrumentProvider


def install_sidecar_provider_classes() -> bool:
    """Monkeypatch NT-core's cached provider factory functions to return
    the sidecar-backed subclasses.

    Must be called BEFORE ``TradingNode.build()`` so the first lookup of
    each factory binds to the patched version.

    Returns True when patching succeeded, False when NT-core was not
    importable (no-op) or the sidecar client module was missing.
    """
    if _get_sidecar_client() is None:
        log.info(
            "[sidecar-provider] sidecar client not importable; skipping "
            "monkeypatch (strategies will use upstream Binance directly)"
        )
        return False

    classes = _build_sidecar_provider_classes()
    if classes is None:
        log.warning(
            "[sidecar-provider] nautilus_trader not importable; skipping "
            "monkeypatch"
        )
        return False

    SpotCls, FutCls = classes

    try:
        from nautilus_trader.adapters.binance import factories as _f
        from nautilus_trader.common.component import LiveClock
        from nautilus_trader.adapters.binance.common.enums import (
            BinanceAccountType,
            BinanceEnvironment,
        )
        from nautilus_trader.adapters.binance.http.client import BinanceHttpClient
        from nautilus_trader.config import InstrumentProviderConfig
        from nautilus_trader.model.identifiers import Venue
        from nautilus_trader.adapters.binance.config import BinanceInstrumentProviderConfig
    except ImportError as exc:
        log.warning(f"[sidecar-provider] cannot import factories: {exc}")
        return False

    def _patched_spot(
        client: BinanceHttpClient,
        clock: LiveClock,
        account_type: BinanceAccountType,
        environment: BinanceEnvironment,
        config: InstrumentProviderConfig,
        venue: Venue,
    ):
        return SpotCls(
            client=client,
            clock=clock,
            account_type=account_type,
            environment=environment,
            config=config,
            venue=venue,
        )

    def _patched_futures(
        client: BinanceHttpClient,
        clock: LiveClock,
        account_type: BinanceAccountType,
        config,
        venue: Venue,
    ):
        return FutCls(
            client=client,
            clock=clock,
            account_type=account_type,
            config=config,
            venue=venue,
        )

    # C4 (2026-05-31 audit): upstream factories are decorated with
    # @lru_cache(1) so all callers (data + exec clients) share the same
    # provider instance. Wrap the patches with the same decorator —
    # otherwise data + exec clients see different instances and their
    # instrument caches diverge silently.
    _f.get_cached_binance_spot_instrument_provider = functools.lru_cache(1)(_patched_spot)
    _f.get_cached_binance_futures_instrument_provider = functools.lru_cache(1)(_patched_futures)
    log.info(
        "[sidecar-provider] installed sidecar-backed provider classes for "
        "spot + futures (NT-core BinanceLiveDataClientFactory will use them; "
        "lru_cache(1) preserved per C4 fix)"
    )
    return True
