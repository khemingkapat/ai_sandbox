"""Unit tests for reusable test helpers in tests/lib/."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

import pytest

from tests.lib.auth import decode_jwt_payload, mint_hs256_jwt
from tests.lib.config import DEFAULT_DEV_JWT_SECRET, ClusterConfig
from tests.lib.kube import KubeClient, is_pod_ready
from tests.lib.manifests import extract_flag_value, has_exact_toleration, parse_k8s_memory_gi

pytestmark = pytest.mark.unit


class _FakeRunner:
    """In-memory CommandRunner double for testing KubeClient via DI.

    Attributes:
        stdout: Canned standard output returned by `run()`.
        stderr: Canned standard error returned by `run()`.
        returncode: Canned exit status returned by `run()`.
        calls: Recorded `(cmd, env)` tuples from every invocation.
    """

    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        """Initialize the fake command runner with canned response values.

        Args:
            stdout: Standard output string to return.
            stderr: Standard error string to return.
            returncode: Process exit code to return.
        """
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Record the command invocation and return the canned result.

        Args:
            cmd: Command argv sequence passed by `KubeClient`.
            env: Optional environment dictionary passed to the subprocess.
            timeout: Optional timeout in seconds (ignored by the fake).

        Returns:
            `CompletedProcess` populated with the canned output and exit code.
        """
        self.calls.append((list(cmd), env))
        return subprocess.CompletedProcess(
            args=list(cmd),
            returncode=self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
        )


def test_cluster_config_defaults_from_empty_env(tmp_path: Path) -> None:
    """Verify ClusterConfig populates expected defaults when env is empty.

    Args:
        tmp_path: Pytest temporary directory used as `repo_root`.
    """
    # Arrange & Act
    cfg = ClusterConfig.from_env({}, repo_root=tmp_path)

    # Assert
    assert cfg.repo_root == tmp_path
    assert cfg.kubeconfig is None
    assert cfg.slurm_ns == "slurm"
    assert cfg.services_ns == "services"
    assert cfg.workload_ns == "workload"
    assert cfg.jwt_secret == DEFAULT_DEV_JWT_SECRET
    assert cfg.tls_verify is False
    assert cfg.gpu_maintenance is False


def test_cluster_config_parses_env_overrides(tmp_path: Path) -> None:
    """Verify ClusterConfig parses kubeconfig, portal URL, and boolean env overrides.

    Args:
        tmp_path: Pytest temporary directory used as `repo_root`.
    """
    # Arrange
    env = {
        "KUBECONFIG": "/tmp/kubeconfig",
        "PORTAL_URL": "https://portal.test",
        "TLS_VERIFY": "true",
        "CLUSTER_GPU_MAINTENANCE": "1",
        "REQUIRE_CLUSTER": "1",
    }

    # Act
    cfg = ClusterConfig.from_env(env, repo_root=tmp_path)

    # Assert
    assert cfg.kubeconfig == "/tmp/kubeconfig"
    assert cfg.portal_url == "https://portal.test"
    assert cfg.tls_verify is True
    assert cfg.gpu_maintenance is True
    assert cfg.require_cluster is True


def test_mint_hs256_jwt_round_trips_unified_claims() -> None:
    """Verify minted HS256 JWTs decode back to the expected unified claim set."""
    # Arrange
    now = 1_700_000_000

    # Act
    token = mint_hs256_jwt("user1", "student", "test-secret", ttl_sec=300, now=now)
    payload = decode_jwt_payload(token)

    # Assert
    assert len(token.split(".")) == 3
    assert payload == {
        "iss": "university-sso",
        "sub": "user1",
        "aud": "cpe-ai-sandbox",
        "role": "student",
        "iat": now,
        "exp": now + 300,
    }


def test_decode_jwt_payload_rejects_malformed_token() -> None:
    """Verify decode_jwt_payload raises ValueError for tokens without three segments."""
    with pytest.raises(ValueError, match="Expected 3 JWT segments"):
        decode_jwt_payload("not-a-jwt")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2Gi", Decimal("2")),
        ("512Mi", Decimal("0.5")),
        ("1Ti", Decimal("1024")),
        (None, None),
        ("invalid", None),
    ],
)
def test_parse_k8s_memory_gi(raw: object, expected: Decimal | None) -> None:
    """Verify Kubernetes memory quantities convert accurately to GiB Decimals.

    Args:
        raw: Raw Kubernetes memory quantity value to parse.
        expected: Expected GiB `Decimal` result, or `None` if invalid.
    """
    assert parse_k8s_memory_gi(raw) == expected


def test_extract_flag_value_handles_both_forms() -> None:
    """Verify extract_flag_value supports both separate-arg and equals-delimited flags."""
    args = ["--model", "Qwen/Qwen3.5-0.8B", "--gpu-memory-utilization=0.35"]
    assert extract_flag_value(args, "--model") == "Qwen/Qwen3.5-0.8B"
    assert extract_flag_value(args, "--gpu-memory-utilization") == "0.35"
    assert extract_flag_value(args, "--missing") is None


def test_has_exact_toleration_matches_all_fields() -> None:
    """Verify has_exact_toleration requires exact matches across all toleration fields."""
    tolerations = [
        {
            "key": "slinky.slurm.net/managed-node",
            "operator": "Equal",
            "value": "slurm-bridge-scheduler",
            "effect": "NoExecute",
        }
    ]
    assert has_exact_toleration(
        tolerations,
        key="slinky.slurm.net/managed-node",
        operator="Equal",
        value="slurm-bridge-scheduler",
        effect="NoExecute",
    )
    assert not has_exact_toleration(
        tolerations,
        key="slinky.slurm.net/managed-node",
        operator="Equal",
        value="other",
        effect="NoExecute",
    )


def test_kube_client_get_json_injects_kubeconfig_and_parses_output() -> None:
    """Verify KubeClient.get_json passes KUBECONFIG and parses JSON stdout."""
    # Arrange
    runner = _FakeRunner(stdout=json.dumps({"metadata": {"name": "hpc-portal"}}))
    kube = KubeClient(kubeconfig="/custom/kubeconfig", runner=runner)

    # Act
    data = kube.get_json("deploy", "hpc-portal", namespace="slurm")

    # Assert
    assert data["metadata"]["name"] == "hpc-portal"
    cmd, env = runner.calls[0]
    assert cmd == ["kubectl", "get", "deploy", "hpc-portal", "-n", "slurm", "-o", "json"]
    assert env is not None and env["KUBECONFIG"] == "/custom/kubeconfig"


def test_kube_client_is_reachable_returns_false_on_nonzero_exit() -> None:
    """Verify KubeClient.is_reachable returns False when kubectl exits non-zero."""
    runner = _FakeRunner(returncode=1, stderr="connection refused")
    kube = KubeClient(runner=runner)
    assert kube.is_reachable() is False


class _SequenceRunner:
    """CommandRunner double returning a sequence of canned responses."""

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        """Initialize with ordered `(returncode, stdout, stderr)` tuples.

        Args:
            responses: Queue of responses popped on each `run()` call.
        """
        self._responses = list(responses)

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Return the next canned `CompletedProcess` result.

        Args:
            cmd: Command argv sequence.
            env: Unused environment mapping.
            timeout: Unused timeout value.

        Returns:
            Popped `CompletedProcess` instance.
        """
        rc, out, err = self._responses.pop(0)
        return subprocess.CompletedProcess(list(cmd), rc, stdout=out, stderr=err)


def test_is_pod_ready_requires_running_phase_and_ready_condition() -> None:
    """Verify is_pod_ready rejects Running pods whose Ready condition is False."""
    ready_pod = {
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
        }
    }
    unready_pod = {
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "False"}],
        }
    }
    pending_pod = {
        "status": {
            "phase": "Pending",
            "conditions": [{"type": "Ready", "status": "True"}],
        }
    }

    assert is_pod_ready(ready_pod) is True
    assert is_pod_ready(unready_pod) is False
    assert is_pod_ready(pending_pod) is False


def test_kube_client_namespace_exists_checks_list_and_propagates_errors() -> None:
    """Verify namespace_exists distinguishes missing namespaces from API failures."""
    ns_list = json.dumps({"items": [{"metadata": {"name": "slurm"}}]})
    kube = KubeClient(runner=_FakeRunner(stdout=ns_list))
    assert kube.namespace_exists("slurm") is True
    assert kube.namespace_exists("services") is False

    err_kube = KubeClient(runner=_FakeRunner(returncode=1, stderr="Forbidden"))
    with pytest.raises(RuntimeError, match="Forbidden"):
        err_kube.namespace_exists("services")


def test_kube_client_find_pods_handles_terminating_fallback_notfound_and_errors() -> None:
    """Verify find_pods filters terminating pods, falls back, and raises on RBAC errors."""
    # Label query returns one terminating pod + one active pod -> only active returned.
    labeled = json.dumps(
        {
            "items": [
                {"metadata": {"name": "p-old", "deletionTimestamp": "2026-01-01T00:00:00Z"}},
                {"metadata": {"name": "p-new"}},
            ]
        }
    )
    kube_active = KubeClient(runner=_SequenceRunner([(0, labeled, "")]))
    assert [p["metadata"]["name"] for p in kube_active.find_pods("slurm", "p")] == ["p-new"]

    # Empty label query falls back to direct pod name lookup.
    direct = json.dumps({"metadata": {"name": "mariadb-0"}})
    kube_direct = KubeClient(
        runner=_SequenceRunner([(0, json.dumps({"items": []}), ""), (0, direct, "")])
    )
    assert [p["metadata"]["name"] for p in kube_direct.find_pods("slurm", "mariadb-0")] == [
        "mariadb-0"
    ]

    # NotFound on fallback returns empty list cleanly.
    kube_missing = KubeClient(
        runner=_SequenceRunner(
            [(0, json.dumps({"items": []}), ""), (1, "", 'Error from server (NotFound): pods "x"')]
        )
    )
    assert kube_missing.find_pods("slurm", "x") == []

    # Non-NotFound error on fallback propagates as RuntimeError.
    kube_forbidden = KubeClient(
        runner=_SequenceRunner(
            [(0, json.dumps({"items": []}), ""), (1, "", "Error from server (Forbidden)")]
        )
    )
    with pytest.raises(RuntimeError, match="Forbidden"):
        kube_forbidden.find_pods("slurm", "x")
