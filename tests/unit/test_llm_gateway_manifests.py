"""Stage 1 offline manifest contract tests for dual-model vLLM and LiteLLM gateway.

Covers L40 dual-vLLM scheduling/VRAM/memory budgets, LiteLLM routing and secret
references, internal NetworkPolicies, and Traefik /v1 IP rate-limiting.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.lib.manifests import (
    extract_flag_value,
    has_exact_toleration,
    load_yaml_docs,
    parse_k8s_memory_gi,
)

pytestmark = pytest.mark.unit

EXPECTED_VLLM_DEPLOYMENTS = ("vllm-fast", "vllm-smart")
MIN_SHM_GI = {"vllm-smart": Decimal("2"), "vllm-fast": Decimal("1")}
SECRET_ENV_NAMES = {
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "DATABASE_URL",
    "POSTGRES_PASSWORD",
}


# ---------------------------------------------------------------------------
# Dual-Model vLLM on L40 (k8s/vllm-deployment.yaml)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def vllm_docs(repo_root: Path) -> list[dict[str, Any]]:
    """Load YAML documents from the dual-model vLLM deployment manifest.

    Args:
        repo_root: Root directory of the repository.

    Returns:
        Parsed YAML documents from `k8s/vllm-deployment.yaml`.
    """
    manifest = repo_root / "k8s" / "vllm-deployment.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    return load_yaml_docs(manifest)


@pytest.fixture(scope="module")
def vllm_deployments(vllm_docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index vLLM Deployment manifests by metadata name.

    Args:
        vllm_docs: Parsed documents from `k8s/vllm-deployment.yaml`.

    Returns:
        Mapping of Deployment name to manifest dictionary.
    """
    return {
        doc["metadata"]["name"]: doc
        for doc in vllm_docs
        if doc.get("kind") == "Deployment"
    }


@pytest.fixture(scope="module")
def vllm_services(vllm_docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index vLLM Service manifests in the services namespace by metadata name.

    Args:
        vllm_docs: Parsed documents from `k8s/vllm-deployment.yaml`.

    Returns:
        Mapping of Service name to manifest dictionary.
    """
    return {
        doc["metadata"]["name"]: doc
        for doc in vllm_docs
        if doc.get("kind") == "Service"
        and (doc.get("metadata") or {}).get("namespace") == "services"
    }


def test_vllm_manifest_defines_exact_two_deployments_in_services_ns(
    vllm_deployments: dict[str, dict[str, Any]],
) -> None:
    """Verify the vLLM manifest defines only vllm-fast and vllm-smart in services.

    Args:
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
    """
    assert set(vllm_deployments.keys()) == set(EXPECTED_VLLM_DEPLOYMENTS)
    for name, dep in vllm_deployments.items():
        assert dep["metadata"].get("namespace") == "services", (
            f"Deployment '{name}' must live in namespace 'services'"
        )


@pytest.mark.parametrize("dep_name", EXPECTED_VLLM_DEPLOYMENTS)
def test_vllm_deployment_scheduling_and_image_invariants(
    vllm_deployments: dict[str, dict[str, Any]],
    dep_name: str,
) -> None:
    """Verify each vLLM Deployment pins the L40 node, image, strategy, and offline mode.

    Args:
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
        dep_name: Name of the parametrized vLLM Deployment under test.
    """
    dep = vllm_deployments[dep_name]
    spec = dep["spec"]
    pod_spec = spec["template"]["spec"]
    container = pod_spec["containers"][0]

    assert (spec.get("strategy") or {}).get("type") == "Recreate"
    assert (pod_spec.get("nodeSelector") or {}).get("kubernetes.io/hostname") == "ai-sandbox-gpu-vm"
    assert has_exact_toleration(
        pod_spec.get("tolerations"),
        key="slinky.slurm.net/managed-node",
        operator="Equal",
        value="slurm-bridge-scheduler",
        effect="NoExecute",
    )
    assert container.get("image") == "vllm/vllm-openai:v0.35.0"

    env_map = {e.get("name"): str(e.get("value", "")) for e in (container.get("env") or [])}
    assert env_map.get("HF_HUB_OFFLINE") == "1"


@pytest.mark.parametrize("dep_name", EXPECTED_VLLM_DEPLOYMENTS)
def test_vllm_deployment_mounts_hf_cache_ro_and_memory_shm(
    vllm_deployments: dict[str, dict[str, Any]],
    dep_name: str,
) -> None:
    """Verify each vLLM Deployment mounts the HF cache read-only and sized memory shm.

    Args:
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
        dep_name: Name of the parametrized vLLM Deployment under test.
    """
    pod_spec = vllm_deployments[dep_name]["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in (pod_spec.get("volumes") or [])}
    mounts = pod_spec["containers"][0].get("volumeMounts") or []

    hf_mounts = [
        m
        for m in mounts
        if ((volumes.get(m["name"]) or {}).get("hostPath") or {}).get("path")
        == "/mnt/storage/models/huggingface"
    ]
    assert hf_mounts, f"{dep_name} must mount hostPath /mnt/storage/models/huggingface"
    assert all(m.get("readOnly") is True for m in hf_mounts)

    shm_mounts = [m for m in mounts if m.get("mountPath") == "/dev/shm"]
    assert shm_mounts, f"{dep_name} must mount /dev/shm"
    shm_empty_dir = (volumes.get(shm_mounts[0]["name"]) or {}).get("emptyDir")
    assert isinstance(shm_empty_dir, dict)
    assert shm_empty_dir.get("medium") == "Memory"
    size_gi = parse_k8s_memory_gi(shm_empty_dir.get("sizeLimit"))
    assert size_gi is not None and size_gi >= MIN_SHM_GI[dep_name]


def test_vllm_fast_waits_for_vllm_smart_health_in_init_container(
    vllm_deployments: dict[str, dict[str, Any]],
) -> None:
    """Verify vllm-fast waits for vllm-smart /health in an init container before starting.

    Args:
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
    """
    pod_spec = vllm_deployments["vllm-fast"]["spec"]["template"]["spec"]
    init_containers = pod_spec.get("initContainers") or []
    target = "vllm-smart-service.services.svc.cluster.local:8001/health"

    blobs = [
        " ".join(
            [str(x) for x in (ic.get("command") or [])]
            + [str(x) for x in (ic.get("args") or [])]
            + [str(e.get("value", "")) for e in (ic.get("env") or [])]
        )
        for ic in init_containers
    ]
    assert any(target in blob for blob in blobs), (
        f"vllm-fast must wait on '{target}' in an initContainer"
    )


def test_vllm_combined_vram_and_host_memory_budgets(
    vllm_deployments: dict[str, dict[str, Any]],
) -> None:
    """Verify combined vLLM GPU utilization and host memory stay within L40 node budgets.

    Args:
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
    """
    total_gpu_util = Decimal("0")
    total_mem_req_gi = Decimal("0")
    total_mem_lim_gi = Decimal("0")

    for name in EXPECTED_VLLM_DEPLOYMENTS:
        container = vllm_deployments[name]["spec"]["template"]["spec"]["containers"][0]
        raw_util = extract_flag_value(
            list(container.get("command") or []) + list(container.get("args") or []),
            "--gpu-memory-utilization",
        )
        assert raw_util is not None, f"{name} missing --gpu-memory-utilization"
        total_gpu_util += Decimal(raw_util)

        resources = container.get("resources") or {}
        req_gi = parse_k8s_memory_gi((resources.get("requests") or {}).get("memory"))
        lim_gi = parse_k8s_memory_gi((resources.get("limits") or {}).get("memory"))
        assert req_gi is not None and lim_gi is not None
        total_mem_req_gi += req_gi
        total_mem_lim_gi += lim_gi

    assert total_gpu_util <= Decimal("0.90")
    assert total_mem_req_gi <= Decimal("24")
    assert total_mem_lim_gi <= Decimal("28")


@pytest.mark.parametrize(
    ("svc_name", "expected_port", "target_dep"),
    [
        ("vllm-service", 8000, "vllm-fast"),
        ("vllm-smart-service", 8001, "vllm-smart"),
    ],
)
def test_vllm_services_expose_expected_ports_and_match_pod_labels(
    vllm_services: dict[str, dict[str, Any]],
    vllm_deployments: dict[str, dict[str, Any]],
    svc_name: str,
    expected_port: int,
    target_dep: str,
) -> None:
    """Verify vLLM Services expose the expected ports and select matching pod labels.

    Args:
        vllm_services: Mapping of vLLM Service name to manifest dictionary.
        vllm_deployments: Mapping of vLLM Deployment name to manifest dictionary.
        svc_name: Name of the Service manifest to validate.
        expected_port: Service port expected to be exposed.
        target_dep: Deployment name whose pod template labels must match the selector.
    """
    svc = vllm_services.get(svc_name)
    assert svc is not None, f"Missing Service '{svc_name}' in namespace 'services'"
    ports = [p.get("port") for p in (svc["spec"].get("ports") or [])]
    assert expected_port in ports

    selector = svc["spec"].get("selector") or {}
    assert selector, f"Service '{svc_name}' has empty selector"
    pod_labels = vllm_deployments[target_dep]["spec"]["template"]["metadata"]["labels"]
    for key, val in selector.items():
        assert pod_labels.get(key) == val


# ---------------------------------------------------------------------------
# LiteLLM Gateway, Postgres, NetworkPolicies & Traefik Security
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel_path", "kind", "name"),
    [
        ("k8s/litellm/02-postgres.yaml", "StatefulSet", "litellm-postgres"),
        ("k8s/litellm/04-deployment.yaml", "Deployment", "litellm"),
    ],
)
def test_litellm_workloads_pin_worker1_and_use_secret_key_refs(
    repo_root: Path,
    rel_path: str,
    kind: str,
    name: str,
) -> None:
    """Verify LiteLLM workloads pin ai-worker1 and source secrets via secretKeyRef.

    Args:
        repo_root: Root directory of the repository.
        rel_path: Repository-relative path to the workload manifest.
        kind: Kubernetes resource kind (e.g. ``StatefulSet`` or ``Deployment``).
        name: Expected metadata name of the workload resource.
    """
    docs = load_yaml_docs(repo_root / rel_path)
    matches = [
        d for d in docs if d.get("kind") == kind and (d.get("metadata") or {}).get("name") == name
    ]
    assert matches, f"{rel_path}: {kind}/{name} not found"

    pod_spec = matches[0]["spec"]["template"]["spec"]
    assert (pod_spec.get("nodeSelector") or {}).get("kubernetes.io/hostname") == "ai-worker1"

    for group in ("initContainers", "containers"):
        for container in pod_spec.get(group) or []:
            for env in container.get("env") or []:
                if env.get("name") in SECRET_ENV_NAMES:
                    assert env.get("value") in (None, ""), (
                        f"{rel_path}: plaintext secret in {env.get('name')}"
                    )
                    assert "secretKeyRef" in (env.get("valueFrom") or {}), (
                        f"{rel_path}: {env.get('name')} must use valueFrom.secretKeyRef"
                    )


def test_litellm_storage_manifest_exists(repo_root: Path) -> None:
    """Verify the LiteLLM storage manifest exists and defines at least one resource.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "litellm" / "01-storage.yaml")
    assert docs, "k8s/litellm/01-storage.yaml must define storage resources"


def test_litellm_configmap_routes_both_models(repo_root: Path) -> None:
    """Verify the LiteLLM ConfigMap routes fast and smart models to their vLLM Services.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "litellm" / "03-configmap.yaml")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None and "config.yaml" in (cm.get("data") or {})

    cfg = yaml.safe_load(cm["data"]["config.yaml"]) or {}
    routes = {
        entry.get("model_name"): str((entry.get("litellm_params") or {}).get("api_base", ""))
        for entry in (cfg.get("model_list") or [])
    }
    assert "vllm-service.services.svc.cluster.local:8000/v1" in routes.get(
        "Qwen/Qwen3.5-0.8B", ""
    )
    assert "vllm-smart-service.services.svc.cluster.local:8001/v1" in routes.get(
        "Qwen/Qwen3.8-27B-FP8", ""
    )


@pytest.mark.parametrize(
    ("rel_path", "expected_ports", "expected_labels"),
    [
        (
            "k8s/network-policies/allow-litellm-postgres-only.yaml",
            {"5432"},
            ("litellm-postgres", "litellm"),
        ),
        (
            "k8s/network-policies/allow-vllm-internal.yaml",
            {"8000", "8001"},
            ("vllm", "litellm", "hpc-portal"),
        ),
        (
            "k8s/network-policies/allow-litellm-portal-only.yaml",
            {"4000"},
            ("litellm", "hpc-portal"),
        ),
    ],
)
def test_llm_gateway_network_policies_restrict_ports_and_selectors(
    repo_root: Path,
    rel_path: str,
    expected_ports: set[str],
    expected_labels: tuple[str, ...],
) -> None:
    """Verify gateway NetworkPolicies restrict ingress to the expected ports and labels.

    Args:
        repo_root: Root directory of the repository.
        rel_path: Repository-relative path to the NetworkPolicy manifest.
        expected_ports: Set of ingress port strings required to be present.
        expected_labels: Tuple of selector/label substrings expected in the policy.
    """
    docs = load_yaml_docs(repo_root / rel_path)
    np_docs = [d for d in docs if d.get("kind") == "NetworkPolicy"]
    assert np_docs, f"{rel_path}: no NetworkPolicy found"

    dumped = yaml.safe_dump(np_docs)
    for label in expected_labels:
        assert label in dumped, f"{rel_path}: missing selector/label {label!r}"

    found_ports = {
        str(p.get("port"))
        for np_doc in np_docs
        for rule in ((np_doc.get("spec") or {}).get("ingress") or [])
        for p in (rule.get("ports") or [])
    }
    assert expected_ports.issubset(found_ports)


def test_traefik_security_configmap_routes_v1_to_litellm_with_ip_ratelimit(
    repo_root: Path,
) -> None:
    """Verify Traefik routes /v1 to LiteLLM using IP-based rate limiting.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "traefik-security-configmap.yaml")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None and "security.yaml" in (cm.get("data") or {})

    http_sec = (yaml.safe_load(cm["data"]["security.yaml"]) or {}).get("http") or {}
    services = http_sec.get("services") or {}
    routers = http_sec.get("routers") or {}
    middlewares = http_sec.get("middlewares") or {}

    servers = ((services.get("vllm-backend") or {}).get("loadBalancer") or {}).get("servers") or []
    urls = [str(s.get("url", "")) for s in servers]
    assert "http://litellm-service.services.svc.cluster.local:4000" in urls

    vllm_router = routers.get("vllm-api") or {}
    assert str(vllm_router.get("rule", "")).strip() == "PathPrefix(`/v1`)"

    vllm_mws = vllm_router.get("middlewares") or []
    for forbidden in ("vllm-forwardauth", "vllm-strip-user-header"):
        assert forbidden not in middlewares
        assert forbidden not in vllm_mws

    source_criterion = (
        ((middlewares.get("vllm-ratelimit") or {}).get("rateLimit") or {}).get("sourceCriterion")
        or {}
    )
    req_hdr = source_criterion.get("requestHeaderName")
    assert req_hdr is None or str(req_hdr).strip().lower() != "authorization"
    assert "ipStrategy" in source_criterion
