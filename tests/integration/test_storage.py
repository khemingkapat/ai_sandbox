"""Stage 2 integration tests for shared storage layout, permissions, and isolation."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

SLURMD_POD = "slurm-worker-slurmd-cpu-0"
SLURMD_CONTAINER = "slurmd"
STORAGE_ROOT = "/mnt/storage"
MODEL_FIXTURE = (
    f"{STORAGE_ROOT}/models/huggingface/hub/"
    "models--BAAI--bge-small-en-v1.5/snapshots/main/config.json"
)
DATASET_FIXTURE = f"{STORAGE_ROOT}/datasets/vision/mnist/dataset_info.json"
PROJECT1_KAGGLE_TOKEN = f"{STORAGE_ROOT}/projects/project1/.kaggle/kaggle.json"
REQUIRED_STORAGE_ENV_VARS = (
    "HF_HUB_CACHE",
    "TORCH_HOME",
    "TRANSFORMERS_OFFLINE",
    "KAGGLE_CONFIG_DIR",
    "KAGGLEHUB_CACHE",
    "TMPDIR",
)


@pytest.fixture
def scratch_probe_file(kube: KubeClient, cluster_cfg: ClusterConfig) -> Iterator[str]:
    """Create a unique scratch file owned by UID/GID 1001 and remove it on teardown.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Yields:
        Absolute path to the temporary probe file under `/mnt/storage/scratch`.
    """
    probe_dir = f"{STORAGE_ROOT}/scratch/probe-{uuid.uuid4().hex[:8]}"
    probe_file = f"{probe_dir}/temp_data.bin"
    try:
        kube.exec(
            SLURMD_POD,
            ["sh", "-c", f"mkdir -p '{probe_dir}' && touch '{probe_file}'"],
            namespace=cluster_cfg.slurm_ns,
            container=SLURMD_CONTAINER,
        )
        kube.exec(
            SLURMD_POD,
            ["chown", "-R", "1001:1001", probe_dir],
            namespace=cluster_cfg.slurm_ns,
            container=SLURMD_CONTAINER,
            check=False,
        )
        yield probe_file
    finally:
        kube.exec(
            SLURMD_POD,
            ["rm", "-rf", probe_dir],
            namespace=cluster_cfg.slurm_ns,
            container=SLURMD_CONTAINER,
            check=False,
        )


# ---------------------------------------------------------------------------
# POSIX Directory Permission Matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relpath", "expected_mode"),
    [
        ("models", "755"),
        ("datasets", "755"),
        ("scratch", "1777"),
        ("projects/project1", "2770"),
        ("projects/project2", "2770"),
    ],
)
def test_storage_directory_permissions(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    relpath: str,
    expected_mode: str,
) -> None:
    """Verify shared storage directories enforce the expected POSIX permission modes.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        relpath: Path relative to `/mnt/storage`.
        expected_mode: Expected octal POSIX permission mode string.
    """
    path = f"{STORAGE_ROOT}/{relpath}"
    proc = kube.exec(
        SLURMD_POD,
        ["stat", "-c", "%a", path],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    actual_mode = proc.stdout.strip() if proc.returncode == 0 else "missing"
    assert actual_mode == expected_mode, (
        f"Permission mismatch on {path}: expected {expected_mode}, got {actual_mode}"
    )


# ---------------------------------------------------------------------------
# Central Model Hub & Curated Datasets Isolation
# ---------------------------------------------------------------------------


def test_central_model_fixture_present_and_tamper_proof(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify the central model fixture exists and unprivileged users cannot write models.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    exists = kube.exec(
        SLURMD_POD,
        ["test", "-f", MODEL_FIXTURE],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert exists.returncode == 0, f"Central model fixture missing: {MODEL_FIXTURE}"

    tamper_path = f"{STORAGE_ROOT}/models/tamper-{uuid.uuid4().hex[:8]}.tmp"
    try:
        tamper = kube.exec(
            SLURMD_POD,
            ["su", "-s", "/bin/sh", "-c", f"touch '{tamper_path}'", "nobody"],
            namespace=cluster_cfg.slurm_ns,
            container=SLURMD_CONTAINER,
            check=False,
        )
        assert tamper.returncode != 0, (
            f"Tamper protection failed: unprivileged user wrote {tamper_path}"
        )
    finally:
        kube.exec(
            SLURMD_POD,
            ["rm", "-f", tamper_path],
            namespace=cluster_cfg.slurm_ns,
            container=SLURMD_CONTAINER,
            check=False,
        )


def test_curated_dataset_accessible_and_kaggle_token_isolated(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify curated datasets exist while project Kaggle tokens remain unreadable.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    dataset = kube.exec(
        SLURMD_POD,
        ["test", "-f", DATASET_FIXTURE],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert dataset.returncode == 0, f"Curated dataset fixture missing: {DATASET_FIXTURE}"

    leak = kube.exec(
        SLURMD_POD,
        ["su", "-s", "/bin/sh", "-c", f"cat '{PROJECT1_KAGGLE_TOKEN}'", "nobody"],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert leak.returncode != 0, (
        f"Cross-tenant leak: unprivileged user read {PROJECT1_KAGGLE_TOKEN}"
    )


# ---------------------------------------------------------------------------
# Ephemeral Scratch Space & Sticky-Bit Protection
# ---------------------------------------------------------------------------


def test_scratch_sticky_bit_prevents_cross_user_deletion(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    scratch_probe_file: str,
) -> None:
    """Verify the scratch sticky bit blocks unprivileged users from deleting others' files.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        scratch_probe_file: Absolute path to the UID/GID 1001 probe file in scratch.
    """
    delete_attempt = kube.exec(
        SLURMD_POD,
        ["su", "-s", "/bin/sh", "-c", f"rm -f '{scratch_probe_file}'", "nobody"],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert delete_attempt.returncode != 0, (
        f"Sticky-bit failure: unprivileged user deleted {scratch_probe_file}"
    )

    still_exists = kube.exec(
        SLURMD_POD,
        ["test", "-f", scratch_probe_file],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert still_exists.returncode == 0, (
        f"Sticky-bit failure: {scratch_probe_file} disappeared after unprivileged rm"
    )


def test_clean_scratch_script_dry_run(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify clean-scratch.sh completes successfully in --dry-run mode.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    script_path = cluster_cfg.repo_root / "scripts" / "clean-scratch.sh"
    script_content = script_path.read_text(encoding="utf-8")
    proc = kube.exec(
        SLURMD_POD,
        ["bash", "-c", script_content, "--", "--dry-run"],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        check=False,
    )
    assert proc.returncode == 0, (
        f"clean-scratch.sh --dry-run failed ({proc.returncode}): {proc.stderr.strip()}"
    )


# ---------------------------------------------------------------------------
# Portal Container Environment Contracts & Storage Auditor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relative_source", ["portal/session_manager.go", "portal/handlers.go"])
def test_portal_injects_required_storage_env_vars(
    cluster_cfg: ClusterConfig,
    relative_source: str,
) -> None:
    """Verify Portal source files inject all required shared-storage environment variables.

    Args:
        cluster_cfg: Active cluster configuration.
        relative_source: Repository-relative path to the Go source file under inspection.
    """
    source_path = cluster_cfg.repo_root / relative_source
    source_text = source_path.read_text(encoding="utf-8")
    missing = [var for var in REQUIRED_STORAGE_ENV_VARS if var not in source_text]
    assert not missing, f"{relative_source} is missing required storage env vars: {missing}"


def test_audit_storage_script_completes_cleanly(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify audit-storage.sh exits zero and reports completion.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    script_path = cluster_cfg.repo_root / "scripts" / "audit-storage.sh"
    script_content = script_path.read_text(encoding="utf-8")
    proc = kube.exec(
        SLURMD_POD,
        ["bash", "-c", script_content],
        namespace=cluster_cfg.slurm_ns,
        container=SLURMD_CONTAINER,
        timeout=60.0,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0 and "Audit complete" in combined, (
        f"audit-storage.sh did not complete cleanly (rc={proc.returncode}):\n{combined.strip()}"
    )
