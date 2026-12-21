"""Stage 1 offline manifest contract tests for observability exporters and policies.

Verifies `dcgm-exporter`, `ServiceMonitor`s, `PrometheusRule` alerts, Grafana
dashboard ConfigMaps, `monitoring` and `services` NetworkPolicies, Slurm/LiteLLM/
Portal instrumentation flags, and Traefik `/metrics` 403 + `/grafana` routing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tests.lib.manifests import has_exact_toleration, load_yaml_docs

pytestmark = pytest.mark.unit

SLINKY_TOLERATION = {
    "key": "slinky.slurm.net/managed-node",
    "operator": "Equal",
    "value": "slurm-bridge-scheduler",
    "effect": "NoExecute",
}


# ---------------------------------------------------------------------------
# DCGM Exporter (k8s/monitoring/01-dcgm-exporter.yaml)
# ---------------------------------------------------------------------------


def test_dcgm_exporter_daemonset_zero_gpu_claim_and_monitoring_resources(
    repo_root: Path,
) -> None:
    """Verify dcgm-exporter runs on GPU nodes with zero GPU claim, Service, and ServiceMonitor.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "01-dcgm-exporter.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    daemonsets = [d for d in docs if d.get("kind") == "DaemonSet"]
    services = [d for d in docs if d.get("kind") == "Service"]
    monitors = [d for d in docs if d.get("kind") == "ServiceMonitor"]
    assert daemonsets, "01-dcgm-exporter.yaml must define a DaemonSet"
    assert services, "01-dcgm-exporter.yaml must define a Service"
    assert monitors, "01-dcgm-exporter.yaml must define a ServiceMonitor"

    ds = daemonsets[0]
    assert (ds.get("metadata") or {}).get("namespace") == "monitoring"
    pod_spec = ds["spec"]["template"]["spec"]

    assert (pod_spec.get("nodeSelector") or {}).get("accelerator") == "nvidia-gpu"
    assert pod_spec.get("runtimeClassName") == "nvidia"
    assert has_exact_toleration(pod_spec.get("tolerations"), **SLINKY_TOLERATION)

    containers = pod_spec.get("containers") or []
    assert containers, "dcgm-exporter DaemonSet must define at least one container"
    for container in containers:
        resources = container.get("resources") or {}
        requests = resources.get("requests") or {}
        limits = resources.get("limits") or {}
        assert "nvidia.com/gpu" not in requests, "dcgm-exporter must NOT request nvidia.com/gpu"
        assert "nvidia.com/gpu" not in limits, "dcgm-exporter must NOT limit nvidia.com/gpu"
        assert requests.get("cpu") and requests.get("memory"), (
            "dcgm-exporter must set CPU and memory requests"
        )
        assert limits.get("cpu") and limits.get("memory"), (
            "dcgm-exporter must set CPU and memory limits"
        )

    env_map = {
        e.get("name"): str(e.get("value", ""))
        for c in containers
        for e in (c.get("env") or [])
    }
    assert env_map.get("NVIDIA_VISIBLE_DEVICES") == "all"
    assert env_map.get("NVIDIA_DRIVER_CAPABILITIES"), (
        "dcgm-exporter must set NVIDIA_DRIVER_CAPABILITIES"
    )


# ---------------------------------------------------------------------------
# ServiceMonitors (k8s/monitoring/02-servicemonitors.yaml)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target_token", "expected_port"),
    [
        ("vllm-fast", "http"),
        ("vllm-smart", "http"),
        ("litellm", "http"),
        ("portal", "ui"),
    ],
)
def test_servicemonitors_cover_llm_and_portal_targets(
    repo_root: Path,
    target_token: str,
    expected_port: str,
) -> None:
    """Verify ServiceMonitors exist for vllm-fast, vllm-smart, litellm, and portal.

    Args:
        repo_root: Root directory of the repository.
        target_token: Substring identifying the ServiceMonitor name or label selector.
        expected_port: Expected Service port name scraped by the ServiceMonitor.
    """
    manifest = repo_root / "k8s" / "monitoring" / "02-servicemonitors.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    docs = [d for d in load_yaml_docs(manifest) if d.get("kind") == "ServiceMonitor"]
    assert docs, "02-servicemonitors.yaml must define ServiceMonitor CRDs"

    matched = [
        d
        for d in docs
        if target_token in str((d.get("metadata") or {}).get("name", ""))
        or target_token in yaml.safe_dump((d.get("spec") or {}).get("selector") or {})
    ]
    assert matched, f"Missing ServiceMonitor for {target_token!r}"

    ports = {
        str(ep.get("port"))
        for sm in matched
        for ep in ((sm.get("spec") or {}).get("endpoints") or [])
    }
    assert expected_port in ports, (
        f"ServiceMonitor for {target_token!r} must scrape port {expected_port!r} (got {ports})"
    )


# ---------------------------------------------------------------------------
# Alert Rules (k8s/monitoring/03-alert-rules.yaml)
# ---------------------------------------------------------------------------


def test_prometheus_rules_cover_core_infrastructure_and_service_alerts(
    repo_root: Path,
) -> None:
    """Verify PrometheusRule covers Node, GPU, Slurm queue, and Central Services alerts.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "03-alert-rules.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    docs = [d for d in load_yaml_docs(manifest) if d.get("kind") == "PrometheusRule"]
    assert docs, "03-alert-rules.yaml must define a PrometheusRule"

    rules = [
        rule
        for doc in docs
        for group in ((doc.get("spec") or {}).get("groups") or [])
        for rule in (group.get("rules") or [])
        if isinstance(rule, dict) and rule.get("alert")
    ]
    assert rules, "PrometheusRule must contain alert definitions"

    all_exprs = "\n".join(str(r.get("expr", "")) for r in rules)
    all_text = yaml.safe_dump(rules).lower()

    assert "node" in all_text and (
        "kube_node_status_condition" in all_exprs or "node-exporter" in all_text
    ), "Alert rules must cover Node down/NotReady"
    assert "dcgm" in all_text or "gpu" in all_text, (
        "Alert rules must cover GPU OOM/unreachable"
    )
    assert "slurm" in all_text, "Alert rules must cover Slurm queue stalled"

    for service_token in ("vllm-fast", "vllm-smart", "litellm", "portal"):
        assert service_token in all_text, (
            f"Central services alert rules must cover {service_token!r}"
        )
    assert "up" in all_exprs and "== 0" in all_exprs, (
        "Central services down rules must evaluate up == 0"
    )
    assert "mlflow" in all_text and "kube_deployment_status_replicas_available" in all_exprs, (
        "Alert rules must cover mlflow via kube_deployment_status_replicas_available"
    )


# ---------------------------------------------------------------------------
# Grafana Dashboards (k8s/monitoring/04-dashboards.yaml)
# ---------------------------------------------------------------------------


def test_grafana_dashboards_configmaps_contain_four_valid_json_dashboards(
    repo_root: Path,
) -> None:
    """Verify 4 labeled dashboard ConfigMaps exist with valid JSON for all 4 domains.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "04-dashboards.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    cms = [d for d in load_yaml_docs(manifest) if d.get("kind") == "ConfigMap"]
    assert len(cms) == 4, f"Expected 4 Grafana dashboard ConfigMaps, found {len(cms)}"

    titles_and_names: list[str] = []
    for cm in cms:
        meta = cm.get("metadata") or {}
        assert meta.get("namespace") == "monitoring"
        assert str((meta.get("labels") or {}).get("grafana_dashboard")) == "1", (
            f"Dashboard ConfigMap {meta.get('name')} must have label grafana_dashboard: '1'"
        )
        data = cm.get("data") or {}
        json_entries = {k: v for k, v in data.items() if k.endswith(".json")}
        assert json_entries, f"Dashboard ConfigMap {meta.get('name')} must contain a .json entry"
        for filename, raw_json in json_entries.items():
            parsed = json.loads(raw_json)
            assert isinstance(parsed, dict), f"{filename} must decode to a JSON object"
            assert parsed.get("title"), f"{filename} must define a dashboard title"
            assert parsed.get("panels"), f"{filename} must define dashboard panels"
            titles_and_names.append(f"{meta.get('name', '')} {parsed['title']}".lower())

    combined = " | ".join(titles_and_names)
    for domain_keyword in ("node", "gpu", "slurm", "llm"):
        assert domain_keyword in combined, (
            f"Provisioned dashboards must cover {domain_keyword!r} (found: {titles_and_names})"
        )


# ---------------------------------------------------------------------------
# NetworkPolicies (monitoring & services)
# ---------------------------------------------------------------------------


def test_monitoring_network_policy_default_deny_and_scoped_ingress(
    repo_root: Path,
) -> None:
    """Verify monitoring namespace enforces default-deny Ingress with Grafana and intra-ns rules.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "06-networkpolicy.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    nps = [d for d in load_yaml_docs(manifest) if d.get("kind") == "NetworkPolicy"]
    assert nps, "06-networkpolicy.yaml must define NetworkPolicy resources"

    for np_doc in nps:
        assert (np_doc.get("metadata") or {}).get("namespace") == "monitoring"

    has_default_deny = any(
        (np_doc.get("spec") or {}).get("podSelector") == {}
        and "Ingress" in ((np_doc.get("spec") or {}).get("policyTypes") or [])
        and not (np_doc.get("spec") or {}).get("ingress")
        for np_doc in nps
    )
    assert has_default_deny, "06-networkpolicy.yaml must include a default-deny Ingress policy"

    dumped = yaml.safe_dump(nps)
    assert "hpc-portal" in dumped and "slurm" in dumped, (
        "Monitoring NetworkPolicy must allow slurm/hpc-portal ingress to Grafana"
    )
    assert "3000" in dumped, "Monitoring NetworkPolicy must allow Grafana port 3000"

    has_intra_monitoring = any(
        any(
            (peer.get("podSelector") == {} and "namespaceSelector" not in peer)
            or (
                (peer.get("namespaceSelector") or {})
                .get("matchLabels", {})
                .get("kubernetes.io/metadata.name")
                == "monitoring"
            )
            for peer in (rule.get("from") or [])
            if isinstance(peer, dict)
        )
        for np_doc in nps
        for rule in ((np_doc.get("spec") or {}).get("ingress") or [])
        if isinstance(rule, dict)
    )
    assert has_intra_monitoring, "Monitoring NetworkPolicy must allow intra-monitoring traffic"


def test_services_allow_monitoring_scrape_network_policy(repo_root: Path) -> None:
    """Verify services NetworkPolicy allows Prometheus in monitoring to scrape vLLM and LiteLLM.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "network-policies" / "allow-monitoring-scrape.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    nps = [d for d in load_yaml_docs(manifest) if d.get("kind") == "NetworkPolicy"]
    assert nps, "allow-monitoring-scrape.yaml must define NetworkPolicy resources"

    for np_doc in nps:
        assert (np_doc.get("metadata") or {}).get("namespace") == "services"

    dumped = yaml.safe_dump(nps)
    assert "monitoring" in dumped
    assert "prometheus" in dumped

    found_ports = {
        str(p.get("port"))
        for np_doc in nps
        for rule in ((np_doc.get("spec") or {}).get("ingress") or [])
        for p in (rule.get("ports") or [])
    }
    assert {"8000", "8001", "4000"}.issubset(found_ports), (
        f"allow-monitoring-scrape.yaml must allow ports 8000, 8001, 4000 (got {found_ports})"
    )


# ---------------------------------------------------------------------------
# Existing Manifest Updates (Slurm, LiteLLM, Portal, Traefik)
# ---------------------------------------------------------------------------


def test_slurm_values_enable_native_openmetrics_and_servicemonitor(
    repo_root: Path,
) -> None:
    """Verify k8s/values.yaml enables controller.metrics and its ServiceMonitor.

    Args:
        repo_root: Root directory of the repository.
    """
    with (repo_root / "k8s" / "values.yaml").open("r", encoding="utf-8") as fh:
        values = yaml.safe_load(fh) or {}
    metrics = (values.get("controller") or {}).get("metrics") or {}
    assert metrics.get("enabled") is True, "controller.metrics.enabled must be true"
    assert (metrics.get("serviceMonitor") or {}).get("enabled") is True, (
        "controller.metrics.serviceMonitor.enabled must be true"
    )


def test_litellm_configmap_enables_prometheus_callback_without_metrics_auth(
    repo_root: Path,
) -> None:
    """Verify LiteLLM ConfigMap enables prometheus callback and internal /metrics scraping.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "litellm" / "03-configmap.yaml")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None and "config.yaml" in (cm.get("data") or {})
    cfg = yaml.safe_load(cm["data"]["config.yaml"]) or {}
    settings = cfg.get("litellm_settings") or {}
    callbacks = settings.get("callbacks") or []
    assert "prometheus" in callbacks, "litellm_settings.callbacks must include 'prometheus'"
    assert settings.get("require_auth_for_metrics_endpoint") is False, (
        "litellm_settings.require_auth_for_metrics_endpoint must be false"
    )


def test_portal_service_has_hpc_portal_label(repo_root: Path) -> None:
    """Verify the portal Service carries label app=hpc-portal for ServiceMonitor discovery.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "portal-deployment.yaml")
    portal_svc = next(
        (
            d
            for d in docs
            if d.get("kind") == "Service" and (d.get("metadata") or {}).get("name") == "portal"
        ),
        None,
    )
    assert portal_svc is not None, "Service/portal not found in k8s/portal-deployment.yaml"
    labels = (portal_svc.get("metadata") or {}).get("labels") or {}
    assert labels.get("app") == "hpc-portal", (
        "Service/portal metadata.labels must include app: hpc-portal"
    )


def test_traefik_blocks_external_metrics_and_routes_grafana_https_only(
    repo_root: Path,
) -> None:
    """Verify Traefik blocks /metrics with 403 on HTTP/HTTPS and routes /grafana on HTTPS only.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "traefik-security-configmap.yaml")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None and "security.yaml" in (cm.get("data") or {})

    http_sec = (yaml.safe_load(cm["data"]["security.yaml"]) or {}).get("http") or {}
    routers = http_sec.get("routers") or {}
    middlewares = http_sec.get("middlewares") or {}

    block_router = routers.get("block-metrics") or {}
    assert set(block_router.get("entryPoints") or []) >= {"web", "websecure"}, (
        "block-metrics router must apply to both web and websecure"
    )
    assert block_router.get("service") == "noop@internal"
    assert "metrics" in str(block_router.get("rule") or "").lower()
    assert "deny-all" in (block_router.get("middlewares") or [])

    deny_mw = (middlewares.get("deny-all") or {}).get("ipAllowList") or {}
    assert "192.0.2.0/32" in (deny_mw.get("sourceRange") or [])
    assert deny_mw.get("rejectStatusCode") == 403

    grafana_router = routers.get("grafana") or {}
    assert grafana_router.get("entryPoints") == ["websecure"], (
        "grafana router must be exposed on websecure only"
    )
    assert "PathPrefix(`/grafana`)" in str(grafana_router.get("rule") or "")
    grafana_mws = grafana_router.get("middlewares") or []
    assert not any("strip" in str(m).lower() for m in grafana_mws), (
        "grafana router must not attach a stripPrefix middleware"
    )
