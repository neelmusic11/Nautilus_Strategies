"""
shared/signing.py - Binance REST HMAC-SHA256 request signing.

Pure helper module: no I/O, no state, no logging. Provides the three
primitives every signed Binance REST call needs:

    now_timestamp_ms()     - wall-clock ms, used as ``timestamp`` param
    sign_query(params, s)  - canonical query string with ``signature=...``
    binance_headers(k)     - ``X-MBX-APIKEY`` header dict

Extracted from ``futures_risk.py`` so every future Binance REST helper
(futures account info, symbol filters, margin-type, etc.) inherits
identical signing behaviour. Re-implementing HMAC signing per call site
is a silent-bug surface: one stray parameter ordering difference breaks
auth in ways that are painful to trace in live trading.

Contract matches Binance's documented SIGNED request scheme:
https://binance-docs.github.io/apidocs/futures/en/#signed-trade-and-user_data-endpoints

- Canonical form: ``urlencode(params)`` then HMAC-SHA256 with the API
  secret as key, hexdigest appended as ``&signature=<hex>``.
- ``timestamp`` and ``recvWindow`` are auto-populated if not already
  provided. Caller may override either by passing them explicitly.
- Recv window default is 5000 ms (Binance's recommended value; the
  maximum accepted is 60000 ms).
"""
from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import urlencode

__all__ = ["now_timestamp_ms", "sign_query", "binance_headers"]

_DEFAULT_RECV_WINDOW_MS = 5000


def now_timestamp_ms() -> int:
    """Return current wall-clock time in milliseconds since epoch."""
    return int(time.time() * 1000)


def sign_query(params: dict, api_secret: str) -> str:
    """Return canonical query string with ``signature=<hex>`` appended.

    The caller passes a plain ``dict`` of request parameters (without
    ``signature``). The helper:

    1. Copies ``params`` (never mutates the caller's dict).
    2. Populates ``timestamp`` with current ms if absent.
    3. Populates ``recvWindow`` with 5000 ms if absent.
    4. URL-encodes the dict via ``urllib.parse.urlencode`` (insertion
       order preserved on Python 3.7+; Binance does not require
       alphabetical ordering, only that the signature is computed over
       the exact bytes that get sent).
    5. Computes HMAC-SHA256 hexdigest over the encoded query using
       ``api_secret`` (UTF-8) as the key.
    6. Returns ``"{qs}&signature={hex}"`` ready to be attached to a URL
       or sent as a POST body.
    """
    if not api_secret:
        raise ValueError("sign_query: api_secret is empty")

    signed_params = dict(params)
    signed_params.setdefault("recvWindow", _DEFAULT_RECV_WINDOW_MS)
    signed_params.setdefault("timestamp", now_timestamp_ms())

    qs = urlencode(signed_params, doseq=True)
    sig = hmac.new(
        api_secret.encode("utf-8"),
        qs.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{qs}&signature={sig}"


def binance_headers(api_key: str) -> dict:
    """Return the standard Binance REST auth header dict."""
    if not api_key:
        raise ValueError("binance_headers: api_key is empty")
    return {"X-MBX-APIKEY": api_key}
