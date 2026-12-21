#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${1:-$(cd "${SCRIPT_DIR}/.." && pwd)}"

echo "Validating WP09-B Wave 2 manifests against repo root: ${REPO_ROOT}"

python3 - "$REPO_ROOT" <<'PYEOF'
import os
import sys

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML (python3-yaml) is required for test-wp09b-wave2.sh", file=sys.stderr)
    sys.exit(1)

repo_root = sys.argv[1]
errors = []

def rel_path(p):
    return os.path.join(repo_root, p)

def load_docs(p):
    full = rel_path(p)
    if not os.path.isfile(full):
        errors.append(f"MISSING FILE: {p}")
        return []
    with open(full, "r", encoding="utf-8") as f:
        try:
            docs = [d for d in yaml.safe_load_all(f) if isinstance(d, dict)]
        except yaml.YAMLError as exc:
            errors.append(f"INVALID YAML in {p}: {exc}")
            return []
    return docs

# 1. Required k8s/litellm/*.yaml files
litellm_files = [
    "k8s/litellm/01-storage.yaml",
    "k8s/litellm/02-postgres.yaml",
    "k8s/litellm/03-configmap.yaml",
    "k8s/litellm/04-deployment.yaml",
]
litellm_docs = {}
for f in litellm_files:
    litellm_docs[f] = load_docs(f)

secret_env_names = {
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "DATABASE_URL",
    "POSTGRES_PASSWORD",
}

def check_pod_spec(label, path, spec):
    if not isinstance(spec, dict):
        errors.append(f"{path}: {label} missing pod spec")
        return
    node_selector = spec.get("nodeSelector") or {}
    if node_selector.get("kubernetes.io/hostname") != "ai-worker1":
        errors.append(
            f"{path}: {label} must pin nodeSelector kubernetes.io/hostname: ai-worker1 "
            f"(got {node_selector.get('kubernetes.io/hostname')!r})"
        )
    for container_group in ("initContainers", "containers"):
        for c in spec.get(container_group) or []:
            cname = c.get("name", "<unnamed>")
            for env in c.get("env") or []:
                ename = env.get("name", "")
                if ename in secret_env_names:
                    if "value" in env and env["value"] not in (None, ""):
                        errors.append(
                            f"{path}: {label}/{cname} sets plaintext value for secret env {ename}"
                        )
                    value_from = env.get("valueFrom") or {}
                    if "secretKeyRef" not in value_from:
                        errors.append(
                            f"{path}: {label}/{cname} env {ename} must use valueFrom.secretKeyRef"
                        )

# 2. litellm-postgres StatefulSet check
pg_found = False
for doc in litellm_docs.get("k8s/litellm/02-postgres.yaml", []):
    if doc.get("kind") == "StatefulSet" and (doc.get("metadata") or {}).get("name") == "litellm-postgres":
        pg_found = True
        pod_spec = (((doc.get("spec") or {}).get("template") or {}).get("spec"))
        check_pod_spec("StatefulSet/litellm-postgres", "k8s/litellm/02-postgres.yaml", pod_spec)
if litellm_docs.get("k8s/litellm/02-postgres.yaml") and not pg_found:
    errors.append("k8s/litellm/02-postgres.yaml: StatefulSet/litellm-postgres not found")

# 3. litellm Deployment check
dep_found = False
for doc in litellm_docs.get("k8s/litellm/04-deployment.yaml", []):
    if doc.get("kind") == "Deployment" and (doc.get("metadata") or {}).get("name") == "litellm":
        dep_found = True
        pod_spec = (((doc.get("spec") or {}).get("template") or {}).get("spec"))
        check_pod_spec("Deployment/litellm", "k8s/litellm/04-deployment.yaml", pod_spec)
if litellm_docs.get("k8s/litellm/04-deployment.yaml") and not dep_found:
    errors.append("k8s/litellm/04-deployment.yaml: Deployment/litellm not found")

# 4. k8s/litellm/03-configmap.yaml model routing check
cm_docs = litellm_docs.get("k8s/litellm/03-configmap.yaml", [])
expected_routes = {
    "Qwen/Qwen3.5-0.8B": "vllm-service.services.svc.cluster.local:8000/v1",
    "Qwen/Qwen3.8-27B-FP8": "vllm-smart-service.services.svc.cluster.local:8001/v1",
}
if cm_docs:
    raw_cfg = None
    for doc in cm_docs:
        if doc.get("kind") == "ConfigMap":
            data = doc.get("data") or {}
            if "config.yaml" in data:
                raw_cfg = data["config.yaml"]
                break
    if not raw_cfg:
        errors.append("k8s/litellm/03-configmap.yaml: missing ConfigMap data['config.yaml']")
    else:
        try:
            cfg = yaml.safe_load(raw_cfg) or {}
        except yaml.YAMLError as exc:
            errors.append(f"k8s/litellm/03-configmap.yaml: invalid embedded config.yaml: {exc}")
            cfg = {}
        model_list = cfg.get("model_list") or []
        found_routes = {}
        for entry in model_list:
            mname = entry.get("model_name")
            params = entry.get("litellm_params") or {}
            found_routes[mname] = str(params.get("api_base", ""))
        for model_name, expected_sub in expected_routes.items():
            actual = found_routes.get(model_name, "")
            if expected_sub not in actual:
                errors.append(
                    f"k8s/litellm/03-configmap.yaml: model {model_name} must route to "
                    f"*{expected_sub}* (got {actual!r})"
                )

# 5. NetworkPolicies check
def check_netpol(path, expected_ports, expected_pod_label_substrs):
    docs = load_docs(path)
    if not docs:
        return
    np_docs = [d for d in docs if d.get("kind") == "NetworkPolicy"]
    if not np_docs:
        errors.append(f"{path}: no NetworkPolicy document found")
        return
    text_blob = yaml.safe_dump(np_docs)
    for substr in expected_pod_label_substrs:
        if substr not in text_blob:
            errors.append(f"{path}: missing expected podSelector/label {substr!r}")
    found_ports = set()
    for np in np_docs:
        for rule in (np.get("spec") or {}).get("ingress") or []:
            for p in rule.get("ports") or []:
                found_ports.add(str(p.get("port")))
    for ep in expected_ports:
        if str(ep) not in found_ports:
            errors.append(f"{path}: missing ingress TCP port {ep} (found {sorted(found_ports)})")

check_netpol(
    "k8s/network-policies/allow-litellm-postgres-only.yaml",
    ["5432"],
    ["litellm-postgres", "litellm"],
)
check_netpol(
    "k8s/network-policies/allow-vllm-internal.yaml",
    ["8000", "8001"],
    ["vllm", "litellm", "hpc-portal"],
)
check_netpol(
    "k8s/network-policies/allow-litellm-portal-only.yaml",
    ["4000"],
    ["litellm", "hpc-portal"],
)

# 6. Traefik security ConfigMap check
traefik_path = "k8s/traefik-security-configmap.yaml"
traefik_docs = load_docs(traefik_path)
if traefik_docs:
    sec_raw = None
    for doc in traefik_docs:
        if doc.get("kind") == "ConfigMap":
            data = doc.get("data") or {}
            if "security.yaml" in data:
                sec_raw = data["security.yaml"]
                break
    if not sec_raw:
        errors.append(f"{traefik_path}: missing ConfigMap data['security.yaml']")
    else:
        try:
            sec = yaml.safe_load(sec_raw) or {}
        except yaml.YAMLError as exc:
            errors.append(f"{traefik_path}: invalid embedded security.yaml: {exc}")
            sec = {}
        http_sec = sec.get("http") or {}
        services = http_sec.get("services") or {}
        routers = http_sec.get("routers") or {}
        middlewares = http_sec.get("middlewares") or {}

        # vllm-backend -> http://litellm-service.services.svc.cluster.local:4000
        servers = (((services.get("vllm-backend") or {}).get("loadBalancer") or {}).get("servers")) or []
        urls = [str(s.get("url", "")) for s in servers]
        expected_backend = "http://litellm-service.services.svc.cluster.local:4000"
        if expected_backend not in urls:
            errors.append(
                f"{traefik_path}: vllm-backend must point to {expected_backend} (got {urls})"
            )

        # vllm-api rule strictly PathPrefix(`/v1`)
        vllm_router = routers.get("vllm-api") or {}
        vllm_rule = str(vllm_router.get("rule", "")).strip()
        if vllm_rule != "PathPrefix(`/v1`)":
            errors.append(
                f"{traefik_path}: vllm-api rule must be strictly PathPrefix(`/v1`) (got {vllm_rule!r})"
            )

        # No vllm-forwardauth or vllm-strip-user-header anywhere in middlewares or vllm-api
        vllm_mws = vllm_router.get("middlewares") or []
        for forbidden in ("vllm-forwardauth", "vllm-strip-user-header"):
            if forbidden in middlewares:
                errors.append(f"{traefik_path}: forbidden middleware {forbidden} still defined")
            if forbidden in vllm_mws:
                errors.append(f"{traefik_path}: vllm-api router still references forbidden middleware {forbidden}")

        # vllm-ratelimit must NOT use requestHeaderName: "Authorization" and MUST use ipStrategy
        rl = ((middlewares.get("vllm-ratelimit") or {}).get("rateLimit")) or {}
        sc = rl.get("sourceCriterion") or {}
        req_hdr = sc.get("requestHeaderName")
        if req_hdr is not None and str(req_hdr).strip().lower() == "authorization":
            errors.append(
                f"{traefik_path}: vllm-ratelimit must NOT use requestHeaderName: Authorization"
            )
        if "ipStrategy" not in sc:
            errors.append(
                f"{traefik_path}: vllm-ratelimit.rateLimit.sourceCriterion must define ipStrategy"
            )

if errors:
    print("WP09-B Wave 2 validation FAILED:", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    sys.exit(1)

print("All WP09-B Wave 2 structural manifest checks PASSED.")
PYEOF

# Optional kubeconform validation when installed
if command -v kubeconform >/dev/null 2>&1; then
    manifest_list=(
        "${REPO_ROOT}/k8s/litellm/01-storage.yaml"
        "${REPO_ROOT}/k8s/litellm/02-postgres.yaml"
        "${REPO_ROOT}/k8s/litellm/03-configmap.yaml"
        "${REPO_ROOT}/k8s/litellm/04-deployment.yaml"
        "${REPO_ROOT}/k8s/network-policies/allow-litellm-postgres-only.yaml"
        "${REPO_ROOT}/k8s/network-policies/allow-vllm-internal.yaml"
        "${REPO_ROOT}/k8s/network-policies/allow-litellm-portal-only.yaml"
        "${REPO_ROOT}/k8s/traefik-security-configmap.yaml"
    )
    echo "Running kubeconform -strict -summary..."
    kubeconform -strict -summary "${manifest_list[@]}"
else
    echo "NOTE: kubeconform not installed; skipping schema validation."
fi
