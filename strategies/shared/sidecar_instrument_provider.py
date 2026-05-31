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
        """Pulls Binance Spot ``/exchangeInfo`` from the NT-V3 sidecar."""

        async def load_all_async(self, filters: dict | None = None) -> None:
            sidecar = _get_sidecar_client()
            if sidecar is None:
                self._log.warning(
                    "[sidecar-provider] sidecar client unavailable — "
                    "falling back to direct Binance /exchangeInfo "
                    "(violates A-6 ≤24/24h budget; investigate)"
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
                f"in {time.time() - t0:.3f}s from sidecar"
            )

            # Synthesize a BinanceSpotExchangeInfo-shaped envelope so the
            # inherited _parse_instrument() works unchanged. The sidecar
            # returns raw /exchangeInfo `symbols[]` entries — wrap them in
            # the same struct shape NT-core's parser expects.
            envelope = {
                "timezone":   "UTC",
                "serverTime": int(time.time() * 1000),
                "symbols":    instruments,
                "rateLimits": [],
                "exchangeFilters": [],
            }
            try:
                exchange_info = msgspec.convert(envelope, BinanceSpotExchangeInfo)
            except Exception as exc:
                self._log.warning(
                    f"[sidecar-provider] spot exchangeInfo convert failed: {exc}; "
                    "falling back to direct /exchangeInfo"
                )
                return await super().load_all_async(filters=filters)

            for symbol_info in exchange_info.symbols:
                self._parse_instrument(
                    symbol_info=symbol_info,
                    fee=None,   # Sidecar doesn't carry trade-fee data.
                    ts_event=millis_to_nanos(exchange_info.serverTime),
                )

        async def load_ids_async(self, instrument_ids, filters=None):  # type: ignore[override]
            """Filter the load_all() result by the requested IDs."""
            await self.load_all_async(filters=filters)

    class SidecarBackedFuturesInstrumentProvider(BinanceFuturesInstrumentProvider):
        """Pulls Binance Futures ``/exchangeInfo`` from the NT-V3 sidecar."""

        async def load_all_async(self, filters: dict | None = None) -> None:
            sidecar = _get_sidecar_client()
            if sidecar is None:
                self._log.warning(
                    "[sidecar-provider] sidecar client unavailable — "
                    "falling back to direct Binance /exchangeInfo "
                    "(violates A-6 ≤24/24h budget; investigate)"
                )
                return await super().load_all_async(filters=filters)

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
                "futuresType": "U_M",
                "assets":     [],
            }
            try:
                exchange_info = msgspec.convert(envelope, BinanceFuturesExchangeInfo)
            except Exception as exc:
                self._log.warning(
                    f"[sidecar-provider] futures exchangeInfo convert failed: {exc}; "
                    "falling back to direct /exchangeInfo"
                )
                return await super().load_all_async(filters=filters)

            # NT-core's futures provider uses per-symbol commission rates;
            # the sidecar does not carry these. Synthesize zero-fee rates so
            # _parse_instrument() can complete; live fee data flows through
            # NT-core's account/wallet API once the data client connects.
            for symbol_info in exchange_info.symbols:
                fee = BinanceFuturesCommissionRate(
                    symbol=symbol_info.symbol,
                    makerCommissionRate="0.0002",
                    takerCommissionRate="0.0004",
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

    _f.get_cached_binance_spot_instrument_provider = _patched_spot
    _f.get_cached_binance_futures_instrument_provider = _patched_futures
    log.info(
        "[sidecar-provider] installed sidecar-backed provider classes for "
        "spot + futures (NT-core BinanceLiveDataClientFactory will use them)"
    )
    return True
