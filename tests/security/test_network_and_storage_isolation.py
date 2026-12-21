"""Security baseline tests for RBAC confinement, NetworkPolicy isolation, and ingress TLS."""

from __future__ import annotations

import json
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.security

PROBE_IMAGE = "busybox:1.36"


def _apply_probe_pod(
    kube: KubeClient,
    *,
    name: str,
    namespace: str,
    component: str,
    command: list[str],
) -> None:
    """Apply a minimal unprivileged busybox probe pod manifest to the cluster.

    Args:
        kube: Kubernetes CLI client.
        name: Pod metadata name.
        namespace: Target namespace.
        component: Value for the `app.kubernetes.io/component` label.
        command: Container entrypoint command and arguments.
    """
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/component": component},
            "annotations": {"slurmjob.slinky.slurm.net/exclusive": "false"},
        },
        "spec": {
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "probe",
                    "image": PROBE_IMAGE,
                    "command": command,
                }
            ],
        },
    }
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            encoding="utf-8",
            delete=False,
        ) as handle:
            json.dump(manifest, handle)
            tmp_path = Path(handle.name)
        kube.run(["apply", "-f", str(tmp_path)], timeout=30.0, check=True)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _wait_pod_ready(
    kube: KubeClient,
    name: str,
    *,
    namespace: str,
    timeout_sec: int = 60,
) -> None:
    """Wait until a pod satisfies the Ready condition.

    Args:
        kube: Kubernetes CLI client.
        name: Pod metadata name.
        namespace: Target namespace.
        timeout_sec: Maximum wait duration in seconds.
    """
    kube.run(
        [
            "wait",
            "--for=condition=Ready",
            f"pod/{name}",
            "-n",
            namespace,
            f"--timeout={timeout_sec}s",
        ],
        timeout=float(timeout_sec + 10),
        check=True,
    )


@pytest.fixture
def workload_probe_pod(kube: KubeClient, cluster_cfg: ClusterConfig) -> Iterator[str]:
    """Spawn a short-lived unprivileged probe pod in the workload namespace.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Yields:
        Name of the Ready probe pod in the workload namespace.
    """
    name = f"sec-probe-{uuid.uuid4().hex[:8]}"
    try:
        _apply_probe_pod(
            kube,
            name=name,
            namespace=cluster_cfg.workload_ns,
            component="test-probe",
            command=["sleep", "300"],
        )
        _wait_pod_ready(kube, name, namespace=cluster_cfg.workload_ns, timeout_sec=30)
        yield name
    finally:
        kube.delete("pod", name, namespace=cluster_cfg.workload_ns, wait=False)


# ---------------------------------------------------------------------------
# RBAC Confinement & ServiceAccount Token Absence
# ---------------------------------------------------------------------------


def test_portal_service_account_cannot_read_nodes_or_secrets(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify portal-sa RBAC denies listing or reading nodes and secrets.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    sa = f"system:serviceaccount:{cluster_cfg.slurm_ns}:portal-sa"

    can_get_nodes = kube.run(
        ["auth", "can-i", "get", "nodes", f"--as={sa}"],
        check=False,
    )
    assert can_get_nodes.stdout.strip() == "no", (
        f"RBAC leak: portal-sa can unexpectedly get nodes ({can_get_nodes.stdout.strip()!r})"
    )

    can_get_secrets = kube.run(
        ["auth", "can-i", "get", "secrets", f"--as={sa}", "-n", cluster_cfg.slurm_ns],
        check=False,
    )
    assert can_get_secrets.stdout.strip() == "no", (
        f"RBAC leak: portal-sa can unexpectedly get secrets in {cluster_cfg.slurm_ns} "
        f"({can_get_secrets.stdout.strip()!r})"
    )


def test_workload_pod_omits_service_account_token(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    workload_probe_pod: str,
) -> None:
    """Verify workload pods do not mount a Kubernetes ServiceAccount token.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        workload_probe_pod: Name of the Ready probe pod in the workload namespace.
    """
    proc = kube.exec(
        workload_probe_pod,
        ["test", "-d", "/var/run/secrets/kubernetes.io/serviceaccount"],
        namespace=cluster_cfg.workload_ns,
        check=False,
    )
    assert proc.returncode != 0, (
        "Workload pod has ServiceAccount token mounted despite automountServiceAccountToken: false"
    )


# ---------------------------------------------------------------------------
# NetworkPolicy Egress & Lateral Movement Isolation
# ---------------------------------------------------------------------------


def test_workload_pod_blocked_from_mariadb(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    workload_probe_pod: str,
) -> None:
    """Verify workload pods are blocked from opening TCP connections to MariaDB:3306.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        workload_probe_pod: Name of the Ready probe pod in the workload namespace.
    """
    mariadb_host = f"mariadb.{cluster_cfg.slurm_ns}.svc.cluster.local"
    proc = kube.exec(
        workload_probe_pod,
        ["nc", "-z", "-w", "3", mariadb_host, "3306"],
        namespace=cluster_cfg.workload_ns,
        check=False,
    )
    assert proc.returncode != 0, (
        f"NetworkPolicy leak: workload pod opened TCP socket to {mariadb_host}:3306"
    )


def test_inter_tenant_lateral_tcp_blocked(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify NetworkPolicies block direct lateral TCP traffic between tenant pods.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-a-{suffix}"
    tenant_b = f"tenant-b-{suffix}"
    ns = cluster_cfg.workload_ns
    try:
        _apply_probe_pod(
            kube,
            name=tenant_a,
            namespace=ns,
            component="tenant-a",
            command=["sleep", "300"],
        )
        _apply_probe_pod(
            kube,
            name=tenant_b,
            namespace=ns,
            component="tenant-b",
            command=["sh", "-c", "while true; do nc -l -p 8888; done"],
        )
        _wait_pod_ready(kube, tenant_a, namespace=ns, timeout_sec=60)
        _wait_pod_ready(kube, tenant_b, namespace=ns, timeout_sec=60)

        tenant_b_pod = kube.get_json("pod", tenant_b, namespace=ns)
        tenant_b_ip = str((tenant_b_pod.get("status") or {}).get("podIP") or "")
        assert tenant_b_ip, f"Pod {tenant_b} did not report a podIP"

        proc = kube.exec(
            tenant_a,
            ["nc", "-z", "-w", "3", tenant_b_ip, "8888"],
            namespace=ns,
            check=False,
        )
        assert proc.returncode != 0, (
            f"Lateral isolation failure: {tenant_a} connected to {tenant_b} ({tenant_b_ip}:8888)"
        )
    finally:
        kube.delete("pod", tenant_a, namespace=ns, wait=False)
        kube.delete("pod", tenant_b, namespace=ns, wait=False)


# ---------------------------------------------------------------------------
# Traefik Ingress TLS Redirect & Security Headers
# ---------------------------------------------------------------------------


def test_traefik_redirects_http_to_https(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Traefik redirects plain HTTP requests on port 80 to HTTPS.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    with (
        kube.port_forward("svc/portal", 80, namespace=cluster_cfg.slurm_ns) as http_url,
        httpx.Client(base_url=http_url, follow_redirects=False, timeout=10.0) as client,
    ):
        resp = client.head("/")
    location = resp.headers.get("location", "")
    assert resp.status_code in {301, 308} and location.startswith("https://"), (
        f"Expected HTTP->HTTPS redirect on port 80, got {resp.status_code} location={location!r}"
    )


def test_traefik_sets_security_headers_on_https(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Traefik emits nosniff and sameorigin security headers on HTTPS.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    with kube.port_forward("svc/portal", 443, namespace=cluster_cfg.slurm_ns) as raw_url:
        https_url = raw_url.replace("http://", "https://", 1)
        with httpx.Client(
            base_url=https_url,
            verify=cluster_cfg.tls_verify,
            follow_redirects=False,
            timeout=10.0,
        ) as client:
            resp = client.head("/")
    content_type_opts = resp.headers.get("x-content-type-options", "").lower()
    frame_opts = resp.headers.get("x-frame-options", "").lower()
    assert content_type_opts == "nosniff", (
        f"Missing/invalid X-Content-Type-Options header: {content_type_opts!r}"
    )
    assert frame_opts == "sameorigin", (
        f"Missing/invalid X-Frame-Options header: {frame_opts!r}"
    )
