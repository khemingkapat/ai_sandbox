"""Pure HS256 JWT helpers for dev/test authentication against the Portal."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def mint_hs256_jwt(
    sub: str,
    role: str,
    secret: str,
    *,
    iss: str = "university-sso",
    aud: str = "cpe-ai-sandbox",
    ttl_sec: int = 600,
    now: int | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Mint a compact HS256 JWT matching Unified JWT v1.2.0 claims.

    Args:
        sub: Subject identifier (e.g., ``user1``).
        role: RBAC role claim (e.g., ``student``, ``instructor``, ``admin``).
        secret: Shared HMAC-SHA256 signing secret.
        iss: Token issuer claim.
        aud: Target audience claim.
        ttl_sec: Token lifetime in seconds from ``now``.
        now: Optional Unix timestamp for deterministic testing.
        extra_claims: Additional custom claims merged into the payload.

    Returns:
        Compact three-segment JWT string (``header.payload.signature``).
    """
    issued_at = int(time.time()) if now is None else now
    header = {"alg": "HS256", "typ": "JWT"}
    payload: dict[str, Any] = {
        "iss": iss,
        "sub": sub,
        "aud": aud,
        "role": role,
        "iat": issued_at,
        "exp": issued_at + ttl_sec,
    }
    if extra_claims:
        payload.update(extra_claims)

    hdr_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    pld_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{hdr_b64}.{pld_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{hdr_b64}.{pld_b64}.{_b64url_encode(sig)}"


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode the payload segment of a JWT without verifying its signature.

    Args:
        token: Compact JWT string containing three dot-separated segments.

    Returns:
        Parsed JSON payload dictionary.

    Raises:
        ValueError: If ``token`` does not contain exactly three segments.
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError(f"Expected 3 JWT segments, got {len(parts)}")
    return json.loads(_b64url_decode(parts[1]).decode("utf-8"))
