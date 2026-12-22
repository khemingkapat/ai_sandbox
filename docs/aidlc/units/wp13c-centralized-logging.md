# Unit: WP13-C — Wave 2: Centralized Logging (Loki + Alloy) & Portal Audit Trail

Status: done
Parent GitHub WP: #105 (Parent Epic #19)
Exploratory? no

## Intent

Eliminate ephemeral container log loss by deploying centralized, 180-day (full-semester) log aggregation in the `monitoring` namespace using **Grafana Loki** (SingleBinary pinned to `ai-worker1` with a hybrid local-WAL + NFS write-once chunk layout) and a **Grafana Alloy** DaemonSet across all cluster nodes, wired into Grafana as a provisioned datasource. Simultaneously upgrade the Web Portal (`portal/`) to emit single-line structured `log/slog` JSON audit events per request (enriched with semantic security/lifecycle actions), and enable redacted JSON access logging (headers + query params stripped) on the Traefik ingress sidecar.

## Scope & Non-goals

**In Scope:**
- **Loki NFS Cold Storage (`k8s/monitoring/07-loki-nfs-storage.yaml`):** Static `PersistentVolume` (`loki-chunks-pv`, `capacity: 100Gi`, `accessModes: [ReadWriteOnce]`, `storageClassName: manual`, `persistentVolumeReclaimPolicy: Retain`, `hostPath: { path: /mnt/storage/monitoring/loki }`) + `PersistentVolumeClaim` (`loki-chunks-pvc` in `monitoring`, explicit `volumeName: loki-chunks-pv`). Pre-apply ops prerequisite on `ai-control`: `mkdir -p /mnt/storage/monitoring/loki/{chunks,rules} && chown -R 10001:10001 /mnt/storage/monitoring/loki && chmod 0775 /mnt/storage/monitoring/loki`.
- **Loki Deployment (`k8s/monitoring/loki-values.yaml`):** Helm values for `grafana/loki` (SingleBinary mode, `fullnameOverride: loki`, `singleBinary.replicas: 1`) pinned to `ai-worker1` with exact Slinky `NoExecute` toleration and bounded CPU/RAM. All distributed/auxiliary subcomponents explicitly disabled (`backend/read/write.replicas: 0`, `chunksCache.enabled: false`, `resultsCache.enabled: false`, `minio.enabled: false`, `gateway.enabled: false`, `lokiCanary.enabled: false`, `test.enabled: false`, `monitoring.selfMonitoring.enabled: false`, `monitoring.lokiCanary.enabled: false`).
  - `loki.auth_enabled: false`, `loki.commonConfig.replication_factor: 1`.
  - **Hybrid storage split:** Hot/mutable paths pinned to `local-path` `5Gi` PVC at `/var/loki` (`commonConfig.path_prefix: /var/loki`, `ingester.wal.dir: /var/loki/wal`, `compactor.working_directory: /var/loki/compactor`, `tsdb_shipper.active_index_directory: /var/loki/tsdb-index`, `tsdb_shipper.cache_location: /var/loki/tsdb-cache`). Cold write-once chunks/rules mounted via `loki-chunks-pvc` at `/mnt/loki-chunks` (`storage.type: filesystem`, `chunks_directory: /mnt/loki-chunks/chunks`, `rules_directory: /mnt/loki-chunks/rules`).
  - **Retention & guardrails:** TSDB `v13` schema, `limits_config.allow_structured_metadata: true`, `limits_config.retention_period: 4320h` (`180d`), `compactor.retention_enabled: true`, `compactor.delete_request_store: filesystem`, `max_line_size: 64KB`, `max_line_size_truncate: true`, `ingestion_rate_mb: 8`, `ingestion_burst_size_mb: 16`, `per_stream_rate_limit: 2MB`, `per_stream_rate_limit_burst: 4MB`.
- **Alloy Log Collector (`k8s/monitoring/alloy-values.yaml`):** Helm values for `grafana/alloy` (`controller.type: daemonset`, `controller.tolerations: [{ operator: Exists }]`, `rbac.create: true`, `alloy.mounts.varlog: true`, `alloy.mounts.dockercontainers: false`, `alloy.securityContext.runAsUser: 0`, bounded CPU/RAM). River config discovers pods in `slurm`, `services`, `monitoring`, and `workload`, runs `stage.cri {}`, applies defense-in-depth `stage.replace` redaction for `([?&](?:token|jwt_token|api_key)=)[^&\s"]+`, drops `/healthz` and `/metrics` noise, attaches low-cardinality index labels (`namespace`, `app`, `container`, `node`) with `pod` as structured metadata, and pushes to `http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push`. *(Uses default `emptyDir` positions — bounded brief re-read on Alloy pod restart in exchange for zero host-write mounts.)*
- **Grafana Datasource (`k8s/monitoring/kube-prometheus-stack-values.yaml`):** Explicitly enable `grafana.sidecar.datasources.enabled: true` and add Loki (`name: Loki`, `uid: loki`, `type: loki`, `access: proxy`, `isDefault: false`, `url: http://loki.monitoring.svc.cluster.local:3100`) under `grafana.additionalDataSources`.
- **ADR 0009 Addendum (`docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md`):** Document the Wave 2 hybrid storage exception (hot WAL/working dir on `local-path`, cold write-once compressed chunks on `/mnt/storage/monitoring/loki`).
- **Portal Structured JSON Audit Logging (`portal/audit_log.go`, `portal/main.go`, `portal/handlers.go`, `portal/rbac.go`, `portal/labs.go`):**
  - Replace Echo's `middleware.Logger()` with a Go stdlib `log/slog` JSON `AuditMiddleware` using **single emission per request**: middleware initializes a mutable `*AuditMeta` in `echo.Context`, handlers/middleware enrich it via `SetAuditEvent(c, action, target)` / `SetAuditIdentity(c, user, role)`, and `AuditMiddleware` emits **one** JSON line per request containing `timestamp`, `user`, `role`, `source_ip`, `action`, `target`, `status`, and `latency_ms`.
  - Default `target` uses `c.Request().URL.Path` (never `RequestURI` or raw query strings) so `?token=<jwt>` is never logged.
  - Canonical `action` values: `sso_login_success`, `sso_login_failure`, `auth_denied`, `rbac_denied`, `cross_tenant_denied`, `lab_launch`, `lab_clone`, `session_spawn`, `session_delete`, `slurm_job_submit`, `slurm_job_cancel`, and fallback `http_request`.
  - Suppress `< 400` noise on `/healthz`, `/metrics`, and `/api/auth/verify` (still log any `>= 400` error/denial on those paths).
- **Traefik JSON Access Logs (`k8s/portal-deployment.yaml`):** Upgrade `traefik:v3.1` ──▶ `traefik:v3.7` (required for query-parameter redaction) and enable `--accesslog=true`, `--accesslog.format=json`, `--accesslog.fields.defaultmode=keep`, `--accesslog.fields.headers.defaultmode=drop`, `--accesslog.fields.headers.names.User-Agent=keep`, `--accesslog.fields.queryparameters.defaultmode=drop` (preventing `Authorization`, `Cookie`, `Referer`, and `?token=<jwt>` leaks).
- **Verification Suites (Pytest + Go):** Offline manifest contract suite (`tests/unit/test_logging_manifests.py`), Go race-tested audit logger suite (`portal/audit_log_test.go`), and live Stage 2 integration suite (`tests/integration/test_observability_logs.py`).

**Non-goals (Explicitly Excluded):**
- **Wave 3 (`WP13-D`):** eBPF kernel-level forensics (Tetragon / Falco).
- **Wave 4 (`WP13-E`):** LLM prompt/response analytics or sentiment tracking.
- **Bash verification scripts:** No `scripts/verify-observability-w2.sh` (`AGENTS.md` mandates Pytest under `tests/`).
- **Modifying `k8s/monitoring/04-dashboards.yaml`:** Existing WP13-B unit test asserts `len(cms) == 4`.
- **Changing `workload` or `services` NetworkPolicies:** Alloy reads `/var/log/pods` on host nodes and pushes intra-`monitoring` (already permitted by `06-networkpolicy.yaml`).

## Constraints and Decisions to Respect

- **ADR 0009 (with Wave 2 Addendum):** All non-DaemonSet monitoring pods MUST pin to `ai-worker1` with exact Slinky `NoExecute` toleration (`slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`) and bounded requests/limits. Loki WAL + active working dir MUST stay on `local-path`; only compressed write-once chunks/rules reside on `/mnt/storage/monitoring/loki`.
- **ADR 0002 (Storage Isolation):** Student pods in `workload` must NEVER mount `/mnt/storage/monitoring` or root `/mnt/storage`. `loki-chunks-pv` / `loki-chunks-pvc` is scoped exclusively to `monitoring`.
- **WP13-B Compatibility:**
  - `tests/security/test_observability_isolation.py` requires every non-DaemonSet pod in `monitoring` to run on `ai-worker1` (DaemonSets like Alloy are exempted via `ownerReferences[].kind == "DaemonSet"`). Disabling Loki subcharts (`chunksCache`, `resultsCache`, `minio`, `gateway`, `lokiCanary`, `backend/read/write`) is mandatory to preserve this invariant.
  - `scripts/lint-k8s.sh` excludes `*values*` from `kubeconform` and runs `kube-linter` on raw manifests in `k8s/`.
  - `portal/` must pass `go vet`, `golangci-lint`, and `go test -race -v ./...`.
- **PII / Secret Hygiene:** Neither Portal `log/slog` audit entries, Traefik JSON access logs, nor Alloy-shipped logs may emit raw JWTs (`?token=`, `Authorization`, `Cookie: sandbox_token=`, `Cookie: session=`, `Referer`).

## Files Allowed to Touch (Create / Modify)

| File | Action | Purpose / Specific Changes |
|---|---|---|
| `docs/aidlc/units/wp13c-centralized-logging.md` | Create | Unit spec, Gate C test lock plan, and Gate D Bolt Log |
| `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md` | Modify | Append Wave 2 addendum documenting Loki hybrid local-WAL + NFS cold-chunk storage exception |
| `k8s/monitoring/07-loki-nfs-storage.yaml` | Create | Static `PersistentVolume` (`loki-chunks-pv`, `100Gi`, `hostPath: /mnt/storage/monitoring/loki`, `storageClassName: manual`, `Retain`) + `PersistentVolumeClaim` (`loki-chunks-pvc` in `monitoring`, `volumeName: loki-chunks-pv`) |
| `k8s/monitoring/loki-values.yaml` | Create | Helm values for `grafana/loki` SingleBinary on `ai-worker1` (`fullnameOverride: loki`, subcharts disabled, `auth_enabled: false`, hybrid `local-path` WAL + `loki-chunks-pvc` 180d chunks, TSDB v13, rate/line caps, bounded resources) |
| `k8s/monitoring/alloy-values.yaml` | Create | Helm values for `grafana/alloy` DaemonSet (`controller.type: daemonset`, `controller.tolerations: [{operator: Exists}]`, `rbac.create: true`, `/var/log/pods` tailing for 4 namespaces, `stage.cri`, token redaction, `/healthz`+`/metrics` drop, push to Loki) |
| `k8s/monitoring/kube-prometheus-stack-values.yaml` | Modify | Enable `grafana.sidecar.datasources.enabled: true` and add Loki (`uid: loki`, `isDefault: false`, `url: http://loki.monitoring.svc.cluster.local:3100`) under `grafana.additionalDataSources` |
| `k8s/portal-deployment.yaml` | Modify | Upgrade `traefik:v3.1` → `traefik:v3.7` and add JSON access log + header/query-param redaction flags |
| `portal/.golangci.yml` | Modify | Set `goconst.ignore-tests: true` so repeated test fixture literals in `portal/audit_log_test.go` do not trigger false-positive `goconst` errors on untouched `portal/auth.go` |
| `portal/audit_log.go` | Create | `log/slog` JSON audit logger, single-emission `AuditMiddleware`, `SetAuditEvent`, `SetAuditIdentity` with required fields (`timestamp`, `user`, `role`, `source_ip`, `action`, `target`, `status`, `latency_ms`) and URL path sanitization |
| `portal/main.go` | Modify | Replace `middleware.Logger()` with `AuditMiddleware(nil)` |
| `portal/handlers.go` | Modify | Call `SetAuditEvent`/`SetAuditIdentity` on SSO login (`handleSSO`, `loginAction`), ForwardAuth denials (`handleAuthVerify`, `handleVLLMAuth`), interactive session spawn/delete and Slurm submit/cancel (`submitJob`, `cancelJob`) |
| `portal/rbac.go` | Modify | Call `SetAuditEvent` on `401`/`302` (`UnifiedJWTMiddleware`), `403` (`RequireRole`), and `403` (`TenantIsolationMiddleware`) |
| `portal/labs.go` | Modify | Call `SetAuditEvent` on lab launch (`handleLaunchLab`) and lab clone (`handleCloneLab`) |
| `portal/audit_log_test.go` | Create | Gate C Go unit tests (`-race`) for single-line JSON schema, canonical actions, `/healthz`+`/metrics`+`/api/auth/verify` `< 400` suppression, and full secret/query-param/cookie redaction |
| `tests/lib/manifests.py` | Modify | Extract shared `nested_get` helper for nested YAML dict traversal |
| `tests/lib/observability.py` | Create | Extract shared `discover_service_port` and `get_grafana_admin_creds` helpers for observability integration suites |
| `tests/unit/test_monitoring_stack_manifests.py` | Modify | Reuse `nested_get` from `tests/lib/manifests.py` |
| `tests/unit/test_logging_manifests.py` | Create | Gate C offline Pytest manifest contract tests for Loki, Alloy, NFS PV/PVC, Grafana Loki datasource, and Traefik v3.7 accesslog + redaction flags |
| `tests/integration/test_observability_metrics.py` | Modify | Reuse `discover_service_port` and `get_grafana_admin_creds` from `tests/lib/observability.py` |
| `tests/integration/test_observability_logs.py` | Create | Gate C live Stage 2 Pytest suite for Loki readiness, bound PVCs, Alloy DaemonSet coverage, Grafana Loki datasource, LogQL search across namespaces, and negative JWT leakage check |
| `docs/aidlc/UNITS.md` | Modify | Gate D closure only: add `WP13-C` row as `done` |

## Files NOT to Touch

| File | Reason |
|---|---|
| `k8s/monitoring/04-dashboards.yaml` | Existing WP13-B unit test asserts exactly 4 ConfigMaps in this file |
| `k8s/monitoring/06-networkpolicy.yaml` | Intra-`monitoring` traffic is already allowed; no NetworkPolicy loosening needed |
| `k8s/traefik-security-configmap.yaml` | Traefik access logging is static CLI config (`portal-deployment.yaml`), not dynamic file config |
| `k8s/network-policies/*` | Zero changes to `workload` or `services` isolation policies |
| `portal/auth.go`, `portal/session_manager.go`, `portal/metrics.go` | Auth verification, pod spawning, and Prometheus metrics behavior must remain untouched |

## Acceptance Criteria (Given / When / Then)

### Happy Path
- [ ] **AC-1 (Loki Hybrid Storage, Pinning & Subchart Isolation):** Given `k8s/monitoring/loki-values.yaml` and `k8s/monitoring/07-loki-nfs-storage.yaml`, when validated by `tests/unit/test_logging_manifests.py`, then Loki uses `fullnameOverride: loki`, `deploymentMode: SingleBinary`, `singleBinary.replicas: 1`, disables all distributed/auxiliary subcharts (`backend`, `read`, `write`, `chunksCache`, `resultsCache`, `minio`, `gateway`, `lokiCanary`, `test`, `monitoring.selfMonitoring`), sets `auth_enabled: false` and `replication_factor: 1`, pins to `ai-worker1` with exact Slinky `NoExecute` toleration and bounded limits, splits hot paths (`/var/loki/{wal,compactor,tsdb-index,tsdb-cache}`) onto `local-path` (`5Gi`) and cold paths (`/mnt/loki-chunks/{chunks,rules}`) onto `loki-chunks-pvc` (`100Gi`, `/mnt/storage/monitoring/loki`, `Retain`), and configures TSDB `v13` with `allow_structured_metadata: true`, `retention_period: 4320h`, `compactor.retention_enabled: true`, and `compactor.delete_request_store: filesystem`.
- [ ] **AC-2 (Alloy Collection, Redaction & Rate Protection):** Given `k8s/monitoring/alloy-values.yaml` and `k8s/monitoring/loki-values.yaml`, when validated by `tests/unit/test_logging_manifests.py`, then Alloy configures `controller.type: daemonset`, `controller.tolerations: [{operator: Exists}]`, `rbac.create: true`, `alloy.mounts.varlog: true`, collects namespaces `slurm`, `services`, `monitoring`, and `workload`, applies `stage.cri` + token query-param redaction + `/healthz`/`/metrics` drop, pushes to `http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push`, and Loki enforces `max_line_size: 64KB`, `max_line_size_truncate: true`, and explicit per-stream/ingestion rate caps.
- [ ] **AC-3 (Grafana Datasource & Traefik v3.7 Redacted JSON Access Logs):** Given `k8s/monitoring/kube-prometheus-stack-values.yaml` and `k8s/portal-deployment.yaml`, when validated by `tests/unit/test_logging_manifests.py`, then Grafana enables `sidecar.datasources.enabled: true` and provisions `loki` (`isDefault: false`, `http://loki.monitoring.svc.cluster.local:3100`), and Traefik uses `traefik:v3.7` with `--accesslog=true`, `--accesslog.format=json`, `--accesslog.fields.headers.defaultmode=drop`, and `--accesslog.fields.queryparameters.defaultmode=drop`.
- [ ] **AC-4 (Portal Single-Line Structured JSON Audit Trail):** Given the Portal with `AuditMiddleware` and `SetAuditEvent`/`SetAuditIdentity`, when requests hit SSO login (success/failure), RBAC-protected routes (`401`/`403`), lab launch/clone (`/launch`, `/api/labs/clone`), and job submit/cancel (`POST /jobs/submit`, `DELETE /jobs/:job_id`), then **exactly one** valid JSON line per request is emitted containing `timestamp`, `user`, `role`, `source_ip`, `action` (matching the canonical action table), `target`, `status`, and `latency_ms`.

### Failure / Boundary Rejection (Negative Proof)
- [ ] **AC-5 (Secret/Token Redaction Across Headers, Cookies & Query Strings):** Given HTTP requests carrying `Authorization: Bearer <secret-jwt>`, `Cookie: sandbox_token=<secret-jwt>`, `Cookie: session=<slurm-jwt>`, or query string `?token=<secret-jwt>` (e.g., `/api/auth/sso?token=<secret-jwt>`, `/login?token=<secret-jwt>`), including on failed auth (`401`/`403`/`302`), when logged by Portal `AuditMiddleware`, then the emitted JSON log output MUST NOT contain the raw token string, cookie value, or `Authorization` header value.
- [ ] **AC-6 (Noisy Health/Metrics/ForwardAuth `< 400` Suppression):** Given `200` requests to `GET /healthz`, `GET /metrics`, and `GET /api/auth/verify`, when processed by `AuditMiddleware`, then zero audit log lines are emitted; given a `401` on `GET /api/auth/verify`, an `auth_denied` audit log line IS emitted.
- [ ] **AC-7 (401/403 RBAC & Cross-Tenant Audit):** Given a student attempting an admin route (`/api/admin/status`) or another student's workspace (`/:other_user/jupyter`), when rejected with `403`, then a single audit JSON record is emitted with `status: 403`, the authenticated `user` and `role`, and `action: "rbac_denied"` or `"cross_tenant_denied"`.

### Integration & Build Verification
- [ ] **AC-8 (Stage 1 Local CI):** `make lint && make test-unit && make test-go && bash scripts/lint-k8s.sh` all exit `0` with zero errors.
- [ ] **AC-9 (Stage 2 Live Cluster — when VPN/SSH tunnel is active):** `uv run pytest tests/integration/test_observability_logs.py tests/security/test_observability_isolation.py` passes, confirming Loki `/ready`, both Loki PVCs (`local-path` and `loki-chunks-pvc`) `Bound`, Grafana Loki datasource health, Alloy DaemonSet running across nodes, searchable logs in Loki across namespaces, zero raw `?token=<sentinel>` leakage in Loki, and zero non-DaemonSet monitoring pods outside `ai-worker1`.
- [ ] **AC-10 (Scope Protection):** Zero edits to files outside "Files Allowed to Touch".

## Open Questions

None — all 3 strategic decisions and all 9 `audit-spec` findings (4 CRITICAL, 5 WARNING) are reconciled above.

## Test / Verification Plan (Locked at Gate C)

- `portal/audit_log_test.go` — Go `-race` tests for single-line `log/slog` JSON audit schema, all 11 canonical actions on real Portal handlers, full secret/cookie/query-param redaction, `< 400` noise suppression on `/healthz`/`/metrics`/`/api/auth/verify`, and concurrency safety.
- `tests/unit/test_logging_manifests.py` — Offline Pytest contract tests (`@pytest.mark.unit`) for `07-loki-nfs-storage.yaml`, `loki-values.yaml`, `alloy-values.yaml`, Grafana Loki datasource in `kube-prometheus-stack-values.yaml`, and Traefik v3.7 redacted JSON access logs in `portal-deployment.yaml`.
- `tests/integration/test_observability_logs.py` — Live Stage 2 Pytest suite (`@pytest.mark.integration`) verifying Loki `/ready`, bound hybrid PVCs, Alloy DaemonSet across all schedulable Ready nodes, Grafana Loki datasource health, live LogQL streams (`slurm`, `services`, `monitoring`), and end-to-end Traefik v3.7 + Portal + Alloy token redaction with positive-control ingestion polling.

## Bolt Log (Updated at Gate D)

- **2026-12-22 — Gate A+B Approved (`88c62f7`):** Reconciled all 4 CRITICAL and 5 WARNING `pro` Auditor findings (Traefik v3.7 query-param drop, Loki subchart disables & TSDB v13/compactor settings, hybrid `/var/loki` + `/mnt/loki-chunks` path split & `10001:10001` ownership, Alloy `controller.tolerations` + `stage.cri`, single-emission `AuditMiddleware`).
- **2026-12-22 — Gate C Locked (`3867214`):** Wrote 3 black-box test suites, resolved all 3 blocking + 5 warning `pro` Test Auditor findings, extracted shared `nested_get` (`tests/lib/manifests.py`) and `discover_service_port`/`get_grafana_admin_creds` (`tests/lib/observability.py`), and locked Gate C via SHA-256 manifest.
- **2026-12-22 — Construction & Live Deploy (`df925be`, `5f41143`):** Implemented Loki + Alloy Helm values, static NFS PV/PVC, Grafana Loki datasource, Traefik v3.7 JSON access logs, Portal `log/slog` audit trail, and ADR 0009 Wave 2 Addendum. Deployed live to `monitoring` (`loki` 7.7.0 / 3.6.20, `alloy`, `kube-prometheus-stack` rev 3) and `slurm` (`hpc-portal:local` + `traefik:v3.7`). Resolved Gate D `pro` Result Auditor's blocking finding (`portal/rbac.go` `synthTok.Raw` revert + Slurm `session` cookie in `portal/audit_log_test.go`).
- **2026-12-22 — Gate D Accepted:**
  - `check-gate-d.py`: `ok: true` (0 tampered, 0 dirty, 0 out-of-scope).
  - Stage 1 CI: `make lint && make test-unit && make test-go && bash scripts/lint-k8s.sh` — exit `0` (86/86 unit tests, `go test -race` PASS, 43/43 K8s manifests valid).
  - Stage 2 Live Pytest: `test_observability_logs.py` (5/5), `test_observability_isolation.py` (3/3), `test_observability_metrics.py` (4/4) — **12/12 PASSED**.
  - `pro` Result Auditor final verdict: `🟡 WARNING` (blocking defect resolved).

### Deferred Follow-ups (Out of Scope for WP13-C)
- **Alloy `stage.drop` narrowing:** Narrow `(?:/healthz|/metrics)` in `k8s/monitoring/alloy-values.yaml` to `2xx` / exact access-log patterns so `>= 400` probes on `/metrics` or `/healthz` are preserved in Loki.
- **Live `hpc-portal:local` image refresh:** Rebuild & push `hpc-portal:local` to `ai-control` on next portal rollout to pick up the 1-line `portal/rbac.go` revert (`5f41143`).
- **Legacy test-helper DRY cleanup:** Deduplicate `_run_ephemeral_pod` (`tests/integration/test_mlflow.py` & `tests/integration/test_qdrant.py`) and `_wait_pod_ready` / `_wait_for_pod_ready` (`tests/security/test_network_and_storage_isolation.py` & `tests/reliability/test_vllm_failover.py`) into `tests/lib/kube.py` in a separate housekeeping PR.
