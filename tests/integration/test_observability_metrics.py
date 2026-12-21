"""Stage 2 live cluster integration tests for observability metrics, dashboards, and alerts.

Verifies live Prometheus scrape targets, 6-node and active GPU PromQL series,
provisioned Grafana dashboards and datasource health, and end-to-end
Alertmanager -> Mailpit SMTP email delivery.
"""

from __future__ import annotations

import base64
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.lib.config import ClusterConfig
from tests.lib.kube import KubeClient

pytestmark = pytest.mark.integration

MONITORING_NS = "monitoring"
SLURM_OPENMETRICS_PATHS = (
    "/metrics/jobs",
    "/metrics/nodes",
    "/metrics/partitions",
    "/metrics/scheduler",
)


def _discover_service_port(
    kube: KubeClient,
    *,
    namespace: str,
    label_selector: str,
    default_name: str,
    default_port: int,
) -> tuple[str, int]:
    """Locate a Service by label selector and return `(svc/<name>, port)`.

    Args:
        kube: Reachable Kubernetes CLI client.
        namespace: Namespace containing the Service.
        label_selector: Label selector matching the target Service.
        default_name: Fallback Service name if selector lookup returns empty.
        default_port: Fallback Service port when ports list is empty.

    Returns:
        Tuple of (`'svc/<name>'`, service port integer).
    """
    data = kube.get_json("services", namespace=namespace, label_selector=label_selector)
    items: list[dict[str, Any]] = data.get("items") or []
    if not items:
        return f"svc/{default_name}", default_port
    svc = items[0]
    name = str(svc["metadata"]["name"])
    ports = svc.get("spec", {}).get("ports") or []
    port = int(ports[0]["port"]) if ports else default_port
    return f"svc/{name}", port


def _get_grafana_admin_creds(kube: KubeClient) -> tuple[str, str]:
    """Read and base64-decode Grafana admin credentials from its K8s Secret.

    Args:
        kube: Reachable Kubernetes CLI client.

    Returns:
        Tuple of `(username, password)`.
    """
    secrets = kube.get_json(
        "secrets",
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=grafana",
    ).get("items") or []
    for secret in secrets:
        data = secret.get("data") or {}
        if "admin-user" in data and "admin-password" in data:
            user = base64.b64decode(data["admin-user"]).decode("utf-8")
            password = base64.b64decode(data["admin-password"]).decode("utf-8")
            return user, password
    pytest.fail("Could not locate Grafana admin Secret with admin-user/admin-password.")


def _prometheus_query(client: httpx.Client, promql: str) -> list[dict[str, Any]]:
    """Execute an instant PromQL query against Prometheus and return the result vector.

    Args:
        client: Open `httpx.Client` pointed at Prometheus.
        promql: PromQL query string.

    Returns:
        List of Prometheus instant vector result items.
    """
    resp = client.get("/api/v1/query", params={"query": promql})
    assert resp.status_code == 200, f"PromQL query {promql!r} failed: HTTP {resp.status_code}"
    payload = resp.json()
    assert payload.get("status") == "success", f"PromQL error for {promql!r}: {payload}"
    return list((payload.get("data") or {}).get("result") or [])


def test_prometheus_targets_up(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify all expected infrastructure, GPU, Slurm, LLM, and Portal targets are UP.

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    svc_ref, svc_port = _discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=prometheus",
        default_name="kube-prometheus-stack-prometheus",
        default_port=9090,
    )
    with (
        kube.port_forward(svc_ref, svc_port, namespace=MONITORING_NS) as prom_url,
        httpx.Client(base_url=prom_url, timeout=15.0) as client,
    ):
        resp = client.get("/api/v1/targets")
        assert resp.status_code == 200
        active_targets: list[dict[str, Any]] = (
            (resp.json().get("data") or {}).get("activeTargets") or []
        )

    up_targets = [t for t in active_targets if t.get("health") == "up"]

    def _matching_up(token: str) -> list[dict[str, Any]]:
        return [
            t
            for t in up_targets
            if token in str((t.get("labels") or {}).get("job", "")).lower()
            or token in str((t.get("labels") or {}).get("service", "")).lower()
            or token in str(t.get("scrapePool", "")).lower()
        ]

    node_exp_up = _matching_up("node-exporter")
    assert len(node_exp_up) == 6, (
        f"Expected 6 UP node-exporter targets, found {len(node_exp_up)}"
    )

    expected_dcgm = 1 if cluster_cfg.gpu_maintenance else 2
    dcgm_up = _matching_up("dcgm")
    assert len(dcgm_up) == expected_dcgm, (
        f"Expected {expected_dcgm} UP dcgm-exporter target(s), found {len(dcgm_up)}"
    )

    slurm_up_urls = [str(t.get("scrapeUrl", "")) for t in _matching_up("slurm")]
    for path in SLURM_OPENMETRICS_PATHS:
        assert any(path in url for url in slurm_up_urls), (
            f"Missing UP slurmctld OpenMetrics target for {path!r} (found: {slurm_up_urls})"
        )

    if not cluster_cfg.gpu_maintenance:
        assert _matching_up("vllm-fast") or _matching_up("vllm-service"), (
            "Expected UP target for vllm-fast"
        )
        assert _matching_up("vllm-smart"), "Expected UP target for vllm-smart"

    assert _matching_up("litellm"), "Expected UP target for litellm"
    assert _matching_up("portal"), "Expected UP target for portal"


def test_promql_live_node_and_gpu_series(kube: KubeClient, cluster_cfg: ClusterConfig) -> None:
    """Verify PromQL returns live series across all 6 nodes and active GPU node(s).

    Args:
        kube: Reachable Kubernetes CLI client.
        cluster_cfg: Active cluster configuration.
    """
    svc_ref, svc_port = _discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=prometheus",
        default_name="kube-prometheus-stack-prometheus",
        default_port=9090,
    )
    with (
        kube.port_forward(svc_ref, svc_port, namespace=MONITORING_NS) as prom_url,
        httpx.Client(base_url=prom_url, timeout=15.0) as client,
    ):
        node_series = _prometheus_query(client, "node_uname_info")
        node_instances = {
            str((s.get("metric") or {}).get("instance", ""))
            for s in node_series
            if (s.get("metric") or {}).get("instance")
        }
        assert len(node_instances) == 6, (
            f"Expected node_uname_info series from 6 nodes, got {len(node_instances)}"
        )

        gpu_series = _prometheus_query(client, "DCGM_FI_DEV_GPU_UTIL")
        if not gpu_series:
            gpu_series = _prometheus_query(client, "DCGM_FI_DEV_FB_USED")

        expected_gpus = 1 if cluster_cfg.gpu_maintenance else 2
        assert len(gpu_series) >= expected_gpus, (
            f"Expected at least {expected_gpus} live DCGM GPU series, got {len(gpu_series)}"
        )


def test_grafana_dashboards_and_prometheus_datasource(kube: KubeClient) -> None:
    """Verify Grafana exposes all 4 provisioned dashboards and healthy Prometheus datasource.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    username, password = _get_grafana_admin_creds(kube)
    svc_ref, svc_port = _discover_service_port(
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

        search_resp = client.get(f"{prefix}/api/search", params={"type": "dash-db"})
        assert search_resp.status_code == 200, (
            f"Grafana /api/search failed: HTTP {search_resp.status_code}"
        )
        dashboards: list[dict[str, Any]] = search_resp.json()
        titles = [str(d.get("title", "")).lower() for d in dashboards]
        combined = " | ".join(titles)
        for keyword in ("node", "gpu", "slurm", "llm"):
            assert keyword in combined, (
                f"Missing provisioned Grafana dashboard covering {keyword!r} (found: {titles})"
            )

        ds_resp = client.get(f"{prefix}/api/datasources")
        assert ds_resp.status_code == 200
        prom_ds = next(
            (ds for ds in ds_resp.json() if ds.get("type") == "prometheus"),
            None,
        )
        assert prom_ds is not None, "Prometheus datasource not found in Grafana"

        health_resp = client.get(f"{prefix}/api/datasources/uid/{prom_ds['uid']}/health")
        assert health_resp.status_code == 200, (
            f"Prometheus datasource health check failed: {health_resp.text}"
        )
        assert str(health_resp.json().get("status", "")).upper() == "OK"


def test_alertmanager_to_mailpit_email_delivery(kube: KubeClient) -> None:
    """Verify a synthetic alert posted to Alertmanager is delivered to Mailpit within 60s.

    Args:
        kube: Reachable Kubernetes CLI client.
    """
    am_ref, am_port = _discover_service_port(
        kube,
        namespace=MONITORING_NS,
        label_selector="app.kubernetes.io/name=alertmanager",
        default_name="kube-prometheus-stack-alertmanager",
        default_port=9093,
    )
    run_id = uuid.uuid4().hex[:10]
    now = datetime.now(tz=UTC)
    payload = [
        {
            "labels": {
                "alertname": "SyntheticObservabilityAlert",
                "severity": "warning",
                "test_run_id": run_id,
            },
            "annotations": {
                "summary": f"Synthetic observability email delivery test ({run_id})",
            },
            "startsAt": now.isoformat().replace("+00:00", "Z"),
            "endsAt": (now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
        }
    ]

    with (
        kube.port_forward(am_ref, am_port, namespace=MONITORING_NS) as am_url,
        kube.port_forward("svc/mailpit", 8025, namespace=MONITORING_NS) as mailpit_url,
        httpx.Client(base_url=am_url, timeout=15.0) as am_client,
        httpx.Client(base_url=mailpit_url, timeout=15.0) as mailpit_client,
    ):
        post_resp = am_client.post("/api/v2/alerts", json=payload)
        assert post_resp.status_code == 200, (
            f"Failed to post synthetic alert to Alertmanager: "
            f"HTTP {post_resp.status_code} {post_resp.text}"
        )

        deadline = time.monotonic() + 60.0
        delivered = False
        while time.monotonic() < deadline:
            msg_resp = mailpit_client.get("/api/v1/messages")
            if msg_resp.status_code == 200:
                messages = (msg_resp.json() or {}).get("messages") or []
                for msg in messages:
                    blob = f"{msg.get('Subject', '')} {msg.get('Snippet', '')}"
                    if "SyntheticObservabilityAlert" in blob and run_id in blob:
                        delivered = True
                        break
            if delivered:
                break
            time.sleep(2.0)

        assert delivered, (
            f"SyntheticObservabilityAlert (run_id={run_id}) was not delivered to Mailpit "
            "within 60 seconds."
        )
