# Unit: WP13-B — Wave 1: Metrics Stack, GPU/Slurm/LLM Exporters & Email Alerts

Status: done (Gate D)
Parent GitHub WP: #104 (Parent Epic #19)
Exploratory? no

## Intent

Deploy the core local Prometheus, Grafana, and Alertmanager observability stack pinned to `ai-worker1` (`services` tier) with zero impact on interactive student capacity (`ai-worker2`/`ai-worker3`), wiring live metrics from all 6 nodes, both NVIDIA GPUs (L40 + RTX 3060 Ti), Slurm native OpenMetrics, vLLM (`vllm-fast` + `vllm-smart`), LiteLLM, and `hpc-portal`, plus 4 provisioned Grafana dashboards, core alert rules, and verified end-to-end SMTP email alerting.

## Scope & Non-goals

- **In scope:**
  - **ADR 0009** (`docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md`) superseding M1 §4.9 ("exporters only").
  - `monitoring` namespace (`k8s/monitoring/00-namespace.yaml`) and `kube-prometheus-stack` Helm values (`k8s/monitoring/kube-prometheus-stack-values.yaml`):
    - Every control-plane component (`prometheusOperator`, `admissionWebhooks.patch`, `prometheus`, `alertmanager`, `grafana`, `kube-state-metrics`) pinned to `ai-worker1` with Slinky `NoExecute` toleration (`slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`).
    - Prometheus active TSDB on `local-path` PVC (`20Gi`, `retention: 30d`, `retentionSize: 15GB`; never NFS).
    - `serviceMonitorSelectorNilUsesHelmValues: false`, `ruleSelectorNilUsesHelmValues: false`, `podMonitorSelectorNilUsesHelmValues: false`.
    - K3s embedded control-plane scrapers disabled (`kubeControllerManager`, `kubeScheduler`, `kubeEtcd`, `kubeProxy` all `enabled: false`).
    - `prometheus-node-exporter` with `tolerations: [{ operator: Exists }]` so it lands on all 6 nodes (including Slinky `NoExecute` nodes).
    - Grafana stateless (`persistence.enabled: false`), `/grafana` subpath (`serve_from_sub_path: true`, `root_url: "%(protocol)s://%(domain)s/grafana/"`), `GF_AUTH_ANONYMOUS_ENABLED=false`, `GF_USERS_ALLOW_SIGN_UP=false`, sidecar dashboard discovery (`label: grafana_dashboard`, `labelValue: "1"`, `searchNamespace: monitoring`).
    - Alertmanager configured with `Watchdog` routed to `"null"`, `group_wait: 10s` (`5s` for `WP13BSyntheticTest`), out-of-band Secret mount (`alertmanager-smtp-secret`), and default SMTP receiver pointing to in-cluster Mailpit (`smtp_require_tls: false`, documented 1-min swap to university SMTP with `true`).
  - Standalone `dcgm-exporter` DaemonSet + Service + `ServiceMonitor` (`k8s/monitoring/01-dcgm-exporter.yaml`) on `accelerator=nvidia-gpu` (`runtimeClassName: nvidia`, Slinky toleration, zero `nvidia.com/gpu` claim, `NVIDIA_VISIBLE_DEVICES=all`, `NVIDIA_DRIVER_CAPABILITIES=utility,compute`, bounded resources).
  - Slurm native OpenMetrics enabled in `k8s/values.yaml` (`controller.metrics.enabled: true`, `serviceMonitor.enabled: true`; verified via `helm template` for `MetricsType=metrics/openmetrics`).
  - LiteLLM Prometheus callback enabled in `k8s/litellm/03-configmap.yaml` (`callbacks: ["prometheus"]`, `require_auth_for_metrics_endpoint: false` — explicitly protected by `allow-litellm-portal-only` + `allow-monitoring-scrape`).
  - `hpc-portal` internal `/metrics` endpoint via `prometheus/client_golang` (Go runtime, HTTP request count/latency keyed by route template `c.Path()` excluding `/metrics` & `/healthz`, active Slurm incidents gauge), Service label `app: hpc-portal` in `k8s/portal-deployment.yaml`, and Traefik rules in `k8s/traefik-security-configmap.yaml`:
    - `block-metrics` router on `[web, websecure]` (`priority: 200`, `PathRegexp(\`(?i)^/metrics(/|$)\`)`, `noop@internal`, `deny-all` `ipAllowList` with `192.0.2.0/32` & `rejectStatusCode: 403`).
    - `grafana` router on `websecure` ONLY (`priority: 50`, `PathPrefix(\`/grafana\`)`, no `stripPrefix`) so HTTP `:80` redirects to HTTPS.
  - Least-privilege NetworkPolicies:
    - `k8s/network-policies/allow-monitoring-scrape.yaml`: Ingress in `services` allowing `monitoring` pods (`app.kubernetes.io/name: prometheus`) to scrape `vllm-fast:8000`, `vllm-smart:8001`, and `litellm:4000`.
    - `k8s/monitoring/06-networkpolicy.yaml`: Default-deny Ingress in `monitoring`, allowing only `slurm`/`app: hpc-portal` → Grafana `:3000`, and intra-`monitoring` traffic (Prometheus `:9090`, Alertmanager `:9093`, Mailpit `:1025`/`:8025`, exporters).
  - `ServiceMonitor` CRDs (`k8s/monitoring/02-servicemonitors.yaml`) matching exact Service labels & port names (`vllm-service:http`, `vllm-smart-service:http`, `litellm-service:http`, `portal:ui`).
  - `PrometheusRule` CRDs (`k8s/monitoring/03-alert-rules.yaml`) for Node down/NotReady, GPU OOM/unreachable, Slurm queue stalled, and Central Services down (`up == 0` for `vllm-fast`, `vllm-smart`, `litellm`, `portal`; `kube_deployment_status_replicas_available == 0` for `mlflow`).
  - 4 provisioned Grafana dashboard ConfigMaps (`k8s/monitoring/04-dashboards.yaml`) covering Cluster Nodes, NVIDIA GPUs, Slurm Jobs/Queues, and Operational LLM/vLLM Health & Token Usage.
  - In-cluster Mailpit SMTP test sink (`k8s/monitoring/05-mailpit.yaml`, pinned to `ai-worker1`, Slinky toleration) for automated end-to-end SMTP email verification.
  - Stage 2 live verification suites (`tests/integration/test_observability_metrics.py`, `tests/security/test_observability_isolation.py`) + Stage 1 locked tests (`portal/metrics_test.go`, `tests/unit/test_monitoring_stack_manifests.py`, `tests/unit/test_observability_exporters_manifests.py`).
- **Non-goals:**
  - Centralized logging / Loki + Alloy (`WP13-C`, Wave 2).
  - Kernel-level eBPF / Tetragon student forensics (`WP13-D`, Wave 3).
  - LLM prompt/response content analytics or sentiment (`WP13-E`, Wave 4).
  - Student-facing Grafana dashboards or SSO ForwardAuth integration.
  - Third-party `slurm-exporter` or NVIDIA GPU Operator.

## Constraints and Decisions to Respect

- **ADR 0009:** Pin all monitoring control-plane pods + Mailpit to `ai-worker1` with `slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute` toleration; Prometheus TSDB strictly on `local-path` PVC (never NFS).
- **ADR 0008 (Dual-GPU Separation):** `dcgm-exporter` must NOT request `nvidia.com/gpu` so it never competes with `vllm-fast`/`vllm-smart` (L40) or `slurm-worker-slurmd-gpu-0` (RTX 3060 Ti).
- **ADR 0002 & Network Trust Boundaries:** Do not weaken `default-deny-workload`. Isolate `monitoring` namespace via Ingress NetworkPolicy; block external `/metrics` at Traefik with HTTP 403; never commit real SMTP or Grafana admin passwords to git.
- **Stage 1 CI Hygiene:** Helm values files MUST contain `values` in the filename (`scripts/lint-k8s.sh`); all manifests pass `lint-k8s.sh`; Go passes `go vet`, `golangci-lint`, `go test -race`; Python unit tests pass `ruff`, `pyright`, `pytest -m unit`; shell scripts pass `bash -n` and `shellcheck`.

## Files Allowed to Touch (Create / Modify)

| File | Action | Purpose / Specific Changes |
|---|---|---|
| `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md` | Create | ADR 0009 superseding M1 §4.9 |
| `docs/aidlc/units/wp13b-observability-w1.md` | Create | This unit specification and Bolt Log |
| `docs/aidlc/UNITS.md` | Modify | Track `WP13-B` status (Gate D closure only) |
| `k8s/monitoring/00-namespace.yaml` | Create | `monitoring` namespace with standard labels |
| `k8s/monitoring/kube-prometheus-stack-values.yaml` | Create | Helm values for `kube-prometheus-stack` pinned to `ai-worker1` (including `admissionWebhooks.patch` & `kube-state-metrics`), `local-path` 20Gi PVC (30d/15GB), K3s control-plane scrapers off, `node-exporter` `operator: Exists` toleration, Grafana `/grafana` stateless, Alertmanager SMTP + `Watchdog` null route |
| `k8s/monitoring/01-dcgm-exporter.yaml` | Create | Standalone `dcgm-exporter` DaemonSet (`accelerator=nvidia-gpu`, `runtimeClassName: nvidia`, Slinky toleration, zero GPU claim, `NVIDIA_VISIBLE_DEVICES=all`), Service, and `ServiceMonitor` |
| `k8s/monitoring/02-servicemonitors.yaml` | Create | `ServiceMonitor` CRDs for `vllm-service` (`http`), `vllm-smart-service` (`http`), `litellm-service` (`http`), and `portal` (`ui`) |
| `k8s/monitoring/03-alert-rules.yaml` | Create | `PrometheusRule` CRD for Node down, GPU OOM/unreachable, Slurm queue stalled, and Central Services down |
| `k8s/monitoring/04-dashboards.yaml` | Create | 4 ConfigMaps (`grafana_dashboard: "1"`) for Cluster Nodes, NVIDIA GPUs, Slurm Jobs/Queues, and Operational LLM/vLLM Health & Token Usage |
| `k8s/monitoring/05-mailpit.yaml` | Create | Lightweight Mailpit Deployment + Service pinned to `ai-worker1` for verifiable in-cluster SMTP alert delivery |
| `k8s/monitoring/06-networkpolicy.yaml` | Create | Default-deny Ingress NetworkPolicy in `monitoring` allowing only `slurm`/`hpc-portal` → Grafana and intra-`monitoring` scraping/alerting |
| `k8s/network-policies/allow-monitoring-scrape.yaml` | Create | Ingress NetworkPolicies in `services` allowing `monitoring` (`app.kubernetes.io/name: prometheus`) to scrape `vllm-fast:8000`, `vllm-smart:8001`, and `litellm:4000` |
| `k8s/values.yaml` | Modify | Enable `controller.metrics.enabled: true` and `controller.metrics.serviceMonitor.enabled: true` (plus `MetricsType=metrics/openmetrics` in `extraConf` if required by chart template) |
| `k8s/litellm/03-configmap.yaml` | Modify | Enable `callbacks: ["prometheus"]` and `require_auth_for_metrics_endpoint: false` under `litellm_settings` |
| `k8s/portal-deployment.yaml` | Modify | Add `labels: { app: hpc-portal }` to `portal` Service metadata for `ServiceMonitor` discovery |
| `k8s/traefik-security-configmap.yaml` | Modify | Add `websecure`-only `/grafana` router (`grafana-backend`) and `[web, websecure]` `/metrics` 403 block (`deny-all` `ipAllowList` + `noop@internal`) |
| `portal/go.mod`, `portal/go.sum` | Modify | Add `github.com/prometheus/client_golang` |
| `portal/metrics.go` | Create | Prometheus metrics registry/middleware (HTTP count/latency using `c.Path()`, skipping `/metrics` & `/healthz`, active Slurm incidents gauge) and `/metrics` handler |
| `portal/main.go` | Modify | Register metrics middleware and internal `GET /metrics` route |
| `portal/telemetry.go` | Modify | Add thread-safe `IncidentCount() int` accessor for Prometheus gauge |
| `portal/metrics_test.go` | Create | Locked Gate C Go unit tests for `/metrics` exposition, HTTP instrumentation (`c.Path()` cardinality safety), and incident count |
| `tests/unit/test_monitoring_stack_manifests.py` | Create | Locked Gate C offline manifest contract tests for `monitoring` namespace, `kube-prometheus-stack-values.yaml`, and Mailpit (reusing `tests/lib/manifests.py`) |
| `tests/unit/test_observability_exporters_manifests.py` | Create | Locked Gate C offline manifest contract tests for `dcgm-exporter`, `ServiceMonitor`s, `PrometheusRule`s, 4 Grafana dashboards, Slurm/LiteLLM/Portal config flags, NetworkPolicies, and Traefik `/metrics` 403 + `/grafana` rules |
| `tests/integration/test_observability_metrics.py` | Create | Locked Gate C Stage 2 live cluster integration tests (reusing `tests/lib/kube.py`): Prometheus targets UP, 6-node/active-GPU PromQL series, 4 Grafana dashboards + datasource health, Alertmanager→Mailpit E2E email delivery |
| `tests/security/test_observability_isolation.py` | Create | Locked Gate C Stage 2 live cluster security/isolation tests (reusing `tests/lib/kube.py`): `ai-worker2`/`ai-worker3`/GPU node isolation, DCGM zero GPU claim, Traefik `/metrics` 403 edge rejection vs internal 200 |

## Files NOT to Touch

| File | Reason |
|---|---|
| `k8s/network-policies/default-deny-workload.yaml` | Must preserve strict student workload isolation |
| `k8s/vllm-deployment.yaml` | vLLM already exposes `/metrics` natively on `:8000` and `:8001`; do not disturb L40 GPU allocations |
| `k8s/nvidia-device-plugin.yaml` | Existing ADR 0008 device plugins must remain untouched |
| `portal/auth*.go`, `portal/labs*.go`, `portal/identity*.go` | Out of scope; do not alter auth, RBAC, or lab launcher logic |

## Acceptance Criteria (Given / When / Then)

1. **Happy Path — All Targets UP & 6-Node/2-GPU Coverage:**
   Given `kube-prometheus-stack`, `dcgm-exporter`, updated `slurm` Helm values, `litellm` config, `hpc-portal:local`, and `ServiceMonitor`s are deployed, when querying Prometheus `/api/v1/targets`, then `node-exporter` (6 targets), `dcgm-exporter` (2 targets when `CLUSTER_GPU_MAINTENANCE!=true`, 1 RTX 3060 Ti target when `true`), `slurmctld` OpenMetrics (`/metrics/{jobs,nodes,partitions,scheduler}`), `vllm-fast` & `vllm-smart` (when L40 online), `litellm`, and `portal` all report `health == "up"`, and PromQL returns live series across all 6 nodes and active GPU nodes.
2. **Happy Path — Grafana Dashboards Provisioned:**
   Given Grafana is running in `monitoring` and routed at `https://<portal>/grafana`, when querying Grafana's `/api/search` API (authenticated as admin), then all 4 provisioned dashboards (Cluster Nodes, NVIDIA GPUs, Slurm Jobs/Queues, Operational LLM/vLLM Health) exist and Grafana's Prometheus datasource health check passes.
3. **Happy Path — End-to-End Alertmanager SMTP Email Delivery:**
   Given Alertmanager is configured with the SMTP receiver pointing to Mailpit (`mailpit.monitoring.svc.cluster.local:1025`) and `group_wait <= 10s`, when a synthetic test alert (`WP13BSyntheticTest`) is posted to Alertmanager `/api/v2/alerts`, then Mailpit's API (`/api/v1/messages`) records a delivered alert email within 60 seconds.
4. **Failure / Boundary Rejection — Student Capacity & Edge Security Isolation:**
   - Given the monitoring stack is deployed, when inspecting all pods in `monitoring` (excluding `node-exporter` and `dcgm-exporter` DaemonSets), then **zero** monitoring control-plane pods are scheduled on `ai-worker2`, `ai-worker3`, `ai-sandbox-gpu-vm`, or `ai-sandbox-gpu02` (all pinned to `ai-worker1`).
   - Given `dcgm-exporter` DaemonSet is deployed, then its container spec requests **zero** `nvidia.com/gpu` resources.
   - Given an external client requests `/metrics` through Traefik (`https://<portal>/metrics`), then Traefik rejects the request with HTTP `403`, while internal cluster calls to `http://portal.slurm.svc.cluster.local:8080/metrics` return HTTP `200` with valid Prometheus exposition text.
5. **Integration / Build Check:**
   - Stage 1: `cd portal && go vet ./... && golangci-lint run && go test -race -v ./...`, `bash -n scripts/*.sh`, `bash scripts/lint-k8s.sh`, `uv run --frozen ruff check tests/`, `uv run --frozen pyright`, and `uv run --frozen pytest -m unit` all exit `0`.
   - Stage 2: `uv run --frozen pytest tests/integration/test_observability_metrics.py tests/security/test_observability_isolation.py` exits `0` on the live cluster.

## Open Questions

None — all 3 strategic decisions resolved at Phase 1.1 and all 17 audit critiques reconciled at Phase 1.3.

## Test / Verification Plan (Locked at Gate C)

- **Stage 1 (Offline / Cloud CI):**
  - `portal/metrics_test.go` — Go unit tests (`go test -race`) verifying `/metrics` Prometheus exposition, HTTP instrumentation with `c.Path()` cardinality safety, and thread-safe incident gauge.
  - `tests/unit/test_monitoring_stack_manifests.py` — Pytest contract tests (`@pytest.mark.unit`) verifying `monitoring` namespace, `ai-worker1` pinning (all 6 control-plane components), `node-exporter` `NoExecute` toleration, `local-path` TSDB (no NFS), K3s scrapers disabled, Grafana stateless `/grafana`, Alertmanager SMTP + `Watchdog` null route, and Mailpit.
  - `tests/unit/test_observability_exporters_manifests.py` — Pytest contract tests (`@pytest.mark.unit`) verifying `dcgm-exporter` zero GPU claim + `NVIDIA_VISIBLE_DEVICES=all`, `ServiceMonitor`s, `PrometheusRule`s, 4 Grafana dashboard ConfigMaps, `monitoring` & `services` NetworkPolicies, Slurm/LiteLLM/Portal config flags, and Traefik `/metrics` 403 block + `websecure`-only `/grafana` route.
- **Stage 2 (In-Cluster Pytest Suites):**
  - `tests/integration/test_observability_metrics.py` — Live integration tests (`@pytest.mark.integration`) verifying Prometheus targets UP, 6-node + active GPU PromQL series (respecting `CLUSTER_GPU_MAINTENANCE`), 4 Grafana dashboards + datasource health, and Alertmanager→Mailpit E2E SMTP delivery.
  - `tests/security/test_observability_isolation.py` — Live security/isolation tests (`@pytest.mark.security`) verifying `ai-worker2`/`ai-worker3`/GPU node isolation, `dcgm-exporter` zero `nvidia.com/gpu` claim, and Traefik `/metrics` 403 edge rejection vs internal 200.

## Bolt Log (Updated at Gate D)

- **2026-12-21 (Gate D Accepted):** Deployed `kube-prometheus-stack` + Mailpit pinned to `ai-worker1` (`local-path` 20Gi TSDB, `30d`/`15GB`), standalone unprivileged `dcgm-exporter` (zero GPU claim, L40 + RTX 3060 Ti), Slurm native OpenMetrics, LiteLLM Prometheus callback, `hpc-portal` internal `/metrics` (`prometheus/client_golang`), least-privilege NetworkPolicies, 4 Grafana dashboards at `/grafana`, and Traefik `/metrics` 403 block. Verified Stage 1 (`go vet`, `golangci-lint`, `go test -race`, `lint-k8s.sh` 42/42, `ruff`, `pyright`, `pytest -m unit` 77/77), Stage 2 live cluster (`pytest` 7/7 passed), `check-gate-d.py` (`ok: true`, 0 tampered/out-of-scope files), and `pro` Result Auditor (`🟡 WARNING`, 0 blocking issues; follow-up hardening noted for `/grafana/metrics` edge block & vLLM token panel).
