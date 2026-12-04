# Project Context: AI Sandbox

Last updated: 2026-12-04

## Purpose
Turnkey, browser-accessible university AI engineering platform providing on-demand interactive workspaces, Slurm HPC batch compute, central AI services, and one-click curriculum labs.

## Major Capabilities
- **Interactive Workspaces & One-Click Labs (`WP12-A`, `WP12-B`, done):** On-demand JupyterLab, VS Code, and Bash pods (`workload` namespace) via Traefik ForwardAuth; `GET /launch?lab=<relpath>` deep-links from LMS/Portal with RO curriculum mount (`labs/`) for students, RW (`GID 2999`) for instructors/admins, and `POST /api/labs/clone` to `my_labs/`.
- **Unified Auth, Self-Service Identity & 3-Tier RBAC (`WP05-B`, `WP12-A`, done):** Central Portal/LMS acts strictly as SSO + deep-link caller via Unified JWT v1.2.0 (`sandbox_token` cookie or Bearer; RS256 JWKS/PEM + HS256 dev fallback; `/api/auth/sso`, `/api/auth/verify`). Roles: `student`, `instructor`/`ta`, `admin` (strict cross-tenant isolation on `/:user/:app`).
- **Batch HPC Workloads (`WP04`, `WP04-B`, `WP05`, `WP06`, done):** SchedMD Slinky Slurm-on-K3s (`slurm` namespace) with Apptainer `.sif` execution across CPU and dedicated GPU (`batch-gpu`) partitions.
- **Central AI Services (`WP09`, `WP10`, `WP11`, `WP14-A`, `WP14-B`, done):** Shared vLLM inference, MLflow + Postgres 16, Qdrant vector DB, in-cluster OCI registry (`services` namespace), plus 5 starter lab curricula.
- **Monitoring, Telemetry & Dual-Path CI (`WP13`, `WP13-A`, `CI01`, done):** Non-blocking Slurm epilog webhook (`scripts/slurm_epilog_webhook.sh`) → 200-slot in-memory ring buffer (`GET /api/v1/telemetry/incidents`, Bearer `TELEMETRY_TOKEN`), Swagger/OpenAPI docs, and Stage 1 Cloud + Stage 2 in-cluster CI runner ([ADR 0005](docs/aidlc/decisions/0005-dual-path-ci-and-runner-architecture.md)).
- **Remaining Planned Work:** `WP09-B` (Two-Tier LiteLLM Gateway & token quotas, [ADR 0006](docs/aidlc/decisions/0006-two-tier-llm-routing-and-token-quota.md)), `WP12` (remaining Portal UI polish), `WP15` (Student docs), `WP16` (Sysadmin runbooks), `WP18` (Early adopter pilot).

## Architecture & Physical Topology
- **Web Portal (`portal/`):** Go 1.26 Echo service managing Unified JWT auth, 3-tier RBAC, K8s Pod/Service lifecycle, Slurm dispatch (`slurmrestd`/`sbatch`), lab launcher, and incident telemetry ([ADR 0001](docs/aidlc/decisions/0001-two-path-workload-execution.md)).
- **Identity & Project Store ([ADR 0007](docs/aidlc/decisions/0007-self-service-identity-and-project-provisioning.md)):** Portal stores self-service `users`, `projects` (slugs `p-<id>`), and `memberships` in **Postgres 16** (`services` namespace; **never SQLite on NFS**). Monotonic UIDs (`2000+`) and GIDs (`10000+`, never reused) are compiled atomically to `/mnt/storage/common/etc/{passwd,group}` (`libnss-extrausers`) and reconciled to `slurmrestd`.
- **Storage Isolation ([ADR 0002](docs/aidlc/decisions/0002-storage-and-uid-isolation.md)):** ~10 TB NFSv4 share at `/mnt/storage` (`ai-control` → workers). Student pods in `workload` run non-root (`PodSecurityContext`, `chmod 2770`) with strictly scoped `subPath` mounts (`projects/<id>`, `labs` RO for students / RW+GID `2999` for staff, `datasets` RO, `models` RO, `common/etc` RO). Never mount root `/mnt/storage` or `/mnt/storage/mlflow` into student pods.
- **Heterogeneous Dual-GPU Split ([ADR 0008](docs/aidlc/decisions/0008-heterogeneous-dual-gpu-node-separation.md)):**
  - **Inference (`ai-sandbox-gpu-vm`, `10.35.123.40`):** NVIDIA L40 (48 GB, Ada CC 8.9), labeled `accelerator=nvidia-gpu,gpu-model=l40,gpu-role=inference`. Dedicated 100% to central `vllm` (`services`). *(Offline for maintenance while `CLUSTER_GPU_MAINTENANCE=true`.)*
  - **Compute (`ai-sandbox-gpu02`, `10.35.123.41`):** NVIDIA RTX 3060 Ti (8 GB, Ampere CC 8.6), 8 vCPU, 15 GiB RAM, labeled `accelerator=nvidia-gpu,gpu-model=rtx3060ti,gpu-role=compute`. Exclusive `nvidia.com/gpu: 1` (no time-slicing) running `slurm-worker-slurmd-gpu-0` (`batch-gpu`, `12Gi` memory cap).
- **Network & Trust Boundaries:** 3 namespaces — `slurm` (control plane), `services` (vLLM, MLflow, Postgres, Qdrant, Registry), `workload` (untrusted student pods). CNI NetworkPolicies block student access to host networks, MariaDB (3306), and Postgres (5432). External traffic enters via Traefik; `/api/v1/telemetry/*` and `/admin` are admin/portal-only.

## Verification & Dev Commands
- **Stage 1 (Local / Cloud CI):** `cd portal && go vet ./... && golangci-lint run && go test -race -v ./...` and `bash -n scripts/*.sh`
- **Stage 2 (In-Cluster Hardware Probes, `concurrency=1`):** `scripts/test-student-golden-path.sh`, `scripts/verify-gpu02.sh`, `scripts/verify-unified-jwt.sh`, `scripts/verify-lab-launcher.sh`, `scripts/verify-llm.sh`, `scripts/verify-mlflow.sh`, `scripts/verify-qdrant.sh`, `scripts/verify-starter-labs.sh`, `scripts/verify-security.sh`
- **Local LMS Demo:** `python3 scripts/mock-lms.py` (`http://localhost:9090`, dev HS256 SSO demo only — never deployed in K8s)
