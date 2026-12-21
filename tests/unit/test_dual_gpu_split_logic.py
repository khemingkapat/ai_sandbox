"""Offline unit tests for Slurm parsing helpers and dual-GPU split invariants."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from typing import Any

import pytest

from tests.lib.gpu_split import (
    COMPUTE_NODE,
    COMPUTE_PLUGIN_LABEL,
    EXTERNAL_NODE_LABEL,
    INFERENCE_NODE,
    INFERENCE_PLUGIN_LABEL,
    should_run_gpu_split,
    validate_disjoint_device_plugins,
    validate_distinct_gpu_uuids,
    validate_node_gpu_capacity,
    validate_node_labels,
    validate_pending_reason_sequence,
    validate_slurm_gpu_registration,
    validate_slurmd_gpu_worker,
    validate_vllm_placement,
)
from tests.lib.kube import KubeClient
from tests.lib.slurm import (
    SinfoNode,
    SlurmClient,
    SqueueJob,
    is_partition_up,
    normalize_gpu_uuid,
    parse_sinfo_nodes,
    parse_squeue_job,
)

pytestmark = pytest.mark.unit


class _FakeRunner:
    """In-memory CommandRunner capturing kubectl invocations for unit tests.

    Attributes:
        responses: Queued ``(returncode, stdout, stderr)`` tuples to replay.
        commands: Recorded command argv lists from each ``run()`` call.
    """

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        """Initialize the fake command runner with a queue of responses.

        Args:
            responses: Sequence of ``(returncode, stdout, stderr)`` tuples to pop in order.
        """
        self.responses = list(responses)
        self.commands: list[list[str]] = []

    def run(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Record the command and return the next queued ``CompletedProcess``.

        Args:
            cmd: Command argv sequence passed by ``KubeClient``.
            env: Optional environment dictionary (ignored by the fake).
            timeout: Optional timeout in seconds (ignored by the fake).

        Returns:
            ``CompletedProcess`` built from the next queued response, or zeroed defaults.
        """
        self.commands.append(list(cmd))
        rc, out, err = self.responses.pop(0) if self.responses else (0, "", "")
        return subprocess.CompletedProcess(list(cmd), rc, stdout=out, stderr=err)


def _node(
    name: str,
    *,
    role: str,
    model: str,
    gpus: str,
    ready: str = "True",
    extra_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a synthetic Kubernetes Node dict with GPU labels and status.

    Args:
        name: Node metadata name.
        role: Value for the `gpu-role` label.
        model: Value for the `gpu-model` label.
        gpus: Allocatable and capacity count for `nvidia.com/gpu`.
        ready: Ready condition status string.
        extra_labels: Optional additional node labels.

    Returns:
        Minimal Node manifest matching validator expectations.
    """
    labels = {
        "accelerator": "nvidia-gpu",
        "gpu-role": role,
        "gpu-model": model,
        **(extra_labels or {}),
    }
    return {
        "metadata": {"name": name, "labels": labels},
        "status": {
            "conditions": [{"type": "Ready", "status": ready}],
            "allocatable": {"nvidia.com/gpu": gpus},
            "capacity": {"nvidia.com/gpu": gpus},
        },
    }


def _plugin_pod(label_name: str, node_name: str, phase: str = "Running") -> dict[str, Any]:
    """Build a synthetic NVIDIA device-plugin Pod dict.

    Args:
        label_name: Value for the `name` pod label.
        node_name: Scheduled node name.
        phase: Pod status phase.

    Returns:
        Minimal Pod manifest for device-plugin placement checks.
    """
    return {
        "metadata": {"name": f"{label_name}-xyz", "labels": {"name": label_name}},
        "spec": {"nodeName": node_name},
        "status": {"phase": phase},
    }


def _slurmd_pod(
    *,
    node_name: str = COMPUTE_NODE,
    phase: str = "Running",
    ready: bool = True,
    mem_limit: str = "12Gi",
) -> dict[str, Any]:
    """Build a synthetic `slurmd` GPU worker Pod dict.

    Args:
        node_name: Scheduled node name.
        phase: Pod status phase.
        ready: Readiness flag for the `slurmd` container.
        mem_limit: Memory limit string for the `slurmd` container.

    Returns:
        Minimal Pod manifest for Slurm GPU worker checks.
    """
    return {
        "metadata": {"name": "slurm-worker-slurmd-gpu-0"},
        "spec": {
            "nodeName": node_name,
            "containers": [
                {"name": "slurmd", "resources": {"limits": {"memory": mem_limit}}},
                {"name": "logfile", "resources": {}},
            ],
        },
        "status": {
            "phase": phase,
            "containerStatuses": [{"name": "slurmd", "ready": ready}],
        },
    }


def _vllm_deploy(name: str, hostname: str) -> dict[str, Any]:
    """Build a synthetic vLLM Deployment dict pinned to a hostname.

    Args:
        name: Deployment metadata name.
        hostname: Target `kubernetes.io/hostname` nodeSelector value.

    Returns:
        Minimal Deployment manifest for placement validation.
    """
    return {
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": hostname}}}},
    }


def _vllm_pod(name: str, app_label: str, node_name: str) -> dict[str, Any]:
    """Build a synthetic Running vLLM Pod dict.

    Args:
        name: Pod metadata name.
        app_label: Value for the `app.kubernetes.io/name` label.
        node_name: Scheduled node name.

    Returns:
        Minimal Pod manifest for placement validation.
    """
    return {
        "metadata": {"name": name, "labels": {"app.kubernetes.io/name": app_label}},
        "spec": {"nodeName": node_name},
        "status": {"phase": "Running"},
    }


# ------------------------------------------------------------------------------
# Slurm pure helpers
# ------------------------------------------------------------------------------


def test_normalize_gpu_uuid() -> None:
    """Verify normalize_gpu_uuid extracts lowercase GPU UUIDs or returns empty string."""
    assert (
        normalize_gpu_uuid("GPU-11111111-2222-3333-4444-555555555555, NVIDIA L40")
        == "gpu-11111111-2222-3333-4444-555555555555"
    )
    assert normalize_gpu_uuid("prefix gpu-abcd-1234 suffix") == "gpu-abcd-1234"
    assert normalize_gpu_uuid("no-uuid-here") == ""


def test_parse_sinfo_nodes_and_partition_state() -> None:
    """Verify sinfo node parsing and partition availability classification."""
    parsed = parse_sinfo_nodes("\n  slurmd-gpu-0|gpu:1  \n\nslurmd-gpu-1|gpu:1\n")
    assert parsed == [
        SinfoNode(node="slurmd-gpu-0", gres="gpu:1"),
        SinfoNode(node="slurmd-gpu-1", gres="gpu:1"),
    ]
    assert is_partition_up("batch-gpu* up 1:00:00 1 idle slurmd-gpu-0") is True
    assert is_partition_up("batch-gpu up 1:00:00 1 mix slurmd-gpu-0") is True
    assert is_partition_up("batch-gpu up 7-00:00:00 1 alloc slurmd-gpu-0") is True
    assert is_partition_up("batch-gpu up 7-00:00:00 1 plnd slurmd-gpu-0") is True
    assert is_partition_up("batch-gpu up 1:00:00 1 drain slurmd-gpu-0") is False
    assert is_partition_up("batch-gpu down 1:00:00 1 idle slurmd-gpu-0") is False
    assert is_partition_up("") is False


def test_parse_squeue_job() -> None:
    """Verify parse_squeue_job parses PENDING/RUNNING rows and ignores blank input."""
    assert parse_squeue_job("PENDING|(Resources)\n", job_id="42") == SqueueJob(
        job_id="42", state="PENDING", reason="Resources"
    )
    assert parse_squeue_job("RUNNING|None\n", job_id="7") == SqueueJob(
        job_id="7", state="RUNNING", reason="None"
    )
    assert parse_squeue_job("   \n") is None


def test_slurm_client_exec_contracts() -> None:
    """Verify SlurmClient dispatches expected kubectl exec commands and parses outputs."""
    runner = _FakeRunner(
        [
            (0, "101\n", ""),
            (0, "PENDING|(Resources)\n", ""),
            (0, "COMPLETED\n", ""),
            (0, "GPU-aaaa, RTX 3060 Ti\n", ""),
            (0, "", ""),
            (0, "", ""),
        ]
    )
    client = SlurmClient(KubeClient(runner=runner), namespace="slurm")

    job_id = client.sbatch_wrap("nvidia-smi", output="/mnt/storage/scratch/out.txt")
    assert job_id == "101"
    assert "--partition=batch-gpu" in runner.commands[0]
    assert "--gres=gpu:1" in runner.commands[0]
    assert "slurm-controller-0" in runner.commands[0]

    job = client.squeue_job("101")
    assert job == SqueueJob(job_id="101", state="PENDING", reason="Resources")
    assert client.sacct_state("101") == "COMPLETED"
    assert "3060 Ti" in client.read_worker_file("/mnt/storage/scratch/out.txt")
    client.remove_worker_file("/mnt/storage/scratch/out.txt")
    client.scancel("101")
    assert "slurm-worker-slurmd-gpu-0" in runner.commands[3]
    assert "scancel" in runner.commands[5]


# ------------------------------------------------------------------------------
# Dual-GPU split pure validators
# ------------------------------------------------------------------------------


def test_node_labels_and_gpu_capacity() -> None:
    """Verify node label and GPU capacity validators accept valid nodes and report mismatches."""
    l40 = _node(INFERENCE_NODE, role="inference", model="l40", gpus="4")
    rtx = _node(COMPUTE_NODE, role="compute", model="rtx3060ti", gpus="1")

    assert validate_node_labels(l40, expected_role="inference", expected_model="l40") == []
    assert validate_node_labels(rtx, expected_role="compute", expected_model="rtx3060ti") == []
    assert validate_node_gpu_capacity(l40, min_gpus=2) == []
    assert validate_node_gpu_capacity(rtx, exact_gpus=1) == []

    bad = _node(COMPUTE_NODE, role="inference", model="wrong", gpus="2", ready="False")
    errors = validate_node_labels(bad, expected_role="compute", expected_model="rtx3060ti")
    assert len(errors) == 3
    assert validate_node_gpu_capacity(bad, exact_gpus=1) != []


def test_disjoint_device_plugins() -> None:
    """Verify device-plugin validation rejects misplaced or duplicate plugin pods."""
    happy = [
        _plugin_pod(INFERENCE_PLUGIN_LABEL, INFERENCE_NODE),
        _plugin_pod(COMPUTE_PLUGIN_LABEL, COMPUTE_NODE),
    ]
    assert validate_disjoint_device_plugins(happy) == []

    wrong_node = [
        _plugin_pod(INFERENCE_PLUGIN_LABEL, INFERENCE_NODE),
        _plugin_pod(COMPUTE_PLUGIN_LABEL, INFERENCE_NODE),
    ]
    errs = validate_disjoint_device_plugins(wrong_node)
    assert any(COMPUTE_PLUGIN_LABEL in e for e in errs)

    duplicate = [
        _plugin_pod(INFERENCE_PLUGIN_LABEL, INFERENCE_NODE),
        _plugin_pod(COMPUTE_PLUGIN_LABEL, COMPUTE_NODE),
        _plugin_pod(COMPUTE_PLUGIN_LABEL, COMPUTE_NODE),
    ]
    assert validate_disjoint_device_plugins(duplicate) != []


def test_slurmd_gpu_worker_and_registration() -> None:
    """Verify slurmd GPU worker checks memory limits, node labels, and Slurm GRES registration."""
    node = _node(COMPUTE_NODE, role="compute", model="rtx3060ti", gpus="1")
    assert validate_slurmd_gpu_worker(_slurmd_pod(), node) == []

    bad_mem = validate_slurmd_gpu_worker(_slurmd_pod(mem_limit="8Gi"), node)
    assert any("12Gi" in e for e in bad_mem)

    labeled_node = _node(
        COMPUTE_NODE,
        role="compute",
        model="rtx3060ti",
        gpus="1",
        extra_labels={EXTERNAL_NODE_LABEL: "true"},
    )
    assert validate_slurmd_gpu_worker(_slurmd_pod(), labeled_node) != []

    assert validate_slurm_gpu_registration([SinfoNode("slurmd-gpu-0", "gpu:1")]) == []
    assert (
        validate_slurm_gpu_registration(
            [SinfoNode("slurmd-gpu-0", "gpu:1"), SinfoNode("ai-sandbox-gpu02", "gpu:1")]
        )
        != []
    )
    assert validate_slurm_gpu_registration([SinfoNode("slurmd-gpu-0", "gpu:0")]) != []


def test_vllm_placement_and_distinct_uuids() -> None:
    """Verify vLLM placement checks and GPU UUID collision detection."""
    deploys = [
        _vllm_deploy("vllm-fast", INFERENCE_NODE),
        _vllm_deploy("vllm-smart", INFERENCE_NODE),
    ]
    pods = [
        _vllm_pod("vllm-fast-1", "vllm-fast", INFERENCE_NODE),
        _vllm_pod("vllm-smart-1", "vllm-smart", INFERENCE_NODE),
    ]
    assert validate_vllm_placement(deploys, pods) == []

    leaked_pods = [_vllm_pod("vllm-fast-1", "vllm-fast", COMPUTE_NODE)]
    assert validate_vllm_placement(deploys, leaked_pods) != []

    wrong_deploys = [
        _vllm_deploy("vllm-fast", COMPUTE_NODE),
        _vllm_deploy("vllm-smart", INFERENCE_NODE),
    ]
    assert validate_vllm_placement(wrong_deploys, pods) != []

    assert (
        validate_distinct_gpu_uuids(
            "gpu-1111", "NVIDIA L40", "gpu-2222", "NVIDIA GeForce RTX 3060 Ti"
        )
        == []
    )
    collision = validate_distinct_gpu_uuids("gpu-1111", "NVIDIA L40", "gpu-1111", "RTX 3060 Ti")
    assert any("collision" in e for e in collision)


def test_pending_reason_sequence() -> None:
    """Verify pending-reason validation accepts Resources waits and rejects leaks or stalls."""
    steady = [SqueueJob("2", "PENDING", "Resources")] * 3
    assert validate_pending_reason_sequence(steady, required_checks=3) == []

    transient_then_resources = [
        SqueueJob("2", "PENDING", "None"),
        SqueueJob("2", "PENDING", "None"),
        SqueueJob("2", "PENDING", "Resources"),
        SqueueJob("2", "PENDING", "Resources"),
    ]
    assert validate_pending_reason_sequence(transient_then_resources, required_checks=2) == []

    spilled = [SqueueJob("2", "RUNNING", "None")]
    assert validate_pending_reason_sequence(spilled, required_checks=2) != []

    stuck_none = [SqueueJob("2", "PENDING", "None")] * 3
    assert validate_pending_reason_sequence(stuck_none, required_checks=2) != []


@pytest.mark.parametrize(
    ("inf_gpus", "comp_gpus", "maint", "expected"),
    [
        (4, 1, False, True),
        (4, 0, False, False),
        (0, 1, False, False),
        (4, 1, True, False),
    ],
)
def test_should_run_gpu_split(
    inf_gpus: int,
    comp_gpus: int,
    maint: bool,
    expected: bool,
) -> None:
    """Verify dual-GPU split gating requires both GPU tiers online and not in maintenance.

    Args:
        inf_gpus: Allocatable GPU count on the inference node.
        comp_gpus: Allocatable GPU count on the compute node.
        maint: Whether GPU maintenance mode is active.
        expected: Expected boolean gating decision.
    """
    should_run, reason = should_run_gpu_split(inf_gpus, comp_gpus, gpu_maintenance=maint)
    assert should_run is expected
    assert reason
