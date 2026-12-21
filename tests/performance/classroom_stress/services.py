"""Central AI services contention probes (Qdrant, MLflow, and L40 vLLM)."""

from __future__ import annotations

import concurrent.futures
import json
from typing import Any

from .auth_http import http_request, make_vllm_jwt
from .config import (
    DEFAULT_VLLM_MAX_TOKENS,
    DEFAULT_VLLM_MODEL,
    DEFAULT_VLLM_PROFILE,
    STRESS_USER_PREFIX,
    VLLM_REALISTIC_TOPICS,
    percentile,
)


def build_vllm_prompt(idx: int, profile: str = DEFAULT_VLLM_PROFILE) -> str:
    """Build a unique per-student prompt so prefix caching cannot collapse requests.

    Args:
        idx: Zero-based probe index used to diversify the prompt text and topic.
        profile: Prompt profile selector (``"smoke"`` or ``"realistic"``).

    Returns:
        Prompt string tailored to the requested probe index and profile.
    """
    student_tag = f"{STRESS_USER_PREFIX}{idx:02d}"
    if profile == "smoke":
        return f"[{student_tag} req-{idx}] Reply with OK."
    topic = VLLM_REALISTIC_TOPICS[idx % len(VLLM_REALISTIC_TOPICS)]
    return (
        f"Student {student_tag} (exercise #{idx:02d}, seed={idx * 7919 + 13}): "
        f"Explain {topic} concisely in numbered bullet points with one small Python "
        f"or math example suitable for an undergraduate AI engineering lab."
    )


def discover_vllm_model(traefik_https_port: int, vllm_secret: bytes | None) -> str:
    """Best-effort auto-discovery via GET /v1/models, falling back to DEFAULT_VLLM_MODEL.

    Args:
        traefik_https_port: Local loopback HTTPS port forwarded to Traefik.
        vllm_secret: Optional HS256 signing secret for the vLLM Bearer token.

    Returns:
        First model ID reported by ``/v1/models``, or ``DEFAULT_VLLM_MODEL`` on fallback.
    """
    headers: dict[str, str] = {}
    if vllm_secret:
        token = make_vllm_jwt(f"{STRESS_USER_PREFIX}00", vllm_secret)
        headers["Authorization"] = f"Bearer {token}"
    code, _, raw, _ = http_request(
        "127.0.0.1",
        traefik_https_port,
        "GET",
        "/v1/models",
        headers=headers,
        use_https=True,
        timeout=10.0,
    )
    if code == 200:
        try:
            data = json.loads(raw.decode("utf-8"))
            models = data.get("data", [])
            if models and isinstance(models, list) and models[0].get("id"):
                return str(models[0]["id"])
        except Exception:
            pass
    return DEFAULT_VLLM_MODEL


def run_central_services_contention(
    n_probes: int,
    traefik_https_port: int,
    vllm_secret: bytes | None,
    skip_vllm: bool,
    vllm_model: str = DEFAULT_VLLM_MODEL,
    vllm_max_tokens: int = DEFAULT_VLLM_MAX_TOKENS,
    vllm_profile: str = DEFAULT_VLLM_PROFILE,
) -> dict[str, Any]:
    """Concurrently probe Qdrant, MLflow, and L40 vLLM through Traefik HTTPS.

    Explicitly classifies Traefik 429 (global vllm-inflight: 15) separately from L40 5xx.

    Args:
        n_probes: Number of concurrent probes issued to each central service.
        traefik_https_port: Local loopback HTTPS port forwarded to Traefik.
        vllm_secret: Optional HS256 signing secret for minting vLLM Bearer JWTs.
        skip_vllm: When ``True``, bypass vLLM chat completion probes.
        vllm_model: Model identifier sent in vLLM chat completion requests.
        vllm_max_tokens: Maximum tokens requested per vLLM completion.
        vllm_profile: Prompt profile name (``"smoke"`` or ``"realistic"``).

    Returns:
        Dictionary with per-service status counts and p50/p95 latencies for
        ``qdrant``, ``mlflow``, and ``vllm``.
    """
    qdrant_codes: list[int] = []
    qdrant_latencies_ms: list[float] = []
    mlflow_codes: list[int] = []
    mlflow_latencies_ms: list[float] = []
    vllm_codes: list[int] = []
    vllm_latencies_ms: list[float] = []

    def probe_qdrant(_idx: int) -> tuple[int, float]:
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "GET",
            "/qdrant/collections",
            use_https=True,
            timeout=15.0,
        )
        return code, lat

    def probe_mlflow(_idx: int) -> tuple[int, float]:
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "GET",
            "/api/2.0/mlflow/experiments/search?max_results=5",
            use_https=True,
            timeout=15.0,
        )
        return code, lat

    def probe_vllm(idx: int) -> tuple[int, float]:
        if skip_vllm or not vllm_secret:
            return -1, 0.0
        token = make_vllm_jwt(f"{STRESS_USER_PREFIX}{idx:02d}", vllm_secret)
        payload = json.dumps(
            {
                "model": vllm_model,
                "messages": [{"role": "user", "content": build_vllm_prompt(idx, vllm_profile)}],
                "max_tokens": vllm_max_tokens,
                "temperature": 0.0,
            }
        ).encode("utf-8")
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "POST",
            "/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=payload,
            use_https=True,
            timeout=25.0,
        )
        return code, lat

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(6, n_probes * 2)) as ex:
        q_futs = [ex.submit(probe_qdrant, i) for i in range(n_probes)]
        m_futs = [ex.submit(probe_mlflow, i) for i in range(n_probes)]
        v_futs = (
            [ex.submit(probe_vllm, i) for i in range(n_probes)]
            if (not skip_vllm and vllm_secret)
            else []
        )

        for f in concurrent.futures.as_completed(q_futs):
            code, lat = f.result()
            qdrant_codes.append(code)
            if code == 200:
                qdrant_latencies_ms.append(lat)
        for f in concurrent.futures.as_completed(m_futs):
            code, lat = f.result()
            mlflow_codes.append(code)
            if code == 200:
                mlflow_latencies_ms.append(lat)
        for f in concurrent.futures.as_completed(v_futs):
            code, lat = f.result()
            if code != -1:
                vllm_codes.append(code)
                if code == 200:
                    vllm_latencies_ms.append(lat)

    return {
        "qdrant": {
            "probes": len(qdrant_codes),
            "http_200": qdrant_codes.count(200),
            "errors": sum(1 for c in qdrant_codes if c != 200),
            "latency_ms_p50": percentile(qdrant_latencies_ms, 50),
            "latency_ms_p95": percentile(qdrant_latencies_ms, 95),
        },
        "mlflow": {
            "probes": len(mlflow_codes),
            "http_200": mlflow_codes.count(200),
            "errors": sum(1 for c in mlflow_codes if c != 200),
            "latency_ms_p50": percentile(mlflow_latencies_ms, 50),
            "latency_ms_p95": percentile(mlflow_latencies_ms, 95),
        },
        "vllm": {
            "skipped": skip_vllm or not vllm_secret,
            "probes": len(vllm_codes),
            "http_200": vllm_codes.count(200),
            "traefik_429_inflight_or_ratelimit": vllm_codes.count(429),
            "l40_5xx": sum(1 for c in vllm_codes if 500 <= c < 600),
            "other_errors": sum(
                1 for c in vllm_codes if c not in (200, 429) and not (500 <= c < 600)
            ),
            "latency_ms_p50": percentile(vllm_latencies_ms, 50),
            "latency_ms_p95": percentile(vllm_latencies_ms, 95),
        },
    }
