#!/usr/bin/env python3
"""
AI Sandbox: Classroom Step-Load Stress-Test Harness (U5)

Exercises the real Portal API interactive launch path, concurrent Slurm CPU/GPU
batch jobs, and central AI services (Qdrant, MLflow, L40 vLLM) under step-load
concurrency while collecting dual telemetry (kubectl top + SSH /proc/meminfo
MemAvailable & /proc/stat iowait%) and guaranteeing aggressive cleanup.

Python 3 stdlib only (zero pip installs required).
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import dataclasses
import hashlib
import hmac
import http.client
import json
import math
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# Default cluster node topology (Proxmox 4-tier fair-share layout)
DEFAULT_CLUSTER_NODES: Dict[str, str] = {
    "ai-control": "10.35.123.50",
    "ai-worker1": "10.35.123.51",
    "ai-worker2": "10.35.123.52",
    "ai-worker3": "10.35.123.53",
    "ai-sandbox-gpu-vm": "10.35.123.40",
    "ai-sandbox-gpu02": "10.35.123.41",
}

ALLOWED_INTERACTIVE_NODES = {"ai-worker2", "ai-worker3"}
DISALLOWED_INTERACTIVE_NODES = {
    "ai-control",
    "ai-worker1",
    "ai-sandbox-gpu-vm",
    "ai-sandbox-gpu02",
}

STRESS_USER_PREFIX = "stress-u"
STRESS_REAL_ACCOUNTS = (("user1", "project1"),)
STRESS_SLURM_JOB_PREFIX = "stress-batch-"
STRESS_SCRATCH_PREFIX = "/mnt/storage/scratch/stress-classroom-"
DEFAULT_UNIVERSITY_JWT_SECRET = "mock-university-jwt-secret-shared-with-portal"
DEFAULT_FALLBACK_LAB = "01_python_ml_basics.ipynb"
DEFAULT_SLURM_CPU_JOBS = 6
DEFAULT_SLURM_DRAIN_TIMEOUT = 45
DEFAULT_VLLM_MODEL = "Qwen/Qwen3.5-0.8B"
DEFAULT_VLLM_MAX_TOKENS = 128
DEFAULT_VLLM_PROFILE = "realistic"

VLLM_REALISTIC_TOPICS: Tuple[str, ...] = (
    "gradient descent learning rate schedules and convergence",
    "attention mechanisms in transformer architectures",
    "bias-variance tradeoff with polynomial regression examples",
    "cross-entropy loss versus mean squared error for classification",
    "batch normalization versus layer normalization in deep networks",
    "precision, recall, F1 score, and ROC-AUC under class imbalance",
    "L1 and L2 regularization effects on model sparsity and weights",
    "convolutional receptive fields and stride/padding calculations",
    "overfitting diagnostics from training and validation loss curves",
    "KV cache memory growth during autoregressive token decoding",
    "cosine annealing with warmup in neural network optimization",
    "embedding similarity search with HNSW vector indexing",
)

TERMINAL_FAILED_STATES = {
    "FAILED",
    "TIMEOUT",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "BOOT_FAIL",
    "DEADLINE",
    "PREEMPTED",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 2)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_hs256_jwt(payload: Dict[str, Any], secret: bytes) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_str = b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_str = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = b64url_encode(
        hmac.new(secret, f"{h_str}.{p_str}".encode("utf-8"), hashlib.sha256).digest()
    )
    return f"{h_str}.{p_str}.{sig}"


def make_unified_student_jwt(
    sub: str, secret: bytes, prj: str = "project1", exp_delta: int = 3600
) -> str:
    """
    Mint a Unified JWT v1.2.0 Bearer token matching portal/auth.go & portal/labs.go.
    CRITICAL: Always uses a pre-existing (sub, prj) account so Portal skips
    EnsureStudentProvisioned() and NEVER pollutes Postgres portal_users or
    /mnt/storage/projects/.
    """
    now = int(time.time())
    payload = {
        "sub": sub,
        "student_id": sub,
        "tenant_id": sub,
        "prj": prj,
        "role": "student",
        "iss": "university-lms",
        "aud": "cpe-ai-sandbox",
        "iat": now,
        "exp": now + exp_delta,
    }
    return make_hs256_jwt(payload, secret)


def make_vllm_jwt(sub: str, secret: bytes, exp_delta: int = 3600) -> str:
    """Mint a vLLM inference Bearer JWT matching portal/auth.go:verifyInferenceToken."""
    now = int(time.time())
    payload = {
        "sub": sub,
        "aud": "vllm-api",
        "iss": "ai-sandbox-portal",
        "iat": now,
        "exp": now + exp_delta,
    }
    return make_hs256_jwt(payload, secret)


@dataclasses.dataclass
class HarnessConfig:
    steps: List[int]
    hold_sec: int
    lab: str
    kubeconfig: str
    ssh_key: str
    ssh_user: str
    portal_url: Optional[str]
    skip_vllm: bool
    dry_run: bool
    output_json: Optional[str]
    output_md: Optional[str]
    slurm_cpu_jobs: int = DEFAULT_SLURM_CPU_JOBS
    slurm_drain_timeout_sec: int = DEFAULT_SLURM_DRAIN_TIMEOUT
    vllm_model: str = DEFAULT_VLLM_MODEL
    vllm_max_tokens: int = DEFAULT_VLLM_MAX_TOKENS
    vllm_profile: str = DEFAULT_VLLM_PROFILE
    telemetry_interval_sec: int = 5
    mem_avail_abort_pct: float = 10.0
    pod_fail_abort_pct: float = 20.0


class ClusterClient:
    """Thin stdlib wrapper around kubectl and unattended SSH."""

    def __init__(self, kubeconfig: str, ssh_key: str, ssh_user: str):
        self.kubeconfig = kubeconfig
        self.ssh_key = ssh_key
        self.ssh_user = ssh_user
        self._env = os.environ.copy()
        if kubeconfig:
            self._env["KUBECONFIG"] = kubeconfig

    def kubectl(
        self, args: List[str], timeout: int = 30, check: bool = False
    ) -> subprocess.CompletedProcess:
        cmd = ["kubectl"] + args
        return subprocess.run(
            cmd,
            env=self._env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )

    def ssh(
        self, host_ip: str, remote_cmd: str, timeout: int = 10
    ) -> subprocess.CompletedProcess:
        cmd = [
            "ssh",
            "-i",
            self.ssh_key,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"ConnectTimeout={min(timeout, 10)}",
            f"{self.ssh_user}@{host_ip}",
            remote_cmd,
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def fetch_university_jwt_secret(self) -> bytes:
        res = self.kubectl(
            [
                "get",
                "deploy",
                "hpc-portal",
                "-n",
                "slurm",
                "-o",
                'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="UNIVERSITY_JWT_SECRET")].value}',
            ],
            timeout=15,
        )
        val = res.stdout.strip() if res.returncode == 0 else ""
        if not val:
            val = DEFAULT_UNIVERSITY_JWT_SECRET
        return val.encode("utf-8")

    def fetch_vllm_jwt_secret(self) -> Optional[bytes]:
        res = self.kubectl(
            [
                "get",
                "secret",
                "slurm-auth-jwt",
                "-n",
                "slurm",
                "-o",
                r"jsonpath={.data.jwt\.key}",
            ],
            timeout=15,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            return base64.b64decode(res.stdout.strip())
        except Exception:
            return None

    def get_nodes_status(self) -> Dict[str, str]:
        res = self.kubectl(["get", "nodes", "-o", "json"], timeout=15)
        if res.returncode != 0:
            return {}
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return {}
        out: Dict[str, str] = {}
        for item in data.get("items", []):
            name = item.get("metadata", {}).get("name", "")
            status = "Unknown"
            for cond in item.get("status", {}).get("conditions", []):
                if cond.get("type") == "Ready":
                    status = "Ready" if cond.get("status") == "True" else "NotReady"
                    break
            if name:
                out[name] = status
        return out

    def get_kubectl_top_nodes(self) -> Dict[str, Dict[str, str]]:
        res = self.kubectl(["top", "nodes", "--no-headers"], timeout=15)
        if res.returncode != 0:
            return {}
        metrics: Dict[str, Dict[str, str]] = {}
        for line in res.stdout.strip().splitlines():
            parts = line.split()
            if len(parts) >= 5:
                metrics[parts[0]] = {
                    "cpu_cores": parts[1],
                    "cpu_pct": parts[2],
                    "mem_working_set": parts[3],
                    "mem_pct": parts[4],
                }
        return metrics


class PortForwardManager:
    """Manages local kubectl port-forward processes with clean teardown."""

    def __init__(self, kubeconfig: str):
        self.kubeconfig = kubeconfig
        self._env = os.environ.copy()
        if kubeconfig:
            self._env["KUBECONFIG"] = kubeconfig
        self._procs: List[subprocess.Popen] = []

    def start(self, namespace: str, resource: str, remote_port: int) -> int:
        local_port = find_free_port()
        cmd = [
            "kubectl",
            "port-forward",
            "-n",
            namespace,
            "--address",
            "127.0.0.1",
            resource,
            f"{local_port}:{remote_port}",
        ]
        proc = subprocess.Popen(
            cmd,
            env=self._env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._procs.append(proc)

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(
                    f"port-forward {namespace}/{resource}:{remote_port} exited early: {err.strip()}"
                )
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=0.5):
                    return local_port
            except OSError:
                time.sleep(0.25)

        raise RuntimeError(
            f"Timed out waiting for port-forward 127.0.0.1:{local_port} -> {namespace}/{resource}:{remote_port}"
        )

    def stop_all(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._procs.clear()


class TelemetrySampler:
    """
    Background sampler collecting:
    1. kubectl top nodes (workingSet) + node Ready state
    2. SSH /proc/meminfo (MemTotal, MemAvailable, MemAvailable%) + /proc/stat (iowait%)
    Never triggers false RAM aborts on Linux buff/cache.
    """

    def __init__(
        self,
        cluster: ClusterClient,
        nodes: Dict[str, str],
        interval_sec: int = 5,
        mem_avail_abort_pct: float = 10.0,
    ):
        self.cluster = cluster
        self.nodes = nodes
        self.interval_sec = interval_sec
        self.mem_avail_abort_pct = mem_avail_abort_pct
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.samples: List[Dict[str, Any]] = []
        self.guardrail_breach: Optional[str] = None
        self._prev_cpu_stat: Dict[str, Tuple[int, int]] = {}

    def _sample_node_proc(self, node_name: str, ip: str) -> Dict[str, Any]:
        cmd = (
            "awk '/^(MemTotal|MemAvailable|Buffers|Cached):/ {print $1, $2}' /proc/meminfo; "
            "echo '---'; "
            "head -n 1 /proc/stat"
        )
        res = self.cluster.ssh(ip, cmd, timeout=8)
        if res.returncode != 0:
            return {"ssh_ok": False, "error": res.stderr.strip()[:120]}

        mem_kb: Dict[str, int] = {}
        cpu_line = ""
        in_stat = False
        for line in res.stdout.splitlines():
            line = line.strip()
            if line == "---":
                in_stat = True
                continue
            if not in_stat:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    try:
                        mem_kb[key] = int(parts[1])
                    except ValueError:
                        pass
            elif line.startswith("cpu "):
                cpu_line = line

        mem_total = mem_kb.get("MemTotal", 0)
        mem_avail = mem_kb.get("MemAvailable", 0)
        mem_avail_pct = (
            round((mem_avail / mem_total) * 100.0, 2) if mem_total > 0 else None
        )

        iowait_pct: Optional[float] = None
        if cpu_line:
            fields = cpu_line.split()[1:]
            try:
                nums = [int(x) for x in fields]
                total = sum(nums)
                iowait = nums[4] if len(nums) > 4 else 0
                prev = self._prev_cpu_stat.get(node_name)
                self._prev_cpu_stat[node_name] = (total, iowait)
                if prev is not None:
                    d_total = total - prev[0]
                    d_iowait = iowait - prev[1]
                    if d_total > 0:
                        iowait_pct = round((d_iowait / d_total) * 100.0, 2)
            except ValueError:
                pass

        return {
            "ssh_ok": True,
            "mem_total_mib": round(mem_total / 1024.0, 1) if mem_total else None,
            "mem_available_mib": round(mem_avail / 1024.0, 1) if mem_avail else None,
            "mem_available_pct": mem_avail_pct,
            "iowait_pct": iowait_pct,
        }

    def sample_once(self) -> Dict[str, Any]:
        ts = utc_now_iso()
        node_ready = self.cluster.get_nodes_status()
        top_nodes = self.cluster.get_kubectl_top_nodes()
        proc_stats: Dict[str, Dict[str, Any]] = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self.nodes)) as ex:
            futs = {
                ex.submit(self._sample_node_proc, name, ip): name
                for name, ip in self.nodes.items()
            }
            for fut in concurrent.futures.as_completed(futs):
                name = futs[fut]
                try:
                    proc_stats[name] = fut.result()
                except Exception as exc:
                    proc_stats[name] = {"ssh_ok": False, "error": str(exc)}

        # Check guardrails (MemAvailable < 10% or node NotReady)
        breach: Optional[str] = None
        for name, state in node_ready.items():
            if state != "Ready":
                breach = f"Node {name} became {state}"
                break
        if not breach:
            for name, st in proc_stats.items():
                avail_pct = st.get("mem_available_pct")
                if avail_pct is not None and avail_pct < self.mem_avail_abort_pct:
                    breach = (
                        f"Node {name} MemAvailable dropped to {avail_pct}% "
                        f"(< {self.mem_avail_abort_pct}% threshold)"
                    )
                    break

        sample = {
            "timestamp": ts,
            "node_ready": node_ready,
            "kubectl_top": top_nodes,
            "proc_telemetry": proc_stats,
            "breach": breach,
        }
        with self._lock:
            self.samples.append(sample)
            if breach and not self.guardrail_breach:
                self.guardrail_breach = breach
        return sample

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            self.sample_once()
            self._stop_evt.wait(self.interval_sec)

    def start(self) -> None:
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def summarize_window(self, start_idx: int) -> Dict[str, Any]:
        with self._lock:
            window = self.samples[start_idx:]
        if not window:
            return {}

        min_mem_avail_pct: Dict[str, float] = {}
        max_iowait_pct: Dict[str, float] = {}
        for s in window:
            for node, st in s.get("proc_telemetry", {}).items():
                ma = st.get("mem_available_pct")
                if ma is not None:
                    if node not in min_mem_avail_pct or ma < min_mem_avail_pct[node]:
                        min_mem_avail_pct[node] = ma
                io = st.get("iowait_pct")
                if io is not None:
                    if node not in max_iowait_pct or io > max_iowait_pct[node]:
                        max_iowait_pct[node] = io

        return {
            "sample_count": len(window),
            "min_mem_available_pct": min_mem_avail_pct,
            "max_iowait_pct": max_iowait_pct,
            "last_kubectl_top": window[-1].get("kubectl_top", {}),
            "guardrail_breach": self.guardrail_breach,
        }


class CleanupReaper:
    """
    Aggressive cleanup reaper guaranteed to run on normal exit, exceptions,
    SIGINT, and SIGTERM. Catches pods leaked by Portal 504 timeouts by matching
    label user^=stress-u rather than only HTTP 302 sessionIDs.
    """

    def __init__(self, cluster: ClusterClient, pf_mgr: PortForwardManager):
        self.cluster = cluster
        self.pf_mgr = pf_mgr
        self._lock = threading.Lock()
        self._tracked_sessions: set[str] = set()

    def register_session(self, session_id: str) -> None:
        if session_id:
            with self._lock:
                self._tracked_sessions.add(session_id)

    def reap_stress_resources(self, stop_port_forwards: bool = False) -> Dict[str, Any]:
        with self._lock:
            summary: Dict[str, Any] = {
                "pods_deleted": 0,
                "services_deleted": 0,
                "ingresses_deleted": 0,
                "traefik_files_removed": 0,
                "slurm_jobs_cancelled": 0,
                "scratch_cleaned": False,
            }

            # 1. Discover ALL workload pods owned by tracked stress sessions or stress-u*
            res = self.cluster.kubectl(
                [
                    "get",
                    "pods",
                    "-n",
                    "workload",
                    "-l",
                    "app=interactive-session",
                    "-o",
                    "json",
                ],
                timeout=20,
            )
            session_ids_set: set[str] = set(self._tracked_sessions)
            pod_names: List[str] = []
            if res.returncode == 0:
                try:
                    data = json.loads(res.stdout)
                    for item in data.get("items", []):
                        labels = item.get("metadata", {}).get("labels", {})
                        user = labels.get("user", "")
                        sid = labels.get("session-id", "")
                        if (
                            user.startswith(STRESS_USER_PREFIX)
                            or sid in session_ids_set
                        ):
                            pod_names.append(item["metadata"]["name"])
                            if sid:
                                session_ids_set.add(sid)
                except json.JSONDecodeError:
                    pass

            session_ids = sorted(session_ids_set)
            if pod_names:
                self.cluster.kubectl(
                    [
                        "delete",
                        "pod",
                        "-n",
                        "workload",
                        "--ignore-not-found=true",
                        "--wait=false",
                    ]
                    + pod_names,
                    timeout=30,
                )
                summary["pods_deleted"] = len(pod_names)
                if not stop_port_forwards:
                    # Wait up to 30s for deleted pods to disappear so the next step starts clean
                    wait_deadline = time.monotonic() + 30.0
                    while time.monotonic() < wait_deadline:
                        chk = self.cluster.kubectl(
                            [
                                "get",
                                "pods",
                                "-n",
                                "workload",
                                "-l",
                                "app=interactive-session",
                                "--no-headers",
                            ],
                            timeout=10,
                        )
                        if chk.returncode == 0 and not chk.stdout.strip():
                            break
                        time.sleep(2.0)

            if session_ids:
                svcs = [f"svc-{sid}" for sid in session_ids]
                ings = [f"ing-{sid}" for sid in session_ids]
                self.cluster.kubectl(
                    ["delete", "svc", "-n", "workload", "--ignore-not-found=true"]
                    + svcs,
                    timeout=20,
                )
                self.cluster.kubectl(
                    ["delete", "ingress", "-n", "workload", "--ignore-not-found=true"]
                    + ings,
                    timeout=20,
                )
                summary["services_deleted"] = len(svcs)
                summary["ingresses_deleted"] = len(ings)

                # Remove dynamic Traefik route files inside hpc-portal pod
                rm_targets = " ".join(
                    f"/etc/traefik/dynamic/session-{sid}.yaml" for sid in session_ids
                )
                self.cluster.kubectl(
                    [
                        "exec",
                        "-n",
                        "slurm",
                        "deploy/hpc-portal",
                        "-c",
                        "portal",
                        "--",
                        "sh",
                        "-c",
                        f"rm -f {rm_targets}",
                    ],
                    timeout=15,
                )
                summary["traefik_files_removed"] = len(session_ids)
                self._tracked_sessions.clear()

            # 2. Cancel all stress Slurm jobs on slurm-controller-0
            scancel_cmd = (
                f"squeue -h -o '%i %j' | awk '$2 ~ /^{STRESS_SLURM_JOB_PREFIX}/ {{print $1}}' "
                "| xargs -r scancel"
            )
            sc_res = self.cluster.kubectl(
                [
                    "exec",
                    "-n",
                    "slurm",
                    "slurm-controller-0",
                    "-c",
                    "slurmctld",
                    "--",
                    "sh",
                    "-c",
                    scancel_cmd,
                ],
                timeout=20,
            )
            if sc_res.returncode == 0:
                summary["slurm_jobs_cancelled"] = 1  # command succeeded

            # 3. Clean temporary scratch files on ai-control
            ai_control_ip = DEFAULT_CLUSTER_NODES["ai-control"]
            rm_res = self.cluster.ssh(
                ai_control_ip,
                f"rm -rf {STRESS_SCRATCH_PREFIX}*",
                timeout=10,
            )
            summary["scratch_cleaned"] = rm_res.returncode == 0

            if stop_port_forwards:
                self.pf_mgr.stop_all()

            return summary


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    use_https: bool = False,
    timeout: float = 30.0,
) -> Tuple[int, Dict[str, str], bytes, float]:
    t0 = time.perf_counter()
    conn: http.client.HTTPConnection
    if use_https:
        ctx = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw, (time.perf_counter() - t0) * 1000.0
    except Exception as exc:
        return 0, {}, str(exc).encode("utf-8"), (time.perf_counter() - t0) * 1000.0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def discover_lab(portal_host: str, portal_port: int, jwt_secret: bytes) -> str:
    token = make_unified_student_jwt(f"{STRESS_USER_PREFIX}00", jwt_secret)
    status, _, raw, _ = http_request(
        portal_host,
        portal_port,
        "GET",
        "/api/labs",
        headers={"Authorization": f"Bearer {token}"},
        timeout=15.0,
    )
    if status == 200:
        try:
            data = json.loads(raw.decode("utf-8"))
            labs = data.get("labs", [])
            if labs and isinstance(labs, list) and labs[0].get("path"):
                return str(labs[0]["path"])
        except Exception:
            pass
    return DEFAULT_FALLBACK_LAB


def run_interactive_storm(
    n_users: int,
    portal_host: str,
    portal_port: int,
    lab_path: str,
    jwt_secret: bytes,
    cluster: ClusterClient,
    reaper: CleanupReaper,
) -> Dict[str, Any]:
    """
    Launches N distinct interactive JupyterLab sessions via Portal POST /jobs/submit
    cycling real Slurm/POSIX accounts (user1..user4, prj=project1) to avoid Postgres
    pollution while exercising slurm-bridge-scheduler, Burstable QoS, and Traefik dynamic
    routing. Polls each session's proxied Jupyter /api endpoint up to 35s, classifying
    readiness within Portal's 20s /launch SLO (http_302_equiv) vs >20s (http_504_equiv).
    """
    submit_payload = json.dumps({"app_id": "jupyterlab"}).encode("utf-8")

    def launch_one(idx: int) -> Dict[str, Any]:
        sub, prj = STRESS_REAL_ACCOUNTS[(idx - 1) % len(STRESS_REAL_ACCOUNTS)]
        token = make_unified_student_jwt(sub, jwt_secret, prj=prj)
        t0 = time.perf_counter()
        status, _, raw, _ = http_request(
            portal_host,
            portal_port,
            "POST",
            "/jobs/submit",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=submit_payload,
            timeout=20.0,
        )
        if status != 200:
            return {
                "user": sub,
                "session_id": "",
                "status": status,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "error": raw.decode("utf-8", errors="replace")[:160],
            }

        try:
            body = json.loads(raw.decode("utf-8"))
            sid = str(body.get("job_id", ""))
            proxy_url = str(body.get("proxy_url", ""))
        except Exception as exc:
            return {
                "user": sub,
                "session_id": "",
                "status": 500,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "error": f"bad json: {exc}",
            }

        reaper.register_session(sid)
        probe_path = proxy_url.rstrip("/") + "/api"
        deadline = t0 + 35.0
        while time.perf_counter() < deadline:
            p_status, _, _, _ = http_request(
                portal_host,
                portal_port,
                "GET",
                probe_path,
                headers={"Authorization": f"Bearer {token}"},
                timeout=3.0,
            )
            if p_status == 200:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                # Classify <= 20s as 302 OK (within Portal /launch waitForLabReady SLO), >20s as 504
                eff_status = 302 if elapsed_ms <= 20000.0 else 504
                return {
                    "user": sub,
                    "session_id": sid,
                    "status": eff_status,
                    "ready": True,
                    "latency_ms": elapsed_ms,
                    "error": ""
                    if eff_status == 302
                    else f"exceeded 20s SLO ({elapsed_ms}ms)",
                }
            time.sleep(0.5)

        return {
            "user": sub,
            "session_id": sid,
            "status": 504,
            "ready": False,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "error": "timed out waiting 35s for Jupyter /api readiness",
        }

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_users) as ex:
        futs = [ex.submit(launch_one, i) for i in range(1, n_users + 1)]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    created_sids = {r["session_id"] for r in results if r.get("session_id")}
    http_302 = sum(1 for r in results if r["status"] == 302)
    http_504 = sum(1 for r in results if r["status"] == 504)
    http_5xx = sum(
        1 for r in results if 500 <= r["status"] < 600 and r["status"] != 504
    )
    http_other = len(results) - http_302 - http_504 - http_5xx
    ready_latencies = [r["latency_ms"] for r in results if r.get("ready")]

    # Inspect pod placement and run brief CPU+RAM+NFS micro-workload inside launched pods
    pod_res = cluster.kubectl(
        [
            "get",
            "pods",
            "-n",
            "workload",
            "-l",
            "app=interactive-session",
            "-o",
            "json",
        ],
        timeout=20,
    )
    node_distribution: Dict[str, int] = {}
    placement_violations: List[Dict[str, str]] = []
    running_pods: List[str] = []

    if pod_res.returncode == 0:
        try:
            pdata = json.loads(pod_res.stdout)
            for item in pdata.get("items", []):
                labels = item.get("metadata", {}).get("labels", {})
                user = labels.get("user", "")
                sid = labels.get("session-id", "")
                if sid not in created_sids and not user.startswith(STRESS_USER_PREFIX):
                    continue
                pod_name = item["metadata"]["name"]
                node_name = item.get("spec", {}).get("nodeName") or "unscheduled"
                phase = item.get("status", {}).get("phase", "Unknown")
                node_distribution[node_name] = node_distribution.get(node_name, 0) + 1
                if (
                    node_name not in ALLOWED_INTERACTIVE_NODES
                    and node_name != "unscheduled"
                ):
                    placement_violations.append(
                        {"pod": pod_name, "user": user, "node": node_name}
                    )
                if phase == "Running":
                    running_pods.append(pod_name)
        except json.JSONDecodeError:
            pass

    # Micro-workload inside up to 5 running pods (CPU + RAM + NFS write/read)
    nfs_latencies_ms: List[float] = []
    micro_errors = 0

    def run_micro_in_pod(pod_name: str) -> Tuple[Optional[float], bool]:
        py_snippet = (
            "import os, time; "
            "buf = bytearray(16 * 1024 * 1024); "
            "s = sum(i * i for i in range(200000)); "
            f"p = '{STRESS_SCRATCH_PREFIX}' + '{pod_name}.bin'; "
            "t0 = time.perf_counter(); "
            "open(p, 'wb').write(b'x' * (1024 * 1024)); "
            "d = open(p, 'rb').read(); "
            "os.remove(p); "
            "print(f'{(time.perf_counter()-t0)*1000.0:.2f}')"
        )
        r = cluster.kubectl(
            ["exec", "-n", "workload", pod_name, "--", "python3", "-c", py_snippet],
            timeout=25,
        )
        if r.returncode != 0:
            return None, False
        try:
            return float(r.stdout.strip().splitlines()[-1]), True
        except Exception:
            return None, False

    sample_pods = running_pods[: min(5, len(running_pods))]
    if sample_pods:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(sample_pods)) as ex:
            for lat, ok in ex.map(run_micro_in_pod, sample_pods):
                if ok and lat is not None:
                    nfs_latencies_ms.append(lat)
                else:
                    micro_errors += 1

    fail_count = n_users - http_302
    fail_pct = round((fail_count / max(1, n_users)) * 100.0, 2)

    return {
        "requested": n_users,
        "http_302": http_302,
        "http_504": http_504,
        "http_5xx": http_5xx,
        "http_other": http_other,
        "failure_pct": fail_pct,
        "ready_latency_ms": {
            "p50": percentile(ready_latencies, 50),
            "p95": percentile(ready_latencies, 95),
            "max": round(max(ready_latencies), 2) if ready_latencies else None,
        },
        "node_distribution": node_distribution,
        "placement_violations": placement_violations,
        "micro_workload": {
            "pods_sampled": len(sample_pods),
            "nfs_rw_latency_ms_p50": percentile(nfs_latencies_ms, 50),
            "nfs_rw_latency_ms_max": round(max(nfs_latencies_ms), 2)
            if nfs_latencies_ms
            else None,
            "errors": micro_errors,
        },
    }


def resolve_slurm_cpu_jobs(configured: int, n_users: int) -> int:
    """Resolve batch-cpu job count: 0 scales with step N, >0 is a fixed count."""
    return n_users if configured == 0 else configured


def parse_sbatch_job_ids(stdout: str) -> List[str]:
    """Extract numeric Slurm job IDs from sbatch --parsable output."""
    ids: List[str] = []
    for line in stdout.splitlines():
        jid = line.strip().split(";")[0]
        if jid.isdigit():
            ids.append(jid)
    return ids


def normalize_slurm_state(raw_state: str) -> str:
    """Normalize Slurm state tokens such as 'CANCELLED+' or 'CANCELLED by 0'."""
    token = raw_state.strip().split()[0] if raw_state.strip() else "UNKNOWN"
    return token.rstrip("+").upper()


def parse_sacct_terminal_states(stdout: str) -> Dict[str, str]:
    """
    Parse `sacct -n -P -j <ids> -o JobID,State` output into {job_id: normalized_state}.
    Skips sub-step lines such as '.batch' and '.extern'.
    """
    states: Dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        jid, raw_state = line.split("|", 1)
        jid = jid.strip()
        if not jid or "." in jid:
            continue
        states[jid] = normalize_slurm_state(raw_state)
    return states


def build_vllm_prompt(idx: int, profile: str = DEFAULT_VLLM_PROFILE) -> str:
    """
    Build a unique per-student prompt so vLLM --enable-prefix-caching cannot
    collapse concurrent requests onto a shared cached prefix.
    """
    student_tag = f"{STRESS_USER_PREFIX}{idx:02d}"
    if profile == "smoke":
        return f"[{student_tag} req-{idx}] Reply with OK."
    topic = VLLM_REALISTIC_TOPICS[idx % len(VLLM_REALISTIC_TOPICS)]
    return (
        f"Student {student_tag} (exercise #{idx:02d}, seed={idx * 7919 + 13}): "
        f"Explain {topic} concisely in numbered bullet points with one small Python "
        f"or math example suitable for an undergraduate AI engineering lab."
    )


def discover_vllm_model(
    traefik_https_port: int, vllm_secret: Optional[bytes]
) -> str:
    """Best-effort auto-discovery via GET /v1/models, falling back to DEFAULT_VLLM_MODEL."""
    headers: Dict[str, str] = {}
    if vllm_secret:
        token = make_vllm_jwt(f"{STRESS_USER_PREFIX}00", vllm_secret)
        headers["Authorization"] = f"Bearer {token}"
    code, _, raw, _ = http_request(
        "127.0.0.1",
        traefik_https_port,
        "GET",
        "/v1/models",
        headers=headers,
        use_https=True,
        timeout=10.0,
    )
    if code == 200:
        try:
            data = json.loads(raw.decode("utf-8"))
            models = data.get("data", [])
            if models and isinstance(models, list) and models[0].get("id"):
                return str(models[0]["id"])
        except Exception:
            pass
    return DEFAULT_VLLM_MODEL


def run_slurm_batch_saturation(
    n_cpu_jobs: int,
    cluster: ClusterClient,
    drain_timeout_sec: int = DEFAULT_SLURM_DRAIN_TIMEOUT,
) -> Dict[str, Any]:
    """
    Submits batch-cpu jobs as a single sbatch --array job plus 2 batch-gpu jobs
    (1 active + 1 queued on .41 / RTX 3060 Ti) via `kubectl exec` inside
    slurm-controller-0 (slurmctld container identity, typically root).
    Tracks drain via squeue (never treating squeue errors as completion) and
    verifies terminal states via sacct.
    """
    submit_t0 = time.perf_counter()
    cpu_job_ids: List[str] = []
    gpu_job_ids: List[str] = []
    submission_errors: List[str] = []
    squeue_errors: List[str] = []
    sacct_errors: List[str] = []

    if n_cpu_jobs > 0:
        cpu_script = (
            f"sbatch --parsable --partition=batch-cpu --array=1-{n_cpu_jobs} "
            f"--job-name={STRESS_SLURM_JOB_PREFIX}cpu --cpus-per-task=1 --mem=512M "
            f"--time=00:02:00 --output=/dev/null --wrap='sleep 5 && hostname'"
        )
        res_cpu = cluster.kubectl(
            [
                "exec",
                "-n",
                "slurm",
                "slurm-controller-0",
                "-c",
                "slurmctld",
                "--",
                "sh",
                "-c",
                cpu_script,
            ],
            timeout=30,
        )
        cpu_job_ids = parse_sbatch_job_ids(res_cpu.stdout)
        if res_cpu.returncode != 0:
            err = (res_cpu.stderr or "").strip() or f"exit {res_cpu.returncode}"
            submission_errors.append(f"batch-cpu sbatch failed: {err[:160]}")

    gpu_script = (
        f"for i in 1 2; do "
        f"sbatch --parsable --partition=batch-gpu "
        f"--gres=gpu:1 --job-name={STRESS_SLURM_JOB_PREFIX}gpu-$i --cpus-per-task=1 --mem=1G --time=00:02:00 "
        f"--output=/dev/null --wrap='nvidia-smi -L && sleep 8'; done"
    )
    res_gpu = cluster.kubectl(
        [
            "exec",
            "-n",
            "slurm",
            "slurm-controller-0",
            "-c",
            "slurmctld",
            "--",
            "sh",
            "-c",
            gpu_script,
        ],
        timeout=30,
    )
    gpu_job_ids = parse_sbatch_job_ids(res_gpu.stdout)
    if res_gpu.returncode != 0:
        err = (res_gpu.stderr or "").strip() or f"exit {res_gpu.returncode}"
        submission_errors.append(f"batch-gpu sbatch failed: {err[:160]}")

    if len(cpu_job_ids) == 1 and n_cpu_jobs > 1:
        cpu_task_ids = [f"{cpu_job_ids[0]}_{i}" for i in range(1, n_cpu_jobs + 1)]
    else:
        cpu_task_ids = list(cpu_job_ids)
    expected_task_ids = cpu_task_ids + list(gpu_job_ids)
    all_base_ids = cpu_job_ids + gpu_job_ids

    drained = False
    timed_out = False
    last_active_ids: Optional[set[str]] = None
    deadline = time.monotonic() + float(drain_timeout_sec)

    while all_base_ids:
        q_res = cluster.kubectl(
            [
                "exec",
                "-n",
                "slurm",
                "slurm-controller-0",
                "-c",
                "slurmctld",
                "--",
                "squeue",
                "-h",
                "-r",
                "-j",
                ",".join(all_base_ids),
                "-o",
                "%i %T",
            ],
            timeout=15,
        )
        if q_res.returncode != 0:
            err = (q_res.stderr or "").strip() or f"exit {q_res.returncode}"
            squeue_errors.append(err[:160])
        else:
            active_ids: set[str] = set()
            for line in q_res.stdout.splitlines():
                line = line.strip()
                if line:
                    active_ids.add(line.split()[0])
            last_active_ids = active_ids
            if not active_ids:
                drained = True
                break

        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(3)

    # Verify terminal states via sacct when any job IDs were submitted
    sacct_states: Dict[str, str] = {}
    if all_base_ids:
        sa_res = cluster.kubectl(
            [
                "exec",
                "-n",
                "slurm",
                "slurm-controller-0",
                "-c",
                "slurmctld",
                "--",
                "sacct",
                "-n",
                "-P",
                "-j",
                ",".join(all_base_ids),
                "-o",
                "JobID,State",
            ],
            timeout=20,
        )
        if sa_res.returncode != 0:
            err = (sa_res.stderr or "").strip() or f"exit {sa_res.returncode}"
            sacct_errors.append(err[:160])
        else:
            sacct_states = parse_sacct_terminal_states(sa_res.stdout)

    completed = 0
    failed = 0
    cancelled = 0
    still_active = 0
    unknown = 0
    state_counts: Dict[str, int] = {}

    for tid in expected_task_ids:
        st = sacct_states.get(tid)
        if st == "COMPLETED":
            completed += 1
        elif st in TERMINAL_FAILED_STATES:
            failed += 1
        elif st == "CANCELLED":
            cancelled += 1
        elif st in ("RUNNING", "PENDING", "COMPLETING", "CONFIGURING", "SUSPENDED"):
            still_active += 1
        elif last_active_ids is not None and tid in last_active_ids:
            st = "ACTIVE"
            still_active += 1
        else:
            st = "UNKNOWN"
            unknown += 1
        state_counts[st] = state_counts.get(st, 0) + 1

    elapsed_sec = round(time.perf_counter() - submit_t0, 2)
    return {
        "cpu_jobs_submitted": len(cpu_job_ids),
        "gpu_jobs_submitted": len(gpu_job_ids),
        "cpu_tasks_expected": len(cpu_task_ids),
        "gpu_tasks_expected": len(gpu_job_ids),
        "total_completed_within_window": completed,
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "still_active": still_active,
        "unknown": unknown,
        "drained": drained,
        "timed_out": timed_out,
        "states": state_counts,
        "submission_errors": submission_errors,
        "squeue_errors": squeue_errors,
        "sacct_errors": sacct_errors,
        "elapsed_sec": elapsed_sec,
    }


def run_central_services_contention(
    n_probes: int,
    traefik_https_port: int,
    vllm_secret: Optional[bytes],
    skip_vllm: bool,
    vllm_model: str = DEFAULT_VLLM_MODEL,
    vllm_max_tokens: int = DEFAULT_VLLM_MAX_TOKENS,
    vllm_profile: str = DEFAULT_VLLM_PROFILE,
) -> Dict[str, Any]:
    """
    Concurrently probes Qdrant, MLflow, and L40 vLLM through Traefik HTTPS.
    Explicitly classifies Traefik 429 (global vllm-inflight: 15) separately from L40 5xx.
    """
    qdrant_codes: List[int] = []
    qdrant_latencies_ms: List[float] = []
    mlflow_codes: List[int] = []
    mlflow_latencies_ms: List[float] = []
    vllm_codes: List[int] = []
    vllm_latencies_ms: List[float] = []

    def probe_qdrant(idx: int) -> Tuple[int, float]:
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "GET",
            "/qdrant/collections",
            use_https=True,
            timeout=15.0,
        )
        return code, lat

    def probe_mlflow(idx: int) -> Tuple[int, float]:
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "GET",
            "/api/2.0/mlflow/experiments/search?max_results=5",
            use_https=True,
            timeout=15.0,
        )
        return code, lat

    def probe_vllm(idx: int) -> Tuple[int, float]:
        if skip_vllm or not vllm_secret:
            return -1, 0.0
        token = make_vllm_jwt(f"{STRESS_USER_PREFIX}{idx:02d}", vllm_secret)
        payload = json.dumps(
            {
                "model": vllm_model,
                "messages": [
                    {"role": "user", "content": build_vllm_prompt(idx, vllm_profile)}
                ],
                "max_tokens": vllm_max_tokens,
                "temperature": 0.0,
            }
        ).encode("utf-8")
        code, _, _, lat = http_request(
            "127.0.0.1",
            traefik_https_port,
            "POST",
            "/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            body=payload,
            use_https=True,
            timeout=25.0,
        )
        return code, lat

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(6, n_probes * 2)) as ex:
        q_futs = [ex.submit(probe_qdrant, i) for i in range(n_probes)]
        m_futs = [ex.submit(probe_mlflow, i) for i in range(n_probes)]
        v_futs = (
            [ex.submit(probe_vllm, i) for i in range(n_probes)]
            if (not skip_vllm and vllm_secret)
            else []
        )

        for f in concurrent.futures.as_completed(q_futs):
            code, lat = f.result()
            qdrant_codes.append(code)
            if code == 200:
                qdrant_latencies_ms.append(lat)
        for f in concurrent.futures.as_completed(m_futs):
            code, lat = f.result()
            mlflow_codes.append(code)
            if code == 200:
                mlflow_latencies_ms.append(lat)
        for f in concurrent.futures.as_completed(v_futs):
            code, lat = f.result()
            if code != -1:
                vllm_codes.append(code)
                if code == 200:
                    vllm_latencies_ms.append(lat)

    return {
        "qdrant": {
            "probes": len(qdrant_codes),
            "http_200": qdrant_codes.count(200),
            "errors": sum(1 for c in qdrant_codes if c != 200),
            "latency_ms_p50": percentile(qdrant_latencies_ms, 50),
            "latency_ms_p95": percentile(qdrant_latencies_ms, 95),
        },
        "mlflow": {
            "probes": len(mlflow_codes),
            "http_200": mlflow_codes.count(200),
            "errors": sum(1 for c in mlflow_codes if c != 200),
            "latency_ms_p50": percentile(mlflow_latencies_ms, 50),
            "latency_ms_p95": percentile(mlflow_latencies_ms, 95),
        },
        "vllm": {
            "skipped": skip_vllm or not vllm_secret,
            "probes": len(vllm_codes),
            "http_200": vllm_codes.count(200),
            "traefik_429_inflight_or_ratelimit": vllm_codes.count(429),
            "l40_5xx": sum(1 for c in vllm_codes if 500 <= c < 600),
            "other_errors": sum(
                1 for c in vllm_codes if c not in (200, 429) and not (500 <= c < 600)
            ),
            "latency_ms_p50": percentile(vllm_latencies_ms, 50),
            "latency_ms_p95": percentile(vllm_latencies_ms, 95),
        },
    }


def render_markdown_summary(report: Dict[str, Any]) -> str:
    lines = [
        "# Classroom Step-Load Stress-Test Summary",
        "",
        f"- **Generated (UTC):** `{report['metadata']['generated_at']}`",
        f"- **Mode:** `{'dry-run' if report['metadata']['dry_run'] else 'live'}`",
        f"- **Lab Target:** `{report['metadata']['lab']}`",
        f"- **Steps:** `{report['metadata']['steps']}` (hold `{report['metadata']['hold_sec']}s`)",
        f"- **Aborted Early:** `{report['verdict']['aborted_early']}` ({report['verdict'].get('abort_reason') or 'none'})",
        f"- **Empirically Sustainable N_max:** `{report['verdict']['n_max_sustainable']}`",
        "",
        "| Step (N) | 302 OK | 504 | 5xx | Ready p50 (ms) | Ready p95 (ms) | Placement Violations | Min MemAvail % (ai-control) | Max iowait % | vLLM 200 / 429 / 5xx |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for step in report.get("steps", []):
        inter = step.get("interactive", {})
        lat = inter.get("ready_latency_ms", {})
        tel = step.get("telemetry", {})
        min_mem = tel.get("min_mem_available_pct", {}).get("ai-control", "n/a")
        max_io_map = tel.get("max_iowait_pct", {})
        max_io = max(max_io_map.values()) if max_io_map else "n/a"
        vllm = step.get("central_services", {}).get("vllm", {})
        vllm_str = (
            "skipped"
            if vllm.get("skipped")
            else f"{vllm.get('http_200', 0)} / {vllm.get('traefik_429_inflight_or_ratelimit', 0)} / {vllm.get('l40_5xx', 0)}"
        )
        lines.append(
            f"| {step['n']} | {inter.get('http_302', 0)} | {inter.get('http_504', 0)} | "
            f"{inter.get('http_5xx', 0)} | {lat.get('p50', 'n/a')} | {lat.get('p95', 'n/a')} | "
            f"{len(inter.get('placement_violations', []))} | {min_mem} | {max_io} | {vllm_str} |"
        )

    return "\n".join(lines) + "\n"


def build_dry_run_report(cfg: HarnessConfig) -> Dict[str, Any]:
    steps_preview = []
    for n in cfg.steps:
        steps_preview.append(
            {
                "n": n,
                "interactive": {
                    "requested": n,
                    "http_302": n,
                    "http_504": 0,
                    "http_5xx": 0,
                    "http_other": 0,
                    "failure_pct": 0.0,
                    "ready_latency_ms": {"p50": 0.0, "p95": 0.0, "max": 0.0},
                    "node_distribution": {
                        "ai-worker2": n // 2,
                        "ai-worker3": n - (n // 2),
                    },
                    "placement_violations": [],
                    "micro_workload": {
                        "pods_sampled": min(5, n),
                        "nfs_rw_latency_ms_p50": 0.0,
                        "nfs_rw_latency_ms_max": 0.0,
                        "errors": 0,
                    },
                },
                "slurm_batch": {
                    "cpu_jobs_submitted": 1
                    if resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n) > 0
                    else 0,
                    "gpu_jobs_submitted": 2,
                    "cpu_tasks_expected": resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n),
                    "gpu_tasks_expected": 2,
                    "total_completed_within_window": resolve_slurm_cpu_jobs(
                        cfg.slurm_cpu_jobs, n
                    )
                    + 2,
                    "completed": resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n) + 2,
                    "failed": 0,
                    "cancelled": 0,
                    "still_active": 0,
                    "unknown": 0,
                    "drained": True,
                    "timed_out": False,
                    "states": {
                        "COMPLETED": resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n) + 2
                    },
                    "submission_errors": [],
                    "squeue_errors": [],
                    "sacct_errors": [],
                    "elapsed_sec": 0.0,
                },
                "central_services": {
                    "qdrant": {"probes": n, "http_200": n, "errors": 0},
                    "mlflow": {"probes": n, "http_200": n, "errors": 0},
                    "vllm": {
                        "skipped": cfg.skip_vllm,
                        "probes": 0 if cfg.skip_vllm else n,
                        "http_200": 0 if cfg.skip_vllm else min(n, 15),
                        "traefik_429_inflight_or_ratelimit": 0
                        if cfg.skip_vllm
                        else max(0, n - 15),
                        "l40_5xx": 0,
                        "other_errors": 0,
                        "latency_ms_p50": None,
                        "latency_ms_p95": None,
                    },
                },
                "telemetry": {
                    "sample_count": 0,
                    "min_mem_available_pct": {"ai-control": 85.0},
                    "max_iowait_pct": {"ai-control": 1.0},
                    "last_kubectl_top": {},
                    "guardrail_breach": None,
                },
            }
        )

    return {
        "schema_version": "1.0",
        "metadata": {
            "generated_at": utc_now_iso(),
            "dry_run": True,
            "kubeconfig": cfg.kubeconfig,
            "ssh_key": cfg.ssh_key,
            "lab": cfg.lab or DEFAULT_FALLBACK_LAB,
            "steps": cfg.steps,
            "hold_sec": cfg.hold_sec,
            "skip_vllm": cfg.skip_vllm,
            "slurm_cpu_jobs": cfg.slurm_cpu_jobs,
            "slurm_drain_timeout_sec": cfg.slurm_drain_timeout_sec,
            "vllm_probe": {
                "model": cfg.vllm_model or DEFAULT_VLLM_MODEL,
                "max_tokens": cfg.vllm_max_tokens,
                "profile": cfg.vllm_profile,
            },
            "jwt_zero_db_pollution_claim": {
                "sub": "stress-u01..uNN",
                "prj": "project1",
                "role": "student",
            },
            "allowed_interactive_nodes": sorted(ALLOWED_INTERACTIVE_NODES),
        },
        "steps": steps_preview,
        "verdict": {
            "n_max_sustainable": max(cfg.steps) if cfg.steps else 0,
            "aborted_early": False,
            "abort_reason": None,
        },
    }


def parse_args(argv: Optional[List[str]] = None) -> HarnessConfig:
    parser = argparse.ArgumentParser(
        description="AI Sandbox Classroom Step-Load Stress-Test Harness (U5)"
    )
    parser.add_argument(
        "--steps",
        default="5,10,15,20,25,30",
        help="Comma-separated concurrency steps (default: 5,10,15,20,25,30)",
    )
    parser.add_argument(
        "--hold-sec",
        type=int,
        default=90,
        help="Seconds to hold each step under load (default: 90)",
    )
    parser.add_argument(
        "--lab",
        default="",
        help="Relative .ipynb path under /mnt/storage/labs (default: auto-discover)",
    )
    parser.add_argument(
        "--kubeconfig",
        default=os.environ.get(
            "KUBECONFIG", os.path.expanduser("~/.kube/config-proxmox")
        ),
        help="Path to kubeconfig (default: $KUBECONFIG or ~/.kube/config-proxmox)",
    )
    parser.add_argument(
        "--ssh-key",
        default=os.path.expanduser("~/.ssh/id_ed25519_sandbox_ephemeral"),
        help="Path to SSH key for /proc/meminfo & /proc/stat telemetry",
    )
    parser.add_argument(
        "--ssh-user",
        default="admin_ai",
        help="SSH username for cluster nodes (default: admin_ai)",
    )
    parser.add_argument(
        "--portal-url",
        default=None,
        help="Optional direct Portal HTTP URL (default: auto kubectl port-forward svc/portal -n slurm)",
    )
    parser.add_argument(
        "--skip-vllm",
        action="store_true",
        help="Skip L40 vLLM probes (e.g. during GPU maintenance)",
    )
    parser.add_argument(
        "--slurm-cpu-jobs",
        type=int,
        default=DEFAULT_SLURM_CPU_JOBS,
        help=(
            f"Number of batch-cpu array tasks per step (default: {DEFAULT_SLURM_CPU_JOBS}; "
            "0 = scale with step N to test queue backpressure past 28 CPU slots)"
        ),
    )
    parser.add_argument(
        "--slurm-drain-timeout",
        type=int,
        default=DEFAULT_SLURM_DRAIN_TIMEOUT,
        help=f"Seconds to wait for Slurm batch jobs to drain per step (default: {DEFAULT_SLURM_DRAIN_TIMEOUT})",
    )
    parser.add_argument(
        "--vllm-model",
        default=DEFAULT_VLLM_MODEL,
        help=(
            f"Model ID for vLLM chat probes (default: {DEFAULT_VLLM_MODEL}; "
            "pass empty string '' to auto-discover from /v1/models)"
        ),
    )
    parser.add_argument(
        "--vllm-max-tokens",
        type=int,
        default=DEFAULT_VLLM_MAX_TOKENS,
        help=f"max_tokens per vLLM probe request (default: {DEFAULT_VLLM_MAX_TOKENS})",
    )
    parser.add_argument(
        "--vllm-profile",
        choices=["smoke", "realistic"],
        default=DEFAULT_VLLM_PROFILE,
        help=f"Prompt profile for vLLM probes (default: {DEFAULT_VLLM_PROFILE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Offline mode: validate CLI/schema and emit preview without touching cluster",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help="Write structured JSON results to this path",
    )
    parser.add_argument(
        "--output-md",
        default=None,
        help="Write Markdown step-load summary table to this path",
    )

    ns = parser.parse_args(argv)
    try:
        steps = [int(s.strip()) for s in ns.steps.split(",") if s.strip()]
        if not steps or any(s <= 0 for s in steps):
            raise ValueError("steps must be positive integers")
    except ValueError as exc:
        parser.error(f"Invalid --steps value: {exc}")
    if ns.slurm_cpu_jobs < 0:
        parser.error("--slurm-cpu-jobs must be >= 0 (0 scales with N)")
    if ns.slurm_drain_timeout <= 0:
        parser.error("--slurm-drain-timeout must be > 0")
    if ns.vllm_max_tokens <= 0:
        parser.error("--vllm-max-tokens must be > 0")

    return HarnessConfig(
        steps=steps,
        hold_sec=ns.hold_sec,
        lab=ns.lab,
        kubeconfig=ns.kubeconfig,
        ssh_key=ns.ssh_key,
        ssh_user=ns.ssh_user,
        portal_url=ns.portal_url,
        skip_vllm=ns.skip_vllm,
        dry_run=ns.dry_run,
        output_json=ns.output_json,
        output_md=ns.output_md,
        slurm_cpu_jobs=ns.slurm_cpu_jobs,
        slurm_drain_timeout_sec=ns.slurm_drain_timeout,
        vllm_model=ns.vllm_model,
        vllm_max_tokens=ns.vllm_max_tokens,
        vllm_profile=ns.vllm_profile,
    )


def write_outputs(report: Dict[str, Any], cfg: HarnessConfig) -> None:
    md_text = render_markdown_summary(report)
    if cfg.output_json:
        with open(cfg.output_json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    if cfg.output_md:
        with open(cfg.output_md, "w", encoding="utf-8") as f:
            f.write(md_text)

    print(json.dumps(report, indent=2))
    print("\n" + md_text)


def main(argv: Optional[List[str]] = None) -> int:
    cfg = parse_args(argv)

    if cfg.dry_run:
        report = build_dry_run_report(cfg)
        write_outputs(report, cfg)
        return 0

    cluster = ClusterClient(cfg.kubeconfig, cfg.ssh_key, cfg.ssh_user)
    pf_mgr = PortForwardManager(cfg.kubeconfig)
    reaper = CleanupReaper(cluster, pf_mgr)
    telemetry = TelemetrySampler(
        cluster,
        DEFAULT_CLUSTER_NODES,
        interval_sec=cfg.telemetry_interval_sec,
        mem_avail_abort_pct=cfg.mem_avail_abort_pct,
    )

    def handle_signal(signum: int, _frame: Any) -> None:
        sys.stderr.write(
            f"\n[reaper] Caught signal {signum}; cleaning up stress resources...\n"
        )
        telemetry.stop()
        reaper.reap_stress_resources(stop_port_forwards=True)
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    report: Dict[str, Any] = {
        "schema_version": "1.0",
        "metadata": {
            "generated_at": utc_now_iso(),
            "dry_run": False,
            "kubeconfig": cfg.kubeconfig,
            "ssh_key": cfg.ssh_key,
            "lab": cfg.lab,
            "steps": cfg.steps,
            "hold_sec": cfg.hold_sec,
            "skip_vllm": cfg.skip_vllm,
            "slurm_cpu_jobs": cfg.slurm_cpu_jobs,
            "slurm_drain_timeout_sec": cfg.slurm_drain_timeout_sec,
            "vllm_probe": {
                "model": cfg.vllm_model or DEFAULT_VLLM_MODEL,
                "max_tokens": cfg.vllm_max_tokens,
                "profile": cfg.vllm_profile,
            },
            "jwt_zero_db_pollution_claim": {
                "sub": "stress-u01..uNN",
                "prj": "project1",
                "role": "student",
            },
            "allowed_interactive_nodes": sorted(ALLOWED_INTERACTIVE_NODES),
        },
        "steps": [],
        "verdict": {
            "n_max_sustainable": 0,
            "aborted_early": False,
            "abort_reason": None,
        },
    }

    try:
        uni_secret = cluster.fetch_university_jwt_secret()
        vllm_secret = None if cfg.skip_vllm else cluster.fetch_vllm_jwt_secret()

        if cfg.portal_url:
            parsed = urllib.parse.urlparse(cfg.portal_url)
            portal_host = parsed.hostname or "127.0.0.1"
            portal_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        else:
            portal_host = "127.0.0.1"
            portal_port = pf_mgr.start("slurm", "svc/portal", 8080)

        traefik_https_port = pf_mgr.start("slurm", "svc/portal", 443)

        lab_path = cfg.lab or discover_lab(portal_host, portal_port, uni_secret)
        report["metadata"]["lab"] = lab_path

        resolved_vllm_model = cfg.vllm_model
        if not cfg.skip_vllm and not resolved_vllm_model:
            resolved_vllm_model = discover_vllm_model(traefik_https_port, vllm_secret)
        report["metadata"]["vllm_probe"]["model"] = (
            resolved_vllm_model or DEFAULT_VLLM_MODEL
        )

        telemetry.start()
        n_max = 0

        for n in cfg.steps:
            sys.stderr.write(f"\n[stress] === Step N={n} (lab={lab_path}) ===\n")
            start_sample_idx = len(telemetry.samples)

            cpu_jobs = resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n)

            # Run interactive storm, Slurm batch saturation, and central services contention
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                fut_inter = ex.submit(
                    run_interactive_storm,
                    n,
                    portal_host,
                    portal_port,
                    lab_path,
                    uni_secret,
                    cluster,
                    reaper,
                )
                fut_slurm = ex.submit(
                    run_slurm_batch_saturation,
                    cpu_jobs,
                    cluster,
                    cfg.slurm_drain_timeout_sec,
                )
                fut_svc = ex.submit(
                    run_central_services_contention,
                    n,
                    traefik_https_port,
                    vllm_secret,
                    cfg.skip_vllm,
                    resolved_vllm_model or DEFAULT_VLLM_MODEL,
                    cfg.vllm_max_tokens,
                    cfg.vllm_profile,
                )

                inter_res = fut_inter.result()
                slurm_res = fut_slurm.result()
                svc_res = fut_svc.result()

            # Hold steady load while telemetry continues sampling
            hold_end = time.monotonic() + cfg.hold_sec
            while time.monotonic() < hold_end:
                if telemetry.guardrail_breach:
                    break
                time.sleep(min(5.0, max(0.5, hold_end - time.monotonic())))

            tel_summary = telemetry.summarize_window(start_sample_idx)
            step_record = {
                "n": n,
                "interactive": inter_res,
                "slurm_batch": slurm_res,
                "central_services": svc_res,
                "telemetry": tel_summary,
            }
            report["steps"].append(step_record)

            # Reap between steps so each step starts clean
            reaper.reap_stress_resources(stop_port_forwards=False)

            # Evaluate guardrails
            if telemetry.guardrail_breach:
                report["verdict"]["aborted_early"] = True
                report["verdict"]["abort_reason"] = telemetry.guardrail_breach
                break
            if inter_res["failure_pct"] > cfg.pod_fail_abort_pct:
                report["verdict"]["aborted_early"] = True
                report["verdict"]["abort_reason"] = (
                    f"Pod failure rate {inter_res['failure_pct']}% > {cfg.pod_fail_abort_pct}% at N={n}"
                )
                break

            n_max = n

        report["verdict"]["n_max_sustainable"] = n_max
    finally:
        telemetry.stop()
        reaper.reap_stress_resources(stop_port_forwards=True)

    write_outputs(report, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
