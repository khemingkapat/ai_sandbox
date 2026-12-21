"""Interactive JupyterLab pod launch storm and micro-workload verification."""

from __future__ import annotations

import concurrent.futures
import json
import time
from typing import Any

from .auth_http import http_request, make_unified_student_jwt
from .cluster import CleanupReaper, ClusterClient
from .config import (
    ALLOWED_INTERACTIVE_NODES,
    DEFAULT_FALLBACK_LAB,
    STRESS_REAL_ACCOUNTS,
    STRESS_SCRATCH_PREFIX,
    STRESS_USER_PREFIX,
    percentile,
)


def discover_lab(portal_host: str, portal_port: int, jwt_secret: bytes) -> str:
    """Discover the first available lab notebook via ``GET /api/labs``.

    Args:
        portal_host: Hostname or IP address serving the Portal HTTP API.
        portal_port: TCP port serving the Portal HTTP API.
        jwt_secret: Shared HS256 signing secret used to mint a probe JWT.

    Returns:
        Relative path of the first discovered lab, or ``DEFAULT_FALLBACK_LAB``
        if discovery fails or returns no labs.
    """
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
) -> dict[str, Any]:
    """Launch N interactive JupyterLab sessions via Portal POST /jobs/submit.

    Cycles pre-existing Slurm/POSIX accounts (user1, prj=project1) to avoid Postgres
    pollution while exercising slurm-bridge-scheduler, Burstable QoS, and Traefik dynamic
    routing. Polls each session's proxied Jupyter /api endpoint up to 35s, classifying
    readiness within Portal's 20s /launch SLO (http_302_equiv) vs >20s (http_504_equiv).

    Args:
        n_users: Number of concurrent interactive session launches to attempt.
        portal_host: Hostname or IP address serving the Portal HTTP API.
        portal_port: TCP port serving the Portal HTTP API.
        lab_path: Target lab notebook path associated with the stress step.
        jwt_secret: Shared HS256 signing secret used to mint student JWTs.
        cluster: Cluster client for pod inspection and micro-workload exec probes.
        reaper: Cleanup reaper used to register launched session IDs.

    Returns:
        Summary dictionary containing HTTP status counts, failure percentage,
        readiness latency percentiles, pod placement distribution, placement
        violations, and NFS micro-workload metrics.
    """
    submit_payload = json.dumps({"app_id": "jupyterlab"}).encode("utf-8")

    def launch_one(idx: int) -> dict[str, Any]:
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
                # Classify <= 20s as 302 OK (Portal /launch SLO), >20s as 504
                eff_status = 302 if elapsed_ms <= 20000.0 else 504
                return {
                    "user": sub,
                    "session_id": sid,
                    "status": eff_status,
                    "ready": True,
                    "latency_ms": elapsed_ms,
                    "error": "" if eff_status == 302 else f"exceeded 20s SLO ({elapsed_ms}ms)",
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

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_users) as ex:
        futs = [ex.submit(launch_one, i) for i in range(1, n_users + 1)]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    created_sids = {r["session_id"] for r in results if r.get("session_id")}
    http_302 = sum(1 for r in results if r["status"] == 302)
    http_504 = sum(1 for r in results if r["status"] == 504)
    http_5xx = sum(1 for r in results if 500 <= r["status"] < 600 and r["status"] != 504)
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
    node_distribution: dict[str, int] = {}
    placement_violations: list[dict[str, str]] = []
    running_pods: list[str] = []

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
                if node_name not in ALLOWED_INTERACTIVE_NODES and node_name != "unscheduled":
                    placement_violations.append(
                        {"pod": pod_name, "user": user, "node": node_name}
                    )
                if phase == "Running":
                    running_pods.append(pod_name)
        except json.JSONDecodeError:
            pass

    # Micro-workload inside up to 5 running pods (CPU + RAM + NFS write/read)
    nfs_latencies_ms: list[float] = []
    micro_errors = 0

    def run_micro_in_pod(pod_name: str) -> tuple[float | None, bool]:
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
            "nfs_rw_latency_ms_max": round(max(nfs_latencies_ms), 2) if nfs_latencies_ms else None,
            "errors": micro_errors,
        },
    }
