"""Integration tests for the dual-vLLM LiteLLM gateway and inference stack.

Follows the heterogeneous dual-GPU split: L40 (`ai-sandbox-gpu-vm`) serves
`vllm-smart`, `vllm-fast`, and `bge-m3` in the `services` namespace, while
RTX 3060 Ti (`slurm-worker-slurmd-gpu-0`) is reserved exclusively for Slurm
`batch-gpu` compute. Secrets such as `LITELLM_MASTER_KEY` are never printed.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from typing import Any

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = [pytest.mark.integration, pytest.mark.gpu]

INFERENCE_NODE = "ai-sandbox-gpu-vm"
EXPECTED_MODELS = frozenset(
    {"Qwen/Qwen3.5-0.8B", "Qwen/Qwen3.8-27B-FP8", "BAAI/bge-m3"}
)
MIN_FREE_VRAM_MIB = int(os.environ.get("MIN_FREE_VRAM_MIB", "2048"))
INFERENCE_WORKLOADS = (
    "deploy/vllm-smart",
    "deploy/vllm-fast",
    "deploy/litellm",
    "sts/litellm-postgres",
    "deploy/bge-m3",
)


def _skip_if_gpu_maintenance(cluster_cfg: ClusterConfig) -> None:
    """Skip the current test when GPU maintenance mode is enabled.

    Args:
        cluster_cfg: Active cluster configuration.
    """
    if cluster_cfg.gpu_maintenance:
        pytest.skip("CLUSTER_GPU_MAINTENANCE=true — skipping live L40 inference checks.")


def _find_running_pod(kube: KubeClient, namespace: str, label_selector: str) -> str:
    """Find the first Running pod matching a label selector or fail the test.

    Args:
        kube: Kubernetes CLI client.
        namespace: Target namespace.
        label_selector: Kubernetes label selector string.

    Returns:
        Name of the matching Running pod.
    """
    data = kube.get_json(
        "pods",
        namespace=namespace,
        label_selector=label_selector,
    )
    for item in data.get("items", []):
        if item.get("status", {}).get("phase") == "Running":
            return str(item["metadata"]["name"])
    pytest.fail(f"No Running pod matching '{label_selector}' in namespace '{namespace}'.")


def _get_litellm_master_key(kube: KubeClient, services_ns: str) -> str:
    """Read and base64-decode LITELLM_MASTER_KEY from secret/litellm-secret.

    Args:
        kube: Kubernetes CLI client.
        services_ns: Namespace containing `litellm-secret`.

    Returns:
        Decoded LiteLLM master key string.
    """
    proc = kube.run(
        [
            "get",
            "secret",
            "litellm-secret",
            "-n",
            services_ns,
            "-o",
            "jsonpath={.data.LITELLM_MASTER_KEY}",
        ],
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        pytest.fail("LITELLM_MASTER_KEY missing in secret/litellm-secret.")
    return base64.b64decode(proc.stdout.strip()).decode("utf-8")


def _portal_curl(
    kube: KubeClient,
    slurm_ns: str,
    portal_pod: str,
    curl_args: list[str],
    *,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    """Run curl inside the portal pod without leaking secret headers in errors.

    Args:
        kube: Kubernetes CLI client.
        slurm_ns: Namespace hosting the portal pod.
        portal_pod: Name of the Running hpc-portal pod.
        curl_args: Arguments passed to the curl command.
        timeout: Maximum command execution duration in seconds.

    Returns:
        Completed subprocess result from executing curl inside the portal container.
    """
    return kube.exec(
        portal_pod,
        ["curl", *curl_args],
        namespace=slurm_ns,
        container="portal",
        timeout=timeout,
        check=False,
    )


@pytest.fixture
def portal_pod(kube: KubeClient, cluster_cfg: ClusterConfig) -> str:
    """Return the name of a Running hpc-portal pod.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Returns:
        Pod name matching `app=hpc-portal`.
    """
    return _find_running_pod(kube, cluster_cfg.slurm_ns, "app=hpc-portal")


@pytest.fixture
def litellm_key(kube: KubeClient, cluster_cfg: ClusterConfig) -> str:
    """Return the LiteLLM master key after checking GPU maintenance state.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Returns:
        Decoded LiteLLM master key string.
    """
    _skip_if_gpu_maintenance(cluster_cfg)
    return _get_litellm_master_key(kube, cluster_cfg.services_ns)


@pytest.fixture
def netpol_probe_pod(kube: KubeClient, cluster_cfg: ClusterConfig) -> Iterator[str]:
    """Provide a unique probe pod name and delete it from workload on teardown.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Yields:
        Unique pod name for NetworkPolicy egress probing.
    """
    pod_name = f"llm-gw-netpol-probe-{uuid.uuid4().hex[:8]}"
    yield pod_name
    with suppress(Exception):
        kube.delete("pod", pod_name, namespace=cluster_cfg.workload_ns, wait=False)


def test_inference_workloads_ready(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify all central inference and LiteLLM workloads complete rollout cleanly.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _skip_if_gpu_maintenance(cluster_cfg)
    for resource in INFERENCE_WORKLOADS:
        kube.run(
            ["rollout", "status", resource, "-n", cluster_cfg.services_ns, "--timeout=60s"],
            timeout=70.0,
        )


def test_dual_vllm_placement_and_runtime_hardening(
    kube: KubeClient, cluster_cfg: ClusterConfig
) -> None:
    """Verify vLLM Deployments run on L40 with Recreate, offline mode, and tight tolerations.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _skip_if_gpu_maintenance(cluster_cfg)
    for name in ("vllm-smart", "vllm-fast"):
        deploy = kube.get_json("deployment", name, namespace=cluster_cfg.services_ns)
        strategy = deploy.get("spec", {}).get("strategy", {}).get("type")
        assert strategy == "Recreate", f"{name} strategy must be Recreate (got {strategy!r})."

        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        env_map = {e["name"]: e.get("value") for e in container.get("env", [])}
        assert env_map.get("HF_HUB_OFFLINE") == "1", f"{name} must enforce HF_HUB_OFFLINE=1."

        tolerations: list[dict[str, Any]] = pod_spec.get("tolerations", [])
        assert not any(t.get("operator") == "Exists" for t in tolerations), (
            f"{name} must not carry a blanket operator=Exists toleration."
        )

        pod_name = _find_running_pod(
            kube, cluster_cfg.services_ns, f"app.kubernetes.io/name={name}"
        )
        pod = kube.get_json("pod", pod_name, namespace=cluster_cfg.services_ns)
        node_name = pod.get("spec", {}).get("nodeName")
        assert node_name == INFERENCE_NODE, (
            f"{name} pod {pod_name} scheduled on {node_name!r} (expected {INFERENCE_NODE!r})."
        )


def test_l40_vram_floor_and_readonly_model_cache(
    kube: KubeClient, cluster_cfg: ClusterConfig
) -> None:
    """Query L40 VRAM on vllm-smart in services ns (never on slurmd-gpu-0).

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _skip_if_gpu_maintenance(cluster_cfg)
    smart_pod = _find_running_pod(
        kube, cluster_cfg.services_ns, "app.kubernetes.io/name=vllm-smart"
    )
    proc = kube.exec(
        smart_pod,
        ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        namespace=cluster_cfg.services_ns,
        container="vllm-smart",
    )
    free_mib = int(proc.stdout.strip().splitlines()[0].strip())
    assert free_mib >= MIN_FREE_VRAM_MIB, (
        f"L40 free VRAM {free_mib} MiB is below floor {MIN_FREE_VRAM_MIB} MiB."
    )

    write_probe = kube.exec(
        smart_pod,
        ["touch", "/root/.cache/huggingface/.security_probe_test"],
        namespace=cluster_cfg.services_ns,
        container="vllm-smart",
        check=False,
    )
    combined = f"{write_probe.stdout}\n{write_probe.stderr}"
    assert write_probe.returncode != 0 and "Read-only file system" in combined, (
        f"Expected read-only model cache mount, got: {combined.strip()}"
    )

    cache_check = kube.exec(
        smart_pod,
        [
            "python3",
            "-c",
            (
                "import glob, os; "
                "root = '/root/.cache/huggingface/hub'; "
                "valid = [d for d in os.listdir(root) if d.startswith('models--') and any("
                "glob.glob(os.path.join(s, '*.safetensors')) and "
                "os.path.isfile(os.path.join(s, 'config.json')) "
                "for s in glob.glob(os.path.join(root, d, 'snapshots', '*')))]; "
                "assert valid, 'no valid snapshots'; print(len(valid))"
            ),
        ],
        namespace=cluster_cfg.services_ns,
        container="vllm-smart",
    )
    assert int(cache_check.stdout.strip()) >= 1


def test_unauthenticated_models_rejected(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str
) -> None:
    """Verify unauthenticated GET /v1/models requests are rejected with HTTP 401.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
    """
    proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        ["-sk", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5", "https://127.0.0.1/v1/models"],
    )
    assert proc.stdout.strip() == "401", f"Expected HTTP 401, got {proc.stdout.strip()!r}."


def test_authenticated_models_expose_catalog(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str, litellm_key: str
) -> None:
    """Verify authenticated GET /v1/models exposes all expected served models.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
        litellm_key: Decoded LiteLLM master key for Bearer authentication.
    """
    proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        [
            "-skf",
            "--max-time",
            "10",
            "-H",
            f"Authorization: Bearer {litellm_key}",
            "https://127.0.0.1/v1/models",
        ],
    )
    assert proc.returncode == 0, "Authenticated GET /v1/models failed."
    model_ids = {item["id"] for item in json.loads(proc.stdout).get("data", [])}
    missing = sorted(EXPECTED_MODELS - model_ids)
    assert not missing, f"Missing models on /v1/models: {missing} (got {sorted(model_ids)})."


def test_embeddings_endpoint_returns_1024_dim(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str, litellm_key: str
) -> None:
    """Verify POST /v1/embeddings returns a 1024-dimensional BGE-M3 embedding.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
        litellm_key: Decoded LiteLLM master key for Bearer authentication.
    """
    payload = json.dumps({"model": "BAAI/bge-m3", "input": "ci smoke test"})
    proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        [
            "-skf",
            "--max-time",
            "15",
            "-X",
            "POST",
            "https://127.0.0.1/v1/embeddings",
            "-H",
            f"Authorization: Bearer {litellm_key}",
            "-H",
            "Content-Type: application/json",
            "-d",
            payload,
        ],
    )
    assert proc.returncode == 0, "POST /v1/embeddings failed."
    dim = len(json.loads(proc.stdout)["data"][0]["embedding"])
    assert dim == 1024, f"Expected 1024-dim embedding, got {dim}."


def test_vllm_smart_parsers_tool_calls_and_reasoning(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str
) -> None:
    """Verify vllm-smart parses both function tool_calls and reasoning responses.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
    """
    _skip_if_gpu_maintenance(cluster_cfg)
    endpoint = f"http://vllm-smart-service.{cluster_cfg.services_ns}.svc.cluster.local:8001/v1/chat/completions"

    tool_payload = json.dumps(
        {
            "model": "Qwen/Qwen3.8-27B-FP8",
            "messages": [
                {"role": "user", "content": "What is the weather in Tokyo? Use get_weather."}
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get current weather for a city",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                    },
                }
            ],
            "tool_choice": "auto",
            "max_tokens": 1024,
        }
    )
    tool_proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        ["-sf", "-X", "POST", endpoint, "-H", "Content-Type: application/json", "-d", tool_payload],
        timeout=60.0,
    )
    assert tool_proc.returncode == 0 and tool_proc.stdout.strip(), "tool_calls request failed."
    tool_msg = json.loads(tool_proc.stdout)["choices"][0]["message"]
    assert tool_msg.get("tool_calls"), f"Missing tool_calls in response: {tool_msg}"

    reason_payload = json.dumps(
        {
            "model": "Qwen/Qwen3.8-27B-FP8",
            "messages": [
                {
                    "role": "user",
                    "content": "Solve: if 3x + 5 = 20, what is x? Show brief reasoning.",
                }
            ],
            "max_tokens": 512,
        }
    )
    reason_proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        [
            "-sf",
            "-X",
            "POST",
            endpoint,
            "-H",
            "Content-Type: application/json",
            "-d",
            reason_payload,
        ],
        timeout=60.0,
    )
    assert reason_proc.returncode == 0 and reason_proc.stdout.strip(), "reasoning request failed."
    reason_msg = json.loads(reason_proc.stdout)["choices"][0]["message"]
    assert reason_msg.get("reasoning") or reason_msg.get("reasoning_content"), (
        f"Missing reasoning content in response: {reason_msg}"
    )


@pytest.mark.parametrize("route", ["/ui", "/key/generate"])
def test_litellm_admin_routes_not_exposed(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str, route: str
) -> None:
    """Verify LiteLLM admin routes are blocked with HTTP 404 or Portal 401.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
        route: Admin HTTP route path to probe on the ingress endpoint.
    """
    proc = _portal_curl(
        kube,
        cluster_cfg.slurm_ns,
        portal_pod,
        ["-sk", "-w", "\n%{http_code}", "--max-time", "5", f"https://127.0.0.1{route}"],
    )
    lines = proc.stdout.splitlines()
    code = lines[-1] if lines else "000"
    body = "\n".join(lines[:-1])
    if code == "404":
        return
    if code == "401":
        parsed = json.loads(body) if body.strip().startswith("{") else {}
        assert parsed.get("error") == "Unauthorized", f"Unexpected 401 body for {route}: {body}"
        return
    pytest.fail(f"Admin route {route} returned HTTP {code} (expected 404 or Portal 401).")


def test_random_bearer_flood_hits_rate_limit(
    kube: KubeClient, cluster_cfg: ClusterConfig, portal_pod: str
) -> None:
    """Verify rapid requests with random Bearer tokens trigger Traefik HTTP 429.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        portal_pod: Name of a Running hpc-portal pod.
    """
    saw_429 = False
    for idx in range(1, 41):
        proc = _portal_curl(
            kube,
            cluster_cfg.slurm_ns,
            portal_pod,
            [
                "-sk",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--max-time",
                "5",
                "-H",
                f"Authorization: Bearer fake-{idx}",
                "https://127.0.0.1/v1/models",
            ],
        )
        if proc.stdout.strip() == "429":
            saw_429 = True
            break
    assert saw_429, "Random Bearer flood did not trigger Traefik IP 429 within 40 requests."


def test_workload_cannot_reach_litellm_postgres(
    kube: KubeClient, cluster_cfg: ClusterConfig, netpol_probe_pod: str
) -> None:
    """Verify workload pods are blocked from connecting to litellm-postgres:5432.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        netpol_probe_pod: Unique pod name created for NetworkPolicy egress probing.
    """
    cmd = (
        f"nc -zw3 litellm-postgres.{cluster_cfg.services_ns}.svc.cluster.local 5432 "
        "&& echo CONNECTED || echo BLOCKED_TCP"
    )
    kube.run(
        [
            "run",
            netpol_probe_pod,
            "-n",
            cluster_cfg.workload_ns,
            "--image=busybox:1.36",
            "--restart=Never",
            "--command",
            "--",
            "sh",
            "-c",
            cmd,
        ],
        timeout=30.0,
    )
    deadline = time.monotonic() + 60.0
    phase = "Unknown"
    while time.monotonic() < deadline:
        pod = kube.get_json("pod", netpol_probe_pod, namespace=cluster_cfg.workload_ns)
        phase = str((pod.get("status") or {}).get("phase") or "Unknown")
        if phase in {"Succeeded", "Failed"}:
            break
        time.sleep(1.0)
    assert phase == "Succeeded", f"NetworkPolicy probe pod ended in phase={phase!r}"
    logs = kube.run(
        ["logs", netpol_probe_pod, "-n", cluster_cfg.workload_ns],
        timeout=15.0,
        check=False,
    )
    output = f"{logs.stdout}\n{logs.stderr}"
    assert "CONNECTED" not in output, "NetworkPolicy leak: workload reached litellm-postgres:5432."
    assert "BLOCKED_TCP" in output, f"NetworkPolicy probe did not execute cleanly: {output.strip()}"
