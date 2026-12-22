# AI Sandbox — Agent Rules

## Project Context
@[Project Context](docs/aidlc/PROJECT_CONTEXT.md)

## Repo-Specific Working Style & Guardrails
- **Skeptical Co-Architect:** Challenge flawed assumptions, over-engineering, and hardcoded configs; prioritize clean architectural boundaries over premature fine-grained edge cases.
- **Branching Policy:** Always create a `feat/<unit-name>` branch before editing code. Follow Global §3 for PRs/merges (never push/PR/merge without explicit confirmation).
- **Testing Policy (Pytest-Only + Reuse First):**
  - **No bash test scripts:** Never create `scripts/verify-*.sh` or shell-based test probes. `scripts/` is strictly for ops/provisioning helpers, runtime hooks, and CI linters (`lint-k8s.sh`, `lint-mermaid.py`).
  - **Where tests live:** Go Portal unit tests live in `portal/*_test.go`; all other tests (offline unit/manifest contracts, live integration, e2e, security, reliability) live under `tests/` and run via `uv run pytest` using markers defined in `pyproject.toml` (`unit`, `integration`, `e2e`, `security`, `reliability`, `gpu`, `destructive`).
  - **Reuse existing modules first:** Before writing new test helpers or fixtures, inspect and reuse `tests/conftest.py` (`repo_root`, `cluster_cfg`, `kube`, `portal_base_url`, `portal_http`, `jwt_factory`, `session_cleanup`) and `tests/lib/` (`kube.py`, `manifests.py`, `auth.py`, `config.py`, `slurm.py`, `gpu_split.py`). Put new shared helpers in `tests/lib/` rather than duplicating `kubectl`, YAML, or HTTP boilerplate in test files.
- **Pre-PR Local CI Gate:** Run `make lint && make test-unit && make test-go` locally before pushing any PR (`ruff`, `pyright`, `bash -n`, `go vet`, `golangci-lint`, offline `pytest -m unit`, and `go test -race`).
- **Live Cluster & SSH Access Gate:** `kubectl`, Stage 2 hardware probes, and node SSH (`admin_ai@ai-control` / `10.35.123.41`) require Khem's VPN + SSH tunnel. Verify reachability first, respect `CLUSTER_GPU_MAINTENANCE` and `concurrency=1`, and revoke any ephemeral SSH keys once finished.
- **Live Cluster Diagnostics Subagent:** Offload read-only `kubectl` / Slurm recon, pod/node triage, and Gate D cluster invariant checks to the repo subagent `cluster-inspector` (`.agents/agents/cluster-inspector.md`) to keep the main context clean.

## On-Demand References (Read only when needed)
- Roadmap & unit status: @docs/aidlc/UNITS.md
- Full AI-DLC bolt conventions (only during `/bolt`): @docs/aidlc/WORKING_AGREEMENT.md
