"""CLI argument parsing and step-load stress-test orchestrator."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import signal
import sys
import time
import urllib.parse
from typing import Any

from .cluster import CleanupReaper, ClusterClient, PortForwardManager
from .config import (
    ALLOWED_INTERACTIVE_NODES,
    DEFAULT_CLUSTER_NODES,
    DEFAULT_SLURM_CPU_JOBS,
    DEFAULT_SLURM_DRAIN_TIMEOUT,
    DEFAULT_VLLM_MAX_TOKENS,
    DEFAULT_VLLM_MODEL,
    DEFAULT_VLLM_PROFILE,
    HarnessConfig,
    utc_now_iso,
)
from .interactive import discover_lab, run_interactive_storm
from .reporting import build_dry_run_report, write_outputs
from .services import discover_vllm_model, run_central_services_contention
from .slurm import resolve_slurm_cpu_jobs, run_slurm_batch_saturation
from .telemetry import TelemetrySampler


def parse_args(argv: list[str] | None = None) -> HarnessConfig:
    """Parse CLI flags into a validated ``HarnessConfig`` instance.

    Args:
        argv: Optional list of command-line arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        Validated ``HarnessConfig`` built from parsed arguments.

    Raises:
        SystemExit: If ``--help`` is passed or any argument fails validation.
    """
    parser = argparse.ArgumentParser(
        description="AI Sandbox Classroom Step-Load Stress-Test Harness"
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
        default=os.environ.get("KUBECONFIG", os.path.expanduser("~/.kube/config-proxmox")),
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
        help=(
            "Optional direct Portal HTTP URL "
            "(default: auto kubectl port-forward svc/portal -n slurm)"
        ),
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
        help=(
            "Seconds to wait for Slurm batch jobs to drain per step "
            f"(default: {DEFAULT_SLURM_DRAIN_TIMEOUT})"
        ),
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


def main(argv: list[str] | None = None) -> int:
    """Run the classroom step-load stress-test harness CLI.

    In live mode, establishes port-forwards, starts background telemetry, executes
    each concurrency step concurrently across interactive sessions, Slurm batch
    jobs, and central AI services, enforces abort guardrails, reaps all stress
    resources on exit or signal, and writes JSON/Markdown outputs.

    Args:
        argv: Optional list of command-line arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        Process exit code (``0`` on normal completion, including dry-run mode).
    """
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
        sys.stderr.write(f"\n[reaper] Caught signal {signum}; cleaning up stress resources...\n")
        telemetry.stop()
        reaper.reap_stress_resources(stop_port_forwards=True)
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    report: dict[str, Any] = {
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
        report["metadata"]["vllm_probe"]["model"] = resolved_vllm_model or DEFAULT_VLLM_MODEL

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
                    f"Pod failure rate {inter_res['failure_pct']}% "
                    f"> {cfg.pod_fail_abort_pct}% at N={n}"
                )
                break

            n_max = n

        report["verdict"]["n_max_sustainable"] = n_max
    finally:
        telemetry.stop()
        reaper.reap_stress_resources(stop_port_forwards=True)

    write_outputs(report, cfg)
    return 0
