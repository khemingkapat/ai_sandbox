"""Live cluster pre-flight health checks for nodes, core DBs, and GPU allocation.

Replaces the legacy `scripts/verify-ci-hardware.sh` bash wrapper so Stage 2 CI
runs 100% through `pytest` with unified JUnit/HTML reporting.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.gpu_split import is_node_ready, parse_gpu_count
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration


def _pod_phase(kube: KubeClient, namespace: str, name: str) -> str | None:
    """Return the phase of a pod matched by `app.kubernetes.io/name` or direct name.

    Args:
        kube: Reachable Kubernetes CLI client.
        namespace: Namespace containing the target pod.
        name: Label value or direct pod metadata name.

    Returns:
        Pod phase string (e.g. `'Running'`), or `None` if no matching pod exists.
    """
    labeled = kube.get_json(
        "pods",
        namespace=namespace,
        label_selector=f"app.kubernetes.io/name={name}",
    )
    items: list[dict[str, Any]] = labeled.get("items", [])
    if items:
        phase = items[0].get("status", {}).get("phase")
        return str(phase) if phase is not None else None

    proc = kube.run(
        ["get", "pod", "-n", namespace, name, "-o", "jsonpath={.status.phase}"],
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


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
def test_core_slurm_control_plane_pods_running(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    pod_name: str,
) -> None:
    """Verify critical Slurm accounting DB and controller pods are Running.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration supplying `slurm_ns`.
        pod_name: Target pod name or `app.kubernetes.io/name` label value.
    """
    phase = _pod_phase(kube, cluster_cfg.slurm_ns, pod_name)
    assert phase == "Running", (
        f"[{cluster_cfg.slurm_ns}] {pod_name} is not Running (phase={phase!r})"
    )


def test_services_postgres_running_when_namespace_active(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify `mlflow-postgres-0` is Running whenever the `services` namespace exists.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration supplying `services_ns`.
    """
    ns_check = kube.run(["get", "ns", cluster_cfg.services_ns], check=False)
    if ns_check.returncode != 0:
        pytest.skip(f"Namespace {cluster_cfg.services_ns!r} is not present on this cluster")

    phase = _pod_phase(kube, cluster_cfg.services_ns, "mlflow-postgres-0")
    assert phase == "Running", (
        f"[{cluster_cfg.services_ns}] mlflow-postgres-0 is not Running (phase={phase!r})"
    )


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
    inference_gpus = sum(parse_gpu_count(node, field="allocatable") for node in nodes)

    if inference_gpus == 0 and cluster_cfg.gpu_maintenance:
        pytest.skip(
            "CLUSTER_GPU_MAINTENANCE=true and inference GPU (L40) is offline as expected"
        )

    assert inference_gpus >= 1, (
        "Cluster GPU regression detected: allocatable gpu-role=inference GPUs is 0 "
        "while CLUSTER_GPU_MAINTENANCE=false. Check NVIDIA driver, container-toolkit, "
        "or device plugin on ai-sandbox-gpu-vm."
    )
