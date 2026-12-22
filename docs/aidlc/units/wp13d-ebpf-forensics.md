# Unit: WP13-D — Wave 3: Kernel-Level CPE Student Forensics (eBPF Tetragon)

Status: done
Parent GitHub WP: #106 (Parent Epic #19)
Exploratory? no

## Intent

Provide tamper-proof, kernel-level forensic visibility into student activity inside untrusted `workload` pods (both CPU and GPU interactive sessions) using **Cilium Tetragon (CO-RE eBPF)** in strictly **observe-only mode** (no blocking or enforcement actions). Capture every `execve` (binary, full arguments, UID, pod, `user`/`project` labels, parent PID) and outbound `tcp_connect` (destination IP/port) even when shell history is disabled (`unset HISTFILE`), ship events automatically via the existing Grafana Alloy DaemonSet into Loki (180-day NFS retention), surface them in an admin-only Grafana Forensics Dashboard, add lightweight Alertmanager alerts for Tetragon health and unambiguous sensitive-file access attempts (`/etc/shadow`, `/etc/sudoers`, `/proc/1/root`), and document the monitoring scope / 180-day retention notice for WP15 student onboarding.

## Decision

Deploy **Tetragon-only** (`cilium/tetragon` chart `1.8.0`, no Falco/Falcosidekick) as a DaemonSet across all worker and GPU nodes (excluding `ai-control` via `nodeAffinity`), with `tetragon-operator` pinned strictly to `ai-worker1` per ADR 0009, filtered exclusively to `namespace=workload` (`PROCESS_EXEC` + `PROCESS_KPROBE`), strictly observe-only (`TracingPolicyNamespaced` for outbound `tcp_connect` and pre-DAC `sys_openat` sensitive-file probes), Prometheus cardinality bounded via `metricsLabelFilter: "namespace,workload"`, Alloy `/healthz|/metrics` drop exempted for `app="tetragon"`, and verified via Pytest (`tests/unit/` + `tests/integration/`).

## Scope & Non-goals

**In Scope:**
- **Tetragon Helm Values (`k8s/monitoring/tetragon-values.yaml`):**
  - `hostNetwork: true` (required by Cilium Tetragon for kernel process visibility). **Pre-deploy ops prerequisite:** on worker/GPU nodes running host UFW, permit `2112/tcp` **only** from `ai-worker1` / K3s pod CIDR (`10.42.0.0/16`), never from the shared university VLAN `10.35.123.0/24`.
  - DaemonSet `affinity.nodeAffinity` excluding `node-role.kubernetes.io/control-plane` (`DoesNotExist`) so Tetragon runs on all worker + GPU nodes (`ai-worker1`, `ai-worker2`, `ai-worker3`, `ai-sandbox-gpu-vm`, `ai-sandbox-gpu02`) and skips `ai-control`.
  - DaemonSet `tolerations: [{ operator: Exists }]` so it schedules across Slinky-tainted nodes (`slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`).
  - `tetragonOperator`: `enabled: true`, `replicas: 1`, `nodeSelector: { kubernetes.io/hostname: ai-worker1 }`, exact Slinky `NoExecute` toleration, `prometheus.serviceMonitor.enabled: false`, and bounded CPU/RAM (`requests: 10m/64Mi`, `limits: 250m/128Mi`) to uphold ADR 0009 and `test_monitoring_control_plane_pods_pinned_to_worker1`.
  - `tetragon`:
    - `enablePolicyFilter: true` (enables in-kernel cgroup filtering for `TracingPolicyNamespaced`).
    - `exportAllowList`: line-separated JSON string (`|-`) restricting stdout/file export strictly to `{"namespace":["workload"],"event_set":["PROCESS_EXEC","PROCESS_KPROBE"]}`.
    - `exportDenyList`: line-separated JSON string (`|-`) dropping health checks (`{"health_check":true}`) and non-workload namespaces (`{"namespace":["","kube-system","services","slurm","monitoring"]}`) as defense-in-depth.
    - `exportRateLimit: 3000` (events/min per node — fork-bomb cap without truncating normal interactive builds).
    - `prometheus.enabled: true`, `prometheus.port: 2112`, `prometheus.metricsLabelFilter: "namespace,workload"` (prevents unbounded `pod`/`binary` series churn in Prometheus on `ai-worker1`; full `pod`/`binary`/`arguments` reside in Loki), `prometheus.serviceMonitor.enabled: true`, `prometheus.serviceMonitor.scrapeInterval: "15s"`.
    - Bounded `resources` (`requests: 50m/128Mi`, `limits: 500m/512Mi`).
  - `export`: `mode: "stdout"` (existing Wave 2 Grafana Alloy DaemonSet automatically tails `container="export-stdout"` in `monitoring` and ships JSON events to Loki), with bounded `export.resources` (`requests: 10m/32Mi`, `limits: 100m/128Mi`).
- **Alloy Forensic-Stream Drop Exemption (`k8s/monitoring/alloy-values.yaml`):**
  - Narrow change: wrap the existing `stage.drop` (`(?:/healthz|/metrics)`) inside `stage.match { selector = "{app!=\"tetragon\"}" ... }` so student `execve` commands containing `/healthz` or `/metrics` are never silently dropped before reaching Loki, while keeping health/metrics noise suppression intact for all other apps.
- **Observe-Only Kernel Tracing Policies (`k8s/monitoring/08-tetragon-policies.yaml`):**
  - Two `cilium.io/v1alpha1` `TracingPolicyNamespaced` resources in `namespace: workload` with **zero** enforcement actions (`Sigkill`, `Override`, `Signal`, `NotifyEnforcer` forbidden; observe-only `Post` / default emit only):
    1. `workload-tcp-connect`: `kprobes` hook on `call: "tcp_connect"`, `syscall: false`, arg 0 `type: "sock"` (covers IPv4 and IPv6, emitting `process_kprobe.args[0].sock_arg.{saddr,daddr,sport,dport}`).
    2. `workload-sensitive-file-read`: `kprobes` hook on `call: "sys_openat"`, `syscall: true`, arg 1 `type: "string"`, `selectors` `matchArgs` `Prefix` matching `["/etc/shadow", "/etc/sudoers", "/proc/1/root"]`. Hooking `sys_openat` runs **before** POSIX DAC `-EACCES` rejection and **before** procfs magic-symlink resolution, so non-root student probes (`UID 2000+`) are reliably captured.
- **Admin-Only Grafana Forensics Dashboard (`k8s/monitoring/09-forensics-dashboard.yaml`):**
  - Separate ConfigMap (`grafana_dashboard: "1"`, `namespace: monitoring`, UID `ai-sandbox-student-forensics`, title `AI Sandbox - Student Activity & Security Forensics`) querying Loki (`uid: loki`) with stream selector `{namespace="monitoring", app="tetragon", container="export-stdout"}` and `| json` field filters aligned to Tetragon's actual schema:
    - Template variables: `user` (maps to `process_exec_process_pod_pod_labels_user` / `process_kprobe_process_pod_pod_labels_user`), `uid` (`process_exec_process_uid`), `student_pod` (`process_exec_process_pod_name`), `binary` (`process_exec_process_binary`), `dest_ip` (`process_kprobe_args_0_sock_arg_daddr`).
    - Panels: Student Process Executions (`execve`), Outbound TCP Connections (`tcp_connect`), Sensitive File Access Probes (`workload-sensitive-file-read`), and Top Executed Binaries.
- **Forensics Prometheus Alerts (`k8s/monitoring/10-forensics-alerts.yaml`):**
  - `PrometheusRule` (`ai-sandbox-forensics-alerts`, `namespace: monitoring`) defining:
    - `TetragonDown`: `up{job=~".*tetragon.*"} == 0` for `2m`, `severity: critical`.
    - `WorkloadSensitiveFileAccess`: `sum by (node, namespace) (increase(tetragon_policy_events_total{policy="workload-sensitive-file-read"}[5m])) > 0` for `0m`, `severity: warning` (observe-only alert).
- **ADR 0009 Wave 3 Addendum (`docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md`):**
  - Document Tetragon-only eBPF scope, `tetragon-operator` pinning to `ai-worker1`, worker+GPU DaemonSet placement excluding `ai-control`, `metricsLabelFilter` cardinality cap, `hostNetwork: true` UFW restriction on `:2112`, and observe-only posture.
- **AUP / Onboarding Notice (`docs/security/STUDENT_MONITORING_AUP_NOTICE.md`):**
  - Concise student-facing notice stating what is recorded (`workload` process executions, outbound connections, portal/API audit events), 180-day retention, and admin-only access for WP15 onboarding inclusion.
- **Pytest Verification Suites (`tests/unit/test_forensics_manifests.py`, `tests/integration/test_observability_forensics.py`):**
  - Offline manifest contract suite (`@pytest.mark.unit`) and live Stage 2 integration suite (`@pytest.mark.integration`).

**Non-goals (Explicitly Excluded):**
- **Falco / Falcosidekick:** Explicitly excluded to avoid dual eBPF engine overhead and false-positive noise on interactive student development workflows.
- **Enforcement / Blocking (`Sigkill`, `Override`, `Signal`, `NotifyEnforcer`):** Strictly observe-only; never kill or block student processes.
- **Batch Slurm (`slurm` namespace) or system namespaces (`kube-system`, `services`, `monitoring`):** Excluded from Tetragon JSON export to keep signal-to-noise high and Loki storage bounded.
- **Wave 4 (`WP13-E`):** LLM prompt/response interaction analytics.
- **Bash verification scripts:** No `scripts/verify-observability-w3.sh` (`AGENTS.md` mandates Pytest under `tests/`).

## Constraints and Decisions to Respect

- **ADR 0009 (Services-Tier Pinning):** Every non-DaemonSet pod in `monitoring` (specifically `tetragon-operator`) MUST be pinned to `ai-worker1` with the Slinky `NoExecute` toleration. `tests/security/test_observability_isolation.py` enforces this invariant live.
- **WP13-B / WP13-C Compatibility:**
  - Do NOT touch `k8s/monitoring/04-dashboards.yaml` (WP13-B unit test asserts `len(cms) == 4`), `k8s/monitoring/03-alert-rules.yaml`, `k8s/monitoring/loki-values.yaml`, or `k8s/monitoring/06-networkpolicy.yaml`.
  - The narrow `stage.match` edit in `k8s/monitoring/alloy-values.yaml` MUST preserve `stage.drop` for `/healthz` and `/metrics` so `tests/unit/test_logging_manifests.py` stays green.
  - `scripts/lint-k8s.sh` (`kubeconform -ignore-missing-schemas` + `kube-linter`) must pass cleanly on all manifests in `k8s/`.
- **Kernel & Hardware Compatibility:** Worker nodes run Ubuntu 24.04 with Linux `6.8.0-139-generic` (`ai-worker1..3`) and Linux `7.0.0-44-generic` (`ai-sandbox-gpu-vm`, `ai-sandbox-gpu02`); CO-RE BTF is used without kernel header compilation. Live tests must check schedulable non-control-plane `Ready` nodes dynamically (respecting `CLUSTER_GPU_MAINTENANCE=true`).
- **Observe-Only Guarantee:** Zero enforcement actions (`Sigkill`, `Override`, `Signal`, `NotifyEnforcer`) in any `TracingPolicyNamespaced`.
- **Loki Line Truncation Note:** Loki caps single lines at `64KB` (`max_line_size_truncate: true`), and Alloy redacts `[?&](?:token|jwt_token|api_key)=...` in command arguments (preserving secret hygiene).

## Files Allowed to Touch (Create / Modify)

| File | Action | Purpose / Specific Changes |
|---|---|---|
| `docs/aidlc/units/wp13d-ebpf-forensics.md` | Modify | Unit spec, Gate C test lock plan, and Gate D Bolt Log |
| `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md` | Modify | Append Wave 3 Addendum (Tetragon-only eBPF scope, `tetragon-operator` pinning, `metricsLabelFilter`, UFW `:2112` guardrail, observe-only posture) |
| `k8s/monitoring/tetragon-values.yaml` | Create | Helm values for `cilium/tetragon` `1.8.0` (worker+GPU nodeAffinity excluding `ai-control`, `tetragonOperator` pinned to `ai-worker1`, `workload`-only line-separated JSON allowlist, stdout export, `metricsLabelFilter: "namespace,workload"`, ServiceMonitor `15s`, bounded resources) |
| `k8s/monitoring/alloy-values.yaml` | Modify | Wrap existing `stage.drop` (`/healthz|/metrics`) in `stage.match { selector = "{app!=\"tetragon\"}" ... }` so forensic commands containing those paths are never silently dropped |
| `k8s/monitoring/08-tetragon-policies.yaml` | Create | Observe-only `TracingPolicyNamespaced` manifests in `workload` (`workload-tcp-connect` via `tcp_connect` + `workload-sensitive-file-read` via `sys_openat`) |
| `k8s/monitoring/09-forensics-dashboard.yaml` | Create | Admin-only Grafana Forensics Dashboard ConfigMap (`grafana_dashboard: "1"`, Loki `uid: loki`, real Tetragon JSON fields: `user` label, `uid`, `student_pod`, `binary`, `sock_arg_daddr`) |
| `k8s/monitoring/10-forensics-alerts.yaml` | Create | `PrometheusRule` (`ai-sandbox-forensics-alerts`) for `TetragonDown` and `WorkloadSensitiveFileAccess` (`tetragon_policy_events_total`) |
| `docs/security/STUDENT_MONITORING_AUP_NOTICE.md` | Create | Student-facing monitoring scope & 180-day retention notice for WP15 onboarding |
| `tests/unit/test_forensics_manifests.py` | Create | Gate C offline Pytest contract tests (`@pytest.mark.unit`) |
| `tests/integration/test_observability_forensics.py` | Create | Gate C live Stage 2 Pytest suite (`@pytest.mark.integration`) |
| `docs/aidlc/UNITS.md` | Modify | Gate D closure only: add `WP13-D` row as `done` |

## Files NOT to Touch

| File | Reason |
|---|---|
| `k8s/monitoring/04-dashboards.yaml` | Existing WP13-B unit test asserts exactly 4 ConfigMaps |
| `k8s/monitoring/03-alert-rules.yaml` | Wave 1 alert rules remain isolated from Wave 3 forensics rules |
| `k8s/monitoring/loki-values.yaml` | Existing Wave 2 Loki hybrid storage and 180d retention already active |
| `k8s/monitoring/06-networkpolicy.yaml` | Intra-`monitoring` scraping and Alloy push already allowed |
| `portal/*` | No Portal code changes required for kernel-level eBPF forensics |

## Acceptance Criteria (Given / When / Then)

### Happy Path
- [ ] **AC-1 (Tetragon Placement, Pinning, Cardinality & Namespace Isolation):** Given `k8s/monitoring/tetragon-values.yaml`, when validated by `tests/unit/test_forensics_manifests.py`, then:
  - `hostNetwork` is `true`, DaemonSet `affinity.nodeAffinity` excludes `node-role.kubernetes.io/control-plane` (`DoesNotExist`), and `tolerations` includes `{ operator: Exists }`.
  - `tetragonOperator` pins to `ai-worker1` with exact Slinky `NoExecute` toleration, `prometheus.serviceMonitor.enabled: false`, and bounded CPU/memory limits.
  - `tetragon.enablePolicyFilter` is `true`, `export.mode` is `"stdout"`, `tetragon.exportAllowList` is a line-separated JSON string restricting export strictly to `namespace: ["workload"]` and `event_set: ["PROCESS_EXEC", "PROCESS_KPROBE"]`, `tetragon.exportDenyList` excludes `kube-system`, `services`, `slurm`, and `monitoring` (plus `health_check: true`), and `tetragon.exportRateLimit` is a positive integer cap (`3000`).
  - `tetragon.prometheus.metricsLabelFilter` is `"namespace,workload"` (excluding `pod` and `binary`), `serviceMonitor.enabled` is `true`, and `scrapeInterval` is `"15s"`.
  - Both `tetragon.resources` and `export.resources` declare bounded CPU/memory requests and limits.
- [ ] **AC-2 (Observe-Only TracingPolicies & Alloy Forensic Exemption):** Given `k8s/monitoring/08-tetragon-policies.yaml` and `k8s/monitoring/alloy-values.yaml`, when validated by `tests/unit/test_forensics_manifests.py`, then:
  - `08-tetragon-policies.yaml` defines two `cilium.io/v1alpha1` `TracingPolicyNamespaced` resources in `namespace: workload`: `workload-tcp-connect` (`tcp_connect`, `syscall: false`, `sock` arg) and `workload-sensitive-file-read` (`sys_openat`, `syscall: true`, `string` arg prefix-matching `/etc/shadow`, `/etc/sudoers`, `/proc/1/root`), with **zero** enforcement actions (`Sigkill`, `Override`, `Signal`, `NotifyEnforcer`).
  - `alloy-values.yaml` wraps `stage.drop` (`/healthz|/metrics`) in a `stage.match` selector excluding `app="tetragon"`.
- [ ] **AC-3 (Grafana Forensics Dashboard & Alerts):** Given `k8s/monitoring/09-forensics-dashboard.yaml` and `k8s/monitoring/10-forensics-alerts.yaml`, when validated by `tests/unit/test_forensics_manifests.py`, then:
  - The dashboard ConfigMap carries `grafana_dashboard: "1"`, valid JSON targeting Loki (`uid: loki`) and `{namespace="monitoring", app="tetragon", container="export-stdout"}`, with filters for `user`, `uid`, `student_pod`, `binary`, and `dest_ip` (`sock_arg_daddr`).
  - The `PrometheusRule` defines `TetragonDown` (`up{job=~".*tetragon.*"} == 0` for `2m`) and `WorkloadSensitiveFileAccess` using `tetragon_policy_events_total{policy="workload-sensitive-file-read"}`.
- [ ] **AC-4 (AUP Documentation):** Given `docs/security/STUDENT_MONITORING_AUP_NOTICE.md`, when checked by `tests/unit/test_forensics_manifests.py`, then it explicitly documents `workload` scope, `execve`/`tcp_connect` capture, 180-day retention, and admin-only forensic access.

### Failure / Boundary Rejection (Negative Proof)
- [ ] **AC-5 (Non-Vacuous Zero Non-Workload Noise in Tetragon Stream):** Given live Tetragon running in `monitoring` after AC-6's positive control has emitted events into Loki, when querying Loki for `{namespace="monitoring", app="tetragon", container="export-stdout"}` over the test window, then at least one valid `workload` JSON event is returned AND **zero** exported Tetragon JSON events have a missing/empty namespace or belong to `kube-system`, `services`, `slurm`, or `monitoring`.
- [ ] **AC-6 (Observe-Only, Non-Root Sensitive-File Probe & Anti-Tamper Proof):** Given a temporary non-root (`runAsUser: 2000`) test pod in `workload`, when executing `unset HISTFILE; /bin/echo <unique-sentinel>`, a short-timeout outbound TCP connect attempt (tolerating NetworkPolicy/egress timeout since `tcp_connect` fires pre-Netfilter), and `cat /etc/shadow || true`, then:
  - The shell command completes cleanly (never blocked/killed by Tetragon).
  - The `process_exec` event containing `<unique-sentinel>`, accurate pod name, `workload` namespace, and `uid: 2000` appears in Loki.
  - The outbound `tcp_connect` (`process_kprobe` with `sock_arg.daddr`) event for the test pod appears in Loki.
  - The pre-DAC `workload-sensitive-file-read` (`process_kprobe` with `/etc/shadow`) event appears in Loki (and increments `tetragon_policy_events_total{policy="workload-sensitive-file-read"}`).

### Integration & Build Verification
- [ ] **AC-7 (Stage 1 Local CI):** `make lint && make test-unit && make test-go && bash scripts/lint-k8s.sh` all exit `0`.
- [ ] **AC-8 (Stage 2 Live Cluster — when VPN/SSH tunnel is active):** `uv run pytest tests/integration/test_observability_forensics.py tests/security/test_observability_isolation.py` passes, confirming Tetragon DaemonSet runs on all schedulable non-control-plane `Ready` nodes (with `0` pods on `ai-control`), `tetragon-operator` runs on `ai-worker1`, Prometheus scrapes Tetragon targets (`up == 1`), Grafana serves the forensics dashboard (`uid: ai-sandbox-student-forensics`), and live `execve` + `tcp_connect` + sensitive-file probe events from `workload` arrive in Loki with zero non-`workload` leakage.
- [ ] **AC-9 (Scope Protection):** Zero edits to files outside "Files Allowed to Touch".

## Design Rationale

Tetragon-only avoids running two overlapping privileged eBPF engines (Tetragon + Falco) and avoids Falco's high false-positive rate against legitimate student Jupyter/bash/pip/curl workflows. Reusing the existing Wave 2 Grafana Alloy DaemonSet via Tetragon's native `export.mode: stdout` (with a narrow `stage.match` exemption for `/healthz|/metrics`) adds zero new log-shipping agents or hostPath mounts while inheriting 180-day NFS Loki retention automatically. Hooking `sys_openat` (`syscall: true`) instead of `security_file_open` ensures non-root student probes (`UID 2000+`) are captured before POSIX DAC `-EACCES` rejection and before procfs symlink resolution. Pinning `tetragon-operator` to `ai-worker1`, capping Prometheus labels via `metricsLabelFilter: "namespace,workload"`, and restricting host `:2112` UFW access strictly to `ai-worker1` preserves ADR 0009's capacity and network isolation.

## Open Questions

None — all 5 CRITICAL findings and all WARNING findings from the independent `pro` Architecture Auditor have been reconciled above.

## Test / Verification Plan (Locked at Gate C)

- `tests/unit/test_forensics_manifests.py` — Offline Pytest contract suite (`@pytest.mark.unit`, 7 tests) verifying `tetragon-values.yaml`, `08-tetragon-policies.yaml`, `alloy-values.yaml` `stage.match` exemption, `09-forensics-dashboard.yaml`, `10-forensics-alerts.yaml`, and `docs/security/STUDENT_MONITORING_AUP_NOTICE.md`.
- `tests/integration/test_observability_forensics.py` — Live Stage 2 Pytest suite (`@pytest.mark.integration`, 3 tests) verifying Tetragon DaemonSet placement across all schedulable non-control-plane `Ready` nodes (0 on `ai-control`), `tetragon-operator` pinning to `ai-worker1`, Prometheus scraping + Grafana forensics dashboard, non-root `UID 2000` `execve` + `tcp_connect` + pre-DAC `/etc/shadow` capture in Loki, `tetragon_policy_events_total{policy="workload-sensitive-file-read"}` Prometheus increment, and non-vacuous zero non-`workload` / `health_check` leakage.

## Bolt Log (Updated at Gate D)

- **2026-12-22 — Gate A+B Approved (`ed3b080`):** Reconciled all 5 CRITICAL and 10 WARNING `pro` Architecture Auditor findings (host UFW `:2112` restriction, pre-DAC `sys_openat` instead of `security_file_open`, `tetragon_policy_events_total` PromQL pinning, `metricsLabelFilter: "namespace,workload"` cardinality cap, observe-only `Post` classification, Alloy `stage.match` `/healthz|/metrics` exemption, real Tetragon JSON dashboard fields).
- **2026-12-22 — Gate C Locked (`6e63ad2`):** Wrote offline unit (7 tests) and live integration (3 tests) suites, resolved all 4 blocking + hardening `pro` Test Auditor findings (`tetragon_policy_events_total` Prometheus delta check, dynamic runtime sentinel avoiding `/bin/sh` vacuous match, `and`→`or` policy match fix, `workload` pod `exclusive: "false"` + `automountServiceAccountToken: false` + Slinky toleration), and locked Gate C via SHA-256 manifest.
- **2026-12-22 — Construction & Live Deploy (`47e6bc4`):** Implemented `tetragon-values.yaml`, `alloy-values.yaml` exemption, `08-tetragon-policies.yaml`, `09-forensics-dashboard.yaml`, `10-forensics-alerts.yaml`, ADR 0009 Wave 3 Addendum, and `STUDENT_MONITORING_AUP_NOTICE.md`. Deployed `alloy` rev 2 and `cilium/tetragon` `1.8.0` rev 1 live across all 5 worker+GPU nodes (`6.8` & `7.0.14` kernels) and applied narrow host UFW rules (`2112/tcp` from `10.35.123.51` and `10.42.0.0/16` only) on `ai-worker2`, `ai-worker3`, and `ai-sandbox-gpu02`.
- **2026-12-22 — Gate D Accepted:**
  - `check-gate-d.py`: `ok: true` (0 tampered, 0 dirty, 0 out-of-scope).
  - Stage 1 CI: `make lint && make test-unit && make test-go && bash scripts/lint-k8s.sh` — exit `0` (`93/93` unit tests, `go test -race` PASS, `46/46` K8s manifests valid).
  - Stage 2 Live Pytest: `test_observability_forensics.py` (3/3), `test_observability_logs.py` (5/5), `test_observability_metrics.py` (4/4), `test_observability_isolation.py` (3/3) — **15/15 PASSED**.
  - `pro` Result Auditor final verdict: `🟢 CLEAN`.
