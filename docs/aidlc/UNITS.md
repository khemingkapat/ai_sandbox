# Units of Work

This table tracks completed baseline capabilities and upcoming work packages. High-level roadmap tracking lives on GitHub Projects (Project #6) and GitHub Issues; individual code bolts live in `docs/aidlc/units/` when active.

*(Note: When remediating pre-AI-DLC components or retrieving historical research drafts for planned units, see [`TRANSFORMATION_PLAYBOOK.md`](file:///home/khemi/workspace/ai_sandbox/docs/aidlc/TRANSFORMATION_PLAYBOOK.md)).*

| # | Unit | Parent GitHub WP | Capability it serves | Status | Verification & Notes |
|---|------|------------------|----------------------|--------|----------------------|
| WP01 | Environment Assessment | #1 | Platform Specs & Hardware Matrix | done | Documented in `docs/reports/M1_SYSTEM_ASSESSMENT_AND_PLANNING_REPORT.md` |
| WP02 | Capacity Planning | #2 | Quotas, Partitions & Sizing | done | Documented in `docs/reports/M1_SYSTEM_ASSESSMENT_AND_PLANNING_REPORT.md` |
| WP03 | Architecture & Tech Stack | #3 | Technology Selection (ADRs) | done | Recorded in `docs/aidlc/decisions/0001..0004.md` |
| WP04 | Slinky Cluster Deployment | #4 | Slurm-on-K8s Orchestration | done | Verified by `scripts/verify-infrastructure.sh` |
| WP04-B | Secondary GPU Compute Node (`ai-sandbox-gpu02`) | #4 / #5 | Heterogeneous Dual-GPU Separation (RTX 3060 Ti) | done | Implements ADR 0008; verified by `scripts/verify-gpu02.sh` (8/8) & ephemeral key revocation |
| dual-gpu-provenance | Dual-GPU Split-Responsibility Provenance Probe | #4 / #5 / #9 | ADR 0008 Dual-Load & Negative Placement Proof | done | `scripts/verify-dual-gpu-split.sh` + Stage 2 CI wiring; offline suite 11/11 (`scripts/test-verify-dual-gpu-split.sh`); live run pending L40 return (`docs/aidlc/units/dual-gpu-provenance.md`) |
| WP05 | Slurm Policy Configuration | #5 | Fairshare, Multi-node, Partitions | done | Verified in `k8s/values.yaml` and `scripts/verify-multi-user-jobs.sh` |
| WP05-B | Self-Service Identity & Project Sync | #5 | Dynamic Student UID/GID & Slurm Sync | done | Implements ADR 0007; verified by `portal/identity_test.go` (`-race`) & `scripts/verify-wp05b.sh` (6/6) |
| WP06 | Container Environments | #6 | Interactive OCI & Apptainer Batch | done | Verified by `scripts/build-oci-images.sh` & Apptainer batch tests |
| WP07 | Shared Storage & Isolation | #7 | Central Storage & Datasets | done | Verified by `scripts/verify-storage.sh` |
| WP08 | Network & Security Baseline | #8 | NetworkPolicies, Traefik TLS | done | Verified by `scripts/verify-security.sh` & `scripts/verify-isolation.sh` |
| WP09 | LLM Inference Server | #9 | vLLM Deployment & Rate Limiting | done | Verified by `scripts/verify-llm.sh` (22/22 checks) |
| WP09-B | Two-Tier LiteLLM Gateway | #9 | Token Quotas & Student Key Pooling | planned | Implements ADR 0006; dual-model serving & LiteLLM proxy |
| WP10 | Curated Model Catalog | #10 | Model Matrix & Deterministic Swap | done | Verified by `docs/MODEL_CATALOG.json` & `scripts/swap-model.sh` |
| WP11 | Experiment Tracking | #11 | Central MLflow & Proxied Artifacts | done | Verified by `scripts/verify-mlflow.sh` (9/9 checks) |
| WP17 | Integration Golden Path | #17 | End-to-End Student Smoke Test | done | Verified by `scripts/test-student-golden-path.sh` |
| CI01 | Dual-Path CI/CD Pipeline | #0 | Cloud Linter + In-Cluster Runner | done | Verified locally & live cluster probe in `docs/aidlc/units/ci01-dual-path-pipeline.md` |
| WP12 | Web Portal Enhancements | #12 | Model Picker & Slurm Integration | planned | Core K8s/Slurm dispatch active in `portal/`; UI additions remaining |
| WP12-A | Unified JWT v1.2.0 & 3-Tier RBAC | #12 | Central Portal SSO, RS256/HS256 & Role Governance | done | Verified by `portal/auth_unified_test.go` with `-race` & `scripts/verify-unified-jwt.sh` (6/6) in `docs/aidlc/units/wp12a-unified-jwt-rbac.md` |
| WP12-B | One-Click Lab Launcher & RO Labs | #12 | Deep-link `/launch?lab=...` & RO/RW `labs/` Mount | done | Verified by `portal/labs_test.go` + `portal/session_manager_test.go` (`-race`) & `scripts/verify-lab-launcher.sh` (6/6) in `docs/aidlc/units/wp12b-one-click-lab-launcher.md` |
| WP13-A | Health Telemetry & Swagger UI | #13 / #0 | Cluster Telemetry & OpenAPI | done | Verified by `portal/telemetry_test.go` with `-race` (8/8 checks) in `docs/aidlc/units/wp13-health-telemetry-swagger.md` |
| WP13 | Monitoring & Telemetry | #13 | Epilog Webhook & Ring Buffer | done | Verified by `portal/telemetry_test.go` with `-race` (15/15 checks) and `scripts/slurm_epilog_webhook.sh` in `docs/aidlc/units/wp13-slurm-epilog-webhook.md` |
| WP13-B | Wave 1: Metrics Stack, Exporters & Email Alerts | #104 / #19 | Local Prometheus/Grafana/Alertmanager on `ai-worker1`, DCGM/Slurm/vLLM/LiteLLM/Portal Metrics & SMTP Alerts | done | Implements ADR 0009; verified by `portal/metrics_test.go` (`-race`), `tests/unit/test_{monitoring_stack,observability_exporters}_manifests.py`, and Stage 2 `tests/{integration/test_observability_metrics,security/test_observability_isolation}.py` (7/7) in `docs/aidlc/units/wp13b-observability-w1.md` |
| WP13-C | Wave 2: Centralized Logging (Loki + Alloy) & Portal Audit Trail | #105 / #19 | 180d Hybrid Local-WAL/NFS Loki on `ai-worker1`, Alloy DaemonSet, Grafana Loki Datasource, Traefik v3.7 Redacted JSON Logs & Portal `log/slog` Audit Trail | done | Extends ADR 0009 (Wave 2 Addendum); verified by `portal/audit_log_test.go` (`-race`), `tests/unit/test_logging_manifests.py` (6/6), and Stage 2 `tests/{integration/test_observability_{logs,metrics},security/test_observability_isolation}.py` (12/12) in `docs/aidlc/units/wp13c-centralized-logging.md` |
| WP13-D | Wave 3: Kernel-Level CPE Student Forensics (eBPF Tetragon) | #106 / #19 | Observe-Only Cilium Tetragon `1.8.0` CO-RE eBPF DaemonSet (`workload` `execve`/`tcp_connect`/`sys_openat`), Alloy Exemption, Grafana Forensics Dashboard, Prometheus Alerts & AUP Notice | done | Extends ADR 0009 (Wave 3 Addendum); verified by `tests/unit/test_forensics_manifests.py` (7/7), `bash scripts/lint-k8s.sh` (46/46), and Stage 2 `tests/{integration/test_observability_{forensics,logs,metrics},security/test_observability_isolation}.py` (15/15) in `docs/aidlc/units/wp13d-ebpf-forensics.md` |
| WP13-E | Wave 4: LLM Interaction Analytics & Flagging (Arize Phoenix) | #107 / #19 | Self-Hosted Arize Phoenix (`version-23.5.0-nonroot`) + `15Gi` `local-path` Postgres on `ai-worker1`, Admin-Only `/phoenix`, Non-Blocking LiteLLM Regex-Scrubbing OTLP Callback + 4 Rule Flags, 180d/80%-Cap Retention CronJob & AUP Update | done | Extends ADR 0009 (Wave 4 Addendum); verified by `tests/unit/test_{llm_analytics_manifests,phoenix_callback}.py` (15/15), `bash scripts/lint-k8s.sh` (49/49), live CronJob smoke test, and Stage 2 `tests/{integration/test_observability_{llm_analytics,metrics},security/test_observability_isolation}.py` (10/10) in `docs/aidlc/units/wp13e-llm-analytics.md` |
| WP14-A | Central Qdrant Vector DB | #14 | Central Vector Search & Storage | done | Verified by `scripts/verify-qdrant.sh` (9/9 checks) in `docs/aidlc/units/wp14a-qdrant-vector-db.md` |
| WP14-B | Starter Labs & Tooling | #14 | Client SDKs & 5 Starter Curricula | done | Verified by `scripts/verify-starter-labs.sh` (10/10 checks) in `docs/aidlc/units/wp14b.md` |
| WP14-C | Batch GPU & Serving Enablers | #14 | Portal `--nv`/`.slurm` submit, `SANDBOX_INFERENCE_TOKEN`, GPU `.sif` recipes, Module 10 `vllm` proxy | done | Verified by `portal/wp14c_enablers_test.go` (`-race`) & Stage 1 CI in `docs/aidlc/units/wp14c-batch-gpu-enablers.md` |
| WP15 | Student Documentation | #15 | Onboarding & Usage Guides | planned | Student quickstart, tool catalog, and GPU usage guide |
| WP16 | Sysadmin Runbooks | #16 | Operations & Upgrades Runbook | planned | Cluster bootstrap, backup/restore, and incident playbook |
| WP18 | Early Adopter Pilot | #18 | Validation with Real Cohort | planned | Depends on WP12–WP16 completion |

---

## Next up

Candidate bolts for the next **Phase 1: Inception & Plan (Gate A+B)** cycle:
- **Unit WP09-B (Two-Tier LiteLLM Gateway & Student Token Quotas):** LiteLLM proxy in `services` namespace, per-student virtual keys/quotas, dual-model serving on GPU #1, and stateless project router documentation (see `docs/aidlc/decisions/0006-two-tier-llm-routing-and-token-quota.md`).
- **Unit WP12 (Web Portal Enhancements):** Remaining UI polish (model picker & Slurm integration enhancements) on top of completed `WP12-A` and `WP12-B`.
- **Unit WP15 (Student Documentation):** Student quickstart, tool catalog, and GPU usage guide.
- **Unit WP16 (Sysadmin Runbooks):** Cluster bootstrap, backup/restore, and incident playbook.
- **Unit WP18 (Early Adopter Pilot):** Validation with a real student cohort once `WP12`–`WP16` are complete.
