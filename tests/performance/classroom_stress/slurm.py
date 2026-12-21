"""Slurm batch-cpu/batch-gpu submission, polling, and terminal state verification."""

from __future__ import annotations

import time
from typing import Any

from .cluster import ClusterClient
from .config import (
    DEFAULT_SLURM_DRAIN_TIMEOUT,
    STRESS_SLURM_JOB_PREFIX,
    TERMINAL_FAILED_STATES,
)


def resolve_slurm_cpu_jobs(configured: int, n_users: int) -> int:
    """Resolve batch-cpu job count: 0 scales with step N, >0 is a fixed count.

    Args:
        configured: Configured ``--slurm-cpu-jobs`` value (``0`` means scale with ``n_users``).
        n_users: Current step concurrency level.

    Returns:
        Effective number of ``batch-cpu`` array tasks to submit.
    """
    return n_users if configured == 0 else configured


def parse_sbatch_job_ids(stdout: str) -> list[str]:
    """Extract numeric Slurm job IDs from sbatch --parsable output.

    Args:
        stdout: Raw stdout text returned by one or more ``sbatch --parsable`` invocations.

    Returns:
        List of numeric job ID strings in submission order.
    """
    ids: list[str] = []
    for line in stdout.splitlines():
        jid = line.strip().split(";")[0]
        if jid.isdigit():
            ids.append(jid)
    return ids


def normalize_slurm_state(raw_state: str) -> str:
    """Normalize Slurm state tokens such as 'CANCELLED+' or 'CANCELLED by 0'.

    Args:
        raw_state: Raw state string reported by ``sacct`` or ``squeue``.

    Returns:
        Uppercased primary state token without trailing ``+``, or ``"UNKNOWN"`` if blank.
    """
    token = raw_state.strip().split()[0] if raw_state.strip() else "UNKNOWN"
    return token.rstrip("+").upper()


def parse_sacct_terminal_states(stdout: str) -> dict[str, str]:
    """Parse `sacct -n -P -j <ids> -o JobID,State` into {job_id: normalized_state}.

    Skips sub-step lines such as '.batch' and '.extern'.

    Args:
        stdout: Raw pipe-delimited stdout text returned by ``sacct -n -P``.

    Returns:
        Mapping of top-level job or array task ID to its normalized state string.
    """
    states: dict[str, str] = {}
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


def run_slurm_batch_saturation(
    n_cpu_jobs: int,
    cluster: ClusterClient,
    drain_timeout_sec: int = DEFAULT_SLURM_DRAIN_TIMEOUT,
) -> dict[str, Any]:
    """Submit batch-cpu array jobs plus 2 batch-gpu jobs inside slurm-controller-0.

    Tracks drain via squeue (never treating squeue errors as completion) and
    verifies terminal states via sacct.

    Args:
        n_cpu_jobs: Number of ``batch-cpu`` array tasks to submit (``0`` skips CPU submission).
        cluster: Cluster client used to execute Slurm commands inside ``slurm-controller-0``.
        drain_timeout_sec: Maximum seconds to poll ``squeue`` waiting for jobs to drain.

    Returns:
        Summary dictionary of submitted/expected task counts, terminal state counts,
        drain and timeout flags, captured command errors, and elapsed seconds.
    """
    submit_t0 = time.perf_counter()
    cpu_job_ids: list[str] = []
    gpu_job_ids: list[str] = []
    submission_errors: list[str] = []
    squeue_errors: list[str] = []
    sacct_errors: list[str] = []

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
        "for i in 1 2; do "
        "sbatch --parsable --partition=batch-gpu "
        f"--gres=gpu:1 --job-name={STRESS_SLURM_JOB_PREFIX}gpu-$i "
        "--cpus-per-task=1 --mem=1G --time=00:02:00 "
        "--output=/dev/null --wrap='nvidia-smi -L && sleep 8'; done"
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
    last_active_ids: set[str] | None = None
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
    sacct_states: dict[str, str] = {}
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
    state_counts: dict[str, int] = {}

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
