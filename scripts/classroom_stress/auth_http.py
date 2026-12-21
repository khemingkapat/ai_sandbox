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
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_hs256_jwt(payload: dict[str, Any], secret: bytes) -> str:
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
    """Mint a vLLM inference Bearer JWT matching portal/auth.go:verifyInferenceToken."""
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
