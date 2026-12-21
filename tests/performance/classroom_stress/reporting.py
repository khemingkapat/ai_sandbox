"""Summary report formatting for JSON and Markdown outputs."""

from __future__ import annotations

import json
from typing import Any

from .config import (
    ALLOWED_INTERACTIVE_NODES,
    DEFAULT_FALLBACK_LAB,
    DEFAULT_VLLM_MODEL,
    HarnessConfig,
    utc_now_iso,
)
from .slurm import resolve_slurm_cpu_jobs


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Render a stress-test report dictionary as a Markdown summary table.

    Args:
        report: Structured stress-test report matching schema version ``"1.0"``.

    Returns:
        Markdown document string including run metadata, verdict, and step table.
    """
    abort_reason = report["verdict"].get("abort_reason") or "none"
    lines = [
        "# Classroom Step-Load Stress-Test Summary",
        "",
        f"- **Generated (UTC):** `{report['metadata']['generated_at']}`",
        f"- **Mode:** `{'dry-run' if report['metadata']['dry_run'] else 'live'}`",
        f"- **Lab Target:** `{report['metadata']['lab']}`",
        f"- **Steps:** `{report['metadata']['steps']}` (hold `{report['metadata']['hold_sec']}s`)",
        f"- **Aborted Early:** `{report['verdict']['aborted_early']}` ({abort_reason})",
        f"- **Empirically Sustainable N_max:** `{report['verdict']['n_max_sustainable']}`",
        "",
        (
            "| Step (N) | 302 OK | 504 | 5xx | Ready p50 (ms) | Ready p95 (ms) "
            "| Placement Violations | Min MemAvail % (ai-control) | Max iowait % "
            "| vLLM 200 / 429 / 5xx |"
        ),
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
            else (
                f"{vllm.get('http_200', 0)} / "
                f"{vllm.get('traefik_429_inflight_or_ratelimit', 0)} / "
                f"{vllm.get('l40_5xx', 0)}"
            )
        )
        lines.append(
            f"| {step['n']} | {inter.get('http_302', 0)} | {inter.get('http_504', 0)} | "
            f"{inter.get('http_5xx', 0)} | {lat.get('p50', 'n/a')} | {lat.get('p95', 'n/a')} | "
            f"{len(inter.get('placement_violations', []))} | {min_mem} | {max_io} | {vllm_str} |"
        )

    return "\n".join(lines) + "\n"


def build_dry_run_report(cfg: HarnessConfig) -> dict[str, Any]:
    """Build an offline preview report without contacting the cluster.

    Args:
        cfg: Parsed harness configuration controlling steps and probe options.

    Returns:
        Schema-compatible preview report dictionary with ``dry_run`` set to ``True``.
    """
    steps_preview = []
    for n in cfg.steps:
        cpu_tasks = resolve_slurm_cpu_jobs(cfg.slurm_cpu_jobs, n)
        total_tasks = cpu_tasks + 2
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
                    "cpu_jobs_submitted": 1 if cpu_tasks > 0 else 0,
                    "gpu_jobs_submitted": 2,
                    "cpu_tasks_expected": cpu_tasks,
                    "gpu_tasks_expected": 2,
                    "total_completed_within_window": total_tasks,
                    "completed": total_tasks,
                    "failed": 0,
                    "cancelled": 0,
                    "still_active": 0,
                    "unknown": 0,
                    "drained": True,
                    "timed_out": False,
                    "states": {"COMPLETED": total_tasks},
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
                        "traefik_429_inflight_or_ratelimit": (
                            0 if cfg.skip_vllm else max(0, n - 15)
                        ),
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


def write_outputs(report: dict[str, Any], cfg: HarnessConfig) -> None:
    """Persist optional JSON/Markdown artifacts and print the report to stdout.

    Args:
        report: Structured stress-test report dictionary to serialize.
        cfg: Harness configuration providing optional ``output_json`` and ``output_md`` paths.
    """
    md_text = render_markdown_summary(report)
    if cfg.output_json:
        with open(cfg.output_json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    if cfg.output_md:
        with open(cfg.output_md, "w", encoding="utf-8") as f:
            f.write(md_text)

    print(json.dumps(report, indent=2))
    print("\n" + md_text)
