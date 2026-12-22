"""Shared pytest fixtures with dependency injection and guaranteed teardown."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

from tests.lib.auth import mint_hs256_jwt
from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """Provide the absolute repository root directory.

    Returns:
        Absolute `Path` to the repository root.
    """
    return Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def cluster_cfg(repo_root: Path) -> ClusterConfig:
    """Load immutable cluster configuration from environment variables.

    Args:
        repo_root: Repository root fixture.

    Returns:
        Populated `ClusterConfig` for the current test session.
    """
    return ClusterConfig.from_env(repo_root=repo_root)


@pytest.fixture(scope="session")
def kube(cluster_cfg: ClusterConfig) -> KubeClient:
    """Provide a reachable `KubeClient` or skip live tests cleanly.

    Args:
        cluster_cfg: Session cluster configuration containing optional `kubeconfig`.

    Returns:
        Initialized `KubeClient` connected to the target cluster.
    """
    client = KubeClient(kubeconfig=cluster_cfg.kubeconfig)
    if not client.is_reachable():
        msg = "Kubernetes cluster is unreachable. Start VPN + `ptunnel` or set KUBECONFIG."
        if cluster_cfg.require_cluster:
            pytest.fail(msg)
        pytest.skip(msg)
    return client


@pytest.fixture(scope="session")
def portal_base_url(cluster_cfg: ClusterConfig, kube: KubeClient) -> Iterator[str]:
    """Yield the Portal base URL, opening a temporary port-forward if needed.

    Args:
        cluster_cfg: Session cluster configuration.
        kube: Reachable `KubeClient` used when `PORTAL_URL` is unset.

    Yields:
        Portal HTTP base URL without a trailing slash.
    """
    if cluster_cfg.portal_url:
        yield cluster_cfg.portal_url.rstrip("/")
        return
    with kube.port_forward("deploy/hpc-portal", 8080, namespace=cluster_cfg.slurm_ns) as url:
        yield url


@pytest.fixture
def portal_http(portal_base_url: str, cluster_cfg: ClusterConfig) -> Iterator[httpx.Client]:
    """Yield a per-test `httpx.Client` configured for the Portal API.

    Args:
        portal_base_url: Base URL from `portal_base_url` fixture.
        cluster_cfg: Session cluster configuration (supplies `tls_verify`).

    Yields:
        Open `httpx.Client` with redirects disabled and a 15s default timeout.
    """
    with httpx.Client(
        base_url=portal_base_url,
        verify=cluster_cfg.tls_verify,
        follow_redirects=False,
        timeout=15.0,
    ) as client:
        yield client


@pytest.fixture(scope="session")
def jwt_factory(cluster_cfg: ClusterConfig) -> Callable[..., str]:
    """Return a factory function that mints HS256 dev/test JWTs.

    Args:
        cluster_cfg: Session cluster configuration supplying `jwt_secret`.

    Returns:
        Callable accepting `(sub, role='student', ttl_sec=600)` and returning a JWT.
    """
    def _mint(sub: str, role: str = "student", ttl_sec: int = 600) -> str:
        return mint_hs256_jwt(sub, role, cluster_cfg.jwt_secret, ttl_sec=ttl_sec)

    return _mint


@pytest.fixture
def session_cleanup(kube: KubeClient, cluster_cfg: ClusterConfig) -> Iterator[list[str]]:
    """Collect spawned workload session IDs and guarantee K8s teardown on exit.

    Args:
        kube: Reachable `KubeClient` used to delete session resources.
        cluster_cfg: Session cluster configuration supplying `workload_ns`.

    Yields:
        Mutable list where tests append session IDs immediately after creation.
    """
    spawned: list[str] = []
    yield spawned
    for session_id in spawned:
        for resource, name in (
            ("pod", f"session-{session_id}"),
            ("svc", f"svc-{session_id}"),
            ("ingress", f"ing-{session_id}"),
        ):
            with suppress(Exception):
                kube.delete(resource, name, namespace=cluster_cfg.workload_ns, wait=False)
