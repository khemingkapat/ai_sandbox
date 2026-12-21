"""Stage 2 live integration tests for self-service identity and project provisioning."""

from __future__ import annotations

import json

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

_EXTRAUSERS_PASSWD = "/mnt/storage/common/etc/passwd"
_SLURMRESTD_PING_URL = "http://slurm-restapi:6820/slurm/v0.0.42/ping"


def test_postgres_statefulset_ready(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the mlflow-postgres StatefulSet reports at least one ready replica.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    sts = kube.get_json("statefulset", "mlflow-postgres", namespace=cluster_cfg.services_ns)
    ready = int((sts.get("status") or {}).get("readyReplicas") or 0)
    assert ready >= 1, f"Expected >= 1 ready mlflow-postgres replica, got {ready}"


@pytest.mark.security
def test_postgres_network_policy_allows_portal(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify allow-postgres-internal permits access from the Portal namespace or pod.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    netpol = kube.get_json(
        "netpol",
        "allow-postgres-internal",
        namespace=cluster_cfg.services_ns,
    )
    rendered = json.dumps(netpol.get("spec") or {})
    assert "hpc-portal" in rendered or cluster_cfg.slurm_ns in rendered, (
        "NetworkPolicy allow-postgres-internal does not allow portal/slurm access"
    )


def test_portal_deployment_configures_database_url(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify deploy/hpc-portal configures a non-empty DATABASE_URL env var or secret ref.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    deploy = kube.get_json("deploy", "hpc-portal", namespace=cluster_cfg.slurm_ns)
    containers = ((deploy.get("spec") or {}).get("template") or {}).get("spec", {}).get(
        "containers"
    ) or []
    portal = next((c for c in containers if c.get("name") == "portal"), None)
    assert portal is not None, "Container 'portal' not found in deploy/hpc-portal"

    env_list = portal.get("env") or []
    db_env = next((e for e in env_list if e.get("name") == "DATABASE_URL"), None)
    assert db_env is not None, "DATABASE_URL env var not configured on hpc-portal"
    has_value = bool(db_env.get("value")) or bool(db_env.get("valueFrom"))
    assert has_value, "DATABASE_URL env var is empty and has no valueFrom reference"


def test_shared_extrausers_passwd_exists(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the shared libnss-extrausers passwd file exists on persistent storage.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    proc = kube.exec(
        "deploy/hpc-portal",
        ["test", "-f", _EXTRAUSERS_PASSWD],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
        check=False,
    )
    assert proc.returncode == 0, f"Missing shared extrausers file: {_EXTRAUSERS_PASSWD}"


def test_baseline_user_preserved_in_extrausers(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify baseline user1 (UID 1001) remains present in the shared extrausers passwd.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    proc = kube.exec(
        "deploy/hpc-portal",
        ["grep", "-c", "^user1:x:1001:", _EXTRAUSERS_PASSWD],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
        check=False,
    )
    count = int(proc.stdout.strip() or "0") if proc.returncode == 0 else 0
    assert count >= 1, "Baseline user1 (UID 1001) not found in shared extrausers passwd"


def test_slurmrestd_ping_authenticated_from_portal(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Portal can authenticate to slurmrestd with a Slurm JWT and receive UP.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    token_proc = kube.exec(
        "slurm-controller-0",
        ["scontrol", "token", "username=root"],
        namespace=cluster_cfg.slurm_ns,
        container="slurmctld",
    )
    raw_token = token_proc.stdout.strip()
    token = raw_token.removeprefix("SLURM_JWT=").strip()
    assert token, "Failed to mint Slurm JWT for root"

    ping_proc = kube.exec(
        "deploy/hpc-portal",
        [
            "curl",
            "-sS",
            "-m",
            "10",
            "-w",
            "\nHTTP_CODE:%{http_code}",
            "-H",
            f"X-SLURM-USER-TOKEN: {token}",
            "-H",
            "X-SLURM-USER-NAME: root",
            _SLURMRESTD_PING_URL,
        ],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    body, _, code_line = ping_proc.stdout.rpartition("\nHTTP_CODE:")
    status_code = code_line.strip()
    assert status_code == "200", f"slurmrestd ping returned HTTP {status_code}: {body}"
    assert '"pinged": "UP"' in body or '"pinged":"UP"' in body, (
        f"Unexpected slurmrestd ping response: {body}"
    )
