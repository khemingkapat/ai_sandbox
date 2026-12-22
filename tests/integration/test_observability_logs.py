"""Stage 2 live cluster integration tests for centralized logging (WP13-C).

Verifies Loki readiness and bound hybrid PVCs (local-path WAL + NFS cold chunks),
Alloy DaemonSet coverage across schedulable Ready cluster nodes, Grafana Loki
datasource health, live LogQL search across namespaces, and end-to-end Traefik +
Portal + Alloy secret redaction with positive-control ingestion confirmation.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient
from tests.lib.observability import (
    MONITORING_NS,
    discover_service_port,
    get_grafana_admin_creds,
)

pytestmark = pytest.mark.integration


def _loki_query_range(
    client: httpx.Client,
    logql: str,
    *,
    start_ns: int | None = None,
    lookback_seconds: int = 900,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Run a LogQL `query_range` against Loki and return matching log streams.

    Args:
        client: Open `httpx.Client` pointed at Loki.
        logql: LogQL query expression.
        start_ns: Optional explicit start timestamp in nanoseconds.
        lookback_seconds: Lookback window in seconds when `start_ns` is omitted.
        limit: Maximum number of log entries to return.

    Returns:
        List of Loki stream result objects.
    """
    end_ns = time.time_ns()
    effective_start = (
        start_ns if start_ns is not None else end_ns - lookback_seconds * 1_000_000_000
    )
    resp = client.get(
        "/loki/api/v1/query_range",
        params={
            "query": logql,
            "start": str(effective_start),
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


def _count_schedulable_ready_nodes(kube: KubeClient) -> int:
    """Count cluster nodes that are Ready=True and not cordoned (unschedulable).

    Args:
        kube: Reachable Kubernetes CLI client.

    Returns:
        Number of schedulable Ready cluster nodes.
    """
    nodes = kube.get_json("nodes").get("items") or []
    ready_count = 0
    for node in nodes:
        if (node.get("spec") or {}).get("unschedulable"):
            continue
        conditions = (node.get("status") or {}).get("conditions") or []
        is_ready = any(
            isinstance(c, dict) and c.get("type") == "Ready" and c.get("status") == "True"
            for c in conditions
        )
        if is_ready:
            ready_count += 1
    return ready_count


def test_loki_ready_and_pvcs_bound(kube: KubeClient) -> None:
    """Verify Loki /ready returns 200 ready and both hybrid PVCs are Bound.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    pvcs = kube.get_json("pvc", namespace=MONITORING_NS).get("items") or []
    by_name = {str((p.get("metadata") or {}).get("name", "")): p for p in pvcs}

    chunks_pvc = by_name.get("loki-chunks-pvc")
    assert chunks_pvc is not None, "Missing PVC loki-chunks-pvc in monitoring namespace"
    chunks_phase = (chunks_pvc.get("status") or {}).get("phase")
    assert chunks_phase == "Bound", (
        f"Expected loki-chunks-pvc to be Bound, got {chunks_phase!r}"
    )

    wal_pvc = by_name.get("storage-loki-0") or next(
        (
            p
            for name, p in by_name.items()
            if "loki" in name
            and name != "loki-chunks-pvc"
            and (p.get("spec") or {}).get("storageClassName") == "local-path"
        ),
        None,
    )
    assert wal_pvc is not None, (
        "Missing local-path Loki WAL PVC (e.g. storage-loki-0) in monitoring"
    )
    wal_phase = (wal_pvc.get("status") or {}).get("phase")
    assert wal_phase == "Bound", (
        f"Expected Loki WAL PVC to be Bound, got {wal_phase!r}"
    )

    with (
        kube.port_forward("svc/loki", 3100, namespace=MONITORING_NS) as loki_url,
        httpx.Client(base_url=loki_url, timeout=15.0) as client,
    ):
        resp = client.get("/ready")
        assert resp.status_code == 200, f"Loki /ready returned HTTP {resp.status_code}: {resp.text}"
        assert "ready" in resp.text.lower()


def test_alloy_daemonset_ready_across_nodes(kube: KubeClient) -> None:
    """Verify Alloy DaemonSet schedules and is Ready on every schedulable Ready node.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    expected_nodes = _count_schedulable_ready_nodes(kube)
    assert expected_nodes > 0, "Expected at least one schedulable Ready cluster node"

    ds_list = kube.get_json(
        "daemonsets",
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=alloy",
    ).get("items") or []
    assert ds_list, "No Alloy DaemonSet found in monitoring namespace"

    status = ds_list[0].get("status") or {}
    desired = int(status.get("desiredNumberScheduled") or 0)
    ready = int(status.get("numberReady") or 0)
    assert desired == expected_nodes, (
        f"Alloy DaemonSet desiredNumberScheduled={desired} does not match "
        f"schedulable Ready cluster node count={expected_nodes} "
        "(check controller.tolerations for tainted nodes)"
    )
    assert ready == desired, (
        f"Alloy DaemonSet not fully ready: numberReady={ready}, desiredNumberScheduled={desired}"
    )


def test_grafana_loki_datasource_healthy(kube: KubeClient) -> None:
    """Verify Grafana provisions the Loki datasource (uid=loki) and reports healthy.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    username, password = get_grafana_admin_creds(kube)
    svc_ref, svc_port = discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=grafana",
        default_name="kube-prometheus-stack-grafana",
        default_port=80,
    )

    with (
        kube.port_forward(svc_ref, svc_port, namespace=MONITORING_NS) as grafana_url,
        httpx.Client(
            base_url=grafana_url,
            auth=(username, password),
            timeout=15.0,
        ) as client,
    ):
        prefix = "/grafana" if client.get("/grafana/api/health").status_code == 200 else ""
        health_resp = client.get(f"{prefix}/api/datasources/uid/loki/health")
        assert health_resp.status_code == 200, (
            f"Grafana Loki datasource health check failed: "
            f"HTTP {health_resp.status_code} {health_resp.text}"
        )
        assert str(health_resp.json().get("status", "")).upper() == "OK"


def test_loki_receives_logs_across_namespaces(kube: KubeClient) -> None:
    """Verify Loki returns non-empty log streams for slurm, services, and monitoring.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    with (
        kube.port_forward("svc/loki", 3100, namespace=MONITORING_NS) as loki_url,
        httpx.Client(base_url=loki_url, timeout=15.0) as client,
    ):
        for ns in ("slurm", "services", "monitoring"):
            streams = _loki_query_range(client, f'{{namespace="{ns}"}}')
            assert streams, f"Expected non-empty Loki log streams for namespace={ns!r}"


def test_loki_redacts_query_token_end_to_end(
    kube: KubeClient,
    cluster_cfg: ClusterConfig,
) -> None:
    """Negative proof: Traefik + Portal + Alloy must redact query/header/cookie tokens.

    Sends a synthetic probe through Traefik (`svc/portal:443`) carrying distinct
    sentinels in `?token=`, `Authorization: Bearer`, and `Cookie: sandbox_token=`,
    waits until the positive-control `sso_login_failure` audit event is confirmed
    ingested in Loki, and only then asserts 0 hits for every sentinel.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    run_id = uuid.uuid4().hex[:10]
    query_sentinel = f"wp13c-query-sentinel-{run_id}"
    bearer_sentinel = f"wp13c-bearer-sentinel-{run_id}"
    cookie_sentinel = f"wp13c-cookie-sentinel-{run_id}"

    start_ns = time.time_ns()

    with kube.port_forward("svc/portal", 443, namespace=cluster_cfg.slurm_ns) as raw_https:
        https_url = raw_https.replace("http://", "https://", 1)
        with httpx.Client(
            base_url=https_url,
            verify=cluster_cfg.tls_verify,
            follow_redirects=False,
            timeout=15.0,
        ) as ext_client:
            resp = ext_client.get(
                "/api/auth/sso",
                params={"token": query_sentinel},
                headers={
                    "Authorization": f"Bearer {bearer_sentinel}",
                    "Cookie": f"sandbox_token={cookie_sentinel}",
                },
            )

    assert resp.status_code in {400, 401, 403}, (
        f"Expected auth rejection for synthetic invalid SSO token via Traefik, "
        f"got HTTP {resp.status_code}"
    )

    with (
        kube.port_forward("svc/loki", 3100, namespace=MONITORING_NS) as loki_url,
        httpx.Client(base_url=loki_url, timeout=15.0) as loki_client,
    ):
        # Positive control: confirm the probe's sso_login_failure event arrived in Loki.
        deadline = time.monotonic() + 30.0
        ingested = False
        while time.monotonic() < deadline:
            control_streams = _loki_query_range(
                loki_client,
                '{namespace="slurm"} |= "sso_login_failure"',
                start_ns=start_ns,
            )
            if control_streams:
                ingested = True
                break
            time.sleep(2.0)

        assert ingested, (
            "Positive control failed: expected Portal 'sso_login_failure' audit event "
            "to be ingested into Loki within 30s after Traefik probe."
        )

        # Negative proof: none of the 3 sentinels may appear anywhere in Loki slurm logs.
        for label, sentinel in (
            ("query ?token=", query_sentinel),
            ("Authorization Bearer", bearer_sentinel),
            ("Cookie sandbox_token=", cookie_sentinel),
        ):
            leaked = _loki_query_range(
                loki_client,
                f'{{namespace="slurm"}} |= "{sentinel}"',
                start_ns=start_ns,
            )
            assert not leaked, (
                f"SECRET LEAK ({label}): sentinel {sentinel!r} appeared in Loki logs: {leaked}"
            )
