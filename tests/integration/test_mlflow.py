"""Stage 2 live integration tests for central MLflow tracking and persistence."""

from __future__ import annotations

import json
import uuid
from contextlib import suppress

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

_POSTGRES_HOST = "mlflow-postgres.services.svc.cluster.local"
_MLFLOW_INTERNAL_URL = "http://mlflow.services.svc.cluster.local:5000"
_TOLERATION_OVERRIDES = json.dumps(
    {
        "spec": {
            "tolerations": [
                {
                    "key": "slinky.slurm.net/managed-node",
                    "operator": "Exists",
                    "effect": "NoExecute",
                }
            ]
        }
    }
)


def _is_pod_ready(pod: dict[str, object]) -> bool:
    """Return True when the first container in a pod reports ready status.

    Args:
        pod: Parsed Kubernetes Pod manifest.

    Returns:
        True if the first container status has `ready=True`.
    """
    status = pod.get("status")
    if not isinstance(status, dict):
        return False
    statuses = status.get("containerStatuses")
    if not isinstance(statuses, list) or not statuses:
        return False
    first = statuses[0]
    return isinstance(first, dict) and first.get("ready") is True


def _run_ephemeral_pod(
    kube: KubeClient,
    *,
    name: str,
    namespace: str,
    image: str,
    command: list[str],
    image_pull_policy: str | None = None,
    overrides: str | None = None,
    timeout: float = 60.0,
) -> tuple[int, str]:
    """Run a one-shot pod to completion and delete it afterwards.

    Args:
        kube: Kubernetes CLI client.
        name: Ephemeral pod name.
        namespace: Target namespace.
        image: Container image reference.
        command: Command and arguments executed in the pod.
        image_pull_policy: Optional Kubernetes imagePullPolicy.
        overrides: Optional JSON pod spec overrides string.
        timeout: Maximum execution time in seconds.

    Returns:
        Tuple of `(returncode, combined_output)`.
    """
    args = ["run", name, "-n", namespace, "--rm", "-i", "--restart=Never", f"--image={image}"]
    if image_pull_policy:
        args.append(f"--image-pull-policy={image_pull_policy}")
    if overrides:
        args.extend(["--overrides", overrides])
    args.extend(["--command", "--", *command])
    try:
        proc = kube.run(args, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout + proc.stderr)
    finally:
        with suppress(Exception):
            kube.delete("pod", name, namespace=namespace, wait=False)


# ---------------------------------------------------------------------------
# Backend & Server Readiness
# ---------------------------------------------------------------------------


def test_mlflow_postgres_statefulset_ready(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the mlflow-postgres-0 StatefulSet pod is ready.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod = kube.get_json("pod", "mlflow-postgres-0", namespace=cluster_cfg.services_ns)
    assert _is_pod_ready(pod), "mlflow-postgres-0 container is not ready"


@pytest.mark.security
def test_workload_cannot_reach_postgres_5432(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify workload pods are blocked from connecting to PostgreSQL on port 5432.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod_name = f"test-mlflow-db-iso-{uuid.uuid4().hex[:8]}"
    rc, output = _run_ephemeral_pod(
        kube,
        name=pod_name,
        namespace=cluster_cfg.workload_ns,
        image="busybox:1.36",
        command=["nc", "-z", "-w", "3", _POSTGRES_HOST, "5432"],
    )
    assert rc != 0, f"Workload unexpectedly connected to PostgreSQL 5432: {output}"


def test_mlflow_server_deployment_ready(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify at least one MLflow server pod is ready in the services namespace.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pods = kube.get_json(
        "pods",
        namespace=cluster_cfg.services_ns,
        label_selector="app.kubernetes.io/name=mlflow",
    )
    items = pods.get("items") or []
    assert items, "No pods found with label app.kubernetes.io/name=mlflow"
    assert any(_is_pod_ready(item) for item in items), "No MLflow server pod is ready"


# ---------------------------------------------------------------------------
# Health, Gateway Routing & REST API
# ---------------------------------------------------------------------------


def test_mlflow_internal_health_endpoint(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify workload pods receive OK from the internal MLflow /health endpoint.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    pod_name = f"test-mlflow-hlth-{uuid.uuid4().hex[:8]}"
    _, output = _run_ephemeral_pod(
        kube,
        name=pod_name,
        namespace=cluster_cfg.workload_ns,
        image="curlimages/curl",
        command=["curl", "-sS", "-m", "5", f"{_MLFLOW_INTERNAL_URL}/health"],
    )
    assert "OK" in output, f"Unexpected MLflow /health output: {output}"


def test_traefik_routes_mlflow_ui_and_api(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify Traefik routes both the MLflow web UI and REST experiment search API.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    ui_proc = kube.exec(
        "deploy/hpc-portal",
        ["curl", "-sk", "-m", "10", "https://127.0.0.1:443/mlflow/"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    assert "<title>MLflow</title>" in ui_proc.stdout, (
        "Traefik /mlflow UI did not return MLflow HTML"
    )

    api_proc = kube.exec(
        "deploy/hpc-portal",
        [
            "curl",
            "-sk",
            "-m",
            "10",
            "https://127.0.0.1:443/api/2.0/mlflow/experiments/search?max_results=5",
        ],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    payload = json.loads(api_proc.stdout)
    experiments = payload.get("experiments") or []
    assert experiments, f"Expected at least one experiment via Traefik API, got: {api_proc.stdout}"


# ---------------------------------------------------------------------------
# End-to-End Experiment Tracking & Artifact Persistence
# ---------------------------------------------------------------------------


def test_student_mlflow_logging_and_artifact_persistence(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify a student pod can log params, metrics, and artifacts persisted on the PVC.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    marker = uuid.uuid4().hex[:10]
    pod_name = f"test-mlflow-e2e-{marker}"
    script = (
        "import os, mlflow\n"
        f"if not os.environ.get('MLFLOW_TRACKING_URI'):\n"
        f"    mlflow.set_tracking_uri('{_MLFLOW_INTERNAL_URL}')\n"
        "mlflow.set_experiment('automated-test-suite')\n"
        f"with mlflow.start_run(run_name='verify-{marker}') as run:\n"
        "    mlflow.log_param('batch_size', 32)\n"
        "    mlflow.log_metric('loss', 0.042, step=1)\n"
        "    with open('output_metric.json', 'w') as f:\n"
        "        f.write('{\"status\": \"verified\"}')\n"
        "    mlflow.log_artifact('output_metric.json')\n"
        "print('VERIFY_SUCCESS_RUN:' + run.info.run_id)\n"
    )
    run_id = ""
    try:
        _, output = _run_ephemeral_pod(
            kube,
            name=pod_name,
            namespace=cluster_cfg.workload_ns,
            image="interactive-jupyter:latest",
            image_pull_policy="IfNotPresent",
            overrides=_TOLERATION_OVERRIDES,
            command=["python", "-c", script],
            timeout=90.0,
        )
        for line in output.splitlines():
            if "VERIFY_SUCCESS_RUN:" in line:
                run_id = line.split("VERIFY_SUCCESS_RUN:", 1)[1].strip()
                break
        assert run_id, f"MLflow logging probe failed: {output}"

        find_proc = kube.exec(
            "deploy/hpc-portal",
            ["find", "/mnt/storage/mlflow/artifacts", "-name", "output_metric.json"],
            namespace=cluster_cfg.slurm_ns,
            container="portal",
        )
        matches = [ln for ln in find_proc.stdout.splitlines() if run_id in ln]
        assert matches, f"Artifact output_metric.json not found on PVC for run {run_id}"
    finally:
        if run_id:
            with suppress(Exception):
                kube.exec(
                    "deploy/hpc-portal",
                    [
                        "curl",
                        "-sk",
                        "-m",
                        "5",
                        "-X",
                        "POST",
                        "-H",
                        "Content-Type: application/json",
                        "-d",
                        json.dumps({"run_id": run_id}),
                        "https://127.0.0.1:443/api/2.0/mlflow/runs/delete",
                    ],
                    namespace=cluster_cfg.slurm_ns,
                    container="portal",
                    check=False,
                )
