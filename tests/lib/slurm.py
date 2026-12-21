"""Pure parsers and DI-friendly Slurm client wrapping KubeClient.exec."""

from __future__ import annotations

import re
import time
from collections.abc import Collection
from dataclasses import dataclass

from tests.lib.kube import KubeClient

_UUID_RE = re.compile(r"(gpu-[0-9a-f-]+)", re.IGNORECASE)


@dataclass(frozen=True)
class SinfoNode:
    """Single node entry parsed from `sinfo -h -o '%N|%G'`."""

    node: str
    gres: str


@dataclass(frozen=True)
class SqueueJob:
    """Single job entry parsed from `squeue -h -o '%T|%R'`."""

    job_id: str
    state: str
    reason: str


def normalize_gpu_uuid(raw: str) -> str:
    """Extract and lowercase a canonical `gpu-...` UUID from nvidia-smi or NVML output."""
    match = _UUID_RE.search(raw)
    return match.group(1).lower() if match else ""


def parse_sinfo_nodes(output: str) -> list[SinfoNode]:
    """Parse lines formatted as `<node>|<gres>` from `sinfo -h -o '%N|%G'`."""
    nodes: list[SinfoNode] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" in line:
            node, gres = line.split("|", 1)
            nodes.append(SinfoNode(node=node.strip(), gres=gres.strip()))
        else:
            nodes.append(SinfoNode(node=line, gres=""))
    return nodes


def is_partition_up(output: str) -> bool:
    """Return True when `sinfo -h -p <partition>` reports `up` and a healthy node state."""
    healthy_states = {"idle", "mix", "alloc", "plnd"}
    tokens = {tok.strip().lower().rstrip("*~-#") for tok in output.split() if tok.strip()}
    return "up" in tokens and bool(tokens & healthy_states)


def parse_squeue_job(output: str, *, job_id: str = "") -> SqueueJob | None:
    """Parse the first non-empty `<state>|<reason>` line from `squeue -h -o '%T|%R'`."""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" in line:
            state, reason = line.split("|", 1)
        else:
            state, reason = line, ""
        cleaned_reason = reason.strip().removeprefix("(").removesuffix(")")
        return SqueueJob(job_id=job_id, state=state.strip(), reason=cleaned_reason)
    return None


class SlurmClient:
    """Thin Slurm command wrapper delegating execution to KubeClient.exec."""

    def __init__(
        self,
        kube: KubeClient,
        *,
        namespace: str = "slurm",
        controller_pod: str = "slurm-controller-0",
        controller_container: str = "slurmctld",
        gpu_worker_pod: str = "slurm-worker-slurmd-gpu-0",
        gpu_worker_container: str = "slurmd",
    ) -> None:
        self._kube = kube
        self._namespace = namespace
        self._controller_pod = controller_pod
        self._controller_container = controller_container
        self._gpu_worker_pod = gpu_worker_pod
        self._gpu_worker_container = gpu_worker_container

    def _exec_controller(
        self,
        command: list[str],
        *,
        timeout: float = 30.0,
        check: bool = True,
    ) -> str:
        proc = self._kube.exec(
            self._controller_pod,
            command,
            namespace=self._namespace,
            container=self._controller_container,
            timeout=timeout,
            check=check,
        )
        return proc.stdout.strip()

    def _exec_gpu_worker(
        self,
        command: list[str],
        *,
        timeout: float = 30.0,
        check: bool = True,
    ) -> str:
        proc = self._kube.exec(
            self._gpu_worker_pod,
            command,
            namespace=self._namespace,
            container=self._gpu_worker_container,
            timeout=timeout,
            check=check,
        )
        return proc.stdout.strip()

    def partition_status(self, partition: str = "batch-gpu") -> str:
        return self._exec_controller(["sinfo", "-h", "-p", partition], check=False)

    def sinfo_nodes(self, partition: str = "batch-gpu") -> list[SinfoNode]:
        out = self._exec_controller(["sinfo", "-h", "-p", partition, "-o", "%N|%G"], check=False)
        return parse_sinfo_nodes(out)

    def sbatch_wrap(
        self,
        script: str,
        *,
        partition: str = "batch-gpu",
        gres: str = "gpu:1",
        time_limit: str = "00:02:00",
        output: str = "/dev/null",
    ) -> str:
        cmd = [
            "sbatch",
            "--parsable",
            f"--partition={partition}",
            f"--gres={gres}",
            f"--time={time_limit}",
            f"--output={output}",
            f"--wrap={script}",
        ]
        return self._exec_controller(cmd, check=True)

    def squeue_job(self, job_id: str) -> SqueueJob | None:
        out = self._exec_controller(
            ["squeue", "-h", "-j", job_id, "-o", "%T|%R"],
            check=False,
        )
        return parse_squeue_job(out, job_id=job_id)

    def sacct_state(self, job_id: str) -> str:
        out = self._exec_controller(
            ["sacct", "-j", job_id, "--format=State", "--noheader", "-P"],
            check=False,
        )
        for line in out.splitlines():
            state = line.strip()
            if state:
                return state.split()[0]
        return ""

    def scancel(self, job_id: str) -> None:
        self._exec_controller(["scancel", job_id], check=False)

    def read_worker_file(self, path: str) -> str:
        return self._exec_gpu_worker(["cat", path], check=False)

    def remove_worker_file(self, path: str) -> None:
        self._exec_gpu_worker(["rm", "-f", path], check=False)

    def wait_for_job_state(
        self,
        job_id: str,
        target_states: Collection[str],
        *,
        poll_sec: float = 2.0,
        timeout_sec: float = 60.0,
    ) -> SqueueJob | None:
        deadline = time.monotonic() + timeout_sec
        last: SqueueJob | None = None
        while time.monotonic() < deadline:
            last = self.squeue_job(job_id)
            if last is not None and last.state in target_states:
                return last
            time.sleep(poll_sec)
        return last

    def wait_for_sacct_terminal(
        self,
        job_id: str,
        *,
        poll_sec: float = 3.0,
        timeout_sec: float = 45.0,
    ) -> str:
        terminal = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY"}
        deadline = time.monotonic() + timeout_sec
        state = ""
        while time.monotonic() < deadline:
            state = self.sacct_state(job_id)
            if state in terminal:
                return state
            time.sleep(poll_sec)
        return state
