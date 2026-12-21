"""Stage 2 live integration & security tests for Portal Unified JWT auth and One-Click Labs."""

from __future__ import annotations

import re
from collections.abc import Callable

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration


@pytest.fixture
def first_seeded_lab(
    portal_http: httpx.Client,
    jwt_factory: Callable[..., str],
) -> str:
    """Discover a real seeded lab notebook from /api/labs to avoid hardcoded curriculum drift.

    Args:
        portal_http: HTTP client configured for the Portal API.
        jwt_factory: Factory callable that mints signed test JWTs.

    Returns:
        Relative path of the first seeded lab notebook.
    """
    token = jwt_factory("user1", role="student")
    resp = portal_http.get("/api/labs", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, f"GET /api/labs failed: {resp.status_code} {resp.text}"
    labs = resp.json().get("labs") or []
    assert labs, "No seeded labs returned by GET /api/labs"
    return str(labs[0]["path"])


# ---------------------------------------------------------------------------
# Cluster Readiness & Unified JWT Auth Contracts
# ---------------------------------------------------------------------------


def test_traefik_security_configmap_exists(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the traefik-security-config ConfigMap exists and defines security.yaml.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    cm = kube.get_json("cm", "traefik-security-config", namespace=cluster_cfg.slurm_ns)
    assert (cm.get("data") or {}).get("security.yaml"), "traefik-security-config missing data"


def test_portal_deployment_has_ready_replica(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify the hpc-portal Deployment reports at least one ready replica.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    deploy = kube.get_json("deploy", "hpc-portal", namespace=cluster_cfg.slurm_ns)
    ready = int((deploy.get("status") or {}).get("readyReplicas") or 0)
    assert ready >= 1, f"Expected >= 1 ready hpc-portal replica, got {ready}"


@pytest.mark.security
def test_unauthenticated_api_verify_returns_401(portal_http: httpx.Client) -> None:
    """Verify unauthenticated JSON requests to /api/auth/verify return HTTP 401.

    Args:
        portal_http: HTTP client configured for the Portal API.
    """
    resp = portal_http.get("/api/auth/verify", headers={"Accept": "application/json"})
    assert resp.status_code == 401


@pytest.mark.security
def test_unauthenticated_html_verify_redirects_302(portal_http: httpx.Client) -> None:
    """Verify unauthenticated HTML requests to /api/auth/verify redirect with HTTP 302.

    Args:
        portal_http: HTTP client configured for the Portal API.
    """
    resp = portal_http.get("/api/auth/verify", headers={"Accept": "text/html"})
    assert resp.status_code == 302


@pytest.mark.security
def test_sso_rejects_missing_token_with_401(portal_http: httpx.Client) -> None:
    """Verify /api/auth/sso rejects requests missing a token with HTTP 401.

    Args:
        portal_http: HTTP client configured for the Portal API.
    """
    resp = portal_http.get("/api/auth/sso")
    assert resp.status_code == 401


@pytest.mark.security
def test_admin_status_denies_unauthenticated_request(portal_http: httpx.Client) -> None:
    """Verify /api/admin/status denies unauthenticated access with HTTP 401 or 403.

    Args:
        portal_http: HTTP client configured for the Portal API.
    """
    resp = portal_http.get("/api/admin/status")
    assert resp.status_code in {401, 403}


# ---------------------------------------------------------------------------
# One-Click Lab Launcher & Read-Only Curriculum Isolation
# ---------------------------------------------------------------------------


def test_labs_directory_seeded_with_staff_group_permissions(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify /mnt/storage/labs has mode 2775, staff GID 2999, and seeded notebooks.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    stat_proc = kube.exec(
        "deploy/hpc-portal",
        ["stat", "-c", "%a:%g", "/mnt/storage/labs"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    assert stat_proc.stdout.strip() == "2775:2999"

    find_proc = kube.exec(
        "deploy/hpc-portal",
        ["find", "/mnt/storage/labs", "-maxdepth", "2", "-name", "*.ipynb"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    notebooks = [line.strip() for line in find_proc.stdout.splitlines() if line.strip()]
    assert notebooks, "Expected at least one seeded .ipynb notebook under /mnt/storage/labs"


def test_api_labs_lists_curriculum_modules(
    portal_http: httpx.Client,
    jwt_factory: Callable[..., str],
) -> None:
    """Verify authenticated GET /api/labs returns at least one .ipynb curriculum module.

    Args:
        portal_http: HTTP client configured for the Portal API.
        jwt_factory: Factory callable that mints signed test JWTs.
    """
    # Arrange
    token = jwt_factory("user1", role="student")

    # Act
    resp = portal_http.get("/api/labs", headers={"Authorization": f"Bearer {token}"})

    # Assert
    assert resp.status_code == 200
    labs = resp.json().get("labs") or []
    assert len(labs) >= 1
    assert all(str(item.get("path", "")).endswith(".ipynb") for item in labs)


@pytest.mark.security
def test_launch_rejects_path_traversal_with_400(
    portal_http: httpx.Client,
    jwt_factory: Callable[..., str],
) -> None:
    """Verify /launch rejects path-traversal lab parameters with HTTP 400.

    Args:
        portal_http: HTTP client configured for the Portal API.
        jwt_factory: Factory callable that mints signed test JWTs.
    """
    token = jwt_factory("user1", role="student")
    resp = portal_http.get(
        "/launch",
        params={"lab": "../../etc/passwd"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 400


@pytest.mark.security
def test_student_lab_launch_redirects_and_mounts_labs_read_only(
    portal_http: httpx.Client,
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    jwt_factory: Callable[..., str],
    session_cleanup: list[str],
    first_seeded_lab: str,
) -> None:
    """Verify student /launch redirects to JupyterLab with labs mounted read-only.

    Args:
        portal_http: HTTP client configured for the Portal API.
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        jwt_factory: Factory callable that mints signed test JWTs.
        session_cleanup: List collecting session IDs for teardown deletion.
        first_seeded_lab: Relative path of a seeded lab notebook.
    """
    # Arrange
    token = jwt_factory("user1", role="student")
    expected_loc = re.compile(
        rf"^/user1/jupyterlab/(?P<sid>[a-zA-Z0-9-]+)/lab/tree/labs/{re.escape(first_seeded_lab)}$"
    )

    # Act (Portal's waitForLabReady polls up to 20s on cold pod start)
    resp = portal_http.get(
        "/launch",
        params={"lab": first_seeded_lab},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )

    # Assert redirect & register cleanup immediately
    assert resp.status_code == 302
    location = resp.headers.get("location", "")
    match = expected_loc.match(location)
    assert match is not None, f"Unexpected redirect location: {location!r}"
    session_id = match.group("sid")
    session_cleanup.append(session_id)

    # Assert Pod spec mounts labs ReadOnly=true
    pod = kube.get_json("pod", f"session-{session_id}", namespace=cluster_cfg.workload_ns)
    mounts = pod["spec"]["containers"][0].get("volumeMounts") or []
    labs_mounts = [m for m in mounts if m.get("subPath") == "labs"]
    assert labs_mounts and labs_mounts[0].get("readOnly") is True

    # Assert kernel rejects writes inside the mounted labs directory (EROFS / EACCES)
    write_proc = kube.exec(
        f"session-{session_id}",
        ["sh", "-c", "touch /mnt/storage/projects/project1/labs/ro_probe.txt"],
        namespace=cluster_cfg.workload_ns,
        check=False,
    )
    assert write_proc.returncode != 0
    combined_err = (write_proc.stdout + write_proc.stderr).lower()
    assert "read-only" in combined_err or "permission denied" in combined_err


def test_api_labs_clone_copies_module_to_writable_my_labs(
    portal_http: httpx.Client,
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    jwt_factory: Callable[..., str],
    first_seeded_lab: str,
) -> None:
    """Verify POST /api/labs/clone copies a seeded lab into the student's my_labs folder.

    Args:
        portal_http: HTTP client configured for the Portal API.
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        jwt_factory: Factory callable that mints signed test JWTs.
        first_seeded_lab: Relative path of a seeded lab notebook.
    """
    token = jwt_factory("user1", role="student")
    resp = portal_http.post(
        "/api/labs/clone",
        headers={"Authorization": f"Bearer {token}"},
        json={"lab": first_seeded_lab},
    )
    assert resp.status_code == 200
    assert "my_labs/" in resp.text

    # Keep NFS repeatable by removing the cloned test folder when path is returned safely.
    try:
        cloned_path = str(resp.json().get("path", "")).strip()
    except ValueError:
        cloned_path = ""
    if cloned_path.startswith("my_labs/") and ".." not in cloned_path:
        cloned_dir = cloned_path.split("/", 2)[:2]
        if len(cloned_dir) == 2 and cloned_dir[1]:
            kube.exec(
                "deploy/hpc-portal",
                ["rm", "-rf", f"/mnt/storage/projects/project1/{'/'.join(cloned_dir)}"],
                namespace=cluster_cfg.slurm_ns,
                container="portal",
                check=False,
            )
