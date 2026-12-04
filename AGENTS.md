# AI Sandbox — Agent Rules

## Project Context
@[Project Context](docs/aidlc/PROJECT_CONTEXT.md)

## Repo-Specific Working Style & Guardrails
- **Skeptical Co-Architect:** Challenge flawed assumptions, over-engineering, and hardcoded configs; prioritize clean architectural boundaries over premature fine-grained edge cases.
- **Branching Policy:** Always create a `feat/<unit-name>` branch before editing code. Follow Global §3 for PRs/merges (never push/PR/merge without explicit confirmation).
- **Pre-PR Local CI Gate:** Run the Stage 1 commands in Project Context (`go vet`, `golangci-lint`, `go test -race`, `bash -n`) locally before pushing any PR.
- **Live Cluster & SSH Access Gate:** `kubectl`, Stage 2 hardware probes, and node SSH (`admin_ai@ai-control` / `10.35.123.41`) require Khem's VPN + SSH tunnel. Verify reachability first, respect `CLUSTER_GPU_MAINTENANCE` and `concurrency=1`, and revoke any ephemeral SSH keys once finished.
- **Live Cluster Diagnostics Subagent:** Offload read-only `kubectl` / Slurm recon, pod/node triage, and Gate D cluster invariant checks to the repo subagent `cluster-inspector` (`.agents/agents/cluster-inspector.md`) to keep the main context clean.

## On-Demand References (Read only when needed)
- Roadmap & unit status: @docs/aidlc/UNITS.md
- Full AI-DLC bolt conventions (only during `/bolt`): @docs/aidlc/WORKING_AGREEMENT.md
