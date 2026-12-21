"""Stage 1 offline manifest contract tests for the monitoring stack and Mailpit.

Verifies the `monitoring` namespace, `kube-prometheus-stack` Helm values
(ai-worker1 pinning, Slinky NoExecute tolerations, local-path TSDB, disabled
K3s control-plane scrapers, node-exporter toleration, stateless Grafana on
/grafana, Alertmanager SMTP & Watchdog routing), and in-cluster Mailpit sink.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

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

CONTROL_PLANE_COMPONENT_PATHS: tuple[tuple[str, ...], ...] = (
    ("prometheusOperator",),
    ("prometheusOperator", "admissionWebhooks", "patch"),
    ("prometheus", "prometheusSpec"),
    ("alertmanager", "alertmanagerSpec"),
    ("grafana",),
    ("kube-state-metrics",),
)

_DURATION_RE = re.compile(r"^(\d+)(s|m|h)$")


def _nested_get(mapping: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any]:
    """Traverse nested dictionaries by key path, returning an empty dict if missing.

    Args:
        mapping: Root dictionary to traverse.
        path: Sequence of nested keys.

    Returns:
        Target dictionary at `path`, or an empty dict if any segment is missing.
    """
    current: Any = mapping
    for key in path:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return current if isinstance(current, dict) else {}


def _duration_to_seconds(raw: object) -> int | None:
    """Parse a Prometheus/Alertmanager duration string (e.g. '10s', '1m') to seconds.

    Args:
        raw: Raw duration string from Alertmanager configuration.

    Returns:
        Duration in whole seconds, or None if unparseable.
    """
    if raw is None:
        return None
    match = _DURATION_RE.fullmatch(str(raw).strip())
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    return amount * multiplier


@pytest.fixture(scope="module")
def stack_values(repo_root: Path) -> dict[str, Any]:
    """Load the kube-prometheus-stack Helm values YAML file.

    Args:
        repo_root: Root directory of the repository.

    Returns:
        Parsed Helm values dictionary.
    """
    values_path = repo_root / "k8s" / "monitoring" / "kube-prometheus-stack-values.yaml"
    assert values_path.is_file(), f"Missing Helm values file: {values_path}"
    with values_path.open("r", encoding="utf-8") as fh:
        loaded = yaml.safe_load(fh)
    assert isinstance(loaded, dict), "kube-prometheus-stack-values.yaml must be a YAML mapping"
    return loaded


# ---------------------------------------------------------------------------
# Namespace (k8s/monitoring/00-namespace.yaml)
# ---------------------------------------------------------------------------


def test_monitoring_namespace_manifest(repo_root: Path) -> None:
    """Verify k8s/monitoring/00-namespace.yaml defines the monitoring Namespace.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "00-namespace.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    docs = load_yaml_docs(manifest)
    namespaces = [
        doc
        for doc in docs
        if doc.get("kind") == "Namespace"
        and (doc.get("metadata") or {}).get("name") == "monitoring"
    ]
    assert namespaces, "00-namespace.yaml must define Namespace/monitoring"


# ---------------------------------------------------------------------------
# kube-prometheus-stack Helm Values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("component_path", CONTROL_PLANE_COMPONENT_PATHS)
def test_monitoring_control_plane_pinned_to_worker1_with_slinky_toleration(
    stack_values: dict[str, Any],
    component_path: tuple[str, ...],
) -> None:
    """Verify all 6 control-plane components pin ai-worker1 and tolerate Slinky NoExecute.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
        component_path: Nested key path to the component configuration block.
    """
    section = _nested_get(stack_values, component_path)
    joined = ".".join(component_path)
    assert section, f"Missing component block '{joined}' in kube-prometheus-stack-values.yaml"

    node_selector = section.get("nodeSelector") or {}
    assert node_selector.get("kubernetes.io/hostname") == "ai-worker1", (
        f"{joined}.nodeSelector must pin kubernetes.io/hostname=ai-worker1"
    )
    assert has_exact_toleration(section.get("tolerations"), **SLINKY_TOLERATION), (
        f"{joined}.tolerations must include exact Slinky NoExecute toleration"
    )


def test_prometheus_tsdb_uses_local_path_retention_and_wide_selectors(
    stack_values: dict[str, Any],
) -> None:
    """Verify Prometheus stores TSDB on local-path with 30d/15GB limits and open selectors.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
    """
    prom_spec = _nested_get(stack_values, ("prometheus", "prometheusSpec"))
    assert prom_spec.get("retention") == "30d"
    assert prom_spec.get("retentionSize") == "15GB"

    for selector_flag in (
        "serviceMonitorSelectorNilUsesHelmValues",
        "ruleSelectorNilUsesHelmValues",
        "podMonitorSelectorNilUsesHelmValues",
    ):
        assert prom_spec.get(selector_flag) is False, (
            f"prometheus.prometheusSpec.{selector_flag} must be false"
        )

    pvc_spec = _nested_get(prom_spec, ("storageSpec", "volumeClaimTemplate", "spec"))
    storage_class = str(pvc_spec.get("storageClassName") or "")
    assert storage_class == "local-path", (
        f"Prometheus TSDB must use local-path storageClassName (got {storage_class!r})"
    )
    assert "nfs" not in storage_class.lower()


@pytest.mark.parametrize(
    "component",
    ("kubeControllerManager", "kubeScheduler", "kubeEtcd", "kubeProxy"),
)
def test_k3s_embedded_control_plane_scrapers_disabled(
    stack_values: dict[str, Any],
    component: str,
) -> None:
    """Verify embedded K3s control-plane component scrapers are explicitly disabled.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
        component: Top-level Helm chart key for the K8s control-plane scraper.
    """
    section = stack_values.get(component)
    assert isinstance(section, dict) and section.get("enabled") is False, (
        f"{component}.enabled must be false on K3s"
    )


def test_node_exporter_tolerates_all_taints(stack_values: dict[str, Any]) -> None:
    """Verify prometheus-node-exporter carries operator: Exists to reach all 6 nodes.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
    """
    node_exp = stack_values.get("prometheus-node-exporter") or {}
    tolerations = node_exp.get("tolerations") or []
    assert any(
        isinstance(t, dict) and t.get("operator") == "Exists" and not t.get("key")
        for t in tolerations
    ), "prometheus-node-exporter.tolerations must include {operator: Exists}"


def test_grafana_stateless_subpath_hardening_and_dashboard_sidecar(
    stack_values: dict[str, Any],
) -> None:
    """Verify Grafana is stateless, served at /grafana, hardened, and loads dashboards.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
    """
    grafana = _nested_get(stack_values, ("grafana",))
    persistence = grafana.get("persistence") or {}
    assert persistence.get("enabled") is False, "grafana.persistence.enabled must be false"

    ini = grafana.get("grafana.ini") or {}
    server = ini.get("server") or {}
    assert str(server.get("serve_from_sub_path", "")).lower() == "true", (
        "grafana.ini.server.serve_from_sub_path must be true"
    )
    root_url = str(server.get("root_url") or "")
    assert root_url.endswith("/grafana/"), (
        f"grafana.ini.server.root_url must end with '/grafana/' (got {root_url!r})"
    )

    env_map = {str(k): str(v).lower() for k, v in (grafana.get("env") or {}).items()}
    anon_ini = (ini.get("auth.anonymous") or {}).get("enabled")
    assert anon_ini is False or env_map.get("GF_AUTH_ANONYMOUS_ENABLED") == "false", (
        "Grafana anonymous auth must be disabled"
    )

    signup_ini = (ini.get("users") or {}).get("allow_sign_up")
    assert signup_ini is False or env_map.get("GF_USERS_ALLOW_SIGN_UP") == "false", (
        "Grafana user self sign-up must be disabled"
    )

    dashboards = _nested_get(grafana, ("sidecar", "dashboards"))
    assert dashboards.get("enabled") is True
    assert dashboards.get("label") == "grafana_dashboard"
    assert str(dashboards.get("labelValue")) == "1"
    search_ns = dashboards.get("searchNamespace")
    assert search_ns == "monitoring" or (
        isinstance(search_ns, list) and "monitoring" in search_ns
    ), f"Grafana sidecar must watch monitoring namespace (got {search_ns!r})"


def test_alertmanager_watchdog_null_route_fast_group_wait_and_mailpit_smtp(
    stack_values: dict[str, Any],
) -> None:
    """Verify Alertmanager silences Watchdog, groups fast, mounts secret, and targets Mailpit.

    Args:
        stack_values: Parsed `kube-prometheus-stack-values.yaml` mapping.
    """
    am = _nested_get(stack_values, ("alertmanager",))
    am_spec = _nested_get(am, ("alertmanagerSpec",))
    am_cfg = _nested_get(am, ("config",))

    secrets = am_spec.get("secrets") or []
    volumes = am_spec.get("volumes") or []
    mounts_smtp_secret = "alertmanager-smtp-secret" in secrets or any(
        (v.get("secret") or {}).get("secretName") == "alertmanager-smtp-secret"
        for v in volumes
        if isinstance(v, dict)
    )
    assert mounts_smtp_secret, "Alertmanager must mount alertmanager-smtp-secret"

    route = am_cfg.get("route") or {}
    sub_routes = route.get("routes") or []

    watchdog_null = False
    for sub in sub_routes:
        if not isinstance(sub, dict) or sub.get("receiver") != "null":
            continue
        matchers = " ".join(str(m) for m in (sub.get("matchers") or []))
        match_dict = sub.get("match") or {}
        if "Watchdog" in matchers or match_dict.get("alertname") == "Watchdog":
            watchdog_null = True
            break
    assert watchdog_null, "Alertmanager must route Watchdog alert to 'null' receiver"

    root_wait = _duration_to_seconds(route.get("group_wait"))
    fast_sub_wait = any(
        (sec := _duration_to_seconds(sub.get("group_wait"))) is not None and sec <= 10
        for sub in sub_routes
        if isinstance(sub, dict)
    )
    assert (root_wait is not None and root_wait <= 10) or fast_sub_wait, (
        "Alertmanager must configure group_wait <= 10s (root or synthetic alert route)"
    )

    global_smarthost = str((am_cfg.get("global") or {}).get("smtp_smarthost") or "")
    receiver_smarthosts = [
        str(ec.get("smarthost") or "")
        for rec in (am_cfg.get("receivers") or [])
        if isinstance(rec, dict)
        for ec in (rec.get("email_configs") or [])
        if isinstance(ec, dict)
    ]
    all_smarthosts = [global_smarthost, *receiver_smarthosts]
    assert any("mailpit.monitoring.svc.cluster.local:1025" in h for h in all_smarthosts), (
        "Alertmanager SMTP smarthost must target mailpit.monitoring.svc.cluster.local:1025"
    )


# ---------------------------------------------------------------------------
# In-Cluster Mailpit SMTP Sink (k8s/monitoring/05-mailpit.yaml)
# ---------------------------------------------------------------------------


def test_mailpit_manifest_pinned_to_worker1_with_smtp_and_ui_ports(repo_root: Path) -> None:
    """Verify Mailpit Deployment pins ai-worker1 with Slinky toleration and exposes 1025/8025.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "05-mailpit.yaml"
    assert manifest.is_file(), f"Missing manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    deployments = [d for d in docs if d.get("kind") == "Deployment"]
    services = [d for d in docs if d.get("kind") == "Service"]
    assert deployments, "05-mailpit.yaml must define a Deployment"
    assert services, "05-mailpit.yaml must define a Service"

    dep = deployments[0]
    assert (dep.get("metadata") or {}).get("namespace") == "monitoring"
    pod_spec = dep["spec"]["template"]["spec"]
    assert (pod_spec.get("nodeSelector") or {}).get("kubernetes.io/hostname") == "ai-worker1"
    assert has_exact_toleration(pod_spec.get("tolerations"), **SLINKY_TOLERATION)

    svc = services[0]
    assert (svc.get("metadata") or {}).get("namespace") == "monitoring"
    ports = {p.get("port") for p in (svc["spec"].get("ports") or [])}
    assert {1025, 8025}.issubset(ports), f"Mailpit Service must expose 1025 and 8025 (got {ports})"
