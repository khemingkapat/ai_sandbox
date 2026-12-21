#!/usr/bin/env python3
"""Thin CLI shim delegating to scripts.classroom_stress.cli.main."""

from __future__ import annotations

import pathlib
import sys

if __package__ in (None, ""):
    repo_root = str(pathlib.Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

from scripts.classroom_stress import (  # noqa: F401
    build_dry_run_report,
    build_vllm_prompt,
    main,
    parse_args,
    run_central_services_contention,
    run_slurm_batch_saturation,
)

if __name__ == "__main__":
    sys.exit(main())
