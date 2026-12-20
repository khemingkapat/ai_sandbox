#!/usr/bin/env bash
set -euo pipefail

# Gate C offline Stage 1 validator for WP09-B Wave 1 (Dual-Model vLLM on L40).
# Usage: scripts/test-wp09b-wave1.sh [path/to/vllm-deployment.yaml]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
MANIFEST="${1:-${REPO_ROOT}/k8s/vllm-deployment.yaml}"

if [[ ! -f "${MANIFEST}" ]]; then
  echo "FAIL: manifest not found: ${MANIFEST}" >&2
  exit 1
fi

echo "==> Validating WP09-B Wave 1 manifest: ${MANIFEST}"

python3 - "${MANIFEST}" <<'PY'
import re
import sys
from decimal import Decimal
import yaml

manifest_path = sys.argv[1]

with open(manifest_path, "r", encoding="utf-8") as fh:
    docs = [d for d in yaml.safe_load_all(fh) if d is not None]

errors = []

def fail(msg):
    errors.append(msg)

def parse_k8s_memory_gi(val):
    if val is None:
        return None
    s = str(val).strip()
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|K|M|G|T)?", s)
    if not m:
        return None
    num = Decimal(m.group(1))
    unit = m.group(2) or ""
    factors = {
        "": Decimal(1) / Decimal(1024 ** 3),
        "Ki": Decimal(1) / Decimal(1024 ** 2),
        "Mi": Decimal(1) / Decimal(1024),
        "Gi": Decimal(1),
        "Ti": Decimal(1024),
        "K": Decimal(1000) / Decimal(1024 ** 3),
        "M": Decimal(1000 ** 2) / Decimal(1024 ** 3),
        "G": Decimal(1000 ** 3) / Decimal(1024 ** 3),
        "T": Decimal(1000 ** 4) / Decimal(1024 ** 3),
    }
    return num * factors[unit]

def extract_flag_value(args, flag):
    if not args:
        return None
    args = [str(a) for a in args]
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None

def has_exact_toleration(tolerations, key, operator, value, effect):
    for t in tolerations or []:
        if (
            t.get("key") == key
            and t.get("operator") == operator
            and t.get("value") == value
            and t.get("effect") == effect
        ):
            return True
    return False

deployments = {}
services = {}

for doc in docs:
    kind = doc.get("kind")
    meta = doc.get("metadata") or {}
    name = meta.get("name")
    ns = meta.get("namespace")
    if kind == "Deployment":
        if ns != "services":
            fail(f"Deployment '{name}' must be in namespace 'services', got '{ns}'")
        deployments[name] = doc
    elif kind == "Service":
        if ns == "services":
            services[name] = doc

expected_deployments = {"vllm-smart", "vllm-fast"}
actual_deployments = set(deployments.keys())
if actual_deployments != expected_deployments:
    fail(
        f"Expected exactly 2 Deployments {sorted(expected_deployments)} in namespace 'services', "
        f"got {sorted(actual_deployments)}"
    )

total_gpu_util = Decimal("0")
total_mem_req_gi = Decimal("0")
total_mem_lim_gi = Decimal("0")
min_shm_gi = {"vllm-smart": Decimal("2"), "vllm-fast": Decimal("1")}

for name in sorted(expected_deployments & actual_deployments):
    dep = deployments[name]
    spec = dep.get("spec") or {}
    strategy_type = (spec.get("strategy") or {}).get("type")
    if strategy_type != "Recreate":
        fail(f"Deployment '{name}' must have strategy.type == 'Recreate', got '{strategy_type}'")

    pod_spec = ((spec.get("template") or {}).get("spec")) or {}
    node_sel = pod_spec.get("nodeSelector") or {}
    if node_sel.get("kubernetes.io/hostname") != "ai-sandbox-gpu-vm":
        fail(
            f"Deployment '{name}' must pin nodeSelector['kubernetes.io/hostname'] == "
            f"'ai-sandbox-gpu-vm', got '{node_sel.get('kubernetes.io/hostname')}'"
        )

    if not has_exact_toleration(
        pod_spec.get("tolerations"),
        "slinky.slurm.net/managed-node",
        "Equal",
        "slurm-bridge-scheduler",
        "NoExecute",
    ):
        fail(
            f"Deployment '{name}' missing exact toleration "
            "key=slinky.slurm.net/managed-node, operator=Equal, "
            "value=slurm-bridge-scheduler, effect=NoExecute"
        )

    containers = pod_spec.get("containers") or []
    if not containers:
        fail(f"Deployment '{name}' has no containers")
        continue
    c = containers[0]

    image = c.get("image")
    if image != "vllm/vllm-openai:v0.35.0":
        fail(f"Deployment '{name}' must use image 'vllm/vllm-openai:v0.35.0', got '{image}'")

    # HF_HUB_OFFLINE=1
    env_map = {e.get("name"): str(e.get("value", "")) for e in (c.get("env") or [])}
    if env_map.get("HF_HUB_OFFLINE") != "1":
        fail(f"Deployment '{name}' must set env HF_HUB_OFFLINE='1', got '{env_map.get('HF_HUB_OFFLINE')}'")

    # Volume checks
    volumes = {v.get("name"): v for v in (pod_spec.get("volumes") or [])}
    mounts = c.get("volumeMounts") or []

    # RO hostPath /mnt/storage/models/huggingface
    hf_mount_ok = False
    for m in mounts:
        v = volumes.get(m.get("name")) or {}
        hp = v.get("hostPath") or {}
        if hp.get("path") == "/mnt/storage/models/huggingface":
            if m.get("readOnly") is True:
                hf_mount_ok = True
            else:
                fail(f"Deployment '{name}' mounts /mnt/storage/models/huggingface without readOnly: true")
    if not hf_mount_ok:
        fail(f"Deployment '{name}' must mount hostPath /mnt/storage/models/huggingface with readOnly: true")

    # Separate emptyDir(medium: Memory) /dev/shm volume with sizeLimit
    shm_ok = False
    for m in mounts:
        if m.get("mountPath") == "/dev/shm":
            v = volumes.get(m.get("name")) or {}
            ed = v.get("emptyDir")
            if not isinstance(ed, dict):
                fail(f"Deployment '{name}' /dev/shm volume must be emptyDir")
            elif ed.get("medium") != "Memory":
                fail(f"Deployment '{name}' /dev/shm emptyDir.medium must be 'Memory', got '{ed.get('medium')}'")
            else:
                size_limit = ed.get("sizeLimit")
                size_gi = parse_k8s_memory_gi(size_limit)
                if size_gi is None:
                    fail(f"Deployment '{name}' /dev/shm emptyDir.sizeLimit missing or unparseable: '{size_limit}'")
                elif size_gi < min_shm_gi[name]:
                    fail(
                        f"Deployment '{name}' /dev/shm sizeLimit ({size_limit}) must be >= {min_shm_gi[name]}Gi"
                    )
                else:
                    shm_ok = True
    if not shm_ok:
        fail(f"Deployment '{name}' must mount a /dev/shm emptyDir(medium: Memory) volume with valid sizeLimit")

    # --gpu-memory-utilization
    raw_util = extract_flag_value(list(c.get("command") or []) + list(c.get("args") or []), "--gpu-memory-utilization")
    if raw_util is None:
        fail(f"Deployment '{name}' missing --gpu-memory-utilization flag")
    else:
        try:
            total_gpu_util += Decimal(raw_util)
        except Exception:
            fail(f"Deployment '{name}' has invalid --gpu-memory-utilization value: '{raw_util}'")

    # Memory requests & limits
    resources = c.get("resources") or {}
    req_mem = (resources.get("requests") or {}).get("memory")
    lim_mem = (resources.get("limits") or {}).get("memory")
    req_gi = parse_k8s_memory_gi(req_mem)
    lim_gi = parse_k8s_memory_gi(lim_mem)
    if req_gi is None:
        fail(f"Deployment '{name}' missing or invalid resources.requests.memory: '{req_mem}'")
    else:
        total_mem_req_gi += req_gi
    if lim_gi is None:
        fail(f"Deployment '{name}' missing or invalid resources.limits.memory: '{lim_mem}'")
    else:
        total_mem_lim_gi += lim_gi

    # Serialized startup initContainer on vllm-fast
    if name == "vllm-fast":
        init_containers = pod_spec.get("initContainers") or []
        target_ref = "vllm-smart-service.services.svc.cluster.local:8001/health"
        found_wait = False
        for ic in init_containers:
            blob = " ".join(
                [str(x) for x in (ic.get("command") or [])]
                + [str(x) for x in (ic.get("args") or [])]
                + [str(e.get("value", "")) for e in (ic.get("env") or [])]
            )
            if target_ref in blob:
                found_wait = True
                break
        if not found_wait:
            fail(f"Deployment 'vllm-fast' must have an initContainer referencing '{target_ref}'")

# Cross-deployment totals (only evaluate when both Deployments exist)
if expected_deployments.issubset(actual_deployments):
    if total_gpu_util > Decimal("0.90"):
        fail(f"Sum of --gpu-memory-utilization ({total_gpu_util}) exceeds 0.90")
    if total_mem_req_gi > Decimal("24"):
        fail(f"Sum of resources.requests.memory ({total_mem_req_gi}Gi) exceeds 24Gi")
    if total_mem_lim_gi > Decimal("28"):
        fail(f"Sum of resources.limits.memory ({total_mem_lim_gi}Gi) exceeds 28Gi")

# Service checks
def check_service(svc_name, expected_port, target_dep_name):
    svc = services.get(svc_name)
    if not svc:
        fail(f"Missing Service '{svc_name}' in namespace 'services'")
        return
    spec = svc.get("spec") or {}
    ports = [p.get("port") for p in (spec.get("ports") or [])]
    if expected_port not in ports:
        fail(f"Service '{svc_name}' must expose port {expected_port}, got {ports}")
    selector = spec.get("selector") or {}
    if not selector:
        fail(f"Service '{svc_name}' has empty selector")
        return
    dep = deployments.get(target_dep_name)
    if dep:
        pod_labels = (((dep.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
        for k, v in selector.items():
            if pod_labels.get(k) != v:
                fail(
                    f"Service '{svc_name}' selector {k}={v} does not match "
                    f"Deployment '{target_dep_name}' pod label {k}={pod_labels.get(k)}"
                )

check_service("vllm-service", 8000, "vllm-fast")
check_service("vllm-smart-service", 8001, "vllm-smart")

if errors:
    print(f"FAIL: {len(errors)} WP09-B Wave 1 invariant violation(s):", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    sys.exit(1)

print(
    f"PASS: WP09-B Wave 1 invariants OK "
    f"(gpu_util_sum={total_gpu_util}, mem_req_sum={total_mem_req_gi}Gi, mem_lim_sum={total_mem_lim_gi}Gi)"
)
PY

if command -v kubeconform >/dev/null 2>&1; then
  echo "==> Running kubeconform on ${MANIFEST}"
  kubeconform -strict -summary "${MANIFEST}"
else
  echo "==> kubeconform not installed in PATH; skipping schema validation"
fi
