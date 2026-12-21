"""Configuration dataclass, cluster topology constants, and small utilities."""

from __future__ import annotations

import dataclasses
import math
import socket
from datetime import UTC, datetime

# Default cluster node topology (Proxmox 4-tier fair-share layout)
DEFAULT_CLUSTER_NODES: dict[str, str] = {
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

VLLM_REALISTIC_TOPICS: tuple[str, ...] = (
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
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values: list[float], pct: float) -> float | None:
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
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclasses.dataclass
class HarnessConfig:
    steps: list[int]
    hold_sec: int
    lab: str
    kubeconfig: str
    ssh_key: str
    ssh_user: str
    portal_url: str | None
    skip_vllm: bool
    dry_run: bool
    output_json: str | None
    output_md: str | None
    slurm_cpu_jobs: int = DEFAULT_SLURM_CPU_JOBS
    slurm_drain_timeout_sec: int = DEFAULT_SLURM_DRAIN_TIMEOUT
    vllm_model: str = DEFAULT_VLLM_MODEL
    vllm_max_tokens: int = DEFAULT_VLLM_MAX_TOKENS
    vllm_profile: str = DEFAULT_VLLM_PROFILE
    telemetry_interval_sec: int = 5
    mem_avail_abort_pct: float = 10.0
    pod_fail_abort_pct: float = 20.0
