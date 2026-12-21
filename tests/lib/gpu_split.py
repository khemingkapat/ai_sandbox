"""Pure validation helpers for heterogeneous dual-GPU split invariants."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.lib.slurm import SinfoNode, SqueueJob

INFERENCE_NODE = "ai-sandbox-gpu-vm"
COMPUTE_NODE = "ai-sandbox-gpu02"
INFERENCE_PLUGIN_LABEL = "nvidia-device-plugin-ds"
COMPUTE_PLUGIN_LABEL = "nvidia-device-plugin-compute-ds"
EXTERNAL_NODE_LABEL = "scheduler.slinky.slurm.net/external-node"
EXPECTED_SLURMD_MEM_LIMIT = "12Gi"
DEFAULT_VLLM_DEPLOYMENTS = ("vllm-fast", "vllm-smart")


def parse_gpu_count(node: dict[str, Any], *, field: str = "allocatable") -> int:
    """Return integer ``nvidia.com/gpu`` count from a Node's status field.

    Args:
        node: Parsed Kubernetes Node manifest dictionary.
        field: Node ``status`` sub-field to inspect (e.g., ``'allocatable'``, ``'capacity'``).

    Returns:
        Integer GPU count, or ``0`` if missing or unparseable.
    """
    raw = node.get("status", {}).get(field, {}).get("nvidia.com/gpu", "0")
    try:
        return int(str(raw).strip())
    except ValueError:
        return 0


def should_run_gpu_split(
    inference_gpus: int,
    compute_gpus: int,
    *,
    gpu_maintenance: bool,
) -> tuple[bool, str]:
    """Decide whether dual-GPU split provenance checks should execute.

    Args:
        inference_gpus: Allocatable GPU count reported on the inference node.
        compute_gpus: Allocatable GPU count reported on the compute node.
        gpu_maintenance: Whether GPU maintenance mode is currently enabled.

    Returns:
        Tuple of ``(should_run, reason)`` explaining the decision.
    """
    if gpu_maintenance:
        return False, "CLUSTER_GPU_MAINTENANCE is enabled"
    if inference_gpus < 1:
        return False, f"inference GPU count is {inference_gpus} (expected >= 1)"
    if compute_gpus < 1:
        return False, f"compute GPU count is {compute_gpus} (expected >= 1)"
    return True, "both inference and compute GPUs are available"


def is_node_ready(node: dict[str, Any]) -> bool:
    """Return True when a Node reports condition ``Ready=True``.

    Args:
        node: Parsed Kubernetes Node manifest dictionary.

    Returns:
        True if a condition with ``type == 'Ready'`` has ``status == 'True'``.
    """
    conditions = node.get("status", {}).get("conditions", [])
    return any(
        cond.get("type") == "Ready" and str(cond.get("status")) == "True"
        for cond in conditions
    )


def validate_node_labels(
    node: dict[str, Any],
    *,
    expected_role: str,
    expected_model: str,
    expected_accelerator: str = "nvidia-gpu",
) -> list[str]:
    """Validate Ready status and required GPU scheduling labels on a Node.

    Args:
        node: Parsed Kubernetes Node manifest dictionary.
        expected_role: Expected value for the ``gpu-role`` label.
        expected_model: Expected value for the ``gpu-model`` label.
        expected_accelerator: Expected value for the ``accelerator`` label.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    name = node.get("metadata", {}).get("name", "<unknown>")
    labels = node.get("metadata", {}).get("labels", {})
    errors: list[str] = []

    if not is_node_ready(node):
        errors.append(f"node {name} is not Ready")

    checks = (
        ("accelerator", expected_accelerator),
        ("gpu-role", expected_role),
        ("gpu-model", expected_model),
    )
    for key, expected in checks:
        actual = labels.get(key)
        if actual != expected:
            errors.append(f"node {name} label {key}={actual!r} (expected {expected!r})")

    return errors


def validate_node_gpu_capacity(
    node: dict[str, Any],
    *,
    min_gpus: int = 1,
    exact_gpus: int | None = None,
    field: str = "allocatable",
) -> list[str]:
    """Validate ``nvidia.com/gpu`` capacity or allocatable count on a Node.

    Args:
        node: Parsed Kubernetes Node manifest dictionary.
        min_gpus: Minimum expected GPU count when ``exact_gpus`` is None.
        exact_gpus: Exact expected GPU count when provided.
        field: Node ``status`` sub-field to inspect (e.g., ``'allocatable'``, ``'capacity'``).

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    name = node.get("metadata", {}).get("name", "<unknown>")
    count = parse_gpu_count(node, field=field)
    if exact_gpus is not None and count != exact_gpus:
        return [f"node {name} {field} nvidia.com/gpu={count} (expected {exact_gpus})"]
    if exact_gpus is None and count < min_gpus:
        return [f"node {name} {field} nvidia.com/gpu={count} (expected >= {min_gpus})"]
    return []


def validate_disjoint_device_plugins(
    pods: Sequence[dict[str, Any]],
    *,
    inference_node: str = INFERENCE_NODE,
    compute_node: str = COMPUTE_NODE,
    inference_label: str = INFERENCE_PLUGIN_LABEL,
    compute_label: str = COMPUTE_PLUGIN_LABEL,
) -> list[str]:
    """Ensure inference and compute NVIDIA device plugins never overlap nodes.

    Args:
        pods: Sequence of parsed Kubernetes Pod manifest dictionaries.
        inference_node: Expected node name for the inference device plugin.
        compute_node: Expected node name for the compute device plugin.
        inference_label: Value of the ``name`` label matching inference plugin pods.
        compute_label: Value of the ``name`` label matching compute plugin pods.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    errors: list[str] = []
    specs = (
        (inference_label, inference_node, compute_node),
        (compute_label, compute_node, inference_node),
    )
    for label_val, allowed_node, forbidden_node in specs:
        matching = [
            pod
            for pod in pods
            if pod.get("metadata", {}).get("labels", {}).get("name") == label_val
        ]
        running_on_allowed = [
            pod
            for pod in matching
            if pod.get("spec", {}).get("nodeName") == allowed_node
            and pod.get("status", {}).get("phase") == "Running"
        ]
        on_forbidden = [
            pod for pod in matching if pod.get("spec", {}).get("nodeName") == forbidden_node
        ]
        if len(running_on_allowed) != 1:
            errors.append(
                f"expected 1 Running {label_val} pod on {allowed_node}, "
                f"found {len(running_on_allowed)}"
            )
        if on_forbidden:
            errors.append(
                f"expected 0 {label_val} pods on {forbidden_node}, found {len(on_forbidden)}"
            )
    return errors


def validate_slurmd_gpu_worker(
    pod: dict[str, Any],
    node: dict[str, Any],
    *,
    expected_node: str = COMPUTE_NODE,
    expected_mem_limit: str = EXPECTED_SLURMD_MEM_LIMIT,
) -> list[str]:
    """Validate ``slurmd`` GPU worker placement, readiness, memory cap, and node labels.

    Args:
        pod: Parsed Pod manifest for the GPU ``slurmd`` worker.
        node: Parsed Node manifest for the compute node.
        expected_node: Node name where the GPU worker must be scheduled.
        expected_mem_limit: Expected memory limit on the ``slurmd`` container.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    errors: list[str] = []
    node_name = pod.get("spec", {}).get("nodeName")
    if node_name != expected_node:
        errors.append(
            f"slurm-worker-slurmd-gpu-0 nodeName={node_name!r} (expected {expected_node!r})"
        )

    phase = pod.get("status", {}).get("phase")
    if phase != "Running":
        errors.append(f"slurm-worker-slurmd-gpu-0 phase={phase!r} (expected 'Running')")

    container_statuses = pod.get("status", {}).get("containerStatuses", [])
    slurmd_status = next((cs for cs in container_statuses if cs.get("name") == "slurmd"), None)
    if slurmd_status is None or not slurmd_status.get("ready"):
        errors.append("slurm-worker-slurmd-gpu-0 container 'slurmd' is not ready")

    containers = pod.get("spec", {}).get("containers", [])
    slurmd_spec = next((c for c in containers if c.get("name") == "slurmd"), {})
    mem_limit = slurmd_spec.get("resources", {}).get("limits", {}).get("memory")
    if mem_limit != expected_mem_limit:
        errors.append(
            f"slurm-worker-slurmd-gpu-0 slurmd memory limit={mem_limit!r} "
            f"(expected {expected_mem_limit!r})"
        )

    ext_label = node.get("metadata", {}).get("labels", {}).get(EXTERNAL_NODE_LABEL)
    if ext_label == "true":
        node_meta_name = node.get("metadata", {}).get("name", expected_node)
        errors.append(
            f"node {node_meta_name} unexpectedly carries {EXTERNAL_NODE_LABEL}=true"
        )

    return errors


def validate_slurm_gpu_registration(
    sinfo_nodes: Sequence[SinfoNode],
    *,
    expected_node: str = "slurmd-gpu-0",
    expected_gres: str = "gpu:1",
) -> list[str]:
    """Ensure ``batch-gpu`` registers exactly one Slurm node with no double-registration.

    Args:
        sinfo_nodes: Parsed ``SinfoNode`` entries for the GPU partition.
        expected_node: Expected Slurm node name.
        expected_gres: Substring expected inside the node's GRES field.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    if len(sinfo_nodes) != 1:
        return [
            f"expected exactly 1 batch-gpu sinfo entry ({expected_node}|{expected_gres}), "
            f"got {len(sinfo_nodes)}: {sinfo_nodes!r}"
        ]
    entry = sinfo_nodes[0]
    errors: list[str] = []
    if entry.node != expected_node:
        errors.append(f"batch-gpu node={entry.node!r} (expected {expected_node!r})")
    if expected_gres not in entry.gres:
        errors.append(f"batch-gpu gres={entry.gres!r} (expected to contain {expected_gres!r})")
    return errors


def validate_vllm_placement(
    deployments: Sequence[dict[str, Any]],
    pods: Sequence[dict[str, Any]],
    *,
    expected_deployments: Sequence[str] = DEFAULT_VLLM_DEPLOYMENTS,
    inference_node: str = INFERENCE_NODE,
    compute_node: str = COMPUTE_NODE,
) -> list[str]:
    """Ensure all vLLM deployments are pinned to the inference node and off the compute node.

    Args:
        deployments: Sequence of parsed Deployment manifests to inspect.
        pods: Sequence of parsed Pod manifests to inspect.
        expected_deployments: Deployment names that must pin to ``inference_node``.
        inference_node: Node name reserved for inference workloads.
        compute_node: Node name forbidden for vLLM pods.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    errors: list[str] = []
    by_name = {dep.get("metadata", {}).get("name"): dep for dep in deployments}
    for dep_name in expected_deployments:
        dep = by_name.get(dep_name)
        if dep is None:
            errors.append(f"deployment {dep_name} not found")
            continue
        selector = (
            dep.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("nodeSelector", {})
            .get("kubernetes.io/hostname")
        )
        if selector != inference_node:
            errors.append(
                f"deployment {dep_name} nodeSelector hostname={selector!r} "
                f"(expected {inference_node!r})"
            )

    for pod in pods:
        pod_name = pod.get("metadata", {}).get("name", "<unknown>")
        pod_label = pod.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name", "")
        if pod_label not in expected_deployments and pod_label != "vllm":
            continue
        pod_node = pod.get("spec", {}).get("nodeName")
        if pod_node == compute_node:
            errors.append(f"vLLM pod {pod_name} scheduled on compute node {compute_node}")

    return errors


def validate_distinct_gpu_uuids(
    inference_uuid: str,
    inference_model: str,
    compute_uuid: str,
    compute_model: str,
) -> list[str]:
    """Verify inference and compute workloads executed on distinct, expected physical GPUs.

    Args:
        inference_uuid: Physical GPU UUID reported by the inference workload.
        inference_model: GPU model name reported by the inference workload.
        compute_uuid: Physical GPU UUID reported by the compute workload.
        compute_model: GPU model name reported by the compute workload.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    errors: list[str] = []
    if not inference_uuid:
        errors.append("inference GPU UUID is empty")
    if not compute_uuid:
        errors.append("compute GPU UUID is empty")
    if "l40" not in inference_model.lower():
        errors.append(f"inference GPU model {inference_model!r} does not match 'L40'")
    if "3060 ti" not in compute_model.lower():
        errors.append(f"compute GPU model {compute_model!r} does not match '3060 Ti'")
    if inference_uuid and compute_uuid and inference_uuid.lower() == compute_uuid.lower():
        errors.append(f"GPU UUID collision: both roles reported {inference_uuid}")
    return errors


def validate_pending_reason_sequence(
    observations: Sequence[SqueueJob],
    *,
    required_checks: int = 3,
) -> list[str]:
    """Validate that a queued second GPU job stays ``PENDING (Resources)`` after transient ``None``.

    Args:
        observations: Ordered ``SqueueJob`` snapshots recorded for the queued job.
        required_checks: Minimum number of consecutive steady ``PENDING (Resources)`` checks.

    Returns:
        List of human-readable validation error messages (empty when valid).
    """
    if not observations:
        return ["no squeue observations recorded for second GPU job"]

    steady_start = 0
    for idx, obs in enumerate(observations):
        if obs.state != "PENDING":
            return [
                f"second GPU job transitioned to state={obs.state!r} "
                f"(reason={obs.reason!r}); expected 'PENDING'"
            ]
        if obs.reason and obs.reason != "None":
            steady_start = idx
            break
    else:
        return ["second GPU job never transitioned from transient reason 'None' to 'Resources'"]

    steady = observations[steady_start:]
    if len(steady) < required_checks:
        return [
            f"expected at least {required_checks} steady PENDING (Resources) checks, "
            f"got {len(steady)}"
        ]

    errors: list[str] = []
    for idx, obs in enumerate(steady, start=1):
        if obs.state != "PENDING":
            errors.append(f"check {idx}: state={obs.state!r} (expected 'PENDING')")
        if obs.reason != "Resources":
            errors.append(f"check {idx}: reason={obs.reason!r} (expected 'Resources')")
    return errors
