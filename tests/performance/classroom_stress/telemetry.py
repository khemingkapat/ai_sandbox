"""Background dual-telemetry sampler (kubectl top + SSH /proc/meminfo & /proc/stat)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
from typing import Any

from .cluster import ClusterClient
from .config import utc_now_iso


class TelemetrySampler:
    """Background node telemetry sampler for K8s metrics and Linux `/proc` stats.

    Collects:
    1. `kubectl top nodes` (workingSet) + node Ready state.
    2. SSH `/proc/meminfo` (MemTotal, MemAvailable, MemAvailable%) + `/proc/stat` (iowait%).
    Never triggers false RAM aborts on Linux buff/cache.

    Attributes:
        cluster: Cluster client used for `kubectl` and SSH telemetry queries.
        nodes: Mapping of cluster node name to IP address.
        interval_sec: Polling interval in seconds between samples.
        mem_avail_abort_pct: Guardrail threshold for node `MemAvailable` percentage.
        samples: Accumulated list of collected telemetry sample dictionaries.
        guardrail_breach: First guardrail breach reason observed, or `None`.
    """

    def __init__(
        self,
        cluster: ClusterClient,
        nodes: dict[str, str],
        interval_sec: int = 5,
        mem_avail_abort_pct: float = 10.0,
    ):
        """Initialize the background telemetry sampler.

        Args:
            cluster: Cluster client used to run `kubectl` and SSH probes.
            nodes: Mapping of node name to IP address for SSH `/proc` polling.
            interval_sec: Sampling interval in seconds.
            mem_avail_abort_pct: Abort threshold for node `MemAvailable` percentage.
        """
        self.cluster = cluster
        self.nodes = nodes
        self.interval_sec = interval_sec
        self.mem_avail_abort_pct = mem_avail_abort_pct
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.samples: list[dict[str, Any]] = []
        self.guardrail_breach: str | None = None
        self._prev_cpu_stat: dict[str, tuple[int, int]] = {}

    def _sample_node_proc(self, node_name: str, ip: str) -> dict[str, Any]:
        cmd = (
            "awk '/^(MemTotal|MemAvailable|Buffers|Cached):/ {print $1, $2}' /proc/meminfo; "
            "echo '---'; "
            "head -n 1 /proc/stat"
        )
        res = self.cluster.ssh(ip, cmd, timeout=8)
        if res.returncode != 0:
            return {"ssh_ok": False, "error": res.stderr.strip()[:120]}

        mem_kb: dict[str, int] = {}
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
                    with contextlib.suppress(ValueError):
                        mem_kb[key] = int(parts[1])
            elif line.startswith("cpu "):
                cpu_line = line

        mem_total = mem_kb.get("MemTotal", 0)
        mem_avail = mem_kb.get("MemAvailable", 0)
        mem_avail_pct = round((mem_avail / mem_total) * 100.0, 2) if mem_total > 0 else None

        iowait_pct: float | None = None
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

    def sample_once(self) -> dict[str, Any]:
        """Collect a single telemetry snapshot across Kubernetes and SSH `/proc`.

        Evaluates node readiness and `MemAvailable%` guardrails and records the
        first observed breach on `self.guardrail_breach`.

        Returns:
            Telemetry sample dictionary containing timestamp, node readiness,
            `kubectl top` metrics, per-node `/proc` stats, and any breach string.
        """
        ts = utc_now_iso()
        node_ready = self.cluster.get_nodes_status()
        top_nodes = self.cluster.get_kubectl_top_nodes()
        proc_stats: dict[str, dict[str, Any]] = {}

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

        # Check guardrails (MemAvailable < abort threshold or node NotReady)
        breach: str | None = None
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
        """Start the background daemon thread that samples telemetry periodically."""
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the sampling loop to exit and join the background thread."""
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def summarize_window(self, start_idx: int) -> dict[str, Any]:
        """Summarize telemetry samples collected from `start_idx` onward.

        Args:
            start_idx: Starting index into `self.samples` for the current step window.

        Returns:
            Dictionary with sample count, per-node minimum `MemAvailable%`,
            per-node maximum `iowait%`, last `kubectl top` snapshot, and any
            guardrail breach string. Returns an empty dictionary if no samples exist.
        """
        with self._lock:
            window = self.samples[start_idx:]
        if not window:
            return {}

        min_mem_avail_pct: dict[str, float] = {}
        max_iowait_pct: dict[str, float] = {}
        for sample in window:
            for node, st in sample.get("proc_telemetry", {}).items():
                ma = st.get("mem_available_pct")
                if ma is not None and (
                    node not in min_mem_avail_pct or ma < min_mem_avail_pct[node]
                ):
                    min_mem_avail_pct[node] = ma
                io = st.get("iowait_pct")
                if io is not None and (node not in max_iowait_pct or io > max_iowait_pct[node]):
                    max_iowait_pct[node] = io

        return {
            "sample_count": len(window),
            "min_mem_available_pct": min_mem_avail_pct,
            "max_iowait_pct": max_iowait_pct,
            "last_kubectl_top": window[-1].get("kubectl_top", {}),
            "guardrail_breach": self.guardrail_breach,
        }
