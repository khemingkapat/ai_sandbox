"""Environment-driven configuration for the AI Sandbox test suite."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DEV_JWT_SECRET = "mock-university-jwt-secret-shared-with-portal"


def _parse_bool(raw: str | None, *, default: bool = False) -> bool:
    """Parse a string environment flag into a boolean.

    Args:
        raw: Raw environment variable value, or None if unset.
        default: Fallback value returned when `raw` is None.

    Returns:
        True for truthy strings (`1`, `true`, `yes`, `on`), otherwise False.
    """
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ClusterConfig:
    """Immutable runtime settings injected into test fixtures.

    Attributes:
        repo_root: Absolute path to the repository root directory.
        kubeconfig: Optional kubeconfig path passed to `kubectl` subprocesses.
        slurm_ns: Kubernetes namespace hosting Slurm and Portal control plane.
        services_ns: Kubernetes namespace hosting shared AI services.
        workload_ns: Kubernetes namespace hosting untrusted student session pods.
        portal_url: Optional pre-forwarded Portal base URL; skips port-forwarding when set.
        gateway_url: External Traefik gateway base URL.
        jwt_secret: Shared HS256 secret used by dev/test JWT minting.
        tls_verify: Whether `httpx` verifies TLS certificates on Portal calls.
        gpu_maintenance: Whether the L40 inference GPU is intentionally offline.
        require_cluster: When True (e.g. Stage 2 CI), fail instead of skipping if unreachable.
    """

    repo_root: Path
    kubeconfig: str | None
    slurm_ns: str = "slurm"
    services_ns: str = "services"
    workload_ns: str = "workload"
    portal_url: str | None = None
    gateway_url: str = "https://ai-sandbox.local"
    jwt_secret: str = DEFAULT_DEV_JWT_SECRET
    tls_verify: bool = False
    gpu_maintenance: bool = False
    require_cluster: bool = False

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        repo_root: Path | None = None,
    ) -> ClusterConfig:
        """Build a `ClusterConfig` from environment variables.

        Args:
            environ: Mapping of environment variables. Defaults to `os.environ`.
            repo_root: Optional repository root override for unit tests.

        Returns:
            Populated immutable `ClusterConfig` instance.
        """
        env = os.environ if environ is None else environ
        root = repo_root or Path(__file__).resolve().parents[2]
        return cls(
            repo_root=root,
            kubeconfig=env.get("KUBECONFIG") or None,
            slurm_ns=env.get("SLURM_NS", "slurm"),
            services_ns=env.get("SERVICES_NS", "services"),
            workload_ns=env.get("WORKLOAD_NS", "workload"),
            portal_url=env.get("PORTAL_URL") or None,
            gateway_url=env.get("GATEWAY_URL", "https://ai-sandbox.local"),
            jwt_secret=env.get("UNIVERSITY_JWT_SECRET", DEFAULT_DEV_JWT_SECRET),
            tls_verify=_parse_bool(env.get("TLS_VERIFY"), default=False),
            gpu_maintenance=_parse_bool(env.get("CLUSTER_GPU_MAINTENANCE"), default=False),
            require_cluster=_parse_bool(env.get("REQUIRE_CLUSTER"), default=False),
        )
