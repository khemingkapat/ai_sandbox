"""Stage 2 live integration tests for seeded starter labs and student SDK runtime."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_STARTER_LABS_REL = Path("templates/projects/project1/starter_labs")
_REMOTE_LABS_DIR = "/mnt/storage/projects/project1/starter_labs"


def _discover_starter_notebooks(repo_root: Path) -> list[str]:
    """Return sorted relative paths of starter `.ipynb` notebooks in templates.

    Args:
        repo_root: Root directory of the repository.

    Returns:
        Sorted POSIX-style paths relative to the starter labs template directory.
    """
    base = repo_root / _STARTER_LABS_REL
    if not base.is_dir():
        return []
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*.ipynb"))


_DISCOVERED_NOTEBOOKS = _discover_starter_notebooks(_REPO_ROOT)


def _probe_pod_overrides() -> str:
    """Build JSON pod spec overrides mimicking a student interactive session.

    Returns:
        JSON-encoded Kubernetes Pod override string for `kubectl run`.
    """
    spec = {
        "metadata": {
            "labels": {
                "app.kubernetes.io/name": "starter-labs-probe",
                "app.kubernetes.io/component": "interactive-session",
            }
        },
        "spec": {
            "restartPolicy": "Never",
            "securityContext": {
                "runAsUser": 1001,
                "runAsGroup": 2001,
                "supplementalGroups": [1001],
                "fsGroup": 2001,
            },
            "tolerations": [
                {
                    "key": "slinky.slurm.net/managed-node",
                    "operator": "Exists",
                    "effect": "NoExecute",
                }
            ],
            "volumes": [
                {
                    "name": "storage-volume",
                    "persistentVolumeClaim": {"claimName": "slinky-storage-pvc"},
                }
            ],
            "containers": [
                {
                    "name": "probe",
                    "image": "interactive-jupyter:latest",
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["sleep", "3600"],
                    "volumeMounts": [
                        {
                            "name": "storage-volume",
                            "mountPath": "/mnt/storage/projects/project1",
                            "subPath": "projects/project1",
                            "readOnly": False,
                        },
                        {
                            "name": "storage-volume",
                            "mountPath": "/mnt/storage/scratch",
                            "subPath": "scratch",
                            "readOnly": False,
                        },
                        {
                            "name": "storage-volume",
                            "mountPath": "/mnt/storage/datasets",
                            "subPath": "datasets",
                            "readOnly": True,
                        },
                        {
                            "name": "storage-volume",
                            "mountPath": "/mnt/storage/models",
                            "subPath": "models",
                            "readOnly": True,
                        },
                        {
                            "name": "storage-volume",
                            "mountPath": "/var/lib/extrausers",
                            "subPath": "common/etc",
                            "readOnly": True,
                        },
                    ],
                    "env": [
                        {"name": "HOME", "value": "/mnt/storage/projects/project1"},
                        {"name": "WORKSPACE", "value": "/mnt/storage/projects/project1"},
                        {"name": "TMPDIR", "value": "/mnt/storage/scratch"},
                        {
                            "name": "MLFLOW_TRACKING_URI",
                            "value": "http://mlflow.services.svc.cluster.local:5000",
                        },
                        {
                            "name": "QDRANT_URL",
                            "value": "http://qdrant.services.svc.cluster.local:6333",
                        },
                    ],
                }
            ],
        },
    }
    return json.dumps(spec)


@pytest.fixture(scope="module")
def probe_pod(kube: KubeClient, cluster_cfg: ClusterConfig) -> Iterator[str]:
    """Start a module-scoped student probe pod and remove it on teardown.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Yields:
        Name of the Running probe pod in the workload namespace.
    """
    pod_name = f"verify-labs-{uuid.uuid4().hex[:8]}"
    try:
        kube.run(
            [
                "run",
                pod_name,
                "-n",
                cluster_cfg.workload_ns,
                "--restart=Never",
                "--image=interactive-jupyter:latest",
                "--image-pull-policy=IfNotPresent",
                f"--overrides={_probe_pod_overrides()}",
                "--command",
                "--",
                "sleep",
                "3600",
            ],
            timeout=30.0,
        )
        deadline = time.monotonic() + 45.0
        phase = ""
        while time.monotonic() < deadline:
            pod = kube.get_json("pod", pod_name, namespace=cluster_cfg.workload_ns)
            phase = str((pod.get("status") or {}).get("phase") or "")
            if phase == "Running":
                break
            time.sleep(1.0)
        assert phase == "Running", f"Probe pod {pod_name} did not reach Running (phase={phase!r})"
        yield pod_name
    finally:
        with suppress(Exception):
            kube.exec(
                pod_name,
                ["sh", "-c", f"rm -f /mnt/storage/scratch/exec_{pod_name}_*.ipynb"],
                namespace=cluster_cfg.workload_ns,
                container="probe",
                check=False,
            )
        with suppress(Exception):
            kube.delete("pod", pod_name, namespace=cluster_cfg.workload_ns, wait=False)


# ---------------------------------------------------------------------------
# Template & Seeded Storage Checks
# ---------------------------------------------------------------------------


def test_canonical_starter_notebooks_present_in_templates(repo_root: Path) -> None:
    """Verify the repository templates directory contains starter `.ipynb` notebooks.

    Args:
        repo_root: Root directory of the repository.
    """
    notebooks = _discover_starter_notebooks(repo_root)
    assert notebooks, f"No starter notebooks found under {repo_root / _STARTER_LABS_REL}"


def test_seeded_starter_labs_permissions_and_count(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    repo_root: Path,
) -> None:
    """Verify seeded starter labs enforce 1001:2001:2770 ownership and expected count.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        repo_root: Root directory of the repository.
    """
    stat_proc = kube.exec(
        "deploy/hpc-portal",
        ["stat", "-c", "%u:%g:%a", _REMOTE_LABS_DIR],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    assert stat_proc.stdout.strip() == "1001:2001:2770"

    find_proc = kube.exec(
        "deploy/hpc-portal",
        ["find", _REMOTE_LABS_DIR, "-name", "*.ipynb"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    seeded = [ln.strip() for ln in find_proc.stdout.splitlines() if ln.strip()]
    expected_min = len(_discover_starter_notebooks(repo_root))
    assert len(seeded) >= expected_min, (
        f"Expected at least {expected_min} seeded notebooks, found {len(seeded)}"
    )


# ---------------------------------------------------------------------------
# Student Runtime SDKs, Isolation & Headless Notebook Execution
# ---------------------------------------------------------------------------


def test_prebaked_sdk_imports(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    probe_pod: str,
) -> None:
    """Verify core prebaked AI and data SDK packages import cleanly in the student image.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        probe_pod: Name of the running student probe pod.
    """
    packages = [
        "polars",
        "dask",
        "pyarrow",
        "qdrant_client",
        "llama_index",
        "mlflow",
        "torch",
        "transformers",
        "peft",
    ]
    script = (
        f"import sys; pkgs = {packages!r}; "
        "failed = [];\n"
        "for p in pkgs:\n"
        "    try: __import__(p)\n"
        "    except Exception as e: failed.append(f'{p}: {e}')\n"
        "sys.exit('FAILED: ' + '; '.join(failed)) if failed else print('ALL_PACKAGES_OK')"
    )
    proc = kube.exec(
        probe_pod,
        ["python3", "-c", script],
        namespace=cluster_cfg.workload_ns,
        container="probe",
        timeout=60.0,
    )
    assert "ALL_PACKAGES_OK" in proc.stdout


@pytest.mark.security
def test_storage_erofs_and_postgres_isolation(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    probe_pod: str,
) -> None:
    """Verify datasets/models return EROFS and PostgreSQL port 5432 is unreachable.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        probe_pod: Name of the running student probe pod.
    """
    script = (
        "import socket, sys\n"
        "for path in ('/mnt/storage/datasets/leak.txt', '/mnt/storage/models/leak.txt'):\n"
        "    try:\n"
        "        open(path, 'w').close()\n"
        "        sys.exit(f'LEAK: {path} was writable')\n"
        "    except OSError as e:\n"
        "        if e.errno != 30:\n"
        "            sys.exit(f'Unexpected errno for {path}: {e}')\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.settimeout(2.0)\n"
        "try:\n"
        "    s.connect(('mlflow-postgres.services.svc.cluster.local', 5432))\n"
        "    s.close()\n"
        "    sys.exit('LEAK: connected to PostgreSQL port 5432')\n"
        "except OSError:\n"
        "    pass\n"
        "print('BOUNDARIES_HARDENED')\n"
    )
    proc = kube.exec(
        probe_pod,
        ["python3", "-c", script],
        namespace=cluster_cfg.workload_ns,
        container="probe",
    )
    assert "BOUNDARIES_HARDENED" in proc.stdout


@pytest.mark.parametrize(
    "notebook_rel",
    _DISCOVERED_NOTEBOOKS,
    ids=[Path(nb).stem for nb in _DISCOVERED_NOTEBOOKS],
)
def test_starter_notebook_executes_headlessly(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    probe_pod: str,
    notebook_rel: str,
) -> None:
    """Verify each seeded starter notebook executes cleanly via nbconvert.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        probe_pod: Name of the running student probe pod.
        notebook_rel: POSIX-style path of the starter notebook relative to `starter_labs`.
    """
    stem = Path(notebook_rel).stem
    out_name = f"exec_{probe_pod}_{stem}.ipynb"
    try:
        proc = kube.exec(
            probe_pod,
            [
                "jupyter",
                "nbconvert",
                "--to",
                "notebook",
                "--execute",
                "--output-dir=/mnt/storage/scratch",
                f"--output={out_name}",
                f"{_REMOTE_LABS_DIR}/{notebook_rel}",
            ],
            namespace=cluster_cfg.workload_ns,
            container="probe",
            timeout=180.0,
        )
        assert "Writing" in (proc.stdout + proc.stderr) or proc.returncode == 0
    finally:
        with suppress(Exception):
            kube.exec(
                probe_pod,
                ["rm", "-f", f"/mnt/storage/scratch/{out_name}"],
                namespace=cluster_cfg.workload_ns,
                container="probe",
                check=False,
            )
