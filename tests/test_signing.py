"""Regression coverage for F-3 — Ed25519 + HMAC auto-detection in
``strategies/shared/signing.sign_query``.

Background: Phase 2 (WS-3 Option E) surfaced that the strategy
futures_risk helper was HMAC-only while production Binance keys are
Ed25519 PEM. NT-core's adapter auto-detects via
``is_ed25519_private_key`` (``adapters/binance/common/credentials.py``);
this aligns the strategy-side signer to the same detection so a
``futures_risk`` REST call doesn't silently corrupt the signature on an
Ed25519 account.

Tests cover:
  - HMAC path unchanged (hex signature, 64 chars, parses as hex)
  - Ed25519 PKCS#8 PEM detected, signed with Ed25519, base64 → URL-encoded
  - Negatives: empty, encrypted PEM marker, plain ASCII secret
  - Backward compat: signature shape and existing field-population behavior
"""
from __future__ import annotations

import base64
import sys
from pathlib import Path
from urllib.parse import parse_qs

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared.signing import (  # noqa: E402
    binance_headers,
    is_ed25519_private_key,
    sign_query,
)


# ── Ed25519 test fixture ────────────────────────────────────────────────────
#
# Deterministic PKCS#8 PEM derived from the 32-byte seed `bytes(range(32))`.
# Generated at import time so no PEM blob is committed to the repo (avoids
# secret-scanner false positives). TEST-ONLY — never reuse in production.

def _make_ed25519_test_pem() -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
    )
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


_ED25519_TEST_PEM = _make_ed25519_test_pem()


# ── is_ed25519_private_key detection ────────────────────────────────────────


def test_detects_ed25519_pem_key() -> None:
    assert is_ed25519_private_key(_ED25519_TEST_PEM) is True


def test_rejects_plain_ascii_hmac_secret() -> None:
    # Typical HMAC secrets are 64-char alphanumeric strings.
    assert is_ed25519_private_key("plain_ascii_hmac_secret") is False
    assert is_ed25519_private_key("a" * 64) is False


def test_rejects_empty_secret() -> None:
    assert is_ed25519_private_key("") is False


def test_rejects_encrypted_pem_marker() -> None:
    # NT-core mirrors this behavior — it can't decrypt encrypted PEMs
    # so it treats them as non-Ed25519 (caller will then fail at sign
    # time with a clearer error).
    enc = (
        "-----BEGIN ENCRYPTED PRIVATE KEY-----\n"
        "garbage\n"
        "-----END ENCRYPTED PRIVATE KEY-----\n"
    )
    assert is_ed25519_private_key(enc) is False


# ── sign_query — HMAC path (existing behavior, unchanged) ──────────────────


def test_hmac_signature_is_hex_64_chars() -> None:
    qs = sign_query({"symbol": "BTCUSDT"}, "test_secret")
    parsed = parse_qs(qs)
    assert "signature" in parsed
    sig = parsed["signature"][0]
    assert len(sig) == 64, "HMAC-SHA256 hex digest is exactly 64 chars"
    int(sig, 16)  # parses as hex — raises if not


def test_hmac_signature_deterministic() -> None:
    # Pin the exact HMAC output so a future signing-helper change can't
    # silently shift the canonical-form bytes.
    qs = sign_query(
        {"symbol": "BTCUSDT", "timestamp": 1700000000000, "recvWindow": 5000},
        "deadbeef",
    )
    sig = parse_qs(qs)["signature"][0]
    # HMAC-SHA256("symbol=BTCUSDT&timestamp=1700000000000&recvWindow=5000",
    #             key="deadbeef")
    import hashlib
    import hmac as _hmac
    expected = _hmac.new(
        b"deadbeef",
        b"symbol=BTCUSDT&timestamp=1700000000000&recvWindow=5000",
        hashlib.sha256,
    ).hexdigest()
    assert sig == expected


def test_hmac_query_string_is_well_formed() -> None:
    qs = sign_query({"symbol": "BTCUSDT"}, "secret")
    parsed = parse_qs(qs)
    assert parsed["symbol"] == ["BTCUSDT"]
    assert "timestamp" in parsed
    assert "recvWindow" in parsed
    assert parsed["recvWindow"] == ["10000"]
    assert "signature" in parsed


def test_caller_can_override_timestamp_and_recvwindow() -> None:
    qs = sign_query(
        {"symbol": "BTCUSDT", "timestamp": 12345, "recvWindow": 10000},
        "secret",
    )
    parsed = parse_qs(qs)
    assert parsed["timestamp"] == ["12345"]
    assert parsed["recvWindow"] == ["10000"]


def test_does_not_mutate_caller_params() -> None:
    params = {"symbol": "BTCUSDT"}
    sign_query(params, "secret")
    assert params == {"symbol": "BTCUSDT"}, "sign_query must not mutate caller dict"


# ── sign_query — Ed25519 path (new under F-3) ──────────────────────────────


def test_ed25519_signature_is_64_byte_base64() -> None:
    qs = sign_query({"symbol": "BTCUSDT"}, _ED25519_TEST_PEM)
    parsed = parse_qs(qs)
    assert "signature" in parsed
    sig = parsed["signature"][0]
    decoded = base64.b64decode(sig)
    assert len(decoded) == 64, "Ed25519 raw signature is exactly 64 bytes"


def test_ed25519_signature_verifies_against_public_key() -> None:
    # Prove the signature is valid Ed25519 over the canonical query string
    # — not just an arbitrary 64-byte blob.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    qs_full = sign_query(
        {"symbol": "BTCUSDT", "timestamp": 1700000000000, "recvWindow": 5000},
        _ED25519_TEST_PEM,
    )
    parsed = parse_qs(qs_full)
    sig_b64 = parsed["signature"][0]
    sig_raw = base64.b64decode(sig_b64)

    canonical = "symbol=BTCUSDT&timestamp=1700000000000&recvWindow=5000"
    private_key = load_pem_private_key(_ED25519_TEST_PEM.encode(), password=None)
    assert isinstance(private_key, Ed25519PrivateKey)
    public_key = private_key.public_key()
    public_key.verify(sig_raw, canonical.encode())  # raises if invalid


def test_ed25519_signature_is_url_safe() -> None:
    # base64 contains +/= which would corrupt a query string — verify
    # the helper URL-encodes the signature so it's safe to inline.
    qs = sign_query({"symbol": "BTCUSDT"}, _ED25519_TEST_PEM)
    sig_segment = qs.rsplit("&signature=", 1)[1]
    # No raw +, /, = in the URL form (they'd be %-encoded as %2B %2F %3D).
    for forbidden in ("+", "/", "="):
        assert forbidden not in sig_segment, (
            f"raw {forbidden!r} in URL-form signature would corrupt the request"
        )


# ── error handling ──────────────────────────────────────────────────────────


def test_sign_query_empty_secret_raises() -> None:
    with pytest.raises(ValueError, match="api_secret is empty"):
        sign_query({"symbol": "BTCUSDT"}, "")


def test_binance_headers_empty_key_raises() -> None:
    with pytest.raises(ValueError, match="api_key is empty"):
        binance_headers("")


def test_binance_headers_returns_apikey_header() -> None:
    headers = binance_headers("MY_API_KEY")
    assert headers == {"X-MBX-APIKEY": "MY_API_KEY"}
