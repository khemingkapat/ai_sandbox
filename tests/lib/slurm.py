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
    """Single node entry parsed from ``sinfo -h -o '%N|%G'``.

    Attributes:
        node: Slurm node name.
        gres: Generic resource (GRES) specification string reported by Slurm.
    """

    node: str
    gres: str


@dataclass(frozen=True)
class SqueueJob:
    """Single job entry parsed from ``squeue -h -o '%T|%R'``.

    Attributes:
        job_id: Slurm job identifier.
        state: Current Slurm job state (e.g., ``'PENDING'``, ``'RUNNING'``).
        reason: State reason string with enclosing parentheses removed.
    """

    job_id: str
    state: str
    reason: str


def normalize_gpu_uuid(raw: str) -> str:
    """Extract and lowercase a canonical ``gpu-...`` UUID from nvidia-smi or NVML output.

    Args:
        raw: Raw text output potentially containing a GPU UUID.

    Returns:
        Lowercased ``gpu-...`` UUID string, or an empty string if none is found.
    """
    match = _UUID_RE.search(raw)
    return match.group(1).lower() if match else ""


def parse_sinfo_nodes(output: str) -> list[SinfoNode]:
    """Parse lines formatted as ``<node>|<gres>`` from ``sinfo -h -o '%N|%G'``.

    Args:
        output: Raw stdout from ``sinfo -h -o '%N|%G'``.

    Returns:
        List of parsed ``SinfoNode`` entries for non-empty lines.
    """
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
    """Return True when ``sinfo -h -p <partition>`` reports ``up`` and a healthy node state.

    Args:
        output: Raw stdout from ``sinfo -h -p <partition>``.

    Returns:
        True if the partition is ``up`` and includes at least one healthy node state
        (``idle``, ``mix``, ``alloc``, or ``plnd``), otherwise False.
    """
    healthy_states = {"idle", "mix", "alloc", "plnd"}
    tokens = {tok.strip().lower().rstrip("*~-#") for tok in output.split() if tok.strip()}
    return "up" in tokens and bool(tokens & healthy_states)


def parse_squeue_job(output: str, *, job_id: str = "") -> SqueueJob | None:
    """Parse the first non-empty ``<state>|<reason>`` line from ``squeue -h -o '%T|%R'``.

    Args:
        output: Raw stdout from ``squeue -h -o '%T|%R'``.
        job_id: Optional Slurm job ID to attach to the returned record.

    Returns:
        Parsed ``SqueueJob`` for the first non-empty line, or None if output is empty.
    """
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
    """Thin Slurm command wrapper delegating execution to ``KubeClient.exec``."""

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
        """Initialize a ``SlurmClient``.

        Args:
            kube: ``KubeClient`` used to execute commands inside Slurm pods.
            namespace: Kubernetes namespace hosting the Slurm control plane and workers.
            controller_pod: Pod name hosting ``slurmctld``.
            controller_container: Container name inside ``controller_pod``.
            gpu_worker_pod: Pod name hosting the GPU ``slurmd`` worker.
            gpu_worker_container: Container name inside ``gpu_worker_pod``.
        """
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
        """Query raw ``sinfo`` status output for a Slurm partition.

        Args:
            partition: Slurm partition name.

        Returns:
            Stripped stdout from ``sinfo -h -p <partition>``.
        """
        return self._exec_controller(["sinfo", "-h", "-p", partition], check=False)

    def sinfo_nodes(self, partition: str = "batch-gpu") -> list[SinfoNode]:
        """List parsed nodes and GRES entries registered to a Slurm partition.

        Args:
            partition: Slurm partition name.

        Returns:
            List of parsed ``SinfoNode`` entries.
        """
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
        """Submit an inline shell command via ``sbatch --wrap``.

        Args:
            script: Shell command string executed by the job.
            partition: Target Slurm partition name.
            gres: Generic resource request (e.g., ``'gpu:1'``).
            time_limit: Wall-clock time limit in Slurm format.
            output: Path for combined job stdout/stderr.

        Returns:
            Parsable job identifier returned by ``sbatch --parsable``.

        Raises:
            RuntimeError: If ``sbatch`` exits non-zero.
        """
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
        """Fetch current ``squeue`` state and reason for a single job.

        Args:
            job_id: Slurm job identifier.

        Returns:
            Parsed ``SqueueJob``, or None if the job is no longer in ``squeue``.
        """
        out = self._exec_controller(
            ["squeue", "-h", "-j", job_id, "-o", "%T|%R"],
            check=False,
        )
        return parse_squeue_job(out, job_id=job_id)

    def sacct_state(self, job_id: str) -> str:
        """Fetch the first reported accounting state for a job from ``sacct``.

        Args:
            job_id: Slurm job identifier.

        Returns:
            Primary state token (e.g., ``'COMPLETED'``), or empty string if absent.
        """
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
        """Cancel a Slurm job, ignoring errors if it has already ended.

        Args:
            job_id: Slurm job identifier to cancel.
        """
        self._exec_controller(["scancel", job_id], check=False)

    def read_worker_file(self, path: str) -> str:
        """Read a file inside the GPU worker pod.

        Args:
            path: Absolute file path inside the GPU worker container.

        Returns:
            Stripped file contents, or empty string if unreadable or missing.
        """
        return self._exec_gpu_worker(["cat", path], check=False)

    def remove_worker_file(self, path: str) -> None:
        """Remove a file inside the GPU worker pod if it exists.

        Args:
            path: Absolute file path inside the GPU worker container.
        """
        self._exec_gpu_worker(["rm", "-f", path], check=False)

    def wait_for_job_state(
        self,
        job_id: str,
        target_states: Collection[str],
        *,
        poll_sec: float = 2.0,
        timeout_sec: float = 60.0,
    ) -> SqueueJob | None:
        """Poll ``squeue`` until a job enters one of ``target_states`` or times out.

        Args:
            job_id: Slurm job identifier to monitor.
            target_states: Collection of acceptable Slurm state strings.
            poll_sec: Sleep interval between polls in seconds.
            timeout_sec: Maximum wait duration in seconds.

        Returns:
            Last observed ``SqueueJob`` matching a target state (or final poll result
            on timeout), or None if no observation was recorded.
        """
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
        """Poll ``sacct`` until a job reaches a terminal accounting state.

        Args:
            job_id: Slurm job identifier to monitor.
            poll_sec: Sleep interval between polls in seconds.
            timeout_sec: Maximum wait duration in seconds.

        Returns:
            Terminal state string (``COMPLETED``, ``FAILED``, ``CANCELLED``,
            ``TIMEOUT``, or ``OUT_OF_MEMORY``), or the last observed state on timeout.
        """
        terminal = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY"}
        deadline = time.monotonic() + timeout_sec
        state = ""
        while time.monotonic() < deadline:
            state = self.sacct_state(job_id)
            if state in terminal:
                return state
            time.sleep(poll_sec)
        return state
