"""
shared/signing.py - Binance REST request signing (HMAC-SHA256 or Ed25519).

Pure helper module: no I/O, no state, no logging. Provides three
primitives every signed Binance REST call needs:

    now_timestamp_ms()         - wall-clock ms, used as ``timestamp`` param
    sign_query(params, s)      - canonical query string with ``signature=...``;
                                 auto-detects HMAC secret vs Ed25519 PEM key
    binance_headers(k)         - ``X-MBX-APIKEY`` header dict
    is_ed25519_private_key(s)  - detection helper, mirrors NT-core

The signing scheme is auto-detected from the ``api_secret`` shape:

- Ed25519 PKCS#8 PEM private key → Binance Ed25519 scheme: signature is
  the URL-safe base64 of the raw 64-byte signature, computed over the
  canonical query string.
- Anything else → HMAC-SHA256 hex digest (Binance's classic scheme).

Detection mirrors NT-core's
``nautilus_trader/adapters/binance/common/credentials.is_ed25519_private_key``
so this helper picks up Ed25519 keys identically to the live adapter.

Contract matches Binance's documented SIGNED request scheme:
https://binance-docs.github.io/apidocs/futures/en/#signed-trade-and-user_data-endpoints

- Canonical form: ``urlencode(params)`` then sign with the chosen
  algorithm; for HMAC the hex digest goes verbatim into the query
  string; for Ed25519 the base64 signature is URL-encoded so it is safe
  to inline.
- ``timestamp`` and ``recvWindow`` are auto-populated if not already
  provided. Caller may override either by passing them explicitly.
- Recv window default is 5000 ms (Binance's recommended value; the
  maximum accepted is 60000 ms).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import quote_plus, urlencode

__all__ = [
    "now_timestamp_ms",
    "sign_query",
    "binance_headers",
    "is_ed25519_private_key",
]

_DEFAULT_RECV_WINDOW_MS = 10000  # Doubled 2026-05-04 from 5000ms after observing
                                  # production -1021 (timestamp outside recvWindow) at
                                  # 04:45 UTC under transient API gateway latency. 10s
                                  # is still well below Binance's 60s upper limit and
                                  # gives headroom for normal demo+prod tail latency
                                  # without compromising replay-attack mitigation.

# Ed25519 PKCS#8 OID (1.3.101.112) — present in any DER-encoded Ed25519
# private key. Matches NT-core's detection in
# nautilus_trader/adapters/binance/common/credentials.py.
_ED25519_OID = b"\x06\x03\x2b\x65\x70"


def now_timestamp_ms() -> int:
    """Return current wall-clock time in milliseconds since epoch."""
    return int(time.time() * 1000)


def is_ed25519_private_key(api_secret: str) -> bool:
    """Return True iff ``api_secret`` looks like an Ed25519 PKCS#8 PEM key.

    Strips PEM headers/footers, base64-decodes the body, and checks for
    the Ed25519 PKCS#8 OID. Returns False for plain HMAC ASCII secrets,
    encrypted PEM keys (NT-core does not support those either), and
    anything that fails to parse — which then falls through to the
    HMAC path.

    Mirrors NT-core's helper so detection is consistent between the live
    Binance adapter and this strategy-side signer.
    """
    if not api_secret or "ENCRYPTED" in api_secret:
        return False
    try:
        key_data = "".join(
            line for line in api_secret.splitlines() if not line.startswith("-----")
        )
        key_bytes = base64.b64decode(key_data, validate=True)
        return _ED25519_OID in key_bytes
    except Exception:
        return False


def _hmac_signature(api_secret: str, qs: str) -> str:
    """HMAC-SHA256 hex digest over the canonical query string."""
    return hmac.new(
        api_secret.encode("utf-8"),
        qs.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _ed25519_signature(api_secret: str, qs: str) -> str:
    """Sign ``qs`` with the Ed25519 PEM private key. Returns base64 ASCII.

    Lazy-imports ``cryptography`` so callers that only need the HMAC
    path don't pay for the Ed25519 dependency at import time.
    """
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    key = load_pem_private_key(api_secret.encode("utf-8"), password=None)
    sig = key.sign(qs.encode("utf-8"))
    return base64.b64encode(sig).decode("ascii")


def sign_query(params: dict, api_secret: str) -> str:
    """Return canonical query string with ``signature=<...>`` appended.

    Auto-detects the signing algorithm from ``api_secret``:

    - PKCS#8 PEM Ed25519 private key → Ed25519 signature, base64-encoded
      then URL-encoded (base64 contains ``+/=`` which need quoting).
    - Anything else → HMAC-SHA256 hex digest (URL-safe by construction).

    Steps:
      1. Copy ``params`` (never mutates the caller's dict).
      2. Populate ``timestamp`` with current ms if absent.
      3. Populate ``recvWindow`` with 5000 ms if absent.
      4. URL-encode the dict via ``urllib.parse.urlencode`` (insertion
         order preserved on Python 3.7+; Binance does not require
         alphabetical ordering, only that the signature is computed over
         the exact bytes that get sent).
      5. Sign with the detected algorithm.
      6. Append ``&signature=<...>`` ready to attach to a URL or POST body.
    """
    if not api_secret:
        raise ValueError("sign_query: api_secret is empty")

    signed_params = dict(params)
    signed_params.setdefault("recvWindow", _DEFAULT_RECV_WINDOW_MS)
    signed_params.setdefault("timestamp", now_timestamp_ms())

    qs = urlencode(signed_params, doseq=True)

    if is_ed25519_private_key(api_secret):
        sig_b64 = _ed25519_signature(api_secret, qs)
        return f"{qs}&signature={quote_plus(sig_b64)}"

    sig_hex = _hmac_signature(api_secret, qs)
    return f"{qs}&signature={sig_hex}"


def binance_headers(api_key: str) -> dict:
    """Return the standard Binance REST auth header dict."""
    if not api_key:
        raise ValueError("binance_headers: api_key is empty")
    return {"X-MBX-APIKEY": api_key}
