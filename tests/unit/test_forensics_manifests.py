"""Stage 1 offline manifest contract tests for WP13-D eBPF student forensics.

Verifies Tetragon Helm values (hostNetwork, non-control-plane DaemonSet
affinity, wildcard tolerations, tetragon-operator ai-worker1 pinning with
Slinky NoExecute toleration, bounded resources, workload-only JSON export
allowlist/denylist, rate limit, Prometheus cardinality cap, ServiceMonitor),
observe-only TracingPolicyNamespaced manifests, Alloy forensic-stream drop
exemption, Grafana Forensics Dashboard ConfigMap, Forensics PrometheusRule
alerts, and the student-facing AUP monitoring notice.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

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

FORBIDDEN_ENFORCEMENT_ACTIONS = frozenset(
    {"sigkill", "override", "signal", "notifyenforcer"}
)

REQUIRED_DENIED_NAMESPACES = frozenset(
    {"kube-system", "services", "slurm", "monitoring"}
)

REQUIRED_SENSITIVE_PREFIXES = frozenset(
    {"/etc/shadow", "/etc/sudoers", "/proc/1/root"}
)


def _load_single_yaml_mapping(path: Path) -> dict[str, Any]:
    """Load a single-document YAML mapping file and assert it exists.

    Args:
        path: Path to the YAML file.

    Returns:
        Parsed YAML mapping dictionary.
    """
    assert path.is_file(), f"Missing YAML file: {path}"
    docs = load_yaml_docs(path)
    assert len(docs) == 1, f"{path.name} must contain exactly one YAML mapping document"
    return docs[0]


def _assert_bounded_resources(resources: dict[str, Any], *, label: str) -> None:
    """Assert that a Kubernetes resources block defines bounded CPU and memory.

    Args:
        resources: Container or component `resources` dictionary.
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


def _parse_json_lines(raw: object, *, field: str) -> list[dict[str, Any]]:
    """Parse a line-separated JSON string into a list of JSON objects.

    Args:
        raw: Raw YAML string containing one JSON object per non-empty line.
        field: Field name for clear assertion failures.

    Returns:
        List of parsed JSON dictionaries.
    """
    assert isinstance(raw, str) and raw.strip(), f"{field} must be a non-empty JSON-lines string"
    parsed: list[dict[str, Any]] = []
    for idx, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            pytest.fail(f"{field} line {idx} is not valid JSON ({exc}): {stripped!r}")
        assert isinstance(obj, dict), f"{field} line {idx} must be a JSON object"
        parsed.append(obj)
    assert parsed, f"{field} must contain at least one JSON filter object"
    return parsed


def _collect_action_values(node: Any) -> list[str]:
    """Recursively collect all `action` string values from a policy structure.

    Args:
        node: Arbitrary nested dict/list/scalar from a Kubernetes manifest.

    Returns:
        List of string values found under any `'action'` key.
    """
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "action" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_collect_action_values(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_action_values(item))
    return found


def _strip_river_comments(cfg: str) -> str:
    """Remove `//` line comments from an Alloy River configuration string.

    Args:
        cfg: Raw Alloy River config text.

    Returns:
        Comment-stripped River config text.
    """
    cleaned_lines: list[str] = []
    for raw_line in cfg.splitlines():
        line = re.sub(r"(^|\s)//.*$", "", raw_line).rstrip()
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _extract_river_block_spans(cfg: str, block_name: str) -> list[tuple[int, int, str]]:
    """Extract `(start, end, body)` spans for all River blocks matching `block_name`.

    Args:
        cfg: Comment-stripped Alloy River config text.
        block_name: Block header name (e.g., `'stage.match'`, `'stage.drop'`).

    Returns:
        List of `(start_index, end_index, inner_body)` tuples.
    """
    spans: list[tuple[int, int, str]] = []
    pattern = re.compile(rf"\b{re.escape(block_name)}\s*\{{")
    pos = 0
    while True:
        match = pattern.search(cfg, pos)
        if not match:
            break
        body_start = match.end()
        depth = 1
        idx = body_start
        while idx < len(cfg) and depth > 0:
            if cfg[idx] == "{":
                depth += 1
            elif cfg[idx] == "}":
                depth -= 1
            idx += 1
        spans.append((match.start(), idx, cfg[body_start : idx - 1]))
        pos = idx
    return spans


# ---------------------------------------------------------------------------
# AC-1: Tetragon Placement, Pinning, Cardinality & Namespace Isolation
# ---------------------------------------------------------------------------


def test_tetragon_values_placement_and_operator_pinning(repo_root: Path) -> None:
    """Verify Tetragon DaemonSet node affinity, tolerations, operator pinning, and resources.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_single_yaml_mapping(
        repo_root / "k8s" / "monitoring" / "tetragon-values.yaml"
    )

    assert values.get("hostNetwork") is True, "hostNetwork must be true for Tetragon"

    node_affinity = nested_get(
        values,
        ("affinity", "nodeAffinity", "requiredDuringSchedulingIgnoredDuringExecution"),
    )
    terms = node_affinity.get("nodeSelectorTerms") or []
    assert any(
        isinstance(expr, dict)
        and expr.get("key") == "node-role.kubernetes.io/control-plane"
        and expr.get("operator") == "DoesNotExist"
        for term in terms
        if isinstance(term, dict)
        for expr in (term.get("matchExpressions") or [])
    ), (
        "DaemonSet affinity.nodeAffinity must exclude "
        "node-role.kubernetes.io/control-plane with operator DoesNotExist"
    )

    tolerations = values.get("tolerations") or []
    assert any(
        isinstance(t, dict) and t.get("operator") == "Exists" and not t.get("key")
        for t in tolerations
    ), "DaemonSet tolerations must include {operator: Exists}"

    operator = nested_get(values, ("tetragonOperator",))
    assert operator.get("enabled") is True, "tetragonOperator.enabled must be true"
    assert operator.get("replicas") == 1, "tetragonOperator.replicas must be 1"
    assert (operator.get("nodeSelector") or {}).get("kubernetes.io/hostname") == "ai-worker1", (
        "tetragonOperator must be pinned to ai-worker1"
    )
    assert has_exact_toleration(operator.get("tolerations"), **SLINKY_TOLERATION), (
        "tetragonOperator.tolerations must include exact Slinky NoExecute toleration"
    )
    assert (
        nested_get(operator, ("prometheus", "serviceMonitor")).get("enabled") is False
    ), "tetragonOperator.prometheus.serviceMonitor.enabled must be false"

    _assert_bounded_resources(operator.get("resources") or {}, label="tetragonOperator")
    _assert_bounded_resources(
        nested_get(values, ("tetragon",)).get("resources") or {},
        label="tetragon",
    )
    _assert_bounded_resources(
        nested_get(values, ("export",)).get("resources") or {},
        label="export",
    )


def test_tetragon_values_filtering_export_and_metrics_cardinality(repo_root: Path) -> None:
    """Verify workload-only export filters, rate limit, stdout mode, and Prometheus caps.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_single_yaml_mapping(
        repo_root / "k8s" / "monitoring" / "tetragon-values.yaml"
    )

    tetragon = nested_get(values, ("tetragon",))
    assert tetragon.get("enablePolicyFilter") is True, (
        "tetragon.enablePolicyFilter must be true"
    )
    assert nested_get(values, ("export",)).get("mode") == "stdout", (
        "export.mode must be 'stdout'"
    )

    allow_rules = _parse_json_lines(
        tetragon.get("exportAllowList"),
        field="tetragon.exportAllowList",
    )
    allowed_events: set[str] = set()
    for rule in allow_rules:
        assert rule.get("namespace") == ["workload"], (
            f"Every exportAllowList entry must restrict strictly to namespace=['workload'], "
            f"got {rule!r}"
        )
        event_set = rule.get("event_set")
        assert isinstance(event_set, list) and event_set, (
            f"Every exportAllowList entry must declare non-empty event_set, got {rule!r}"
        )
        assert set(event_set).issubset({"PROCESS_EXEC", "PROCESS_KPROBE"}), (
            f"exportAllowList event_set must only contain PROCESS_EXEC/PROCESS_KPROBE, "
            f"got {event_set!r}"
        )
        allowed_events.update(str(ev) for ev in event_set)
    assert allowed_events == {"PROCESS_EXEC", "PROCESS_KPROBE"}, (
        f"exportAllowList must cover both PROCESS_EXEC and PROCESS_KPROBE, got {allowed_events!r}"
    )

    deny_rules = _parse_json_lines(
        tetragon.get("exportDenyList"),
        field="tetragon.exportDenyList",
    )
    assert any(rule.get("health_check") is True for rule in deny_rules), (
        "exportDenyList must include a rule with health_check: true"
    )
    denied_namespaces: set[str] = set()
    for rule in deny_rules:
        ns_list = rule.get("namespace")
        if isinstance(ns_list, list):
            denied_namespaces.update(str(ns) for ns in ns_list)
    missing_denied = REQUIRED_DENIED_NAMESPACES - denied_namespaces
    assert not missing_denied, (
        f"exportDenyList missing required non-workload namespaces: {sorted(missing_denied)}"
    )

    rate_limit = tetragon.get("exportRateLimit")
    assert isinstance(rate_limit, int) and not isinstance(rate_limit, bool) and rate_limit > 0, (
        f"tetragon.exportRateLimit must be a positive integer (got {rate_limit!r})"
    )

    prom = nested_get(tetragon, ("prometheus",))
    assert prom.get("enabled") is True, "tetragon.prometheus.enabled must be true"

    label_filter = str(prom.get("metricsLabelFilter") or "")
    labels = [part.strip() for part in label_filter.split(",") if part.strip()]
    assert set(labels) == {"namespace", "workload"}, (
        f"metricsLabelFilter must be 'namespace,workload' (got {label_filter!r})"
    )
    assert "pod" not in labels and "binary" not in labels, (
        f"metricsLabelFilter must reject high-cardinality pod/binary labels (got {label_filter!r})"
    )

    sm = nested_get(prom, ("serviceMonitor",))
    assert sm.get("enabled") is True, (
        "tetragon.prometheus.serviceMonitor.enabled must be true"
    )
    assert sm.get("scrapeInterval") == "15s", (
        f"tetragon.prometheus.serviceMonitor.scrapeInterval must be '15s' "
        f"(got {sm.get('scrapeInterval')!r})"
    )


# ---------------------------------------------------------------------------
# AC-2: Observe-Only TracingPolicies & Alloy Forensic Exemption
# ---------------------------------------------------------------------------


def test_tetragon_policies_observe_only_contract(repo_root: Path) -> None:
    """Verify two observe-only TracingPolicyNamespaced resources in workload namespace.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "08-tetragon-policies.yaml"
    assert manifest.is_file(), f"Missing Tetragon policies manifest: {manifest}"
    docs = load_yaml_docs(manifest)
    assert len(docs) == 2, f"Expected 2 TracingPolicyNamespaced docs, found {len(docs)}"

    by_name: dict[str, dict[str, Any]] = {}
    for doc in docs:
        assert doc.get("apiVersion") == "cilium.io/v1alpha1", (
            f"Expected apiVersion cilium.io/v1alpha1, got {doc.get('apiVersion')!r}"
        )
        assert doc.get("kind") == "TracingPolicyNamespaced", (
            f"Expected kind TracingPolicyNamespaced, got {doc.get('kind')!r}"
        )
        meta = doc.get("metadata") or {}
        assert meta.get("namespace") == "workload", (
            f"TracingPolicyNamespaced {meta.get('name')!r} must be in namespace 'workload'"
        )
        actions = _collect_action_values(doc.get("spec") or {})
        forbidden_found = [
            act for act in actions if act.strip().lower() in FORBIDDEN_ENFORCEMENT_ACTIONS
        ]
        assert not forbidden_found, (
            f"Policy {meta.get('name')!r} contains forbidden enforcement action(s): "
            f"{forbidden_found!r}"
        )
        by_name[str(meta.get("name") or "")] = doc

    tcp_policy = by_name.get("workload-tcp-connect")
    assert tcp_policy is not None, "Missing TracingPolicyNamespaced 'workload-tcp-connect'"
    tcp_kprobes = (tcp_policy.get("spec") or {}).get("kprobes") or []
    assert any(
        isinstance(kp, dict)
        and kp.get("call") == "tcp_connect"
        and kp.get("syscall") is False
        and any(
            isinstance(arg, dict)
            and arg.get("index") == 0
            and arg.get("type") == "sock"
            for arg in (kp.get("args") or [])
        )
        for kp in tcp_kprobes
    ), (
        "workload-tcp-connect must hook tcp_connect with syscall: false and arg index 0 type 'sock'"
    )

    file_policy = by_name.get("workload-sensitive-file-read")
    assert file_policy is not None, (
        "Missing TracingPolicyNamespaced 'workload-sensitive-file-read'"
    )
    file_kprobes = (file_policy.get("spec") or {}).get("kprobes") or []
    openat_kp = next(
        (
            kp
            for kp in file_kprobes
            if isinstance(kp, dict)
            and kp.get("call") == "sys_openat"
            and kp.get("syscall") is True
        ),
        None,
    )
    assert openat_kp is not None, (
        "workload-sensitive-file-read must hook sys_openat with syscall: true"
    )
    assert any(
        isinstance(arg, dict)
        and arg.get("index") == 1
        and arg.get("type") == "string"
        for arg in (openat_kp.get("args") or [])
    ), "workload-sensitive-file-read must capture arg index 1 with type 'string'"

    matched_prefixes: set[str] = set()
    for selector in openat_kp.get("selectors") or []:
        if not isinstance(selector, dict):
            continue
        for match_arg in selector.get("matchArgs") or []:
            if (
                isinstance(match_arg, dict)
                and match_arg.get("index") == 1
                and match_arg.get("operator") == "Prefix"
            ):
                matched_prefixes.update(str(v) for v in (match_arg.get("values") or []))
    missing_prefixes = REQUIRED_SENSITIVE_PREFIXES - matched_prefixes
    assert not missing_prefixes, (
        f"workload-sensitive-file-read missing Prefix match values on arg index 1: "
        f"{sorted(missing_prefixes)}"
    )


def test_alloy_values_exempts_tetragon_from_healthz_metrics_drop(repo_root: Path) -> None:
    """Verify Alloy wraps /healthz|/metrics stage.drop in stage.match excluding app='tetragon'.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_single_yaml_mapping(repo_root / "k8s" / "monitoring" / "alloy-values.yaml")
    raw_river = str(nested_get(values, ("alloy", "configMap")).get("content") or "")
    river_cfg = _strip_river_comments(raw_river)

    match_spans = _extract_river_block_spans(river_cfg, "stage.match")
    assert match_spans, "alloy-values.yaml must wrap stage.drop inside a stage.match block"

    tetragon_exempt_spans: list[tuple[int, int, str]] = []
    for start, end, body in match_spans:
        has_tetragon_exclusion = bool(
            re.search(
                r'selector\s*=\s*(?:`[^`]*app!="tetragon"[^`]*`'
                r'|"[^"]*app!=\\"tetragon\\"[^"]*")',
                body,
            )
        )
        drop_bodies = [b for _, _, b in _extract_river_block_spans(body, "stage.drop")]
        combined_drops = "\n".join(drop_bodies)
        if has_tetragon_exclusion and "/healthz" in combined_drops and "/metrics" in combined_drops:
            tetragon_exempt_spans.append((start, end, body))

    assert tetragon_exempt_spans, (
        "alloy-values.yaml must wrap stage.drop (/healthz|/metrics) inside a "
        "stage.match block with selector excluding app=\"tetragon\""
    )

    # Ensure no unwrapped stage.drop outside the exempt stage.match drops /healthz or /metrics.
    remaining = river_cfg
    for start, end, _ in sorted(tetragon_exempt_spans, reverse=True):
        remaining = remaining[:start] + remaining[end:]
    for _, _, unwrapped_drop in _extract_river_block_spans(remaining, "stage.drop"):
        assert "/healthz" not in unwrapped_drop and "/metrics" not in unwrapped_drop, (
            "Found unwrapped stage.drop filtering /healthz or /metrics outside "
            "the app!=\"tetragon\" stage.match block"
        )


# ---------------------------------------------------------------------------
# AC-3: Grafana Forensics Dashboard & Prometheus Alerts
# ---------------------------------------------------------------------------


def test_forensics_dashboard_configmap_contract(repo_root: Path) -> None:
    """Verify Grafana Forensics Dashboard ConfigMap targets Loki Tetragon stream and filters.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "09-forensics-dashboard.yaml"
    assert manifest.is_file(), f"Missing Forensics Dashboard manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    cm = next((d for d in docs if d.get("kind") == "ConfigMap"), None)
    assert cm is not None, "09-forensics-dashboard.yaml must define a ConfigMap"

    meta = cm.get("metadata") or {}
    assert meta.get("namespace") == "monitoring", (
        "Forensics dashboard ConfigMap must be in namespace 'monitoring'"
    )
    assert (meta.get("labels") or {}).get("grafana_dashboard") == "1", (
        "Forensics dashboard ConfigMap must carry label grafana_dashboard: '1'"
    )

    data = cm.get("data") or {}
    json_entries = [(k, v) for k, v in data.items() if str(k).endswith(".json")]
    assert json_entries, "Forensics dashboard ConfigMap data must contain a .json entry"

    _, raw_json = json_entries[0]
    dashboard = json.loads(str(raw_json))
    assert isinstance(dashboard, dict), "Dashboard JSON must decode to an object"
    assert dashboard.get("uid") == "ai-sandbox-student-forensics", (
        f"Expected dashboard uid 'ai-sandbox-student-forensics', got {dashboard.get('uid')!r}"
    )

    serialized = json.dumps(dashboard)
    assert '"uid": "loki"' in serialized, (
        "Forensics dashboard must target Loki datasource uid='loki'"
    )

    panel_exprs: list[str] = []
    for panel in dashboard.get("panels") or []:
        if not isinstance(panel, dict):
            continue
        for target in panel.get("targets") or []:
            if isinstance(target, dict) and isinstance(target.get("expr"), str):
                panel_exprs.append(target["expr"])
    assert panel_exprs, "Forensics dashboard must define panels with LogQL target expressions"

    combined_exprs = "\n".join(panel_exprs)
    assert (
        'namespace="monitoring"' in combined_exprs
        and 'app="tetragon"' in combined_exprs
        and 'container="export-stdout"' in combined_exprs
    ), (
        "Forensics dashboard LogQL expressions must query "
        '{namespace="monitoring", app="tetragon", container="export-stdout"}'
    )
    assert "process_exec" in combined_exprs, (
        "Forensics dashboard panels must query process_exec events"
    )
    assert "workload-sensitive-file-read" in combined_exprs, (
        "Forensics dashboard panels must query workload-sensitive-file-read events"
    )
    for field_name in (
        "process_exec_process_pod_pod_labels_user",
        "process_exec_process_uid",
        "process_exec_process_pod_name",
        "process_exec_process_binary",
        "process_kprobe_args_0_sock_arg_daddr",
    ):
        assert field_name in serialized, (
            f"Forensics dashboard must reference Tetragon JSON field {field_name!r}"
        )

    template_vars = {
        str(item.get("name") or "")
        for item in (nested_get(dashboard, ("templating",)).get("list") or [])
        if isinstance(item, dict)
    }
    required_vars = {"user", "uid", "student_pod", "binary", "dest_ip"}
    missing_vars = required_vars - template_vars
    assert not missing_vars, (
        f"Forensics dashboard missing required template variables: {sorted(missing_vars)}"
    )


def test_forensics_alerts_prometheus_rule_contract(repo_root: Path) -> None:
    """Verify PrometheusRule ai-sandbox-forensics-alerts defines TetragonDown and file-access alert.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "10-forensics-alerts.yaml"
    assert manifest.is_file(), f"Missing Forensics Alerts manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    rule_doc = next(
        (
            d
            for d in docs
            if d.get("kind") == "PrometheusRule"
            and (d.get("metadata") or {}).get("name") == "ai-sandbox-forensics-alerts"
        ),
        None,
    )
    assert rule_doc is not None, (
        "10-forensics-alerts.yaml must define PrometheusRule 'ai-sandbox-forensics-alerts'"
    )
    assert (rule_doc.get("metadata") or {}).get("namespace") == "monitoring", (
        "PrometheusRule ai-sandbox-forensics-alerts must be in namespace 'monitoring'"
    )

    alerts: dict[str, dict[str, Any]] = {}
    for group in (rule_doc.get("spec") or {}).get("groups") or []:
        if not isinstance(group, dict):
            continue
        for rule in group.get("rules") or []:
            if isinstance(rule, dict) and rule.get("alert"):
                alerts[str(rule["alert"])] = rule

    down_alert = alerts.get("TetragonDown")
    assert down_alert is not None, "Missing alert rule 'TetragonDown'"
    down_expr = str(down_alert.get("expr") or "")
    assert re.search(r'up\{job=~"\.\*tetragon\.\*"\}\s*==\s*0', down_expr), (
        f"TetragonDown expr must check up{{job=~\".*tetragon.*\"}} == 0, got {down_expr!r}"
    )
    assert down_alert.get("for") == "2m", (
        f"TetragonDown must set for: '2m', got {down_alert.get('for')!r}"
    )
    assert (down_alert.get("labels") or {}).get("severity") == "critical", (
        "TetragonDown must set labels.severity: 'critical'"
    )

    file_alert = alerts.get("WorkloadSensitiveFileAccess")
    assert file_alert is not None, "Missing alert rule 'WorkloadSensitiveFileAccess'"
    file_expr = str(file_alert.get("expr") or "")
    assert "tetragon_policy_events_total" in file_expr, (
        f"WorkloadSensitiveFileAccess must query tetragon_policy_events_total, got {file_expr!r}"
    )
    assert 'policy="workload-sensitive-file-read"' in file_expr, (
        "WorkloadSensitiveFileAccess must filter policy=\"workload-sensitive-file-read\", "
        f"got {file_expr!r}"
    )
    assert file_alert.get("for") == "0m", (
        f"WorkloadSensitiveFileAccess must set for: '0m', got {file_alert.get('for')!r}"
    )
    assert (file_alert.get("labels") or {}).get("severity") == "warning", (
        "WorkloadSensitiveFileAccess must set labels.severity: 'warning'"
    )


# ---------------------------------------------------------------------------
# AC-4: Student Monitoring AUP Notice
# ---------------------------------------------------------------------------


def test_student_monitoring_aup_notice_contract(repo_root: Path) -> None:
    """Verify student AUP notice documents workload scope, captures, 180d retention, and access.

    Args:
        repo_root: Root directory of the repository.
    """
    notice_path = repo_root / "docs" / "security" / "STUDENT_MONITORING_AUP_NOTICE.md"
    assert notice_path.is_file(), f"Missing AUP notice document: {notice_path}"

    text = notice_path.read_text(encoding="utf-8")
    lower = text.lower()
    assert "workload" in lower, "AUP notice must explicitly document 'workload' scope"
    assert "execve" in lower, "AUP notice must explicitly document 'execve' capture"
    assert "tcp_connect" in lower, "AUP notice must explicitly document 'tcp_connect' capture"
    assert re.search(r"\b180\b.*day", lower) or re.search(r"180[- ]day", lower), (
        "AUP notice must explicitly document 180-day retention"
    )
    assert "admin" in lower and ("forensic" in lower or "only" in lower), (
        "AUP notice must explicitly document admin-only forensic access"
    )
