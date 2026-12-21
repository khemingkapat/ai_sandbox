"""Unit tests for the classroom step-load stress-test harness package."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any
from unittest import mock

import pytest

from tests.performance.classroom_stress import cli, reporting, services, slurm

pytestmark = pytest.mark.unit


def _cp(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Create a synthetic kubectl CompletedProcess result.

    Args:
        returncode: Process exit status code.
        stdout: Captured standard output text.
        stderr: Captured standard error text.

    Returns:
        CompletedProcess instance with `args=["kubectl"]`.
    """
    return subprocess.CompletedProcess(
        args=["kubectl"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class FakeClusterClient:
    """Minimal mock ClusterClient dispatching responses by command content.

    Attributes:
        calls: Recorded ``kubectl`` argument lists from every invocation.
    """

    def __init__(self, handler: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> None:
        """Initialize the fake client with a response handler callback.

        Args:
            handler: Callable mapping a ``kubectl`` argv list to a ``CompletedProcess``.
        """
        self._handler = handler
        self.calls: list[list[str]] = []

    def kubectl(
        self, args: list[str], timeout: int = 30, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Record the ``kubectl`` call and delegate execution to the handler.

        Args:
            args: Arguments passed to ``kubectl``.
            timeout: Optional timeout in seconds (ignored by the fake).
            check: Optional exit-code check flag (ignored by the fake).

        Returns:
            ``CompletedProcess`` returned by the configured handler.
        """
        self.calls.append(args)
        return self._handler(args)


class TestSlurmBatchSaturation:
    """Unit tests for Slurm batch saturation tracking and error handling."""
    def test_squeue_nonzero_never_falsely_completes(self) -> None:
        """Verify non-zero squeue/sacct calls keep jobs unknown instead of marking complete."""
        def handler(args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = " ".join(args)
            if "batch-cpu" in cmd:
                return _cp(0, stdout="100;slurm\n")
            if "batch-gpu" in cmd:
                return _cp(0, stdout="201;slurm\n202;slurm\n")
            if "squeue" in cmd:
                return _cp(1, stdout="", stderr="slurm_load_jobs error: socket timeout")
            if "sacct" in cmd:
                return _cp(1, stdout="", stderr="sacct db unavailable")
            raise AssertionError(f"Unexpected kubectl call: {args}")

        client = FakeClusterClient(handler)
        # Advance monotonic clock past deadline on first check after 1 retry
        clock = iter([0.0, 0.5, 100.0])
        with (
            mock.patch.object(slurm.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(slurm.time, "sleep"),
        ):
            res = slurm.run_slurm_batch_saturation(4, client, drain_timeout_sec=10)  # type: ignore[arg-type]

        assert res["cpu_jobs_submitted"] == 1
        assert res["gpu_jobs_submitted"] == 2
        assert res["cpu_tasks_expected"] == 4
        assert res["total_completed_within_window"] == 0
        assert res["completed"] == 0
        assert res["unknown"] == 6
        assert res["drained"] is False
        assert res["timed_out"] is True
        assert len(res["squeue_errors"]) >= 1
        assert len(res["sacct_errors"]) >= 1

    def test_timeout_reports_partial_completion_and_distinguishes_failed(self) -> None:
        """Verify drain timeout preserves partial completion counts and separates failed states."""
        def handler(args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = " ".join(args)
            if "batch-cpu" in cmd:
                # Confirm single array job submission is used
                assert "--array=1-3" in cmd
                return _cp(0, stdout="300;slurm\n")
            if "batch-gpu" in cmd:
                return _cp(0, stdout="401;slurm\n402;slurm\n")
            if "squeue" in cmd:
                # 300_3 and 402 still active when deadline expires
                return _cp(0, stdout="300_3 RUNNING\n402 PENDING\n")
            if "sacct" in cmd:
                sacct_out = "\n".join(
                    [
                        "300_1|COMPLETED",
                        "300_1.batch|COMPLETED",
                        "300_1.extern|COMPLETED",
                        "300_2|FAILED",
                        "300_3|RUNNING",
                        "401|CANCELLED+",
                        "402|PENDING",
                    ]
                )
                return _cp(0, stdout=sacct_out)
            raise AssertionError(f"Unexpected kubectl call: {args}")

        client = FakeClusterClient(handler)
        clock = iter([0.0, 20.0])
        with (
            mock.patch.object(slurm.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(slurm.time, "sleep"),
        ):
            res = slurm.run_slurm_batch_saturation(3, client, drain_timeout_sec=10)  # type: ignore[arg-type]

        assert res["timed_out"] is True
        assert res["drained"] is False
        assert res["total_completed_within_window"] == 1
        assert res["completed"] == 1
        assert res["failed"] == 1
        assert res["cancelled"] == 1
        assert res["still_active"] == 2
        assert res["unknown"] == 0
        assert res["states"]["COMPLETED"] == 1
        assert res["states"]["FAILED"] == 1
        assert res["states"]["CANCELLED"] == 1

    def test_partial_sbatch_failure_captures_emitted_job_ids(self) -> None:
        """Verify partial sbatch failures still track emitted job IDs and record errors."""
        def handler(args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = " ".join(args)
            if "batch-cpu" in cmd:
                return _cp(1, stdout="501;slurm\n502;slurm\n", stderr="partial fail")
            if "batch-gpu" in cmd:
                return _cp(1, stdout="601;slurm\n", stderr="second gpu rejected")
            if "squeue" in cmd:
                return _cp(0, stdout="")
            if "sacct" in cmd:
                return _cp(0, stdout="501|COMPLETED\n502|COMPLETED\n601|COMPLETED\n")
            raise AssertionError(f"Unexpected kubectl call: {args}")

        client = FakeClusterClient(handler)
        res = slurm.run_slurm_batch_saturation(4, client, drain_timeout_sec=10)  # type: ignore[arg-type]

        assert res["cpu_jobs_submitted"] == 2
        assert res["gpu_jobs_submitted"] == 1
        assert res["cpu_tasks_expected"] == 2
        assert res["gpu_tasks_expected"] == 1
        assert res["completed"] == 3
        assert res["drained"] is True
        assert len(res["submission_errors"]) == 2
        assert "batch-cpu" in res["submission_errors"][0]
        assert "batch-gpu" in res["submission_errors"][1]


class TestVLLMProbesAndCLI:
    """Unit tests for vLLM contention probes and dry-run CLI reporting."""
    def test_probe_vllm_uses_distinct_prompts_and_configured_params(self) -> None:
        """Verify vLLM contention probes send distinct prompts with configured parameters."""
        captured_vllm_payloads: list[dict[str, Any]] = []
        status_cycle = iter([200, 429, 502, 200])

        def fake_http(
            host: str,
            port: int,
            method: str,
            path: str,
            headers: dict[str, str] | None = None,
            body: bytes | None = None,
            use_https: bool = False,
            timeout: float = 30.0,
        ) -> tuple[int, dict[str, str], bytes, float]:
            if path == "/v1/chat/completions":
                assert body is not None
                captured_vllm_payloads.append(json.loads(body.decode("utf-8")))
                code = next(status_cycle)
                return code, {}, b"{}", 12.5
            return 200, {}, b"{}", 5.0

        with mock.patch.object(services, "http_request", side_effect=fake_http):
            res = services.run_central_services_contention(
                n_probes=4,
                traefik_https_port=443,
                vllm_secret=b"unit-test-secret",
                skip_vllm=False,
                vllm_model="custom/org-model-7b",
                vllm_max_tokens=96,
                vllm_profile="realistic",
            )

        assert len(captured_vllm_payloads) == 4
        prompts = set()
        for payload in captured_vllm_payloads:
            assert payload["model"] == "custom/org-model-7b"
            assert payload["max_tokens"] == 96
            prompts.add(payload["messages"][0]["content"])
        assert len(prompts) == 4, "Every student probe must send a distinct prompt"

        vllm_res = res["vllm"]
        assert vllm_res["http_200"] == 2
        assert vllm_res["traefik_429_inflight_or_ratelimit"] == 1
        assert vllm_res["l40_5xx"] == 1
        assert vllm_res["other_errors"] == 0

    def test_dry_run_report_records_new_cli_flags_and_scales_when_zero(self) -> None:
        """Verify dry-run reporting records CLI flags and scales CPU tasks when count is zero."""
        cfg = cli.parse_args(
            [
                "--dry-run",
                "--steps",
                "5,30",
                "--slurm-cpu-jobs",
                "0",
                "--slurm-drain-timeout",
                "120",
                "--vllm-model",
                "my/model",
                "--vllm-max-tokens",
                "64",
                "--vllm-profile",
                "smoke",
            ]
        )
        report = reporting.build_dry_run_report(cfg)
        meta = report["metadata"]
        assert meta["slurm_cpu_jobs"] == 0
        assert meta["slurm_drain_timeout_sec"] == 120
        assert meta["vllm_probe"] == {
            "model": "my/model",
            "max_tokens": 64,
            "profile": "smoke",
        }
        assert report["steps"][0]["slurm_batch"]["cpu_tasks_expected"] == 5
        assert report["steps"][1]["slurm_batch"]["cpu_tasks_expected"] == 30
