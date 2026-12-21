"""AI Sandbox classroom step-load stress-test harness package.

Python 3 stdlib only (zero pip installs required).
"""

from __future__ import annotations

from .auth_http import (
    b64url_encode,
    http_request,
    make_hs256_jwt,
    make_unified_student_jwt,
    make_vllm_jwt,
)
from .cli import main, parse_args
from .cluster import CleanupReaper, ClusterClient, PortForwardManager
from .config import (
    ALLOWED_INTERACTIVE_NODES,
    DEFAULT_CLUSTER_NODES,
    DEFAULT_FALLBACK_LAB,
    DEFAULT_SLURM_CPU_JOBS,
    DEFAULT_SLURM_DRAIN_TIMEOUT,
    DEFAULT_UNIVERSITY_JWT_SECRET,
    DEFAULT_VLLM_MAX_TOKENS,
    DEFAULT_VLLM_MODEL,
    DEFAULT_VLLM_PROFILE,
    DISALLOWED_INTERACTIVE_NODES,
    STRESS_REAL_ACCOUNTS,
    STRESS_SCRATCH_PREFIX,
    STRESS_SLURM_JOB_PREFIX,
    STRESS_USER_PREFIX,
    TERMINAL_FAILED_STATES,
    VLLM_REALISTIC_TOPICS,
    HarnessConfig,
    find_free_port,
    percentile,
    utc_now_iso,
)
from .interactive import discover_lab, run_interactive_storm
from .reporting import build_dry_run_report, render_markdown_summary, write_outputs
from .services import (
    build_vllm_prompt,
    discover_vllm_model,
    run_central_services_contention,
)
from .slurm import (
    normalize_slurm_state,
    parse_sacct_terminal_states,
    parse_sbatch_job_ids,
    resolve_slurm_cpu_jobs,
    run_slurm_batch_saturation,
)
from .telemetry import TelemetrySampler

__all__ = [
    "ALLOWED_INTERACTIVE_NODES",
    "DEFAULT_CLUSTER_NODES",
    "DEFAULT_FALLBACK_LAB",
    "DEFAULT_SLURM_CPU_JOBS",
    "DEFAULT_SLURM_DRAIN_TIMEOUT",
    "DEFAULT_UNIVERSITY_JWT_SECRET",
    "DEFAULT_VLLM_MAX_TOKENS",
    "DEFAULT_VLLM_MODEL",
    "DEFAULT_VLLM_PROFILE",
    "DISALLOWED_INTERACTIVE_NODES",
    "STRESS_REAL_ACCOUNTS",
    "STRESS_SCRATCH_PREFIX",
    "STRESS_SLURM_JOB_PREFIX",
    "STRESS_USER_PREFIX",
    "TERMINAL_FAILED_STATES",
    "VLLM_REALISTIC_TOPICS",
    "CleanupReaper",
    "ClusterClient",
    "HarnessConfig",
    "PortForwardManager",
    "TelemetrySampler",
    "b64url_encode",
    "build_dry_run_report",
    "build_vllm_prompt",
    "discover_lab",
    "discover_vllm_model",
    "find_free_port",
    "http_request",
    "main",
    "make_hs256_jwt",
    "make_unified_student_jwt",
    "make_vllm_jwt",
    "normalize_slurm_state",
    "parse_args",
    "parse_sacct_terminal_states",
    "parse_sbatch_job_ids",
    "percentile",
    "render_markdown_summary",
    "resolve_slurm_cpu_jobs",
    "run_central_services_contention",
    "run_interactive_storm",
    "run_slurm_batch_saturation",
    "utc_now_iso",
    "write_outputs",
]
