"""Stage 1 offline manifest contract tests for WP13-E LLM analytics (Arize Phoenix).

Verifies Phoenix PostgreSQL StatefulSet and local-path PVC, Arize Phoenix
Deployment and Service, bounded daily retention CronJob, LiteLLM ConfigMap
callback parity and Deployment mounts/env, monitoring NetworkPolicies,
Traefik websecure-only /phoenix routing, and student AUP LLM disclosure.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.lib.manifests import (
    has_exact_toleration,
    load_yaml_docs,
    nested_get,
    parse_k8s_memory_gi,
)

pytestmark = pytest.mark.unit

SLINKY_TOLERATION = {
    "key": "slinky.slurm.net/managed-node",
    "operator": "Equal",
    "value": "slurm-bridge-scheduler",
    "effect": "NoExecute",
}

PHOENIX_IMAGE = "arizephoenix/phoenix:version-23.5.0-nonroot"
PHOENIX_COLLECTOR_URL = "http://phoenix.monitoring.svc.cluster.local:6006/v1/traces"
PHOENIX_BACKEND_URL = "http://phoenix.monitoring.svc.cluster.local:6006"


def _assert_bounded_resources(resources: dict[str, Any], *, label: str) -> None:
    """Assert that a Kubernetes container defines bounded CPU and memory resources.

    Args:
        resources: Container `resources` dictionary.
        label: Human-readable component label for assertion messages.
    """
    requests = resources.get("requests") or {}
    limits = resources.get("limits") or {}
    assert requests.get("cpu") and requests.get("memory"), (
        f"{label} must set CPU and memory requests"
    )
    assert limits.get("cpu") and limits.get("memory"), (
        f"{label} must set CPU and memory limits"
    )
    mem_limit = parse_k8s_memory_gi(limits.get("memory"))
    assert mem_limit is not None and mem_limit > Decimal(0), (
        f"{label} memory limit must be a valid K8s quantity (got {limits.get('memory')!r})"
    )


def _assert_non_privileged_security_context(container: dict[str, Any], *, label: str) -> None:
    """Assert container securityContext sets privileged=false and allowPrivilegeEscalation=false.

    Args:
        container: Container spec dictionary.
        label: Human-readable component label for assertion messages.
    """
    sec = container.get("securityContext") or {}
    assert sec.get("privileged") is False, f"{label} must set securityContext.privileged: false"
    assert sec.get("allowPrivilegeEscalation") is False, (
        f"{label} must set securityContext.allowPrivilegeEscalation: false"
    )


def _assert_ai_worker1_placement(pod_spec: dict[str, Any], *, label: str) -> None:
    """Assert pod spec is pinned to ai-worker1 with exact Slinky NoExecute toleration.

    Args:
        pod_spec: Pod `spec` dictionary.
        label: Human-readable component label for assertion messages.
    """
    node_selector = pod_spec.get("nodeSelector") or {}
    assert node_selector.get("kubernetes.io/hostname") == "ai-worker1", (
        f"{label} must pin nodeSelector['kubernetes.io/hostname'] to 'ai-worker1'"
    )
    assert has_exact_toleration(pod_spec.get("tolerations"), **SLINKY_TOLERATION), (
        f"{label} must include exact Slinky NoExecute toleration "
        "(operator=Equal, value=slurm-bridge-scheduler)"
    )


def _env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return a mapping of environment variable name to env entry dict.

    Args:
        container: Container spec dictionary.

    Returns:
        Dictionary keyed by env var `name`.
    """
    result: dict[str, dict[str, Any]] = {}
    for entry in container.get("env") or []:
        if isinstance(entry, dict) and entry.get("name"):
            result[str(entry["name"])] = entry
    return result


def _references_secret(container: dict[str, Any], secret_name: str) -> bool:
    """Return True if a container references `secret_name` via `envFrom` or `env`.

    Args:
        container: Container spec dictionary.
        secret_name: Expected Kubernetes Secret name.

    Returns:
        True when `secret_name` is referenced in `envFrom` or any `env` entry.
    """
    for item in container.get("envFrom") or []:
        if isinstance(item, dict) and nested_get(item, ("secretRef",)).get("name") == secret_name:
            return True
    for entry in container.get("env") or []:
        if (
            isinstance(entry, dict)
            and nested_get(entry, ("valueFrom", "secretKeyRef")).get("name") == secret_name
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# AC-1: Phoenix Postgres, Phoenix Deployment, Retention CronJob & LiteLLM Parity
# ---------------------------------------------------------------------------


def test_phoenix_postgres_manifest_contract(repo_root: Path) -> None:
    """Verify 11-phoenix-postgres.yaml StatefulSet, 15Gi local-path PVC, and placement.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "11-phoenix-postgres.yaml"
    assert manifest.is_file(), f"Missing Phoenix Postgres manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    sts = next((d for d in docs if d.get("kind") == "StatefulSet"), None)
    assert sts is not None, "11-phoenix-postgres.yaml must define a StatefulSet"
    assert (sts.get("metadata") or {}).get("namespace") == "monitoring", (
        "phoenix-postgres StatefulSet must be in namespace 'monitoring'"
    )

    pod_spec = nested_get(sts, ("spec", "template", "spec"))
    _assert_ai_worker1_placement(pod_spec, label="phoenix-postgres")

    containers = pod_spec.get("containers") or []
    assert containers, "phoenix-postgres StatefulSet must define at least one container"
    pg = containers[0]
    assert pg.get("image") == "postgres:16-alpine", (
        f"phoenix-postgres must use image 'postgres:16-alpine', got {pg.get('image')!r}"
    )
    _assert_non_privileged_security_context(pg, label="phoenix-postgres")
    _assert_bounded_resources(pg.get("resources") or {}, label="phoenix-postgres")
    assert _references_secret(pg, "phoenix-postgres-secret"), (
        "phoenix-postgres container must reference 'phoenix-postgres-secret'"
    )

    # Verify pg_isready health probe is configured.
    probes_text = " ".join(
        str(nested_get(pg, (probe, "exec")).get("command") or "")
        for probe in ("readinessProbe", "livenessProbe")
    )
    assert "pg_isready" in probes_text, (
        "phoenix-postgres must configure pg_isready readiness/liveness probes"
    )

    # Verify 15Gi local-path PVC (via volumeClaimTemplates or standalone PVC).
    vcts = (sts.get("spec") or {}).get("volumeClaimTemplates") or []
    standalone_pvcs = [d for d in docs if d.get("kind") == "PersistentVolumeClaim"]
    pvc_specs = [
        v.get("spec") or {} for v in [*vcts, *standalone_pvcs] if isinstance(v, dict)
    ]
    assert pvc_specs, "11-phoenix-postgres.yaml must define a PersistentVolumeClaim"
    assert any(
        spec.get("storageClassName") == "local-path"
        and parse_k8s_memory_gi(nested_get(spec, ("resources", "requests")).get("storage"))
        == Decimal(15)
        for spec in pvc_specs
    ), "phoenix-postgres PVC must use storageClassName 'local-path' with 15Gi storage"

    svc = next((d for d in docs if d.get("kind") == "Service"), None)
    assert svc is not None, "11-phoenix-postgres.yaml must define a ClusterIP Service"
    svc_ports = [int(p.get("port") or 0) for p in (svc.get("spec") or {}).get("ports") or []]
    assert 5432 in svc_ports, "phoenix-postgres Service must expose port 5432"


def test_phoenix_deployment_and_service_manifest_contract(repo_root: Path) -> None:
    """Verify 12-phoenix.yaml Deployment, pinned image, auth env, probes, and Service.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "12-phoenix.yaml"
    assert manifest.is_file(), f"Missing Phoenix manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    dep = next((d for d in docs if d.get("kind") == "Deployment"), None)
    assert dep is not None, "12-phoenix.yaml must define a Deployment"
    assert (dep.get("metadata") or {}).get("namespace") == "monitoring", (
        "phoenix Deployment must be in namespace 'monitoring'"
    )
    assert (dep.get("spec") or {}).get("replicas") == 1, (
        "phoenix Deployment must set replicas: 1"
    )

    pod_spec = nested_get(dep, ("spec", "template", "spec"))
    _assert_ai_worker1_placement(pod_spec, label="phoenix")

    containers = pod_spec.get("containers") or []
    assert containers, "phoenix Deployment must define at least one container"
    phoenix = containers[0]
    assert phoenix.get("image") == PHOENIX_IMAGE, (
        f"phoenix must use pinned image {PHOENIX_IMAGE!r}, got {phoenix.get('image')!r}"
    )
    _assert_non_privileged_security_context(phoenix, label="phoenix")
    _assert_bounded_resources(phoenix.get("resources") or {}, label="phoenix")
    assert _references_secret(phoenix, "phoenix-secret"), (
        "phoenix container must reference 'phoenix-secret'"
    )

    env = _env_map(phoenix)
    assert str((env.get("PHOENIX_ENABLE_AUTH") or {}).get("value") or "").lower() == "true", (
        "phoenix must set PHOENIX_ENABLE_AUTH='true'"
    )
    assert (env.get("PHOENIX_HOST_ROOT_PATH") or {}).get("value") == "/phoenix", (
        "phoenix must set PHOENIX_HOST_ROOT_PATH='/phoenix'"
    )
    assert str((env.get("PHOENIX_DEFAULT_RETENTION_POLICY_DAYS") or {}).get("value") or "") == (
        "180"
    ), "phoenix must set PHOENIX_DEFAULT_RETENTION_POLICY_DAYS='180'"

    for probe_name in ("readinessProbe", "livenessProbe"):
        http_get = nested_get(phoenix, (probe_name, "httpGet"))
        assert http_get.get("path") == "/healthz", (
            f"phoenix {probe_name} must probe path '/healthz', got {http_get.get('path')!r}"
        )
        assert http_get.get("port") in {6006, "http"}, (
            f"phoenix {probe_name} must probe port 6006, got {http_get.get('port')!r}"
        )

    svc = next((d for d in docs if d.get("kind") == "Service"), None)
    assert svc is not None, "12-phoenix.yaml must define a Service"
    assert (svc.get("metadata") or {}).get("namespace") == "monitoring", (
        "phoenix Service must be in namespace 'monitoring'"
    )
    svc_ports = [int(p.get("port") or 0) for p in (svc.get("spec") or {}).get("ports") or []]
    assert 6006 in svc_ports, "phoenix Service must expose port 6006"


def test_phoenix_retention_cronjob_manifest_contract(repo_root: Path) -> None:
    """Verify 13-phoenix-retention-cronjob.yaml bounded retention, placement, and no VACUUM FULL.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "13-phoenix-retention-cronjob.yaml"
    assert manifest.is_file(), f"Missing Phoenix retention CronJob manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    cron = next((d for d in docs if d.get("kind") == "CronJob"), None)
    assert cron is not None, "13-phoenix-retention-cronjob.yaml must define a CronJob"
    assert (cron.get("metadata") or {}).get("namespace") == "monitoring", (
        "phoenix retention CronJob must be in namespace 'monitoring'"
    )

    spec = cron.get("spec") or {}
    assert spec.get("concurrencyPolicy") == "Forbid", (
        "CronJob must set concurrencyPolicy: Forbid"
    )
    assert spec.get("successfulJobsHistoryLimit") == 1, (
        "CronJob must set successfulJobsHistoryLimit: 1"
    )
    assert spec.get("failedJobsHistoryLimit") == 1, (
        "CronJob must set failedJobsHistoryLimit: 1"
    )

    job_spec = nested_get(spec, ("jobTemplate", "spec"))
    deadline = job_spec.get("activeDeadlineSeconds")
    assert isinstance(deadline, int) and not isinstance(deadline, bool) and deadline > 0, (
        f"CronJob must set positive integer activeDeadlineSeconds (got {deadline!r})"
    )

    pod_spec = nested_get(job_spec, ("template", "spec"))
    _assert_ai_worker1_placement(pod_spec, label="phoenix-retention-prune")

    containers = pod_spec.get("containers") or []
    assert containers, "CronJob must define at least one container"
    container = containers[0]
    assert container.get("image") == "postgres:16-alpine", (
        f"CronJob must use image 'postgres:16-alpine', got {container.get('image')!r}"
    )
    _assert_non_privileged_security_context(container, label="phoenix-retention-prune")
    _assert_bounded_resources(container.get("resources") or {}, label="phoenix-retention-prune")
    assert _references_secret(container, "phoenix-postgres-secret"), (
        "CronJob container must reference 'phoenix-postgres-secret'"
    )

    script = " ".join(
        str(part)
        for part in [*(container.get("command") or []), *(container.get("args") or [])]
    )
    lower_script = script.lower()
    assert "180 days" in lower_script, "Retention CronJob must enforce 180-day trace cutoff"
    assert "pg_database_size" in lower_script and "12884901888" in script, (
        "Retention CronJob must check pg_database_size against 80% of 15Gi (12884901888 bytes)"
    )
    assert "limit" in lower_script and ("/ 5" in lower_script or "/5" in lower_script), (
        "Retention CronJob must delete a single bounded oldest-20% batch (LIMIT ... COUNT(*) / 5)"
    )
    assert "vacuum analyze" in lower_script, (
        "Retention CronJob must run non-locking VACUUM ANALYZE"
    )
    assert "vacuum full" not in lower_script, (
        "Retention CronJob must NEVER execute locking VACUUM FULL"
    )


def test_litellm_phoenix_callback_configmap_and_deployment_contract(repo_root: Path) -> None:
    """Verify LiteLLM ConfigMap callback parity and Deployment mount/env wiring.

    Args:
        repo_root: Root directory of the repository.
    """
    callback_path = repo_root / "k8s" / "litellm" / "phoenix_callback.py"
    assert callback_path.is_file(), f"Missing callback source file: {callback_path}"
    callback_src = callback_path.read_text(encoding="utf-8")

    cm_docs = load_yaml_docs(repo_root / "k8s" / "litellm" / "03-configmap.yaml")
    cm = next((d for d in cm_docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None, "k8s/litellm/03-configmap.yaml must define a ConfigMap"
    cm_data = cm.get("data") or {}

    assert "phoenix_callback.py" in cm_data, (
        "litellm-config ConfigMap must embed data['phoenix_callback.py']"
    )
    assert cm_data["phoenix_callback.py"] == callback_src, (
        "03-configmap.yaml data['phoenix_callback.py'] must match "
        "k8s/litellm/phoenix_callback.py byte-for-byte"
    )

    litellm_cfg = yaml.safe_load(str(cm_data.get("config.yaml") or ""))
    assert isinstance(litellm_cfg, dict), "litellm-config data['config.yaml'] must be a mapping"
    callbacks = nested_get(litellm_cfg, ("litellm_settings",)).get("callbacks") or []
    assert "prometheus" in callbacks, "litellm_settings.callbacks must preserve 'prometheus'"
    assert "phoenix_callback.phoenix_proxy_handler" in callbacks, (
        "litellm_settings.callbacks must register 'phoenix_callback.phoenix_proxy_handler'"
    )

    dep_docs = load_yaml_docs(repo_root / "k8s" / "litellm" / "04-deployment.yaml")
    dep = next((d for d in dep_docs if d.get("kind") == "Deployment"), None)
    assert dep is not None, "k8s/litellm/04-deployment.yaml must define a Deployment"

    containers = nested_get(dep, ("spec", "template", "spec")).get("containers") or []
    litellm = next((c for c in containers if c.get("name") == "litellm"), None)
    assert litellm is not None, "litellm Deployment must contain a 'litellm' container"

    mounts = litellm.get("volumeMounts") or []
    assert any(
        isinstance(m, dict)
        and m.get("mountPath") == "/app/phoenix_callback.py"
        and m.get("subPath") == "phoenix_callback.py"
        and m.get("readOnly") is True
        for m in mounts
    ), (
        "litellm container must mount /app/phoenix_callback.py with "
        "subPath='phoenix_callback.py' and readOnly=true"
    )

    env = _env_map(litellm)
    pythonpath = str((env.get("PYTHONPATH") or {}).get("value") or "")
    assert "/app" in pythonpath.split(":"), (
        f"litellm container must set PYTHONPATH including '/app', got {pythonpath!r}"
    )
    assert (env.get("PHOENIX_COLLECTOR_ENDPOINT") or {}).get("value") == PHOENIX_COLLECTOR_URL, (
        f"litellm PHOENIX_COLLECTOR_ENDPOINT must be {PHOENIX_COLLECTOR_URL!r}"
    )
    assert (env.get("PHOENIX_PROJECT_NAME") or {}).get("value"), (
        "litellm container must set non-empty PHOENIX_PROJECT_NAME"
    )
    assert "PHOENIX_HASH_USER_ID" in env, "litellm container must set PHOENIX_HASH_USER_ID"
    assert "PHOENIX_HIGH_LATENCY_MS" in env, "litellm container must set PHOENIX_HIGH_LATENCY_MS"

    for secret_env in ("PHOENIX_ADMIN_SECRET", "PHOENIX_USER_HASH_SALT"):
        entry = env.get(secret_env)
        assert entry is not None, f"litellm container must declare env {secret_env!r}"
        ref = nested_get(entry, ("valueFrom", "secretKeyRef"))
        assert ref.get("name") == "litellm-phoenix-secret", (
            f"{secret_env} must reference secret 'litellm-phoenix-secret'"
        )
        assert ref.get("optional") is True, (
            f"{secret_env} secretKeyRef must set optional: true for fail-open startup"
        )


# ---------------------------------------------------------------------------
# AC-2: Monitoring NetworkPolicies & Traefik Websecure-Only /phoenix Routing
# ---------------------------------------------------------------------------


def test_monitoring_networkpolicy_phoenix_isolation(repo_root: Path) -> None:
    """Verify default-deny preserved and least-privilege ingress to phoenix:6006.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "monitoring" / "06-networkpolicy.yaml")
    by_name = {
        str((d.get("metadata") or {}).get("name") or ""): d
        for d in docs
        if d.get("kind") == "NetworkPolicy"
    }

    default_deny = by_name.get("default-deny-monitoring-ingress")
    assert default_deny is not None, "Must preserve NetworkPolicy 'default-deny-monitoring-ingress'"
    assert (default_deny.get("spec") or {}).get("podSelector") == {}, (
        "default-deny-monitoring-ingress must select all pods ({})"
    )
    assert not (default_deny.get("spec") or {}).get("ingress"), (
        "default-deny-monitoring-ingress must not define any ingress allow rules"
    )

    portal_np = by_name.get("allow-portal-to-phoenix")
    assert portal_np is not None, "Missing NetworkPolicy 'allow-portal-to-phoenix'"
    _assert_phoenix_ingress_policy(
        portal_np,
        expected_ns="slurm",
        expected_pod_labels={"app": "hpc-portal"},
        expected_port=6006,
    )

    litellm_np = by_name.get("allow-litellm-to-phoenix")
    assert litellm_np is not None, "Missing NetworkPolicy 'allow-litellm-to-phoenix'"
    _assert_phoenix_ingress_policy(
        litellm_np,
        expected_ns="services",
        expected_pod_labels={"app.kubernetes.io/name": "litellm"},
        expected_port=6006,
    )


def _assert_phoenix_ingress_policy(
    policy: dict[str, Any],
    *,
    expected_ns: str,
    expected_pod_labels: dict[str, str],
    expected_port: int,
) -> None:
    """Assert a NetworkPolicy allows TCP ingress only from the expected peer to phoenix.

    Args:
        policy: Parsed NetworkPolicy manifest dict.
        expected_ns: Allowed source namespace name.
        expected_pod_labels: Allowed source pod selector labels.
        expected_port: Allowed TCP destination port.
    """
    name = str((policy.get("metadata") or {}).get("name") or "")
    assert (policy.get("metadata") or {}).get("namespace") == "monitoring", (
        f"{name} must be in namespace 'monitoring'"
    )
    spec = policy.get("spec") or {}
    target_labels = nested_get(spec, ("podSelector", "matchLabels"))
    assert "phoenix" in target_labels.values(), (
        f"{name} podSelector must target phoenix pods (got {target_labels!r})"
    )

    ingress_rules = spec.get("ingress") or []
    assert ingress_rules, f"{name} must define ingress rules"
    matched = False
    for rule in ingress_rules:
        if not isinstance(rule, dict):
            continue
        ports = [int(p.get("port") or 0) for p in rule.get("ports") or [] if isinstance(p, dict)]
        if expected_port not in ports:
            continue
        for peer in rule.get("from") or []:
            if not isinstance(peer, dict):
                continue
            ns_labels = nested_get(peer, ("namespaceSelector", "matchLabels"))
            pod_labels = nested_get(peer, ("podSelector", "matchLabels"))
            if (
                ns_labels.get("kubernetes.io/metadata.name") == expected_ns
                and all(pod_labels.get(k) == v for k, v in expected_pod_labels.items())
            ):
                matched = True
    assert matched, (
        f"{name} must allow TCP {expected_port} from namespace={expected_ns!r} "
        f"podLabels={expected_pod_labels!r}"
    )


def test_traefik_phoenix_websecure_only_routing(repo_root: Path) -> None:
    """Verify Traefik defines phoenix router on websecure only with stripprefix and backend.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "traefik-security-configmap.yaml")
    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None, "traefik-security-configmap.yaml must define a ConfigMap"

    raw_security = str((cm.get("data") or {}).get("security.yaml") or "")
    cfg = yaml.safe_load(raw_security)
    assert isinstance(cfg, dict), "security.yaml must parse to a YAML mapping"

    routers = nested_get(cfg, ("http", "routers"))
    phoenix_router = routers.get("phoenix")
    assert isinstance(phoenix_router, dict), "Traefik security.yaml must define router 'phoenix'"

    entry_points = phoenix_router.get("entryPoints") or []
    assert entry_points == ["websecure"], (
        f"phoenix router must bind strictly to ['websecure'] (not 'web'), got {entry_points!r}"
    )
    rule = str(phoenix_router.get("rule") or "")
    assert "PathPrefix(`/phoenix`)" in rule or 'PathPrefix("/phoenix")' in rule, (
        f"phoenix router rule must match PathPrefix('/phoenix'), got {rule!r}"
    )
    middlewares = phoenix_router.get("middlewares") or []
    assert "phoenix-stripprefix" in middlewares, (
        f"phoenix router must apply middleware 'phoenix-stripprefix', got {middlewares!r}"
    )
    assert phoenix_router.get("service") == "phoenix-backend", (
        f"phoenix router must target service 'phoenix-backend', "
        f"got {phoenix_router.get('service')!r}"
    )

    # Ensure no other router exposes /phoenix over unencrypted 'web'.
    for router_name, router_cfg in routers.items():
        if not isinstance(router_cfg, dict):
            continue
        if "/phoenix" in str(router_cfg.get("rule") or ""):
            assert "web" not in (router_cfg.get("entryPoints") or []), (
                f"Router {router_name!r} must never expose /phoenix on unencrypted 'web'"
            )

    strip_mw = nested_get(cfg, ("http", "middlewares", "phoenix-stripprefix", "stripPrefix"))
    assert "/phoenix" in (strip_mw.get("prefixes") or []), (
        "phoenix-stripprefix middleware must strip prefix '/phoenix'"
    )

    servers = nested_get(cfg, ("http", "services", "phoenix-backend", "loadBalancer")).get(
        "servers"
    ) or []
    assert any(
        isinstance(s, dict) and s.get("url") == PHOENIX_BACKEND_URL for s in servers
    ), f"phoenix-backend must point to {PHOENIX_BACKEND_URL!r}"


# ---------------------------------------------------------------------------
# AC-4: Student Monitoring AUP Notice LLM Analytics Disclosure
# ---------------------------------------------------------------------------


def test_student_aup_notice_includes_llm_analytics_disclosure(repo_root: Path) -> None:
    """Verify AUP notice preserves WP13-D clauses and adds WP13-E LLM logging disclosure.

    Args:
        repo_root: Root directory of the repository.
    """
    notice_path = repo_root / "docs" / "security" / "STUDENT_MONITORING_AUP_NOTICE.md"
    assert notice_path.is_file(), f"Missing AUP notice document: {notice_path}"

    lower = notice_path.read_text(encoding="utf-8").lower()

    # Preserved WP13-D clauses.
    assert "workload" in lower, "AUP notice must preserve 'workload' scope"
    assert "execve" in lower, "AUP notice must preserve 'execve' capture"
    assert "tcp_connect" in lower, "AUP notice must preserve 'tcp_connect' capture"

    # Added WP13-E clauses.
    assert "llm" in lower and ("gateway" in lower or "litellm" in lower), (
        "AUP notice must document shared LLM gateway logging"
    )
    assert "prompt" in lower, "AUP notice must document prompt/response logging"
    assert ("regex" in lower or "redaction" in lower or "redacted" in lower) and (
        "pii" in lower or "secret" in lower
    ), "AUP notice must document regex redaction of common secret/PII patterns"
    assert (re.search(r"\b180\b.*day", lower) or re.search(r"180[- ]day", lower)) and (
        "storage" in lower or "cap" in lower
    ), "AUP notice must document 180-day and storage-cap retention"
    assert "admin" in lower and "only" in lower, (
        "AUP notice must document admin-only access"
    )
    assert "mask" in lower and "ner" in lower, (
        "AUP notice must advise students on data masking / NER before calling the shared LLM"
    )
