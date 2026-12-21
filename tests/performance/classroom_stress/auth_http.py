"""JWT minting and stdlib HTTP client helpers."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import ssl
import time
from typing import Any


def b64url_encode(data: bytes) -> str:
    """Encode raw bytes using unpadded URL-safe Base64.

    Args:
        data: Raw byte sequence to encode.

    Returns:
        URL-safe Base64 string without trailing ``=`` padding.
    """
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_hs256_jwt(payload: dict[str, Any], secret: bytes) -> str:
    """Mint a compact HS256-signed JSON Web Token.

    Args:
        payload: JWT claims dictionary to serialize as the token body.
        secret: Shared HMAC-SHA256 signing key bytes.

    Returns:
        Compact ``header.payload.signature`` JWT string.
    """
    header = {"alg": "HS256", "typ": "JWT"}
    h_str = b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_str = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = b64url_encode(
        hmac.new(secret, f"{h_str}.{p_str}".encode(), hashlib.sha256).digest()
    )
    return f"{h_str}.{p_str}.{sig}"


def make_unified_student_jwt(
    sub: str, secret: bytes, prj: str = "project1", exp_delta: int = 3600
) -> str:
    """Mint a Unified JWT v1.2.0 Bearer token matching portal/auth.go & portal/labs.go.

    CRITICAL: Always uses a pre-existing (sub, prj) account so Portal skips
    EnsureStudentProvisioned() and NEVER pollutes Postgres portal_users or
    /mnt/storage/projects/.

    Args:
        sub: Student subject identifier (also populated in ``student_id`` and ``tenant_id``).
        secret: Shared HS256 signing secret configured on the Portal deployment.
        prj: Pre-existing project slug claim. Defaults to ``"project1"``.
        exp_delta: Token lifetime in seconds from the current Unix timestamp.

    Returns:
        HS256-signed Unified JWT string.
    """
    now = int(time.time())
    payload = {
        "sub": sub,
        "student_id": sub,
        "tenant_id": sub,
        "prj": prj,
        "role": "student",
        "iss": "university-lms",
        "aud": "cpe-ai-sandbox",
        "iat": now,
        "exp": now + exp_delta,
    }
    return make_hs256_jwt(payload, secret)


def make_vllm_jwt(sub: str, secret: bytes, exp_delta: int = 3600) -> str:
    """Mint a vLLM inference Bearer JWT matching portal/auth.go:verifyInferenceToken.

    Args:
        sub: Subject identifier recorded in the token.
        secret: Shared HS256 signing key bytes from the ``slurm-auth-jwt`` Secret.
        exp_delta: Token lifetime in seconds from the current Unix timestamp.

    Returns:
        HS256-signed JWT string scoped to the ``vllm-api`` audience.
    """
    now = int(time.time())
    payload = {
        "sub": sub,
        "aud": "vllm-api",
        "iss": "ai-sandbox-portal",
        "iat": now,
        "exp": now + exp_delta,
    }
    return make_hs256_jwt(payload, secret)


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    use_https: bool = False,
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], bytes, float]:
    """Perform an HTTP/HTTPS request using stdlib ``http.client`` and measure latency.

    HTTPS connections skip certificate verification to support local port-forwards
    to Traefik using self-signed or cluster-internal certificates. Transport
    exceptions are caught and returned as status ``0`` with the error message bytes.

    Args:
        host: Target hostname or IP address.
        port: Target TCP port number.
        method: HTTP verb (for example, ``"GET"`` or ``"POST"``).
        path: Request target path including any query string.
        headers: Optional mapping of HTTP request headers.
        body: Optional raw request body bytes.
        use_https: Whether to connect over TLS.
        timeout: Socket timeout in seconds.

    Returns:
        Tuple of ``(status_code, lowercased_headers, response_body, latency_ms)``.
        ``status_code`` is ``0`` when a connection or protocol exception occurs.
    """
    t0 = time.perf_counter()
    conn: http.client.HTTPConnection
    if use_https:
        ctx = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw, (time.perf_counter() - t0) * 1000.0
    except Exception as exc:
        return 0, {}, str(exc).encode("utf-8"), (time.perf_counter() - t0) * 1000.0
    finally:
        with contextlib.suppress(Exception):
            conn.close()
