"""Live cluster checks for GPU compute node and heterogeneous dual-GPU split invariants."""

from __future__ import annotations

import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.gpu_split import (
    COMPUTE_NODE,
    COMPUTE_PLUGIN_LABEL,
    INFERENCE_NODE,
    parse_gpu_count,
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
from tests.lib.slurm import SlurmClient, SqueueJob, is_partition_up, normalize_gpu_uuid

pytestmark = [pytest.mark.integration, pytest.mark.gpu]


def _get_node(kube: KubeClient, name: str) -> dict[str, Any]:
    """Fetch a Kubernetes Node manifest as JSON.

    Args:
        kube: Kubernetes CLI client.
        name: Node metadata name.

    Returns:
        Parsed Node manifest dictionary.
    """
    return kube.get_json("node", name)


def _require_compute_gpu(kube: KubeClient, cluster_cfg: ClusterConfig) -> dict[str, Any]:
    """Ensure the compute GPU node is online and not under maintenance.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Returns:
        Parsed Node manifest for the compute GPU node.
    """
    if cluster_cfg.gpu_maintenance:
        pytest.skip("CLUSTER_GPU_MAINTENANCE is enabled")
    node = _get_node(kube, COMPUTE_NODE)
    if parse_gpu_count(node, field="allocatable") < 1:
        pytest.skip(f"{COMPUTE_NODE} reports 0 allocatable GPUs")
    return node


def _require_dual_gpu(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ensure both inference and compute GPU nodes are ready for split checks.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Returns:
        Tuple of `(inference_node, compute_node)` manifests.
    """
    if cluster_cfg.gpu_maintenance:
        pytest.skip("CLUSTER_GPU_MAINTENANCE is enabled")
    inf_node = _get_node(kube, INFERENCE_NODE)
    comp_node = _get_node(kube, COMPUTE_NODE)
    should_run, reason = should_run_gpu_split(
        parse_gpu_count(inf_node, field="allocatable"),
        parse_gpu_count(comp_node, field="allocatable"),
        gpu_maintenance=cluster_cfg.gpu_maintenance,
    )
    if not should_run:
        pytest.skip(f"Dual-GPU split check skipped: {reason}")
    return inf_node, comp_node


def _query_vllm_gpu_identity(
    kube: KubeClient,
    *,
    namespace: str,
    pod_name: str,
    container: str,
) -> tuple[str, str]:
    """Query the GPU UUID and model name visible inside a vLLM pod.

    Args:
        kube: Kubernetes CLI client.
        namespace: Namespace hosting the vLLM pod.
        pod_name: Target vLLM pod name.
        container: Container name within the pod.

    Returns:
        Tuple of `(normalized_uuid, model_name)`.
    """
    proc = kube.exec(
        pod_name,
        ["nvidia-smi", "--query-gpu=uuid,name", "--format=csv,noheader"],
        namespace=namespace,
        container=container,
        check=False,
    )
    raw = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    if not raw:
        py_probe = (
            "import torch; p = torch.cuda.get_device_properties(0); "
            "print(f'GPU-{getattr(p, \"uuid\", \"\")}, {p.name}')"
        )
        proc = kube.exec(
            pod_name,
            ["python3", "-c", py_probe],
            namespace=namespace,
            container=container,
            check=True,
        )
        raw = proc.stdout.strip().splitlines()[0]
    parts = raw.split(",", 1)
    model = parts[1].strip() if len(parts) > 1 else ""
    return normalize_gpu_uuid(raw), model


def test_compute_node_labels_capacity_and_device_plugin(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify the compute node carries expected GPU labels, capacity, and device plugin.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    node = _require_compute_gpu(kube, cluster_cfg)
    assert validate_node_labels(node, expected_role="compute", expected_model="rtx3060ti") == []
    assert validate_node_gpu_capacity(node, exact_gpus=1, field="capacity") == []

    pods = kube.get_json(
        "pods",
        namespace="kube-system",
        label_selector=f"name={COMPUTE_PLUGIN_LABEL}",
    )
    items = pods.get("items", [])
    running_on_compute = [
        p
        for p in items
        if p.get("spec", {}).get("nodeName") == COMPUTE_NODE
        and p.get("status", {}).get("phase") == "Running"
    ]
    assert len(running_on_compute) == 1, (
        f"expected 1 Running {COMPUTE_PLUGIN_LABEL} pod on {COMPUTE_NODE}, "
        f"found {len(running_on_compute)}"
    )


def test_disjoint_device_plugins_and_slurmd_cap(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify disjoint device plugins, slurmd caps, and Slurm GPU GRES registration.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    inf_node, comp_node = _require_dual_gpu(kube, cluster_cfg)
    assert validate_node_labels(inf_node, expected_role="inference", expected_model="l40") == []
    assert validate_node_labels(
        comp_node, expected_role="compute", expected_model="rtx3060ti"
    ) == []
    assert validate_node_gpu_capacity(inf_node, min_gpus=2) == []
    assert validate_node_gpu_capacity(comp_node, exact_gpus=1) == []

    kube_pods = kube.get_json("pods", namespace="kube-system").get("items", [])
    assert validate_disjoint_device_plugins(kube_pods) == []

    slurmd_pod = kube.get_json("pod", "slurm-worker-slurmd-gpu-0", namespace=cluster_cfg.slurm_ns)
    assert validate_slurmd_gpu_worker(slurmd_pod, comp_node) == []

    slurm = SlurmClient(kube, namespace=cluster_cfg.slurm_ns)
    assert is_partition_up(slurm.partition_status("batch-gpu"))
    assert validate_slurm_gpu_registration(slurm.sinfo_nodes("batch-gpu")) == []


def test_dual_gpu_vllm_placement_guard(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify vLLM Deployments and Pods remain pinned strictly to the inference node.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _require_dual_gpu(kube, cluster_cfg)
    deployments = kube.get_json("deployments", namespace=cluster_cfg.services_ns).get("items", [])
    pods = kube.get_json("pods", namespace=cluster_cfg.services_ns).get("items", [])
    assert validate_vllm_placement(deployments, pods) == []


def test_baseline_cluster_invariants(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify core control/worker nodes, Slurm daemons, Portal, and Qdrant are healthy.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    for node_name in ("ai-control", "ai-worker1"):
        node = _get_node(kube, node_name)
        conditions = node.get("status", {}).get("conditions", [])
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        assert ready, f"node {node_name} is not Ready"

    for pod_name in ("slurm-worker-slurmd-cpu-0", "slurm-worker-slurmd-cpu-1", "mariadb-0"):
        pod = kube.get_json("pod", pod_name, namespace=cluster_cfg.slurm_ns)
        assert pod.get("status", {}).get("phase") == "Running", f"{pod_name} is not Running"

    portal = kube.get_json("deploy", "hpc-portal", namespace=cluster_cfg.slurm_ns)
    qdrant = kube.get_json("statefulset", "qdrant", namespace=cluster_cfg.services_ns)
    assert int(portal.get("status", {}).get("readyReplicas", 0)) >= 1
    assert int(qdrant.get("status", {}).get("readyReplicas", 0)) >= 1


def test_live_compute_sbatch_job_runs_on_rtx3060ti(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify a Slurm batch-gpu job executes on the dedicated RTX 3060 Ti compute GPU.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _require_compute_gpu(kube, cluster_cfg)
    slurm = SlurmClient(kube, namespace=cluster_cfg.slurm_ns)
    out_path = f"/mnt/storage/scratch/pytest-gpu-{uuid.uuid4().hex[:8]}.out"
    job_id = ""
    try:
        job_id = slurm.sbatch_wrap(
            "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader",
            partition="batch-gpu",
            gres="gpu:1",
            time_limit="00:02:00",
            output=out_path,
        )
        assert job_id
        state = slurm.wait_for_sacct_terminal(job_id, poll_sec=3.0, timeout_sec=45.0)
        output = slurm.read_worker_file(out_path)
        assert state == "COMPLETED", f"job {job_id} ended with state={state!r}, out={output!r}"
        assert "3060 ti" in output.lower(), f"unexpected GPU output: {output!r}"
    finally:
        if job_id:
            slurm.scancel(job_id)
        slurm.remove_worker_file(out_path)


def test_simultaneous_dual_load_and_negative_placement(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify concurrent vLLM and Slurm GPU workloads use distinct GPUs without spilling.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    _require_dual_gpu(kube, cluster_cfg)
    hold_sec = int(os.environ.get("DUAL_GPU_HOLD_SEC", "60"))
    poll_sec = float(os.environ.get("DUAL_GPU_POLL_SEC", "2"))
    pending_checks = int(os.environ.get("DUAL_GPU_PENDING_CHECKS", "3"))
    reason_wait_sec = float(os.environ.get("DUAL_GPU_REASON_WAIT_SEC", "15"))
    max_latency_sec = float(os.environ.get("DUAL_GPU_MAX_LATENCY_SEC", "15"))
    burst_count = int(os.environ.get("DUAL_GPU_BURST_COUNT", "4"))

    fast_pods = kube.get_json(
        "pods",
        namespace=cluster_cfg.services_ns,
        label_selector="app.kubernetes.io/name=vllm-fast",
    ).get("items", [])
    assert fast_pods, "no vllm-fast pod found"
    vllm_fast_pod = fast_pods[0]["metadata"]["name"]

    models_proc = kube.exec(
        "deploy/hpc-portal",
        ["curl", "-sf", f"http://vllm-service.{cluster_cfg.services_ns}.svc.cluster.local:8000/v1/models"],
        namespace=cluster_cfg.slurm_ns,
        container="portal",
    )
    served_model = json.loads(models_proc.stdout)["data"][0]["id"]
    l40_uuid, l40_model = _query_vllm_gpu_identity(
        kube,
        namespace=cluster_cfg.services_ns,
        pod_name=vllm_fast_pod,
        container="vllm-fast",
    )

    slurm = SlurmClient(kube, namespace=cluster_cfg.slurm_ns)
    out_path = f"/mnt/storage/scratch/dual-gpu-burn-{uuid.uuid4().hex[:8]}.out"
    job1_id = ""
    job2_id = ""
    try:
        wrap = (
            "nvidia-smi --query-gpu=uuid,name --format=csv,noheader; "
            f"sleep {hold_sec}"
        )
        job1_id = slurm.sbatch_wrap(wrap, output=out_path)
        j1_state = slurm.wait_for_job_state(
            job1_id, {"RUNNING"}, poll_sec=poll_sec, timeout_sec=60.0
        )
        assert j1_state is not None and j1_state.state == "RUNNING"

        compute_raw = ""
        for _ in range(10):
            compute_raw = slurm.read_worker_file(out_path)
            if compute_raw:
                break
            time.sleep(poll_sec)
        first_line = compute_raw.splitlines()[0] if compute_raw else ""
        comp_parts = first_line.split(",", 1)
        comp_uuid = normalize_gpu_uuid(first_line)
        comp_model = comp_parts[1].strip() if len(comp_parts) > 1 else ""
        assert validate_distinct_gpu_uuids(l40_uuid, l40_model, comp_uuid, comp_model) == []

        job2_id = slurm.sbatch_wrap("sleep 5", output="/dev/null")
        payload = json.dumps(
            {
                "model": served_model,
                "messages": [{"role": "user", "content": "Say ok"}],
                "max_tokens": 8,
            }
        )

        def _send_one(_: int) -> tuple[str, float]:
            """Send one chat-completion request to vLLM and measure latency.

            Args:
                _: Unused worker index from `ThreadPoolExecutor.map`.

            Returns:
                Tuple of `(http_status_code, elapsed_seconds)`.
            """
            start = time.monotonic()
            proc = kube.exec(
                "deploy/hpc-portal",
                [
                    "curl",
                    "-s",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    "-X",
                    "POST",
                    f"http://vllm-service.{cluster_cfg.services_ns}.svc.cluster.local:8000/v1/chat/completions",
                    "-H",
                    "Content-Type: application/json",
                    "-d",
                    payload,
                ],
                namespace=cluster_cfg.slurm_ns,
                container="portal",
                check=False,
            )
            return proc.stdout.strip(), time.monotonic() - start

        with ThreadPoolExecutor(max_workers=burst_count) as pool:
            results = list(pool.map(_send_one, range(burst_count)))
        for code, latency in results:
            assert code == "200", f"vLLM burst returned HTTP {code}"
            assert latency <= max_latency_sec, (
                f"vLLM burst latency {latency:.2f}s > {max_latency_sec}s"
            )

        j1_post = slurm.squeue_job(job1_id)
        assert j1_post is not None and j1_post.state == "RUNNING"

        observations: list[SqueueJob] = []
        deadline = time.monotonic() + reason_wait_sec
        while True:
            obs = slurm.squeue_job(job2_id)
            assert obs is not None, f"job {job2_id} disappeared from squeue"
            observations.append(obs)
            if obs.state != "PENDING" or (obs.reason and obs.reason != "None"):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_sec)

        for check_idx in range(1, pending_checks):
            time.sleep(poll_sec)
            obs = slurm.squeue_job(job2_id)
            assert obs is not None, f"job {job2_id} disappeared during check {check_idx}"
            observations.append(obs)
            j1_check = slurm.squeue_job(job1_id)
            assert j1_check is not None and j1_check.state == "RUNNING"

        assert validate_pending_reason_sequence(observations, required_checks=pending_checks) == []
    finally:
        if job1_id:
            slurm.scancel(job1_id)
        if job2_id:
            slurm.scancel(job2_id)
        slurm.remove_worker_file(out_path)
