"""Stage 2 live cluster integration tests for WP13-D eBPF student forensics.

Verifies Tetragon DaemonSet placement across schedulable non-control-plane
Ready nodes (0 pods on ai-control), tetragon-operator pinning to ai-worker1,
Prometheus scraping of Tetragon targets, Grafana Forensics Dashboard
provisioning, live end-to-end capture of non-root workload execve (with
HISTFILE unset), outbound tcp_connect, and pre-DAC /etc/shadow openat probes in
Loki, and non-vacuous zero non-workload namespace leakage.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient, is_pod_ready
from tests.lib.observability import (
    MONITORING_NS,
    discover_service_port,
    get_grafana_admin_creds,
)

pytestmark = pytest.mark.integration

TETRAGON_LOKI_SELECTOR = '{namespace="monitoring", app="tetragon", container="export-stdout"}'
SLINKY_NO_EXECUTE_TOLERATION = {
    "key": "slinky.slurm.net/managed-node",
    "operator": "Equal",
    "value": "slurm-bridge-scheduler",
    "effect": "NoExecute",
}


def _query_sensitive_file_policy_total(prom_client: httpx.Client) -> float:
    """Query the current summed `tetragon_policy_events_total` for sensitive-file probes.

    Args:
        prom_client: Open `httpx.Client` pointed at Prometheus.

    Returns:
        Current counter total as a float (0.0 if the series has not emitted yet).
    """
    promql = 'sum(tetragon_policy_events_total{policy="workload-sensitive-file-read"})'
    resp = prom_client.get("/api/v1/query", params={"query": promql})
    assert resp.status_code == 200, (
        f"Prometheus query {promql!r} failed: HTTP {resp.status_code} {resp.text}"
    )
    payload = resp.json()
    assert payload.get("status") == "success", f"PromQL error for {promql!r}: {payload}"
    result: list[dict[str, Any]] = (payload.get("data") or {}).get("result") or []
    if not result:
        return 0.0
    value = (result[0].get("value") or [None, "0"])[1]
    return float(value)


def _schedulable_non_control_plane_ready_nodes(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> set[str]:
    """Return names of schedulable Ready worker/GPU nodes excluding control-plane.

    Respects `cluster_cfg.gpu_maintenance` and node cordoning/readiness dynamically.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.

    Returns:
        Set of expected node names that should host Tetragon DaemonSet pods.
    """
    nodes = kube.get_json("nodes").get("items") or []
    expected: set[str] = set()
    for node in nodes:
        meta = node.get("metadata") or {}
        name = str(meta.get("name") or "")
        labels = meta.get("labels") or {}
        if "node-role.kubernetes.io/control-plane" in labels or name == "ai-control":
            continue
        if (node.get("spec") or {}).get("unschedulable"):
            continue
        conditions = (node.get("status") or {}).get("conditions") or []
        is_ready = any(
            isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True"
            for c in conditions
        )
        if not is_ready:
            continue
        if cluster_cfg.gpu_maintenance and labels.get("gpu-role") == "inference":
            continue
        expected.add(name)
    return expected


def _loki_query_range(
    client: httpx.Client,
    logql: str,
    *,
    start_ns: int,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Execute a Loki `query_range` call and return stream result objects.

    Args:
        client: Open `httpx.Client` pointed at Loki.
        logql: LogQL query expression.
        start_ns: Start timestamp in nanoseconds.
        limit: Maximum number of log lines to fetch.

    Returns:
        List of Loki stream result dicts.
    """
    end_ns = time.time_ns()
    resp = client.get(
        "/loki/api/v1/query_range",
        params={
            "query": logql,
            "start": str(start_ns),
            "end": str(end_ns),
            "limit": str(limit),
        },
    )
    assert resp.status_code == 200, (
        f"Loki query_range {logql!r} failed: HTTP {resp.status_code} {resp.text}"
    )
    payload = resp.json()
    assert payload.get("status") == "success", f"Loki query error for {logql!r}: {payload}"
    return list((payload.get("data") or {}).get("result") or [])


def _extract_tetragon_events(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Decode JSON Tetragon event envelopes from Loki stream result entries.

    Args:
        streams: Stream result list returned by Loki `query_range`.

    Returns:
        List of parsed JSON event dictionaries.
    """
    events: list[dict[str, Any]] = []
    for stream in streams:
        for entry in stream.get("values") or []:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            line = str(entry[1]).strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return events


def _event_process(event: dict[str, Any]) -> dict[str, Any] | None:
    """Return the `process` dict from a Tetragon `process_exec` or `process_kprobe` event.

    Args:
        event: Decoded Tetragon JSON event envelope.

    Returns:
        The nested `process` dictionary if present, otherwise None.
    """
    for key in ("process_exec", "process_kprobe", "process_exit", "process_tracepoint"):
        payload = event.get(key)
        if isinstance(payload, dict) and isinstance(payload.get("process"), dict):
            return payload["process"]
    return None


def _matches_exec_event(
    event: dict[str, Any],
    *,
    namespace: str,
    pod_name: str,
    sentinel: str,
) -> bool:
    """Return True if `event` is the expected non-root `/bin/echo` `process_exec` event.

    Args:
        event: Decoded Tetragon JSON event.
        namespace: Expected Kubernetes namespace.
        pod_name: Expected probe pod name.
        sentinel: Dynamically constructed argument sentinel emitted by `/bin/echo`.

    Returns:
        True when pod, namespace, UID 2000, non-`/bin/sh` echo binary, and sentinel match.
    """
    exec_ev = event.get("process_exec")
    if not isinstance(exec_ev, dict):
        return False
    proc = exec_ev.get("process")
    if not isinstance(proc, dict):
        return False
    pod = proc.get("pod") or {}
    if pod.get("namespace") != namespace or pod.get("name") != pod_name:
        return False
    if proc.get("uid") != 2000:
        return False
    binary = str(proc.get("binary") or "")
    if binary == "/bin/sh" or not binary.endswith("/echo"):
        return False
    return sentinel in str(proc.get("arguments") or "")


def _matches_tcp_connect_event(
    event: dict[str, Any],
    *,
    namespace: str,
    pod_name: str,
) -> bool:
    """Return True if `event` is a `workload-tcp-connect` kprobe event to 1.1.1.1:443.

    Args:
        event: Decoded Tetragon JSON event.
        namespace: Expected Kubernetes namespace.
        pod_name: Expected probe pod name.

    Returns:
        True when pod, namespace, policy, `tcp_connect`, and `sock_arg` target match.
    """
    kprobe = event.get("process_kprobe")
    if not isinstance(kprobe, dict):
        return False
    proc = kprobe.get("process") or {}
    pod = proc.get("pod") or {}
    if pod.get("namespace") != namespace or pod.get("name") != pod_name:
        return False
    if str(kprobe.get("policy_name") or "") != "workload-tcp-connect":
        return False
    if "tcp_connect" not in str(kprobe.get("function_name") or ""):
        return False
    for arg in kprobe.get("args") or []:
        if not isinstance(arg, dict):
            continue
        sock_arg = arg.get("sock_arg")
        if (
            isinstance(sock_arg, dict)
            and str(sock_arg.get("daddr") or "").strip() == "1.1.1.1"
            and int(sock_arg.get("dport") or 0) == 443
        ):
            return True
    return False


def _matches_sensitive_file_event(
    event: dict[str, Any],
    *,
    namespace: str,
    pod_name: str,
) -> bool:
    """Return True if `event` is a `workload-sensitive-file-read` `/etc/shadow` probe event.

    Args:
        event: Decoded Tetragon JSON event.
        namespace: Expected Kubernetes namespace.
        pod_name: Expected probe pod name.

    Returns:
        True when pod, namespace, policy, `openat` hook, and `/etc/shadow` arg match.
    """
    kprobe = event.get("process_kprobe")
    if not isinstance(kprobe, dict):
        return False
    proc = kprobe.get("process") or {}
    pod = proc.get("pod") or {}
    if pod.get("namespace") != namespace or pod.get("name") != pod_name:
        return False
    policy_name = str(kprobe.get("policy_name") or "")
    func_name = str(kprobe.get("function_name") or "")
    if policy_name != "workload-sensitive-file-read" or "openat" not in func_name:
        return False
    for arg in kprobe.get("args") or []:
        if isinstance(arg, dict) and "/etc/shadow" in str(arg.get("string_arg") or ""):
            return True
    return False


# ---------------------------------------------------------------------------
# AC-8: Placement, Pinning, Prometheus Scrape & Grafana Dashboard
# ---------------------------------------------------------------------------


def test_tetragon_placement_operator_pinning_and_health(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Verify Tetragon DaemonSet runs on non-control-plane Ready nodes and operator on ai-worker1.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    expected_nodes = _schedulable_non_control_plane_ready_nodes(kube, cluster_cfg)
    assert expected_nodes, "Expected at least one schedulable non-control-plane Ready node"

    ds_list = kube.get_json(
        "daemonsets",
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=tetragon",
    ).get("items") or []
    assert ds_list, "No Tetragon DaemonSet found in monitoring namespace"

    status = ds_list[0].get("status") or {}
    desired = int(status.get("desiredNumberScheduled") or 0)
    ready = int(status.get("numberReady") or 0)
    assert desired >= len(expected_nodes), (
        f"Tetragon DaemonSet desiredNumberScheduled={desired} is smaller than "
        f"expected non-control-plane Ready nodes={sorted(expected_nodes)}"
    )
    assert ready == desired, (
        f"Tetragon DaemonSet not fully ready: numberReady={ready}, "
        f"desiredNumberScheduled={desired}"
    )

    ds_pods = kube.get_json(
        "pods",
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=tetragon",
    ).get("items") or []
    active_ds_pods = [
        p for p in ds_pods if not (p.get("metadata") or {}).get("deletionTimestamp")
    ]
    scheduled_nodes = {str((p.get("spec") or {}).get("nodeName") or "") for p in active_ds_pods}
    assert "ai-control" not in scheduled_nodes, (
        "Tetragon DaemonSet must schedule 0 pods on ai-control"
    )
    missing_nodes = expected_nodes - scheduled_nodes
    assert not missing_nodes, (
        f"Tetragon DaemonSet missing pods on Ready worker/GPU nodes: {sorted(missing_nodes)}"
    )

    op_pods = kube.get_json(
        "pods",
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=tetragon-operator",
    ).get("items") or []
    active_op_pods = [
        p for p in op_pods if not (p.get("metadata") or {}).get("deletionTimestamp")
    ]
    assert active_op_pods, "No tetragon-operator pod found in monitoring namespace"
    for pod in active_op_pods:
        name = str((pod.get("metadata") or {}).get("name") or "")
        node_name = str((pod.get("spec") or {}).get("nodeName") or "")
        assert node_name == "ai-worker1", (
            f"tetragon-operator pod {name!r} must run on ai-worker1 (found on {node_name!r})"
        )
        assert is_pod_ready(pod), f"tetragon-operator pod {name!r} is not Ready"


def test_prometheus_scrapes_tetragon_and_grafana_serves_forensics_dashboard(
    kube: KubeClient,
) -> None:
    """Verify Prometheus scrapes Tetragon (up == 1) and Grafana serves forensics dashboard.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    prom_ref, prom_port = discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=prometheus",
        default_name="kube-prometheus-stack-prometheus",
        default_port=9090,
    )
    with (
        kube.port_forward(prom_ref, prom_port, namespace=MONITORING_NS) as prom_url,
        httpx.Client(base_url=prom_url, timeout=15.0) as prom_client,
    ):
        resp = prom_client.get("/api/v1/query", params={"query": 'up{job=~".*tetragon.*"}'})
        assert resp.status_code == 200, (
            f"Prometheus query for Tetragon targets failed: HTTP {resp.status_code}"
        )
        payload = resp.json()
        assert payload.get("status") == "success", f"PromQL error: {payload}"
        series: list[dict[str, Any]] = (payload.get("data") or {}).get("result") or []
        assert series, "Prometheus returned 0 series for up{job=~\".*tetragon.*\"}"
        for item in series:
            value = (item.get("value") or [None, "0"])[1]
            assert float(value) == 1.0, (
                f"Expected Tetragon Prometheus target up == 1, got {item!r}"
            )

    username, password = get_grafana_admin_creds(kube)
    graf_ref, graf_port = discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=grafana",
        default_name="kube-prometheus-stack-grafana",
        default_port=80,
    )
    with (
        kube.port_forward(graf_ref, graf_port, namespace=MONITORING_NS) as graf_url,
        httpx.Client(base_url=graf_url, auth=(username, password), timeout=15.0) as graf_client,
    ):
        prefix = "/grafana" if graf_client.get("/grafana/api/health").status_code == 200 else ""
        dash_resp = graf_client.get(f"{prefix}/api/dashboards/uid/ai-sandbox-student-forensics")
        assert dash_resp.status_code == 200, (
            "Grafana failed to serve dashboard UID 'ai-sandbox-student-forensics': "
            f"HTTP {dash_resp.status_code} {dash_resp.text}"
        )
        assert (dash_resp.json().get("dashboard") or {}).get("uid") == (
            "ai-sandbox-student-forensics"
        )


# ---------------------------------------------------------------------------
# AC-6 + AC-5: Live Observe-Only Capture & Non-Vacuous Namespace Isolation
# ---------------------------------------------------------------------------


def test_tetragon_workload_forensics_capture_and_non_workload_isolation(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
    tmp_path: Path,
) -> None:
    """Verify non-root workload probes reach Loki with zero non-workload namespace leakage.

    Spawns a temporary non-root (`runAsUser: 2000`) probe pod in `workload` that
    executes `unset HISTFILE; /bin/echo <sentinel>`, an outbound TCP connect
    attempt, and `cat /etc/shadow || true`. Confirms the pod exits 0
    (observe-only), verifies all three kernel events arrive in Loki, and
    non-vacuously asserts zero exported Tetragon events have missing/empty or
    non-workload namespaces.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
        tmp_path: Pytest temporary directory for the ephemeral probe manifest.
    """
    run_id = uuid.uuid4().hex[:10]
    pod_name = f"wp13d-forensics-probe-{run_id}"
    sentinel_prefix = "wp13d-exec"
    sentinel = f"{sentinel_prefix}-{run_id}"
    workload_ns = cluster_cfg.workload_ns

    probe_manifest: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": workload_ns,
            "labels": {
                "app": "wp13d-forensics-probe",
                "user": "forensics-probe",
            },
            "annotations": {
                "slurmjob.slinky.slurm.net/exclusive": "false",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "tolerations": [SLINKY_NO_EXECUTE_TOLERATION],
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 2000,
                "runAsGroup": 2000,
            },
            "containers": [
                {
                    "name": "probe",
                    "image": "busybox:1.36",
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["/bin/sh", "-c"],
                    "args": [
                        f'P1="{sentinel_prefix}"; P2="{run_id}"; '
                        'unset HISTFILE; /bin/echo "${P1}-${P2}"; '
                        "nc -z -w 2 1.1.1.1 443 || true; "
                        "cat /etc/shadow || true; "
                        "exit 0"
                    ],
                    "resources": {
                        "requests": {"cpu": "10m", "memory": "16Mi"},
                        "limits": {"cpu": "100m", "memory": "64Mi"},
                    },
                }
            ],
        },
    }

    manifest_file = tmp_path / f"{pod_name}.json"
    manifest_file.write_text(json.dumps(probe_manifest), encoding="utf-8")

    prom_ref, prom_port = discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=prometheus",
        default_name="kube-prometheus-stack-prometheus",
        default_port=9090,
    )

    with (
        kube.port_forward(prom_ref, prom_port, namespace=MONITORING_NS) as prom_url,
        httpx.Client(base_url=prom_url, timeout=15.0) as prom_client,
    ):
        baseline_policy_events = _query_sensitive_file_policy_total(prom_client)
        start_ns = time.time_ns()
        try:
            kube.run(["apply", "-f", str(manifest_file)], timeout=30.0)

            phase = ""
            exit_code: int | None = None
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                pod_obj = kube.get_json("pod", pod_name, namespace=workload_ns)
                status = pod_obj.get("status") or {}
                phase = str(status.get("phase") or "")
                if phase in {"Succeeded", "Failed"}:
                    c_statuses = status.get("containerStatuses") or []
                    if c_statuses:
                        terminated = (c_statuses[0].get("state") or {}).get("terminated") or {}
                        raw_code = terminated.get("exitCode")
                        exit_code = int(raw_code) if raw_code is not None else None
                    break
                time.sleep(2.0)

            assert phase == "Succeeded" and exit_code == 0, (
                f"Observe-only probe pod {pod_name!r} did not exit cleanly "
                f"(phase={phase!r}, exitCode={exit_code!r})"
            )
        finally:
            kube.delete("pod", pod_name, namespace=workload_ns, wait=False)

        # AC-6 Prometheus check: sensitive-file policy counter must increment after probe.
        after_policy_events = baseline_policy_events
        prom_deadline = time.monotonic() + 45.0
        while time.monotonic() < prom_deadline:
            after_policy_events = _query_sensitive_file_policy_total(prom_client)
            if after_policy_events > baseline_policy_events:
                break
            time.sleep(3.0)

        assert after_policy_events > baseline_policy_events, (
            "Expected tetragon_policy_events_total{policy=\"workload-sensitive-file-read\"} "
            f"to increment after /etc/shadow probe (before={baseline_policy_events}, "
            f"after={after_policy_events})"
        )

    with (
        kube.port_forward("svc/loki", 3100, namespace=MONITORING_NS) as loki_url,
        httpx.Client(base_url=loki_url, timeout=15.0) as loki_client,
    ):
        # Targeted query for AC-6 so busy windows never truncate probe pod events.
        targeted_query = f'{TETRAGON_LOKI_SELECTOR} |= "{pod_name}"'
        found_exec = False
        found_tcp = False
        found_sensitive_file = False

        poll_deadline = time.monotonic() + 45.0
        while time.monotonic() < poll_deadline:
            targeted_streams = _loki_query_range(
                loki_client,
                targeted_query,
                start_ns=start_ns,
                limit=500,
            )
            probe_events = _extract_tetragon_events(targeted_streams)
            found_exec = any(
                _matches_exec_event(
                    ev, namespace=workload_ns, pod_name=pod_name, sentinel=sentinel
                )
                for ev in probe_events
            )
            found_tcp = any(
                _matches_tcp_connect_event(ev, namespace=workload_ns, pod_name=pod_name)
                for ev in probe_events
            )
            found_sensitive_file = any(
                _matches_sensitive_file_event(ev, namespace=workload_ns, pod_name=pod_name)
                for ev in probe_events
            )
            if found_exec and found_tcp and found_sensitive_file:
                break
            time.sleep(3.0)

        assert found_exec, (
            f"Expected /bin/echo process_exec event for pod={pod_name!r}, uid=2000, "
            f"sentinel={sentinel!r} in Loki within 45s"
        )
        assert found_tcp, (
            f"Expected workload-tcp-connect process_kprobe event to 1.1.1.1:443 "
            f"for pod={pod_name!r} in Loki within 45s"
        )
        assert found_sensitive_file, (
            f"Expected workload-sensitive-file-read (/etc/shadow) process_kprobe event "
            f"for pod={pod_name!r} in Loki within 45s"
        )

        # AC-5: Non-vacuous isolation proof over the unfiltered Tetragon event stream.
        unfiltered_streams = _loki_query_range(
            loki_client,
            TETRAGON_LOKI_SELECTOR,
            start_ns=start_ns,
            limit=500,
        )
        all_events = _extract_tetragon_events(unfiltered_streams)

        workload_events = 0
        leaked_namespaces: list[str] = []
        health_check_leaks = 0
        for ev in all_events:
            if ev.get("health_check"):
                health_check_leaks += 1
            proc = _event_process(ev)
            if proc is None:
                continue
            pod_ns = str((proc.get("pod") or {}).get("namespace") or "").strip()
            if pod_ns == workload_ns:
                workload_events += 1
            else:
                leaked_namespaces.append(pod_ns or "<empty>")

        assert workload_events >= 1, (
            "Non-vacuous guard failed: expected at least 1 workload event in Tetragon Loki stream"
        )
        assert health_check_leaks == 0, (
            f"Health check events leaked into Tetragon Loki stream (count={health_check_leaks})"
        )
        assert not leaked_namespaces, (
            "Non-workload leakage detected in Tetragon Loki export stream "
            f"(expected only {workload_ns!r}): {sorted(set(leaked_namespaces))}"
        )
