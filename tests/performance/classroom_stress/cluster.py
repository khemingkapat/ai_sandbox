"""kubectl/SSH cluster client, port-forward manager, and aggressive cleanup reaper."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import socket
import subprocess
import threading
import time
from typing import Any

from .config import (
    DEFAULT_CLUSTER_NODES,
    DEFAULT_UNIVERSITY_JWT_SECRET,
    STRESS_SCRATCH_PREFIX,
    STRESS_SLURM_JOB_PREFIX,
    STRESS_USER_PREFIX,
    find_free_port,
)


class ClusterClient:
    """Thin stdlib wrapper around kubectl and unattended SSH.

    Attributes:
        kubeconfig: Path to the Kubernetes kubeconfig file.
        ssh_key: Path to the SSH private key used for cluster node commands.
        ssh_user: SSH username for cluster nodes.
    """

    def __init__(self, kubeconfig: str, ssh_key: str, ssh_user: str):
        """Initialize the cluster client with kubeconfig and SSH credentials.

        Args:
            kubeconfig: Path to the kubeconfig file (empty string uses ambient env).
            ssh_key: Path to the SSH private key file.
            ssh_user: SSH username for connecting to cluster nodes.
        """
        self.kubeconfig = kubeconfig
        self.ssh_key = ssh_key
        self.ssh_user = ssh_user
        self._env = os.environ.copy()
        if kubeconfig:
            self._env["KUBECONFIG"] = kubeconfig

    def kubectl(
        self, args: list[str], timeout: int = 30, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Execute a ``kubectl`` command using the configured kubeconfig environment.

        Args:
            args: Arguments appended after ``kubectl``.
            timeout: Command timeout in seconds.
            check: If ``True``, raise ``CalledProcessError`` on non-zero exit status.

        Returns:
            Completed subprocess result with captured text stdout and stderr.

        Raises:
            subprocess.CalledProcessError: If ``check`` is ``True`` and kubectl fails.
            subprocess.TimeoutExpired: If the command exceeds ``timeout`` seconds.
        """
        cmd = ["kubectl", *args]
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
    ) -> subprocess.CompletedProcess[str]:
        """Execute a non-interactive SSH command on a cluster node.

        Args:
            host_ip: Target node IP address or hostname.
            remote_cmd: Shell command string executed on the remote host.
            timeout: Command and connect timeout ceiling in seconds.

        Returns:
            Completed subprocess result with captured text stdout and stderr.
        """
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
        """Read ``UNIVERSITY_JWT_SECRET`` from ``deploy/hpc-portal`` in namespace ``slurm``.

        Returns:
            UTF-8 encoded secret bytes, falling back to
            ``DEFAULT_UNIVERSITY_JWT_SECRET`` if the env var is absent or unreadable.
        """
        jsonpath = (
            'jsonpath={.spec.template.spec.containers[0].env'
            '[?(@.name=="UNIVERSITY_JWT_SECRET")].value}'
        )
        res = self.kubectl(
            ["get", "deploy", "hpc-portal", "-n", "slurm", "-o", jsonpath],
            timeout=15,
        )
        val = res.stdout.strip() if res.returncode == 0 else ""
        if not val:
            val = DEFAULT_UNIVERSITY_JWT_SECRET
        return val.encode("utf-8")

    def fetch_vllm_jwt_secret(self) -> bytes | None:
        """Read and base64-decode ``jwt.key`` from Secret ``slurm-auth-jwt``.

        Returns:
            Decoded JWT signing key bytes, or ``None`` if unavailable or invalid.
        """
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

    def get_nodes_status(self) -> dict[str, str]:
        """Query Kubernetes node readiness via ``kubectl get nodes -o json``.

        Returns:
            Mapping of node name to ``"Ready"``, ``"NotReady"``, or ``"Unknown"``.
            Returns an empty dictionary if the query or JSON decode fails.
        """
        res = self.kubectl(["get", "nodes", "-o", "json"], timeout=15)
        if res.returncode != 0:
            return {}
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            return {}
        out: dict[str, str] = {}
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

    def get_kubectl_top_nodes(self) -> dict[str, dict[str, str]]:
        """Query current CPU and memory working-set usage via ``kubectl top nodes``.

        Returns:
            Mapping of node name to ``cpu_cores``, ``cpu_pct``, ``mem_working_set``,
            and ``mem_pct`` strings. Returns an empty dictionary on failure.
        """
        res = self.kubectl(["top", "nodes", "--no-headers"], timeout=15)
        if res.returncode != 0:
            return {}
        metrics: dict[str, dict[str, str]] = {}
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
    """Manages local kubectl port-forward processes with clean teardown.

    Attributes:
        kubeconfig: Path to the Kubernetes kubeconfig file.
    """

    def __init__(self, kubeconfig: str):
        """Initialize the port-forward manager.

        Args:
            kubeconfig: Path to the kubeconfig file (empty string uses ambient env).
        """
        self.kubeconfig = kubeconfig
        self._env = os.environ.copy()
        if kubeconfig:
            self._env["KUBECONFIG"] = kubeconfig
        self._procs: list[subprocess.Popen[str]] = []

    def start(self, namespace: str, resource: str, remote_port: int) -> int:
        """Start a loopback ``kubectl port-forward`` and wait until it accepts TCP.

        Args:
            namespace: Kubernetes namespace owning the target resource.
            resource: Target resource reference (for example, ``"svc/portal"``).
            remote_port: Port number on the target Kubernetes resource.

        Returns:
            Local TCP port bound on ``127.0.0.1``.

        Raises:
            RuntimeError: If the subprocess exits early or fails to listen within 15s.
        """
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
                    f"port-forward {namespace}/{resource}:{remote_port} "
                    f"exited early: {err.strip()}"
                )
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=0.5):
                    # Drain stderr in background so kubectl never deadlocks on a full pipe buffer.
                    def _drain(stream: Any) -> None:
                        with contextlib.suppress(OSError, ValueError):
                            for _ in stream:
                                pass

                    if proc.stderr is not None:
                        threading.Thread(target=_drain, args=(proc.stderr,), daemon=True).start()
                    return local_port
            except OSError:
                time.sleep(0.25)

        raise RuntimeError(
            f"Timed out waiting for port-forward 127.0.0.1:{local_port} "
            f"-> {namespace}/{resource}:{remote_port}"
        )

    def stop_all(self) -> None:
        """Terminate all managed port-forward subprocesses and close their stderr pipes."""
        for proc in self._procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    with contextlib.suppress(Exception):
                        proc.kill()
            if proc.stderr is not None:
                with contextlib.suppress(OSError, ValueError):
                    proc.stderr.close()
        self._procs.clear()


class CleanupReaper:
    """Aggressive cleanup reaper guaranteed to run on exit, exceptions, SIGINT, and SIGTERM.

    Catches pods leaked by Portal 504 timeouts by matching label user^=stress-u,
    tracked HTTP 302 sessionIDs, or pods created after the baseline snapshot.

    Attributes:
        cluster: Cluster client used to issue kubectl and SSH cleanup commands.
        pf_mgr: Port-forward manager stopped on final teardown.
    """

    def __init__(self, cluster: ClusterClient, pf_mgr: PortForwardManager):
        """Snapshot baseline interactive pods and prepare the cleanup reaper.

        Args:
            cluster: Cluster client for kubectl and SSH operations.
            pf_mgr: Port-forward manager associated with this run.
        """
        self.cluster = cluster
        self.pf_mgr = pf_mgr
        self._lock = threading.Lock()
        self._tracked_sessions: set[str] = set()
        self._baseline_pods: set[str] = self._snapshot_session_pods()

    def _snapshot_session_pods(self) -> set[str]:
        res = self.cluster.kubectl(
            [
                "get",
                "pods",
                "-n",
                "workload",
                "-l",
                "app=interactive-session",
                "-o",
                "jsonpath={range .items[*]}{.metadata.name}{\"\\n\"}{end}",
            ],
            timeout=10,
        )
        if res.returncode != 0:
            return set()
        return {line.strip() for line in res.stdout.splitlines() if line.strip()}

    def register_session(self, session_id: str) -> None:
        """Record a launched session ID so its resources are reaped on cleanup.

        Args:
            session_id: Non-empty interactive session identifier to track.
        """
        if session_id:
            with self._lock:
                self._tracked_sessions.add(session_id)

    def reap_stress_resources(self, stop_port_forwards: bool = False) -> dict[str, Any]:
        """Delete stress workload pods, services, ingresses, Traefik files, jobs, and scratch data.

        Args:
            stop_port_forwards: When ``True``, skips waiting for pod termination and
                stops all managed port-forward subprocesses at the end.

        Returns:
            Dictionary summarizing counts of deleted Kubernetes resources, removed
            Traefik dynamic route files, Slurm cancellation status, and scratch cleanup.
        """
        with self._lock:
            summary: dict[str, Any] = {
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
            pod_names: list[str] = []
            if res.returncode == 0:
                try:
                    data = json.loads(res.stdout)
                    for item in data.get("items", []):
                        pod_name = item["metadata"]["name"]
                        labels = item.get("metadata", {}).get("labels", {})
                        user = labels.get("user", "")
                        sid = labels.get("session-id", "")
                        is_new_since_start = pod_name not in self._baseline_pods
                        if (
                            user.startswith(STRESS_USER_PREFIX)
                            or sid in session_ids_set
                            or is_new_since_start
                        ):
                            pod_names.append(pod_name)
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
                        *pod_names,
                    ],
                    timeout=30,
                )
                summary["pods_deleted"] = len(pod_names)
                if not stop_port_forwards:
                    target_set = set(pod_names)
                    wait_deadline = time.monotonic() + 30.0
                    while time.monotonic() < wait_deadline:
                        remaining = self._snapshot_session_pods() & target_set
                        if not remaining:
                            break
                        time.sleep(2.0)

            if session_ids:
                svcs = [f"svc-{sid}" for sid in session_ids]
                ings = [f"ing-{sid}" for sid in session_ids]
                self.cluster.kubectl(
                    ["delete", "svc", "-n", "workload", "--ignore-not-found=true", *svcs],
                    timeout=20,
                )
                self.cluster.kubectl(
                    ["delete", "ingress", "-n", "workload", "--ignore-not-found=true", *ings],
                    timeout=20,
                )
                summary["services_deleted"] = len(svcs)
                summary["ingresses_deleted"] = len(ings)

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
                summary["slurm_jobs_cancelled"] = 1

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
