#!/usr/bin/env bash
# ==============================================================================
# test-verify-dual-gpu-split.sh
# Offline mocked test suite for scripts/verify-dual-gpu-split.sh and
# scripts/verify-ci-hardware.sh (ADR 0008 Dual-GPU Split-Responsibility Provenance).
# ==============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_PROBE="${REPO_ROOT}/scripts/verify-dual-gpu-split.sh"
TARGET_CI="${REPO_ROOT}/scripts/verify-ci-hardware.sh"

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

MOCK_BIN="${TMP_DIR}/bin"
MOCK_STATE="${TMP_DIR}/state"
mkdir -p "$MOCK_BIN" "$MOCK_STATE"

# Fast deterministic timing overrides for offline tests
export DUAL_GPU_HOLD_SEC=1
export DUAL_GPU_POLL_SEC=0
export DUAL_GPU_PENDING_CHECKS=2
export DUAL_GPU_MAX_LATENCY_SEC=5
export DUAL_GPU_BURST_COUNT=4

# ------------------------------------------------------------------------------
# Create mock kubectl (Python 3) supporting get (json/jsonpath/no-headers) & exec
# ------------------------------------------------------------------------------
cat > "${MOCK_BIN}/kubectl" <<'PYEOF'
#!/usr/bin/env python3
import http.server
import json
import os
import re
import socketserver
import sys
import threading

SCENARIO = os.environ.get("MOCK_SCENARIO", "happy")
STATE_DIR = os.environ["MOCK_STATE_DIR"]
TRACE_FILE = os.environ.get("MOCK_TRACE_FILE", os.path.join(STATE_DIR, "trace.log"))
INFERENCE_GPUS = os.environ.get("MOCK_INFERENCE_GPUS", "4")
COMPUTE_GPUS = os.environ.get("MOCK_COMPUTE_GPUS", "1")


def trace(msg: str) -> None:
    with open(TRACE_FILE, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def load_jobs() -> dict:
    p = os.path.join(STATE_DIR, "jobs.json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"next_id": 101, "jobs": {}}


def save_jobs(data: dict) -> None:
    p = os.path.join(STATE_DIR, "jobs.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f)


def build_resources() -> dict:
    vllm_node = "ai-sandbox-gpu02" if SCENARIO == "vllm_on_gpu02" else "ai-sandbox-gpu-vm"
    compute_plugin_node = "ai-sandbox-gpu-vm" if SCENARIO == "plugin_on_wrong_node" else "ai-sandbox-gpu02"
    slurmd_mem_limit = "8Gi" if SCENARIO == "missing_12gi_limit" else "12Gi"

    nodes = [
        {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {
                "name": "ai-control",
                "labels": {"kubernetes.io/hostname": "ai-control"},
            },
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {"cpu": "8", "memory": "16Gi"},
                "capacity": {"cpu": "8", "memory": "16Gi"},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {
                "name": "ai-sandbox-gpu-vm",
                "labels": {
                    "accelerator": "nvidia-gpu",
                    "gpu-role": "inference",
                    "gpu-model": "l40",
                    "kubernetes.io/hostname": "ai-sandbox-gpu-vm",
                },
            },
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {"nvidia.com/gpu": str(INFERENCE_GPUS), "cpu": "16", "memory": "64Gi"},
                "capacity": {"nvidia.com/gpu": str(INFERENCE_GPUS), "cpu": "16", "memory": "64Gi"},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {
                "name": "ai-sandbox-gpu02",
                "labels": {
                    "accelerator": "nvidia-gpu",
                    "gpu-role": "compute",
                    "gpu-model": "rtx3060ti",
                    "kubernetes.io/hostname": "ai-sandbox-gpu02",
                },
            },
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {"nvidia.com/gpu": str(COMPUTE_GPUS), "cpu": "8", "memory": "15Gi"},
                "capacity": {"nvidia.com/gpu": str(COMPUTE_GPUS), "cpu": "8", "memory": "15Gi"},
            },
        },
    ]

    pods = [
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "nvidia-device-plugin-ds-abcde",
                "namespace": "kube-system",
                "labels": {"name": "nvidia-device-plugin-ds"},
            },
            "spec": {"nodeName": "ai-sandbox-gpu-vm", "containers": [{"name": "nvidia-device-plugin-ctr"}]},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"name": "nvidia-device-plugin-ctr", "ready": True}],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "nvidia-device-plugin-compute-ds-fghij",
                "namespace": "kube-system",
                "labels": {"name": "nvidia-device-plugin-compute-ds"},
            },
            "spec": {"nodeName": compute_plugin_node, "containers": [{"name": "nvidia-device-plugin-ctr"}]},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"name": "nvidia-device-plugin-ctr", "ready": True}],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "mariadb-0",
                "namespace": "slurm",
                "labels": {"app.kubernetes.io/name": "mariadb-0"},
            },
            "spec": {"nodeName": "ai-control", "containers": [{"name": "mariadb"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "mariadb", "ready": True}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "slurm-controller-0",
                "namespace": "slurm",
                "labels": {"app.kubernetes.io/name": "slurm-controller-0"},
            },
            "spec": {"nodeName": "ai-control", "containers": [{"name": "slurmctld"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "slurmctld", "ready": True}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "slurm-worker-slurmd-gpu-0",
                "namespace": "slurm",
                "labels": {"app.kubernetes.io/name": "slurmd"},
            },
            "spec": {
                "nodeName": "ai-sandbox-gpu02",
                "containers": [
                    {
                        "name": "slurmd",
                        "resources": {"limits": {"memory": slurmd_mem_limit, "nvidia.com/gpu": "1"}},
                    },
                    {"name": "logfile", "resources": {}},
                ],
            },
            "status": {
                "phase": "Running",
                "containerStatuses": [
                    {"name": "slurmd", "ready": True},
                    {"name": "logfile", "ready": True},
                ],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "vllm-fast-7d8f9c-xyz",
                "namespace": "services",
                "labels": {"app.kubernetes.io/name": "vllm-fast"},
            },
            "spec": {"nodeName": vllm_node, "containers": [{"name": "vllm-fast"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "vllm-fast", "ready": True}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "vllm-smart-7d8f9c-abc",
                "namespace": "services",
                "labels": {"app.kubernetes.io/name": "vllm-smart"},
            },
            "spec": {"nodeName": vllm_node, "containers": [{"name": "vllm-smart"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "vllm-smart", "ready": True}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "mlflow-postgres-0",
                "namespace": "services",
                "labels": {"app.kubernetes.io/name": "mlflow-postgres-0"},
            },
            "spec": {"nodeName": "ai-control", "containers": [{"name": "postgres"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "postgres", "ready": True}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "hpc-portal-6b7c8d-12345",
                "namespace": "services",
                "labels": {"app.kubernetes.io/name": "hpc-portal"},
            },
            "spec": {"nodeName": "ai-control", "containers": [{"name": "portal"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "portal", "ready": True}]},
        },
    ]

    daemonsets = [
        {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": "nvidia-device-plugin-daemonset", "namespace": "kube-system"},
            "spec": {"template": {"spec": {"nodeSelector": {"gpu-model": "l40"}}}},
            "status": {"desiredNumberScheduled": 1, "numberReady": 1},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": "nvidia-device-plugin-compute", "namespace": "kube-system"},
            "spec": {"template": {"spec": {"nodeSelector": {"gpu-model": "rtx3060ti"}}}},
            "status": {"desiredNumberScheduled": 1, "numberReady": 1},
        },
    ]

    deployments = [
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "vllm-fast", "namespace": "services"},
            "spec": {
                "replicas": 1,
                "template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": vllm_node}}},
            },
            "status": {"replicas": 1, "readyReplicas": 1},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "vllm-smart", "namespace": "services"},
            "spec": {
                "replicas": 1,
                "template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": vllm_node}}},
            },
            "status": {"replicas": 1, "readyReplicas": 1},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "hpc-portal", "namespace": "services"},
            "spec": {"replicas": 1, "template": {"spec": {}}},
            "status": {"replicas": 1, "readyReplicas": 1},
        },
    ]

    namespaces = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "kube-system"}},
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "slurm"}},
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "services"}},
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "workload"}},
    ]

    return {
        "node": nodes,
        "pod": pods,
        "daemonset": daemonsets,
        "deployment": deployments,
        "namespace": namespaces,
    }


def norm_kind(k: str) -> str:
    k = k.lower()
    mapping = {
        "nodes": "node", "no": "node", "node": "node",
        "pods": "pod", "po": "pod", "pod": "pod",
        "daemonsets": "daemonset", "daemonset": "daemonset", "ds": "daemonset",
        "deployments": "deployment", "deployment": "deployment", "deploy": "deployment",
        "namespaces": "namespace", "namespace": "namespace", "ns": "namespace",
    }
    return mapping.get(k, k)


def parse_selector(sel: str) -> list:
    if not sel:
        return []
    preds = []
    for part in sel.split(","):
        if "!=" in part:
            k, v = part.split("!=", 1)
            preds.append((k.strip(), "!=", v.strip()))
        elif "=" in part:
            k, v = part.split("=", 1)
            preds.append((k.strip(), "=", v.strip()))
    return preds


def match_labels(obj: dict, preds: list) -> bool:
    labels = obj.get("metadata", {}).get("labels", {})
    for k, op, v in preds:
        actual = labels.get(k)
        if op == "=" and actual != v:
            return False
        if op == "!=" and actual == v:
            return False
    return True


def split_path_tokens(expr: str) -> list:
    tokens = []
    cur = ""
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch == "\\" and i + 1 < len(expr):
            cur += expr[i + 1]
            i += 2
        elif ch == ".":
            if cur:
                tokens.append(cur)
                cur = ""
            i += 1
        elif ch == "[":
            if cur:
                tokens.append(cur)
                cur = ""
            end = expr.find("]", i)
            if end == -1:
                cur += expr[i:]
                break
            tokens.append(expr[i : end + 1])
            i = end + 1
        else:
            cur += ch
            i += 1
    if cur:
        tokens.append(cur)
    return tokens


def eval_path(obj, expr: str):
    expr = expr.strip()
    if expr.startswith("{") and expr.endswith("}"):
        expr = expr[1:-1]
    if expr == "" or expr == "@":
        return [obj]
    if expr.startswith("@."):
        expr = expr[2:]
    elif expr.startswith("."):
        expr = expr[1:]
    tokens = split_path_tokens(expr)
    cur = [obj]
    for tok in tokens:
        nxt = []
        if tok.startswith("[") and tok.endswith("]"):
            inner = tok[1:-1]
            if inner == "*":
                for item in cur:
                    if isinstance(item, list):
                        nxt.extend(item)
            elif inner.startswith("?(@."):
                # Simple filter ?(@.key=="val") or ?(@.key=='val')
                m = re.match(r'\?\(@\.([^=]+)==["\']([^"\']+)["\']\)', inner)
                if m:
                    fk, fv = m.group(1), m.group(2)
                    for item in cur:
                        if isinstance(item, list):
                            for elem in item:
                                if isinstance(elem, dict) and str(elem.get(fk, "")) == fv:
                                    nxt.append(elem)
            elif inner.isdigit():
                idx = int(inner)
                for item in cur:
                    if isinstance(item, list) and idx < len(item):
                        nxt.append(item[idx])
            else:
                key = inner.strip("'\"")
                for item in cur:
                    if isinstance(item, dict) and key in item:
                        nxt.append(item[key])
        else:
            for item in cur:
                if isinstance(item, dict) and tok in item:
                    nxt.append(item[tok])
        cur = nxt
    return cur


def eval_jsonpath(obj, jp: str) -> str:
    if jp.startswith("jsonpath="):
        jp = jp[len("jsonpath="):]
    # Handle {range .items[*]}...{end}
    range_m = re.search(r"\{range\s+([^}]+)\}(.*?)\{end\}", jp, re.DOTALL)
    if range_m:
        prefix = jp[: range_m.start()]
        r_expr = range_m.group(1)
        body = range_m.group(2)
        suffix = jp[range_m.end() :]
        items = eval_path(obj, r_expr)
        out = eval_jsonpath(obj, prefix) if prefix else ""
        for it in items:
            out += eval_jsonpath(it, body)
        if suffix:
            out += eval_jsonpath(obj, suffix)
        return out

    # Replace {...} tokens
    def repl(m):
        inner = m.group(1)
        if inner == r"\n":
            return "\n"
        if inner == r"\t":
            return "\t"
        if inner.startswith('"') and inner.endswith('"'):
            return inner[1:-1].replace(r"\n", "\n").replace(r"\t", "\t")
        vals = eval_path(obj, inner)
        if not vals:
            return ""
        parts = []
        for v in vals:
            if isinstance(v, (dict, list)):
                parts.append(json.dumps(v))
            elif isinstance(v, bool):
                parts.append("true" if v else "false")
            else:
                parts.append(str(v))
        return " ".join(parts)

    return re.sub(r"\{([^}]+)\}", repl, jp)


def handle_get(args: list) -> int:
    ns = None
    all_ns = False
    selector = ""
    output = ""
    no_headers = False
    positional = []

    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-n", "--namespace") and i + 1 < len(args):
            ns = args[i + 1]
            i += 2
        elif a in ("-A", "--all-namespaces"):
            all_ns = True
            i += 1
        elif a in ("-l", "--selector") and i + 1 < len(args):
            selector = args[i + 1]
            i += 2
        elif a.startswith("-l") and len(a) > 2:
            selector = a[2:]
            i += 1
        elif a in ("-o", "--output") and i + 1 < len(args):
            output = args[i + 1]
            i += 2
        elif a.startswith("-o"):
            output = a[2:]
            i += 1
        elif a == "--no-headers":
            no_headers = True
            i += 1
        elif a == "--ignore-not-found":
            i += 1
        elif a.startswith("-"):
            i += 1
        else:
            positional.append(a)
            i += 1

    if not positional:
        return 1

    res_arg = positional[0]
    res_name = positional[1] if len(positional) > 1 else None
    if "/" in res_arg and not res_name:
        res_kind, res_name = res_arg.split("/", 1)
    else:
        res_kind = res_arg

    kind = norm_kind(res_kind)
    resources = build_resources().get(kind, [])

    # Filter by namespace if applicable (ignore namespace mismatch for hpc-portal if not specified)
    if ns and not all_ns and kind not in ("node", "namespace"):
        if res_name == "hpc-portal":
            pass
        else:
            resources = [r for r in resources if r["metadata"].get("namespace") == ns]

    if res_name:
        matches = [r for r in resources if r["metadata"]["name"] == res_name]
        if not matches:
            sys.stderr.write(f"Error from server (NotFound): {kind}s \"{res_name}\" not found\n")
            return 1
        target = matches[0]
        items = matches
    else:
        preds = parse_selector(selector)
        items = [r for r in resources if match_labels(r, preds)]
        target = {"apiVersion": "v1", "kind": "List", "items": items}

    if output == "json":
        print(json.dumps(target))
        return 0
    if output.startswith("jsonpath="):
        print(eval_jsonpath(target, output), end="")
        return 0
    if output == "name":
        for it in items:
            print(f"{kind}/{it['metadata']['name']}")
        return 0

    # Table output
    if not no_headers:
        print("NAME\tSTATUS\tREADY")
    for it in items:
        name = it["metadata"]["name"]
        if kind == "node":
            conds = it["status"].get("conditions", [])
            ready = "Ready" if any(c["type"] == "Ready" and c["status"] == "True" for c in conds) else "NotReady"
            print(f"{name}\t{ready}\tcontrol-plane")
        elif kind == "pod":
            phase = it["status"]["phase"]
            cs = it["status"].get("containerStatuses", [])
            r_cnt = sum(1 for c in cs if c.get("ready"))
            node_n = it["spec"].get("nodeName", "")
            if output == "wide":
                print(f"{name}\t{r_cnt}/{len(cs)}\t{phase}\t0\t1m\t10.0.0.1\t{node_n}")
            else:
                print(f"{name}\t{r_cnt}/{len(cs)}\t{phase}\t0\t1m")
        elif kind == "deployment":
            r = it["status"].get("readyReplicas", 0)
            t = it["status"].get("replicas", 0)
            print(f"{name}\t{r}/{t}\t{r}\t{r}\t1m")
        elif kind == "daemonset":
            d = it["status"].get("desiredNumberScheduled", 0)
            r = it["status"].get("numberReady", 0)
            print(f"{name}\t{d}\t{r}\t{r}")
        else:
            print(name)
    return 0


def handle_exec(args: list) -> int:
    if "--" not in args:
        return 1
    idx = args.index("--")
    meta = args[:idx]
    cmd_args = args[idx + 1 :]
    cmd_str = " ".join(cmd_args)
    meta_str = " ".join(meta)

    # 1. vllm pod (-c vllm) -> GPU UUID query
    if "vllm" in meta_str and "hpc-portal" not in meta_str:
        print("GPU-11111111-1111-1111-1111-111111111111, NVIDIA L40")
        return 0

    # 2. slurm-controller-0 (-c slurmctld) -> sinfo / sbatch / squeue / scancel
    if "slurm-controller-0" in meta_str or "slurmctld" in meta_str:
        if "sinfo" in cmd_str:
            if "%N|%G" in cmd_str:
                print("slurmd-gpu-0|gpu:1")
            else:
                print("batch-gpu* up 1:00:00 1 idle slurmd-gpu-0")
            return 0

        if "sbatch" in cmd_str:
            jobs = load_jobs()
            jid = str(jobs["next_id"])
            jobs["next_id"] += 1

            # Detect Job #1 vs Job #2 by output path
            m_out = re.search(r"--output[=\s]+(\S+)", cmd_str)
            out_path = m_out.group(1) if m_out else "/dev/null"

            if out_path != "/dev/null":
                # Job #1
                jobs["jobs"][jid] = {"state": "RUNNING", "reason": "None", "node": "slurmd-gpu-0"}
                scratch_dir = os.path.join(STATE_DIR, "scratch")
                os.makedirs(scratch_dir, exist_ok=True)
                local_out = os.path.join(scratch_dir, os.path.basename(out_path))
                uuid_line = (
                    "GPU-11111111-1111-1111-1111-111111111111, NVIDIA L40"
                    if SCENARIO == "same_uuid_collision"
                    else "GPU-22222222-2222-2222-2222-222222222222, NVIDIA GeForce RTX 3060 Ti"
                )
                with open(local_out, "w", encoding="utf-8") as f:
                    f.write(uuid_line + "\n")
            else:
                # Job #2
                if SCENARIO == "job2_spills_running":
                    jobs["jobs"][jid] = {"state": "RUNNING", "reason": "None", "node": "slurmd-gpu-0"}
                elif SCENARIO == "job2_transient_none_reason":
                    jobs["jobs"][jid] = {"state": "PENDING", "reason": "None", "node": "", "none_polls_left": 2}
                else:
                    jobs["jobs"][jid] = {"state": "PENDING", "reason": "Resources", "node": ""}

            save_jobs(jobs)
            print(jid)
            return 0

        if "squeue" in cmd_str:
            state_data = load_jobs()
            jobs = state_data["jobs"]
            mutated = False
            for jid, info in jobs.items():
                if "-j" in cmd_str and jid not in cmd_str:
                    continue
                reason = info["reason"]
                if info.get("none_polls_left", 0) > 0:
                    info["none_polls_left"] -= 1
                    if info["none_polls_left"] == 0:
                        info["reason"] = "Resources"
                    mutated = True
                if "%T|%R" in cmd_str:
                    print(f"{info['state']}|{reason}")
                elif "%i|%T|%R" in cmd_str:
                    print(f"{jid}|{info['state']}|{reason}")
                else:
                    print(f"{jid} batch-gpu {info['state']} {reason} {info['node']}")
            if mutated:
                save_jobs(state_data)
            return 0

        if "scancel" in cmd_str:
            trace(f"scancel:{cmd_str}")
            jobs = load_jobs()
            for jid in list(jobs["jobs"].keys()):
                if jid in cmd_str:
                    del jobs["jobs"][jid]
            save_jobs(jobs)
            return 0

        return 0

    # 3. slurm-worker-slurmd-gpu-0 (-c slurmd) -> scratch file read / cleanup
    if "slurmd" in meta_str:
        scratch_dir = os.path.join(STATE_DIR, "scratch")
        if "rm " in cmd_str:
            if os.path.isdir(scratch_dir):
                for fn in os.listdir(scratch_dir):
                    if fn.startswith("dual-gpu-burn-"):
                        os.remove(os.path.join(scratch_dir, fn))
            return 0
        # Read scratch file
        m_file = re.search(r"(/mnt/storage/scratch/\S+)", cmd_str)
        if m_file:
            local_out = os.path.join(scratch_dir, os.path.basename(m_file.group(1)))
            if os.path.exists(local_out):
                with open(local_out, "r", encoding="utf-8") as f:
                    sys.stdout.write(f.read())
                return 0
            return 1
        return 0

    # 4. deploy/hpc-portal (-c portal) -> vLLM HTTP requests
    if "hpc-portal" in meta_str or "portal" in meta_str:
        if "/v1/models" in cmd_str:
            body = '{"object":"list","data":[{"id":"Qwen/Qwen2.5-7B-Instruct"}]}'
            if "%{http_code}" in cmd_str:
                print(body)
                print("200")
            else:
                print(body)
            return 0
        if "/v1/chat/completions" in cmd_str:
            if SCENARIO == "inference_503":
                if " -f" in cmd_str or "--fail" in cmd_str:
                    sys.stderr.write("curl: (22) The requested URL returned error: 503\n")
                    return 22
                if "%{http_code}" in cmd_str:
                    print('{"error":"Service Unavailable"}')
                    print("503")
                    return 0
                print('{"error":"Service Unavailable"}')
                return 1
            body = '{"id":"chatcmpl-mock","choices":[{"message":{"content":"ok"}}]}'
            if "%{http_code}" in cmd_str:
                print(body)
                print("200")
            else:
                print(body)
            return 0

    return 0


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 1
    sub = args[0]
    if sub == "version":
        print("Client Version: v1.31.0-mock")
        return 0
    if sub == "get":
        return handle_get(args[1:])
    if sub == "exec":
        return handle_exec(args[1:])
    if sub == "rollout":
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
PYEOF
chmod +x "${MOCK_BIN}/kubectl"

export PATH="${MOCK_BIN}:${PATH}"

PASS_COUNT=0
FAIL_COUNT=0

run_probe_case() {
  local name="$1"
  local scenario="$2"
  local expected_exit="$3"
  local expect_pattern="$4"
  local require_scancel="${5:-false}"

  local case_state="${TMP_DIR}/state_${name}"
  rm -rf "$case_state"
  mkdir -p "$case_state"
  local trace_file="${case_state}/trace.log"
  : > "$trace_file"

  local out=""
  local rc=0
  set +e
  out=$(MOCK_SCENARIO="$scenario" MOCK_STATE_DIR="$case_state" MOCK_TRACE_FILE="$trace_file" bash "$TARGET_PROBE" 2>&1)
  rc=$?
  set -e

  if [ "$rc" -ne "$expected_exit" ]; then
    echo "❌ FAIL [$name]: expected exit $expected_exit, got $rc"
    echo "--- output ---"
    echo "$out"
    FAIL_COUNT=$((FAIL_COUNT + 1))
    return 1
  fi

  if [ -n "$expect_pattern" ] && ! echo "$out" | grep -qE "$expect_pattern"; then
    echo "❌ FAIL [$name]: output missing pattern /$expect_pattern/"
    echo "--- output ---"
    echo "$out"
    FAIL_COUNT=$((FAIL_COUNT + 1))
    return 1
  fi

  if [ "$require_scancel" = "true" ] && ! grep -q "scancel:" "$trace_file"; then
    echo "❌ FAIL [$name]: expected scancel cleanup to be invoked, trace was empty"
    echo "--- output ---"
    echo "$out"
    FAIL_COUNT=$((FAIL_COUNT + 1))
    return 1
  fi

  echo "✅ PASS [$name]"
  PASS_COUNT=$((PASS_COUNT + 1))
  return 0
}

run_ci_case() {
  local name="$1"
  local inf_gpus="$2"
  local comp_gpus="$3"
  local maint="$4"
  local expected_exit="$5"
  local check_mode="$6"

  local ci_dir="${TMP_DIR}/ci_${name}"
  local case_state="${TMP_DIR}/state_ci_${name}"
  rm -rf "$ci_dir" "$case_state"
  mkdir -p "${ci_dir}/scripts" "$case_state"
  local ci_trace="${ci_dir}/ci_trace.log"
  : > "$ci_trace"

  cp "$TARGET_CI" "${ci_dir}/scripts/verify-ci-hardware.sh"
  for s in verify-storage.sh verify-security.sh verify-gpu02.sh verify-llm.sh test-student-golden-path.sh verify-wp09b-smoke.sh verify-dual-gpu-split.sh; do
    cat > "${ci_dir}/scripts/${s}" <<EOF
#!/usr/bin/env bash
echo "${s}" >> "${ci_trace}"
exit 0
EOF
    chmod +x "${ci_dir}/scripts/${s}"
  done

  local out=""
  local rc=0
  set +e
  out=$(cd "$ci_dir" && MOCK_SCENARIO="happy" MOCK_STATE_DIR="$case_state" MOCK_INFERENCE_GPUS="$inf_gpus" MOCK_COMPUTE_GPUS="$comp_gpus" CLUSTER_GPU_MAINTENANCE="$maint" bash scripts/verify-ci-hardware.sh 2>&1)
  rc=$?
  set -e

  if [ "$rc" -ne "$expected_exit" ]; then
    echo "❌ FAIL [$name]: expected exit $expected_exit, got $rc"
    echo "--- output ---"
    echo "$out"
    FAIL_COUNT=$((FAIL_COUNT + 1))
    return 1
  fi

  case "$check_mode" in
    before_golden)
      local dual_line smoke_line
      dual_line=$(grep -n "^verify-dual-gpu-split.sh$" "$ci_trace" | head -n1 | cut -d: -f1 || true)
      smoke_line=$(grep -n "^verify-wp09b-smoke.sh$" "$ci_trace" | head -n1 | cut -d: -f1 || true)
      if [ -z "$dual_line" ] || [ -z "$smoke_line" ] || [ "$dual_line" -ge "$smoke_line" ]; then
        echo "❌ FAIL [$name]: expected verify-dual-gpu-split.sh before verify-wp09b-smoke.sh"
        echo "--- trace ---"
        cat "$ci_trace"
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return 1
      fi
      ;;
    skip_with_warn)
      if grep -q "^verify-dual-gpu-split.sh$" "$ci_trace"; then
        echo "❌ FAIL [$name]: verify-dual-gpu-split.sh should have been skipped when COMPUTE_GPUS=0"
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return 1
      fi
      if ! echo "$out" | grep -qiE "SKIPPED|warn"; then
        echo "❌ FAIL [$name]: expected warning/SKIPPED message when COMPUTE_GPUS=0"
        echo "--- output ---"
        echo "$out"
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return 1
      fi
      ;;
    maint_skip)
      if grep -q "^verify-dual-gpu-split.sh$" "$ci_trace"; then
        echo "❌ FAIL [$name]: verify-dual-gpu-split.sh should not run in maintenance mode"
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return 1
      fi
      ;;
  esac

  echo "✅ PASS [$name]"
  PASS_COUNT=$((PASS_COUNT + 1))
  return 0
}

echo "=============================================================================="
echo "🧪 Running Dual-GPU Split-Responsibility Offline Test Suite"
echo "=============================================================================="

# AC #1: Happy path
run_probe_case "ac1_happy_path" "happy" 0 "L40" "false" || true
# Also verify 3060 Ti appears in happy path
if [ -f "${TMP_DIR}/state_ac1_happy_path/trace.log" ]; then
  if ! MOCK_SCENARIO="happy" MOCK_STATE_DIR="${TMP_DIR}/state_ac1_happy_path" bash "$TARGET_PROBE" 2>&1 | grep -F "3060 Ti" >/dev/null; then
    echo "❌ FAIL [ac1_3060ti_output]: happy path output missing '3060 Ti'"
    FAIL_COUNT=$((FAIL_COUNT + 1))
  else
    echo "✅ PASS [ac1_3060ti_output]"
    PASS_COUNT=$((PASS_COUNT + 1))
  fi
fi

# AC #2: Disjoint plugin & 12Gi limit violations
run_probe_case "ac2a_plugin_wrong_node" "plugin_on_wrong_node" 1 "" "false" || true
run_probe_case "ac2b_missing_12gi_limit" "missing_12gi_limit" 1 "" "false" || true

# AC #3a: Same-UUID collision -> exit 1 + scancel
run_probe_case "ac3a_same_uuid_collision" "same_uuid_collision" 1 "" "true" || true

# AC #3b: Inference 503 degradation -> exit 1 + scancel
run_probe_case "ac3b_inference_503" "inference_503" 1 "" "true" || true

# AC #4a: vllm placed on ai-sandbox-gpu02 -> exit 1
run_probe_case "ac4a_vllm_on_gpu02" "vllm_on_gpu02" 1 "" "false" || true

# AC #4b: 2nd batch-gpu job spills/runs instead of PENDING -> exit 1 + scancel
run_probe_case "ac4b_job2_spills_running" "job2_spills_running" 1 "" "true" || true

# AC #4c: 2nd batch-gpu job transiently reports PENDING (None) before Slurm classifies Resources -> exit 0
run_probe_case "ac4c_job2_transient_none_reason" "job2_transient_none_reason" 0 "remained PENDING \(Resources\)" "false" || true

# AC #5: Stage 2 CI wiring in verify-ci-hardware.sh
run_ci_case "ac5a_ci_both_gpus" 4 1 "false" 0 "before_golden" || true
run_ci_case "ac5b_ci_no_compute_gpu" 4 0 "false" 0 "skip_with_warn" || true
run_ci_case "ac5c_ci_maint_mode" 0 1 "true" 0 "maint_skip" || true

echo "=============================================================================="
echo "Summary: ${PASS_COUNT} passed, ${FAIL_COUNT} failed"
echo "=============================================================================="

if [ "$FAIL_COUNT" -ne 0 ]; then
  exit 1
fi
exit 0
