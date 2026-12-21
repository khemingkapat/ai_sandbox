"""Destructive sibling-pod failover probes for dual-model vLLM on L40.

Uses `kubectl delete pod` rather than in-container `kill -9 1`, since Linux
protects PID 1 inside a container from SIGKILL within its own PID namespace.
"""

from __future__ import annotations

import os
import time

import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = [pytest.mark.reliability, pytest.mark.gpu, pytest.mark.destructive]

RECOVERY_TIMEOUT_SEC = int(os.environ.get("RECOVERY_TIMEOUT_SEC", "660"))
WAIT_POLL_SEC = float(os.environ.get("WAIT_POLL_SEC", "5"))


def _get_pod_summary(
    kube: KubeClient, namespace: str, label_selector: str, container: str
) -> tuple[str, str, bool, int] | None:
    """Fetch name, phase, readiness, and restart count for a labeled pod.

    Args:
        kube: Kubernetes CLI client.
        namespace: Target namespace.
        label_selector: Kubernetes label selector string.
        container: Container name to inspect in `containerStatuses`.

    Returns:
        Tuple of `(name, phase, ready, restarts)` or None if no pod exists.
    """
    data = kube.get_json("pods", namespace=namespace, label_selector=label_selector)
    items = data.get("items", [])
    if not items:
        return None
    pod = items[0]
    name = str(pod["metadata"]["name"])
    phase = str(pod.get("status", {}).get("phase", ""))
    statuses = pod.get("status", {}).get("containerStatuses", [])
    ready = False
    restarts = 0
    for status in statuses:
        if status.get("name") == container:
            ready = bool(status.get("ready", False))
            restarts = int(status.get("restartCount", 0))
            break
    return name, phase, ready, restarts


def _wait_for_pod_ready(
    kube: KubeClient,
    namespace: str,
    app_label: str,
    timeout_sec: float,
    *,
    exclude_pod: str | None = None,
) -> tuple[str, int]:
    """Poll until a matching pod is Running and Ready.

    Args:
        kube: Kubernetes CLI client.
        namespace: Target namespace.
        app_label: Value for `app.kubernetes.io/name`.
        timeout_sec: Maximum wait duration in seconds.
        exclude_pod: Optional pod name to ignore while waiting for replacement.

    Returns:
        Tuple of `(pod_name, restart_count)` for the Ready pod.
    """
    deadline = time.monotonic() + timeout_sec
    selector = f"app.kubernetes.io/name={app_label}"
    while time.monotonic() < deadline:
        summary = _get_pod_summary(kube, namespace, selector, app_label)
        if summary is not None:
            name, phase, ready, restarts = summary
            if name != exclude_pod and phase == "Running" and ready:
                return name, restarts
        time.sleep(WAIT_POLL_SEC)
    pytest.fail(
        f"Timed out after {timeout_sec}s waiting for {app_label} "
        f"(exclude={exclude_pod}) to become Ready."
    )


@pytest.mark.parametrize(
    ("victim_app", "survivor_app"),
    [
        ("vllm-fast", "vllm-smart"),
        ("vllm-smart", "vllm-fast"),
    ],
)
def test_sibling_vllm_pod_restart_isolation(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    victim_app: str,
    survivor_app: str,
) -> None:
    """Verify deleting one vLLM pod recovers cleanly without restarting its sibling.

    Args:
        kube: Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        victim_app: App label of the vLLM Deployment whose pod is deleted.
        survivor_app: App label of the sibling vLLM Deployment expected to stay Ready.
    """
    if cluster_cfg.gpu_maintenance:
        pytest.skip("CLUSTER_GPU_MAINTENANCE=true — skipping live L40 failover probe.")

    ns = cluster_cfg.services_ns
    old_victim_pod, _ = _wait_for_pod_ready(kube, ns, victim_app, timeout_sec=120)
    survivor_pod_before, survivor_restarts_before = _wait_for_pod_ready(
        kube, ns, survivor_app, timeout_sec=120
    )

    kube.delete("pod", old_victim_pod, namespace=ns, wait=False)
    new_victim_pod, _ = _wait_for_pod_ready(
        kube, ns, victim_app, timeout_sec=RECOVERY_TIMEOUT_SEC, exclude_pod=old_victim_pod
    )
    assert new_victim_pod != old_victim_pod

    survivor_after = _get_pod_summary(
        kube, ns, f"app.kubernetes.io/name={survivor_app}", survivor_app
    )
    assert survivor_after is not None, f"Sibling {survivor_app} pod disappeared."
    survivor_pod_after, phase_after, ready_after, survivor_restarts_after = survivor_after
    assert survivor_pod_after == survivor_pod_before, (
        f"Sibling {survivor_app} was replaced ({survivor_pod_before} -> {survivor_pod_after})."
    )
    assert phase_after == "Running" and ready_after, f"Sibling {survivor_app} is no longer Ready."
    assert survivor_restarts_after == survivor_restarts_before, (
        f"Sibling {survivor_app} restarted unexpectedly "
        f"({survivor_restarts_before} -> {survivor_restarts_after}) when {victim_app} was deleted."
    )
