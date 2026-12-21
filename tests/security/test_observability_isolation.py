"""Stage 2 live security and placement isolation tests for the observability stack.

Verifies student/GPU node capacity isolation (monitoring control-plane pods
pinned strictly to `ai-worker1`), zero GPU resource claims by `dcgm-exporter`,
and Traefik edge rejection of external `/metrics` requests vs internal access.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.security

MONITORING_NS = "monitoring"
ALLOWED_CONTROL_PLANE_NODE = "ai-worker1"
FORBIDDEN_CONTROL_PLANE_NODES = frozenset(
    {"ai-worker2", "ai-worker3", "ai-sandbox-gpu-vm", "ai-sandbox-gpu02"}
)


def _is_exporter_daemonset_pod(pod: dict[str, Any]) -> bool:
    """Return True if a pod belongs to node-exporter or dcgm-exporter DaemonSet.

    Args:
        pod: Kubernetes Pod resource dictionary.

    Returns:
        True when the pod is owned by a DaemonSet or named for node/dcgm exporter.
    """
    meta = pod.get("metadata") or {}
    name = str(meta.get("name", ""))
    if "node-exporter" in name or "dcgm-exporter" in name:
        return True
    owners = meta.get("ownerReferences") or []
    return any(isinstance(o, dict) and o.get("kind") == "DaemonSet" for o in owners)


def test_monitoring_control_plane_pods_pinned_to_worker1(kube: KubeClient) -> None:
    """Verify all non-DaemonSet monitoring pods run strictly on ai-worker1.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    pods: list[dict[str, Any]] = kube.get_json("pods", namespace=MONITORING_NS).get("items") or []
    control_plane_pods = [p for p in pods if not _is_exporter_daemonset_pod(p)]
    assert control_plane_pods, "Expected non-DaemonSet control-plane pods in monitoring namespace"

    misplaced: list[str] = []
    for pod in control_plane_pods:
        name = str((pod.get("metadata") or {}).get("name", ""))
        node = str((pod.get("spec") or {}).get("nodeName") or "")
        if node in FORBIDDEN_CONTROL_PLANE_NODES or node != ALLOWED_CONTROL_PLANE_NODE:
            misplaced.append(f"{name} -> {node or '<unscheduled>'}")

    assert not misplaced, (
        f"Monitoring control-plane pods must be pinned strictly to {ALLOWED_CONTROL_PLANE_NODE}: "
        f"{misplaced}"
    )


def test_dcgm_exporter_claims_zero_gpus_and_runs_only_on_gpu_nodes(kube: KubeClient) -> None:
    """Verify live dcgm-exporter requests zero nvidia.com/gpu and runs only on GPU nodes.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    ds = kube.get_json("daemonset", "dcgm-exporter", namespace=MONITORING_NS)
    containers: list[dict[str, Any]] = (
        (((ds.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    )
    assert containers, "dcgm-exporter DaemonSet has no containers"

    for container in containers:
        resources = container.get("resources") or {}
        requests = resources.get("requests") or {}
        limits = resources.get("limits") or {}
        assert "nvidia.com/gpu" not in requests, (
            f"dcgm-exporter container {container.get('name')} must not request nvidia.com/gpu"
        )
        assert "nvidia.com/gpu" not in limits, (
            f"dcgm-exporter container {container.get('name')} must not limit nvidia.com/gpu"
        )

    gpu_nodes_data = kube.get_json("nodes", label_selector="accelerator=nvidia-gpu")
    gpu_node_names = {
        str((n.get("metadata") or {}).get("name", ""))
        for n in (gpu_nodes_data.get("items") or [])
    }
    assert gpu_node_names, "Expected at least one node labeled accelerator=nvidia-gpu"

    pods = kube.get_json("pods", namespace=MONITORING_NS).get("items") or []
    dcgm_pods = [
        p for p in pods if "dcgm-exporter" in str((p.get("metadata") or {}).get("name", ""))
    ]
    assert dcgm_pods, "Expected at least one dcgm-exporter pod in monitoring namespace"

    for pod in dcgm_pods:
        node_name = str((pod.get("spec") or {}).get("nodeName") or "")
        assert node_name in gpu_node_names, (
            f"dcgm-exporter pod {(pod.get('metadata') or {}).get('name')} scheduled on non-GPU "
            f"node {node_name!r} (GPU nodes: {sorted(gpu_node_names)})"
        )


def test_external_metrics_blocked_while_internal_metrics_accessible(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Traefik HTTPS rejects /metrics with 403 while internal :8080/metrics returns 200.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    with kube.port_forward("svc/portal", 443, namespace=cluster_cfg.slurm_ns) as raw_https:
        https_url = raw_https.replace("http://", "https://", 1)
        with httpx.Client(
            base_url=https_url,
            verify=cluster_cfg.tls_verify,
            follow_redirects=False,
            timeout=10.0,
        ) as ext_client:
            ext_resp = ext_client.get("/metrics")
    assert ext_resp.status_code == 403, (
        f"Expected Traefik HTTPS /metrics to return 403, got HTTP {ext_resp.status_code}"
    )

    with (
        kube.port_forward("svc/portal", 8080, namespace=cluster_cfg.slurm_ns) as internal_url,
        httpx.Client(base_url=internal_url, follow_redirects=False, timeout=10.0) as int_client,
    ):
        int_resp = int_client.get("/metrics")
    assert int_resp.status_code == 200, (
        f"Expected internal portal :8080/metrics to return 200, got HTTP {int_resp.status_code}"
    )
    assert "portal_http_requests_total" in int_resp.text, (
        "Internal /metrics response missing expected metric 'portal_http_requests_total'"
    )
