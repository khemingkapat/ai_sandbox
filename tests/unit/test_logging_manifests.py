"""Stage 1 offline manifest contract tests for WP13-C centralized logging.

Verifies Loki NFS static PV/PVC storage, Loki SingleBinary Helm values (ai-worker1
pinning, Slinky NoExecute toleration, disabled subcharts, hybrid local-path WAL +
NFS cold chunks, TSDB v13, 180-day retention, rate/line caps), Alloy DaemonSet
Helm values (log tailing across 4 namespaces, CRI parsing, token redaction, noise
drop, Loki push), Grafana Loki datasource provisioning, and Traefik v3.7 redacted
JSON access logs.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.lib.manifests import (
    extract_flag_value,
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

LOKI_PUSH_URL = "http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push"
LOKI_BASE_URL = "http://loki.monitoring.svc.cluster.local:3100"
_TRAEFIK_TAG_RE = re.compile(r"traefik:v?(\d+)\.(\d+)(?:\.(\d+))?")
_BYTE_RATE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(B|KB|MB|GB|Ki|Mi|Gi)$", re.IGNORECASE)


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    """Load a single YAML mapping file and assert it exists.

    Args:
        path: Path to the YAML file.

    Returns:
        Parsed YAML dictionary.
    """
    assert path.is_file(), f"Missing YAML file: {path}"
    with path.open("r", encoding="utf-8") as fh:
        loaded = yaml.safe_load(fh)
    assert isinstance(loaded, dict), f"{path.name} must be a YAML mapping"
    return loaded


def _assert_bounded_resources(resources: dict[str, Any], *, label: str) -> None:
    """Assert that a Kubernetes resources block defines CPU/memory requests and limits.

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


def _strip_river_comments(cfg: str) -> str:
    """Remove `//` line comments from an Alloy River configuration string.

    Preserves `://` URL schemes by only stripping `//` when preceded by
    start-of-line or whitespace.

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


def _extract_river_blocks(cfg: str, block_name: str) -> list[str]:
    """Extract balanced `{ ... }` bodies for all River blocks matching `block_name`.

    Args:
        cfg: Comment-stripped Alloy River config text.
        block_name: Block header name (e.g., `'stage.replace'`, `'stage.drop'`).

    Returns:
        List of block body strings (inside the outer braces).
    """
    blocks: list[str] = []
    pattern = re.compile(rf"\b{re.escape(block_name)}\s*\{{")
    pos = 0
    while True:
        match = pattern.search(cfg, pos)
        if not match:
            break
        start = match.end()
        depth = 1
        idx = start
        while idx < len(cfg) and depth > 0:
            if cfg[idx] == "{":
                depth += 1
            elif cfg[idx] == "}":
                depth -= 1
            idx += 1
        blocks.append(cfg[start : idx - 1])
        pos = idx
    return blocks


def _assert_positive_byte_rate(raw: object, *, field: str) -> None:
    """Assert that a Loki byte-rate quantity (e.g. '2MB', '4MB') is positive.

    Args:
        raw: Raw config value.
        field: Field name for assertion messages.
    """
    text = str(raw or "").strip()
    match = _BYTE_RATE_RE.fullmatch(text)
    assert match is not None and Decimal(match.group(1)) > Decimal(0), (
        f"{field} must be a positive byte quantity (got {raw!r})"
    )


# ---------------------------------------------------------------------------
# AC-1: Loki NFS Static Storage (k8s/monitoring/07-loki-nfs-storage.yaml)
# ---------------------------------------------------------------------------


def test_loki_nfs_storage_pv_and_pvc_contract(repo_root: Path) -> None:
    """Verify static Loki NFS PV and PVC enforce 100Gi manual Retain hostPath contract.

    Args:
        repo_root: Root directory of the repository.
    """
    manifest = repo_root / "k8s" / "monitoring" / "07-loki-nfs-storage.yaml"
    assert manifest.is_file(), f"Missing Loki NFS storage manifest: {manifest}"
    docs = load_yaml_docs(manifest)

    pvs = [d for d in docs if d.get("kind") == "PersistentVolume"]
    pvcs = [d for d in docs if d.get("kind") == "PersistentVolumeClaim"]
    assert pvs, "07-loki-nfs-storage.yaml must define a PersistentVolume"
    assert pvcs, "07-loki-nfs-storage.yaml must define a PersistentVolumeClaim"

    pv = next(
        (d for d in pvs if (d.get("metadata") or {}).get("name") == "loki-chunks-pv"),
        None,
    )
    assert pv is not None, "Expected PersistentVolume named 'loki-chunks-pv'"
    pv_spec = pv.get("spec") or {}
    assert parse_k8s_memory_gi((pv_spec.get("capacity") or {}).get("storage")) == Decimal(100), (
        "loki-chunks-pv capacity.storage must be 100Gi"
    )
    assert "ReadWriteOnce" in (pv_spec.get("accessModes") or [])
    assert pv_spec.get("storageClassName") == "manual"
    assert pv_spec.get("persistentVolumeReclaimPolicy") == "Retain"
    assert (pv_spec.get("hostPath") or {}).get("path") == "/mnt/storage/monitoring/loki"

    pvc = next(
        (d for d in pvcs if (d.get("metadata") or {}).get("name") == "loki-chunks-pvc"),
        None,
    )
    assert pvc is not None, "Expected PersistentVolumeClaim named 'loki-chunks-pvc'"
    assert (pvc.get("metadata") or {}).get("namespace") == "monitoring"
    pvc_spec = pvc.get("spec") or {}
    assert pvc_spec.get("volumeName") == "loki-chunks-pv"
    assert pvc_spec.get("storageClassName") == "manual"
    assert "ReadWriteOnce" in (pvc_spec.get("accessModes") or [])
    pvc_storage = nested_get(pvc_spec, ("resources", "requests")).get("storage")
    assert parse_k8s_memory_gi(pvc_storage) == Decimal(100), (
        "loki-chunks-pvc must request 100Gi"
    )


# ---------------------------------------------------------------------------
# AC-1 & AC-2: Loki SingleBinary Helm Values (k8s/monitoring/loki-values.yaml)
# ---------------------------------------------------------------------------


def test_loki_values_single_binary_pinning_and_subcharts_disabled(repo_root: Path) -> None:
    """Verify Loki runs SingleBinary pinned to ai-worker1 with all subcharts disabled.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_yaml_mapping(repo_root / "k8s" / "monitoring" / "loki-values.yaml")

    assert values.get("fullnameOverride") == "loki"
    assert values.get("deploymentMode") == "SingleBinary"

    sb = nested_get(values, ("singleBinary",))
    assert sb.get("replicas") == 1
    assert (sb.get("nodeSelector") or {}).get("kubernetes.io/hostname") == "ai-worker1"
    assert has_exact_toleration(sb.get("tolerations"), **SLINKY_TOLERATION), (
        "singleBinary.tolerations must include exact Slinky NoExecute toleration"
    )
    _assert_bounded_resources(sb.get("resources") or {}, label="loki.singleBinary")

    for zero_replica_component in ("backend", "read", "write"):
        comp = values.get(zero_replica_component)
        assert isinstance(comp, dict) and comp.get("replicas") == 0, (
            f"{zero_replica_component}.replicas must be 0 in SingleBinary mode"
        )

    for disabled_component in (
        ("chunksCache",),
        ("resultsCache",),
        ("minio",),
        ("gateway",),
        ("lokiCanary",),
        ("test",),
        ("monitoring", "selfMonitoring"),
        ("monitoring", "lokiCanary"),
    ):
        section = nested_get(values, disabled_component)
        joined = ".".join(disabled_component)
        assert section.get("enabled") is False, f"{joined}.enabled must be false"


def test_loki_values_hybrid_storage_retention_and_rate_limits(repo_root: Path) -> None:
    """Verify Loki hybrid local-path/NFS split, TSDB v13, 180d retention, and rate caps.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_yaml_mapping(repo_root / "k8s" / "monitoring" / "loki-values.yaml")

    sb = nested_get(values, ("singleBinary",))
    persistence = nested_get(sb, ("persistence",))
    assert persistence.get("enabled") is True
    assert persistence.get("storageClass") == "local-path"
    assert parse_k8s_memory_gi(persistence.get("size")) == Decimal(5), (
        "singleBinary.persistence.size must be 5Gi on local-path"
    )

    extra_vols = sb.get("extraVolumes") or []
    chunks_vol = next(
        (
            v
            for v in extra_vols
            if isinstance(v, dict)
            and (v.get("persistentVolumeClaim") or {}).get("claimName") == "loki-chunks-pvc"
        ),
        None,
    )
    assert chunks_vol is not None and chunks_vol.get("name"), (
        "singleBinary.extraVolumes must define a named volume referencing loki-chunks-pvc"
    )

    extra_mounts = sb.get("extraVolumeMounts") or []
    assert any(
        isinstance(m, dict)
        and m.get("name") == chunks_vol.get("name")
        and m.get("mountPath") == "/mnt/loki-chunks"
        for m in extra_mounts
    ), (
        f"singleBinary.extraVolumeMounts must mount volume {chunks_vol.get('name')!r} "
        "at /mnt/loki-chunks"
    )

    loki = nested_get(values, ("loki",))
    assert loki.get("auth_enabled") is False
    common = nested_get(loki, ("commonConfig",))
    assert common.get("replication_factor") == 1
    assert common.get("path_prefix") == "/var/loki"

    storage = nested_get(loki, ("storage",))
    assert storage.get("type") == "filesystem"
    fs_cfg = nested_get(storage, ("filesystem",))
    assert str(fs_cfg.get("chunks_directory") or "").startswith("/mnt/loki-chunks/")
    assert str(fs_cfg.get("rules_directory") or "").startswith("/mnt/loki-chunks/")

    # Hot/mutable paths must stay on /var/loki (local-path PVC).
    wal_dir = str(nested_get(loki, ("ingester", "wal")).get("dir") or "")
    assert wal_dir.startswith("/var/loki/"), (
        f"ingester.wal.dir must be under /var/loki (got {wal_dir!r})"
    )

    compactor = nested_get(loki, ("compactor",))
    assert str(compactor.get("working_directory") or "").startswith("/var/loki/")
    assert compactor.get("retention_enabled") is True
    assert compactor.get("delete_request_store") == "filesystem"

    tsdb_shipper = nested_get(loki, ("storage_config", "tsdb_shipper"))
    assert str(tsdb_shipper.get("active_index_directory") or "").startswith("/var/loki/")
    assert str(tsdb_shipper.get("cache_location") or "").startswith("/var/loki/")

    # Schema: TSDB v13.
    configs = nested_get(loki, ("schemaConfig",)).get("configs") or []
    assert any(
        isinstance(c, dict) and c.get("store") == "tsdb" and str(c.get("schema")) == "v13"
        for c in configs
    ), "loki.schemaConfig.configs must define a TSDB v13 schema"

    # Retention & rate-limit guardrails (AC-1 & AC-2).
    limits = nested_get(loki, ("limits_config",))
    assert limits.get("allow_structured_metadata") is True
    assert limits.get("retention_period") == "4320h"
    assert str(limits.get("max_line_size") or "").upper() == "64KB"
    assert limits.get("max_line_size_truncate") is True

    ing_rate = limits.get("ingestion_rate_mb")
    ing_burst = limits.get("ingestion_burst_size_mb")
    assert isinstance(ing_rate, (int, float)) and ing_rate > 0, (
        f"limits_config.ingestion_rate_mb must be positive (got {ing_rate!r})"
    )
    assert isinstance(ing_burst, (int, float)) and ing_burst > 0, (
        f"limits_config.ingestion_burst_size_mb must be positive (got {ing_burst!r})"
    )
    _assert_positive_byte_rate(
        limits.get("per_stream_rate_limit"),
        field="limits_config.per_stream_rate_limit",
    )
    _assert_positive_byte_rate(
        limits.get("per_stream_rate_limit_burst"),
        field="limits_config.per_stream_rate_limit_burst",
    )


# ---------------------------------------------------------------------------
# AC-2: Alloy DaemonSet Helm Values (k8s/monitoring/alloy-values.yaml)
# ---------------------------------------------------------------------------


def test_alloy_values_daemonset_collection_redaction_and_loki_push(repo_root: Path) -> None:
    """Verify Alloy runs as a cluster-wide DaemonSet collecting 4 namespaces with redaction.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_yaml_mapping(repo_root / "k8s" / "monitoring" / "alloy-values.yaml")

    controller = nested_get(values, ("controller",))
    assert controller.get("type") == "daemonset"
    tolerations = controller.get("tolerations") or []
    assert any(
        isinstance(t, dict) and t.get("operator") == "Exists" and not t.get("key")
        for t in tolerations
    ), "controller.tolerations must include {operator: Exists}"

    assert nested_get(values, ("rbac",)).get("create") is True

    alloy = nested_get(values, ("alloy",))
    mounts = nested_get(alloy, ("mounts",))
    assert mounts.get("varlog") is True
    assert mounts.get("dockercontainers") is False
    assert nested_get(alloy, ("securityContext",)).get("runAsUser") == 0
    _assert_bounded_resources(alloy.get("resources") or {}, label="alloy")

    raw_river = str(nested_get(alloy, ("configMap",)).get("content") or "")
    river_cfg = _strip_river_comments(raw_river)
    assert river_cfg.strip(), "alloy.configMap.content must contain active River config"

    for ns in ("slurm", "services", "monitoring", "workload"):
        assert ns in river_cfg, f"Alloy River config must collect namespace {ns!r}"

    assert _extract_river_blocks(river_cfg, "stage.cri"), (
        "Alloy River config must define an active stage.cri block"
    )

    replace_blocks = _extract_river_blocks(river_cfg, "stage.replace")
    assert replace_blocks, "Alloy River config must define an active stage.replace block"
    assert any(
        all(secret_key in blk for secret_key in ("token", "jwt_token", "api_key"))
        for blk in replace_blocks
    ), "stage.replace block must contain redaction regex covering token, jwt_token, and api_key"

    drop_blocks = _extract_river_blocks(river_cfg, "stage.drop")
    assert drop_blocks, "Alloy River config must define active stage.drop block(s)"
    combined_drops = "\n".join(drop_blocks)
    assert "/healthz" in combined_drops and "/metrics" in combined_drops, (
        "stage.drop block(s) must filter both /healthz and /metrics"
    )

    for label in ("namespace", "app", "container", "node"):
        assert label in river_cfg, f"Alloy River config must attach low-cardinality label {label!r}"

    sm_blocks = _extract_river_blocks(river_cfg, "stage.structured_metadata")
    assert sm_blocks and any("pod" in blk for blk in sm_blocks), (
        "Alloy River config must attach 'pod' inside a stage.structured_metadata block"
    )

    label_blocks = _extract_river_blocks(river_cfg, "stage.labels")
    assert not any(re.search(r"\bpod\b", blk) for blk in label_blocks), (
        "'pod' must NOT be promoted to a high-cardinality index label in stage.labels"
    )
    assert not re.search(r'target_label\s*=\s*"pod"', river_cfg), (
        "'pod' must NOT be promoted to an index label via target_label = \"pod\""
    )

    assert LOKI_PUSH_URL in river_cfg, (
        f"Alloy River config must push to {LOKI_PUSH_URL}"
    )


# ---------------------------------------------------------------------------
# AC-3: Grafana Loki Datasource & Traefik v3.7 Redacted JSON Access Logs
# ---------------------------------------------------------------------------


def test_grafana_provisions_loki_datasource(repo_root: Path) -> None:
    """Verify Grafana enables datasource sidecar and provisions Loki as a non-default source.

    Args:
        repo_root: Root directory of the repository.
    """
    values = _load_yaml_mapping(
        repo_root / "k8s" / "monitoring" / "kube-prometheus-stack-values.yaml"
    )
    grafana = nested_get(values, ("grafana",))
    assert nested_get(grafana, ("sidecar", "datasources")).get("enabled") is True, (
        "grafana.sidecar.datasources.enabled must be true"
    )

    additional = grafana.get("additionalDataSources") or []
    loki_ds = next(
        (
            ds
            for ds in additional
            if isinstance(ds, dict) and ds.get("uid") == "loki"
        ),
        None,
    )
    assert loki_ds is not None, (
        "grafana.additionalDataSources must include a datasource with uid='loki'"
    )
    assert loki_ds.get("name") == "Loki"
    assert loki_ds.get("type") == "loki"
    assert loki_ds.get("access") == "proxy"
    assert loki_ds.get("isDefault") is False
    assert loki_ds.get("url") == LOKI_BASE_URL


def test_traefik_v37_redacted_json_access_logs(repo_root: Path) -> None:
    """Verify Portal Traefik sidecar runs >= v3.6.19 (v3.7) with redacted JSON access logs.

    Args:
        repo_root: Root directory of the repository.
    """
    docs = load_yaml_docs(repo_root / "k8s" / "portal-deployment.yaml")
    dep = next(
        (
            d
            for d in docs
            if d.get("kind") == "Deployment"
            and (d.get("metadata") or {}).get("name") == "hpc-portal"
        ),
        None,
    )
    assert dep is not None, "Deployment/hpc-portal not found in k8s/portal-deployment.yaml"

    containers = dep["spec"]["template"]["spec"].get("containers") or []
    traefik = next((c for c in containers if c.get("name") == "traefik"), None)
    assert traefik is not None, "traefik sidecar container not found in Deployment/hpc-portal"

    image = str(traefik.get("image") or "")
    match = _TRAEFIK_TAG_RE.search(image)
    assert match is not None, f"Could not parse Traefik semver from image {image!r}"
    version = (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    assert version >= (3, 6, 19), (
        f"Traefik image must be >= v3.6.19 (v3.7) for query-param redaction, got {image!r}"
    )

    args = traefik.get("args") or []
    assert str(extract_flag_value(args, "--accesslog")).lower() == "true", (
        "Traefik must enable --accesslog=true"
    )
    assert extract_flag_value(args, "--accesslog.format") == "json", (
        "Traefik must set --accesslog.format=json"
    )
    assert extract_flag_value(args, "--accesslog.fields.defaultmode") == "keep", (
        "Traefik must set --accesslog.fields.defaultmode=keep"
    )
    assert extract_flag_value(args, "--accesslog.fields.headers.defaultmode") == "drop", (
        "Traefik must set --accesslog.fields.headers.defaultmode=drop"
    )
    assert extract_flag_value(args, "--accesslog.fields.headers.names.User-Agent") == "keep", (
        "Traefik must set --accesslog.fields.headers.names.User-Agent=keep"
    )
    assert extract_flag_value(args, "--accesslog.fields.queryparameters.defaultmode") == "drop", (
        "Traefik must set --accesslog.fields.queryparameters.defaultmode=drop"
    )

    # Sensitive headers must never be overridden to keep.
    lowered_args = [str(a).lower() for a in args]
    for sensitive in ("authorization", "cookie", "referer"):
        prefix = f"--accesslog.fields.headers.names.{sensitive}"
        assert not any(
            a.startswith(prefix) and a.endswith("=keep") for a in lowered_args
        ), f"Traefik must NOT override sensitive header {sensitive!r} to keep"
