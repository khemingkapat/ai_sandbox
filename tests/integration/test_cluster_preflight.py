"""Live cluster pre-flight health checks for nodes, core DBs, and GPU allocation.

Replaces the legacy `scripts/verify-ci-hardware.sh` bash wrapper so Stage 2 CI
runs 100% through `pytest` with unified JUnit/HTML reporting.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.gpu_split import INFERENCE_NODE, is_node_ready, parse_gpu_count
from tests.lib.kube import KubeClient, is_pod_ready

pytestmark = pytest.mark.integration


def test_all_cluster_nodes_are_ready(kube: KubeClient) -> None:
    """Verify every node in the K3s fleet reports `Ready=True`.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    nodes: list[dict[str, Any]] = kube.get_json("nodes").get("items", [])
    assert nodes, "Cluster returned zero nodes from `kubectl get nodes`"

    not_ready = [
        node.get("metadata", {}).get("name", "<unknown>")
        for node in nodes
        if not is_node_ready(node)
    ]
    assert not not_ready, f"Cluster nodes not Ready: {not_ready}"


@pytest.mark.parametrize(
    ("pod_name",),
    [
        ("mariadb-0",),
        ("slurm-controller-0",),
    ],
)
def test_core_slurm_control_plane_pods_ready(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    pod_name: str,
) -> None:
    """Verify critical Slurm accounting DB and controller pods are Running and Ready.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration supplying `slurm_ns`.
        pod_name: Target pod name or `app.kubernetes.io/name` label value.
    """
    pods = kube.find_pods(cluster_cfg.slurm_ns, pod_name)
    assert pods, f"[{cluster_cfg.slurm_ns}] {pod_name} pod not found"

    unready = [
        pod.get("metadata", {}).get("name", pod_name)
        for pod in pods
        if not is_pod_ready(pod)
    ]
    assert not unready, f"[{cluster_cfg.slurm_ns}] pods not Running+Ready: {unready}"


def test_services_postgres_ready_when_namespace_active(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify `mlflow-postgres-0` is Running and Ready whenever `services` exists.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration supplying `services_ns`.
    """
    if not kube.namespace_exists(cluster_cfg.services_ns):
        pytest.skip(f"Namespace {cluster_cfg.services_ns!r} is not present on this cluster")

    pods = kube.find_pods(cluster_cfg.services_ns, "mlflow-postgres-0")
    assert pods, f"[{cluster_cfg.services_ns}] mlflow-postgres-0 pod not found"

    unready = [
        pod.get("metadata", {}).get("name", "mlflow-postgres-0")
        for pod in pods
        if not is_pod_ready(pod)
    ]
    assert not unready, f"[{cluster_cfg.services_ns}] pods not Running+Ready: {unready}"


def test_inference_gpu_allocatable_unless_in_maintenance(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Fail fast if inference GPU (L40) disappears while maintenance mode is off.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration supplying `gpu_maintenance`.
    """
    nodes: list[dict[str, Any]] = kube.get_json(
        "nodes", label_selector="gpu-role=inference"
    ).get("items", [])
    assert nodes, (
        f"No cluster node carries label gpu-role=inference (expected {INFERENCE_NODE})"
    )

    inference_gpus = sum(parse_gpu_count(node, field="allocatable") for node in nodes)
    if inference_gpus == 0 and cluster_cfg.gpu_maintenance:
        pytest.skip(
            "CLUSTER_GPU_MAINTENANCE=true and inference GPU (L40) is offline as expected"
        )

    assert inference_gpus >= 1, (
        "Cluster GPU regression detected: allocatable gpu-role=inference GPUs is 0 "
        "while CLUSTER_GPU_MAINTENANCE=false. Check NVIDIA driver, container-toolkit, "
        f"or device plugin on {INFERENCE_NODE}."
    )
