"""Stage 2 live integration tests for central Qdrant vector DB and isolation."""

from __future__ import annotations

import json
import uuid
from contextlib import suppress

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

_QDRANT_INTERNAL_URL = "http://qdrant.services.svc.cluster.local:6333"
_POSTGRES_HOST = "mlflow-postgres.services.svc.cluster.local"


def _run_ephemeral_pod(
    kube: KubeClient,
    *,
    name: str,
    namespace: str,
    image: str,
    command: list[str],
    timeout: float = 45.0,
) -> tuple[int, str]:
    """Run a one-shot pod to completion and delete it afterwards.

    Args:
        kube: Kubernetes CLI client.
        name: Ephemeral pod name.
        namespace: Target namespace.
        image: Container image reference.
        command: Command and arguments executed in the pod.
        timeout: Maximum execution time in seconds.

    Returns:
        Tuple of `(returncode, combined_output)`.
    """
    args = [
        "run",
        name,
        "-n",
        namespace,
        "--rm",
        "-i",
        "--restart=Never",
        f"--image={image}",
        "--command",
        "--",
        *command,
    ]
    try:
        proc = kube.run(args, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout + proc.stderr)
    finally:
        with suppress(Exception):
            kube.delete("pod", name, namespace=namespace, wait=False)


# ---------------------------------------------------------------------------
# StatefulSet Readiness & Network Isolation
# ---------------------------------------------------------------------------


def test_qdrant_statefulset_ready_without_gpu(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify qdrant-0 is ready and does not request any GPU resource limits.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod = kube.get_json("pod", "qdrant-0", namespace=cluster_cfg.services_ns)
    statuses = (pod.get("status") or {}).get("containerStatuses") or []
    assert statuses and statuses[0].get("ready") is True, "qdrant-0 container is not ready"

    containers = (pod.get("spec") or {}).get("containers") or []
    limits = (containers[0].get("resources") or {}).get("limits") or {} if containers else {}
    assert "nvidia.com/gpu" not in limits, f"Qdrant must not request GPU limits, got: {limits}"


@pytest.mark.security
def test_workload_cannot_reach_postgres_5432(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify workload pods are blocked from connecting to PostgreSQL on port 5432.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod_name = f"test-qdrant-db-iso-{uuid.uuid4().hex[:8]}"
    rc, output = _run_ephemeral_pod(
        kube,
        name=pod_name,
        namespace=cluster_cfg.workload_ns,
        image="busybox:1.36",
        command=["nc", "-z", "-w", "3", _POSTGRES_HOST, "5432"],
    )
    assert rc != 0, f"Workload unexpectedly connected to PostgreSQL 5432: {output}"


# ---------------------------------------------------------------------------
# Health Endpoints & Traefik Routing
# ---------------------------------------------------------------------------


def test_qdrant_internal_healthz(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify workload pods pass the internal Qdrant /healthz probe.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod_name = f"test-qdrant-hlth-{uuid.uuid4().hex[:8]}"
    _, output = _run_ephemeral_pod(
        kube,
        name=pod_name,
        namespace=cluster_cfg.workload_ns,
        image="curlimages/curl",
        command=["curl", "-sS", "-m", "5", f"{_QDRANT_INTERNAL_URL}/healthz"],
    )
    assert "healthz check passed" in output.lower(), f"Unexpected /healthz output: {output}"


def test_traefik_routes_qdrant_healthz_and_dashboard(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Traefik routes both Qdrant /healthz and the web dashboard.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    hlth_proc = kube.exec(
        "deploy/hpc-portal",
        ["curl", "-sk", "-m", "5", "https://127.0.0.1:443/qdrant/healthz"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    assert "healthz check passed" in hlth_proc.stdout.lower()

    ui_proc = kube.exec(
        "deploy/hpc-portal",
        ["curl", "-sk", "-m", "5", "https://127.0.0.1:443/qdrant/dashboard"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    assert "qdrant" in ui_proc.stdout.lower(), "Traefik /qdrant/dashboard did not return dashboard"


# ---------------------------------------------------------------------------
# Collection Lifecycle, Similarity Search & PVC Persistence
# ---------------------------------------------------------------------------


def test_qdrant_collection_lifecycle_and_persistence(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Qdrant collection creation, upsert, similarity search, and PVC persistence.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    suffix = uuid.uuid4().hex[:10]
    collection = f"verify_test_{suffix}"
    base_url = f"{_QDRANT_INTERNAL_URL}/collections/{collection}"

    try:
        # Create collection
        _, create_out = _run_ephemeral_pod(
            kube,
            name=f"test-qd-create-{suffix}",
            namespace=cluster_cfg.workload_ns,
            image="curlimages/curl",
            command=[
                "curl",
                "-sS",
                "-m",
                "5",
                "-X",
                "PUT",
                base_url,
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps({"vectors": {"size": 4, "distance": "Cosine"}}),
            ],
        )
        assert '"status":"ok"' in create_out, f"Collection creation failed: {create_out}"

        # Upsert points synchronously
        points_payload = {
            "points": [
                {"id": 1, "vector": [0.05, 0.61, 0.76, 0.74], "payload": {"doc": "lesson-1"}},
                {"id": 2, "vector": [0.19, 0.81, 0.75, 0.11], "payload": {"doc": "lesson-2"}},
                {"id": 3, "vector": [0.91, 0.12, 0.38, 0.22], "payload": {"doc": "lesson-3"}},
            ]
        }
        _, upsert_out = _run_ephemeral_pod(
            kube,
            name=f"test-qd-upsert-{suffix}",
            namespace=cluster_cfg.workload_ns,
            image="curlimages/curl",
            command=[
                "curl",
                "-sS",
                "-m",
                "5",
                "-X",
                "PUT",
                f"{base_url}/points?wait=true",
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps(points_payload),
            ],
        )
        assert '"status":"completed"' in upsert_out, f"Point upsert failed: {upsert_out}"

        # Cosine similarity search
        search_payload = {
            "vector": [0.05, 0.60, 0.75, 0.73],
            "limit": 1,
            "with_payload": True,
        }
        _, search_out = _run_ephemeral_pod(
            kube,
            name=f"test-qd-search-{suffix}",
            namespace=cluster_cfg.workload_ns,
            image="curlimages/curl",
            command=[
                "curl",
                "-sS",
                "-m",
                "5",
                "-X",
                "POST",
                f"{base_url}/points/search",
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps(search_payload),
            ],
        )
        assert '"id":1' in search_out, f"Expected top-1 match id=1, got: {search_out}"

        # Verify persistence on shared storage PVC
        find_proc = kube.exec(
            "deploy/hpc-portal",
            ["find", "/mnt/storage/qdrant", "-name", f"*{collection}*"],
            namespace=cluster_cfg.slurm_ns,
            container="portal",
        )
        assert find_proc.stdout.strip(), f"No PVC storage entries found for {collection}"
    finally:
        with suppress(Exception):
            _run_ephemeral_pod(
                kube,
                name=f"test-qd-del-{suffix}",
                namespace=cluster_cfg.workload_ns,
                image="curlimages/curl",
                command=["curl", "-sS", "-m", "5", "-X", "DELETE", base_url],
            )
