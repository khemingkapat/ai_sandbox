#!/usr/bin/env python3
"""Stdlib unit tests for hardened Slurm batch & vLLM helpers in stress-test-classroom.py."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

MODULE_PATH = pathlib.Path(__file__).resolve().parent / "stress-test-classroom.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("stress_test_classroom", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


stc = _load_module()


def _cp(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["kubectl"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class FakeClusterClient:
    """Minimal mock ClusterClient dispatching responses by command content."""

    def __init__(self, handler):
        self._handler = handler
        self.calls: List[List[str]] = []

    def kubectl(
        self, args: List[str], timeout: int = 30, check: bool = False
    ) -> subprocess.CompletedProcess:
        self.calls.append(args)
        return self._handler(args)


class TestSlurmBatchSaturation(unittest.TestCase):
    def test_squeue_nonzero_never_falsely_completes(self):
        def handler(args: List[str]) -> subprocess.CompletedProcess:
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
            mock.patch.object(stc.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(stc.time, "sleep"),
        ):
            res = stc.run_slurm_batch_saturation(4, client, drain_timeout_sec=10)

        self.assertEqual(res["cpu_jobs_submitted"], 1)
        self.assertEqual(res["gpu_jobs_submitted"], 2)
        self.assertEqual(res["cpu_tasks_expected"], 4)
        self.assertEqual(res["total_completed_within_window"], 0)
        self.assertEqual(res["completed"], 0)
        self.assertEqual(res["unknown"], 6)
        self.assertFalse(res["drained"])
        self.assertTrue(res["timed_out"])
        self.assertGreaterEqual(len(res["squeue_errors"]), 1)
        self.assertGreaterEqual(len(res["sacct_errors"]), 1)

    def test_timeout_reports_partial_completion_and_distinguishes_failed(self):
        def handler(args: List[str]) -> subprocess.CompletedProcess:
            cmd = " ".join(args)
            if "batch-cpu" in cmd:
                # Confirm single array job submission is used
                self.assertIn("--array=1-3", cmd)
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
            mock.patch.object(stc.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(stc.time, "sleep"),
        ):
            res = stc.run_slurm_batch_saturation(3, client, drain_timeout_sec=10)

        self.assertTrue(res["timed_out"])
        self.assertFalse(res["drained"])
        self.assertEqual(res["total_completed_within_window"], 1)
        self.assertEqual(res["completed"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["cancelled"], 1)
        self.assertEqual(res["still_active"], 2)
        self.assertEqual(res["unknown"], 0)
        self.assertEqual(res["states"]["COMPLETED"], 1)
        self.assertEqual(res["states"]["FAILED"], 1)
        self.assertEqual(res["states"]["CANCELLED"], 1)

    def test_partial_sbatch_failure_captures_emitted_job_ids(self):
        def handler(args: List[str]) -> subprocess.CompletedProcess:
            cmd = " ".join(args)
            if "batch-cpu" in cmd:
                return _cp(1, stdout="501;slurm\n502;slurm\n", stderr="partial fail")
            if "batch-gpu" in cmd:
                return _cp(1, stdout="601;slurm\n", stderr="second gpu rejected")
            if "squeue" in cmd:
                return _cp(0, stdout="")
            if "sacct" in cmd:
                return _cp(
                    0, stdout="501|COMPLETED\n502|COMPLETED\n601|COMPLETED\n"
                )
            raise AssertionError(f"Unexpected kubectl call: {args}")

        client = FakeClusterClient(handler)
        res = stc.run_slurm_batch_saturation(4, client, drain_timeout_sec=10)

        self.assertEqual(res["cpu_jobs_submitted"], 2)
        self.assertEqual(res["gpu_jobs_submitted"], 1)
        self.assertEqual(res["cpu_tasks_expected"], 2)
        self.assertEqual(res["gpu_tasks_expected"], 1)
        self.assertEqual(res["completed"], 3)
        self.assertTrue(res["drained"])
        self.assertEqual(len(res["submission_errors"]), 2)
        self.assertIn("batch-cpu", res["submission_errors"][0])
        self.assertIn("batch-gpu", res["submission_errors"][1])


class TestVLLMProbesAndCLI(unittest.TestCase):
    def test_probe_vllm_uses_distinct_prompts_and_configured_params(self):
        captured_vllm_payloads: List[Dict[str, Any]] = []
        status_cycle = iter([200, 429, 502, 200])

        def fake_http(
            host: str,
            port: int,
            method: str,
            path: str,
            headers: Optional[Dict[str, str]] = None,
            body: Optional[bytes] = None,
            use_https: bool = False,
            timeout: float = 30.0,
        ) -> Tuple[int, Dict[str, str], bytes, float]:
            if path == "/v1/chat/completions":
                assert body is not None
                captured_vllm_payloads.append(json.loads(body.decode("utf-8")))
                code = next(status_cycle)
                return code, {}, b"{}", 12.5
            return 200, {}, b"{}", 5.0

        with mock.patch.object(stc, "http_request", side_effect=fake_http):
            res = stc.run_central_services_contention(
                n_probes=4,
                traefik_https_port=443,
                vllm_secret=b"unit-test-secret",
                skip_vllm=False,
                vllm_model="custom/org-model-7b",
                vllm_max_tokens=96,
                vllm_profile="realistic",
            )

        self.assertEqual(len(captured_vllm_payloads), 4)
        prompts = set()
        for payload in captured_vllm_payloads:
            self.assertEqual(payload["model"], "custom/org-model-7b")
            self.assertEqual(payload["max_tokens"], 96)
            prompts.add(payload["messages"][0]["content"])
        self.assertEqual(len(prompts), 4, "Every student probe must send a distinct prompt")

        vllm_res = res["vllm"]
        self.assertEqual(vllm_res["http_200"], 2)
        self.assertEqual(vllm_res["traefik_429_inflight_or_ratelimit"], 1)
        self.assertEqual(vllm_res["l40_5xx"], 1)
        self.assertEqual(vllm_res["other_errors"], 0)

    def test_dry_run_report_records_new_cli_flags_and_scales_when_zero(self):
        cfg = stc.parse_args(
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
        report = stc.build_dry_run_report(cfg)
        meta = report["metadata"]
        self.assertEqual(meta["slurm_cpu_jobs"], 0)
        self.assertEqual(meta["slurm_drain_timeout_sec"], 120)
        self.assertEqual(
            meta["vllm_probe"],
            {"model": "my/model", "max_tokens": 64, "profile": "smoke"},
        )
        self.assertEqual(report["steps"][0]["slurm_batch"]["cpu_tasks_expected"], 5)
        self.assertEqual(report["steps"][1]["slurm_batch"]["cpu_tasks_expected"], 30)


if __name__ == "__main__":
    unittest.main()
