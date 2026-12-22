# 0009 — Local Observability Stack Pinned to Services Tier (`ai-worker1`)

Date: 2026-12-21
Status: accepted

## Context

In Milestone 1 (`M1_SYSTEM_ASSESSMENT_AND_PLANNING_REPORT.md` §4.9), the initial architecture recommended deploying **exporters only** on the AI Sandbox cluster and pushing/scraping metrics to an external university monitoring stack to conserve RAM on a smaller early-stage topology.

Since M1, the cluster has evolved into a 6-node Proxmox Fair-Share 4-Tier Topology (`ai-control`, `ai-worker1`, `ai-worker2`, `ai-worker3`, `ai-sandbox-gpu-vm` L40, `ai-sandbox-gpu02` RTX 3060 Ti). Specifically:
- `ai-worker1` (`services` tier, 8 vCPU / 31.3 GiB RAM) hosts central AI services (`bge-m3`, `litellm`, `mlflow`, `qdrant`, Postgres) and currently uses only ~3% CPU (`259m`) and ~17% RAM (`5.5 GiB`), leaving ~5.75 vCPU and ~26 GiB unrequested headroom.
- `ai-worker2` and `ai-worker3` (12 vCPU / 47 GiB each) are reserved for interactive student workspaces (`workload` namespace) and CPU batch compute (`slurmd-cpu`).
- No external university Prometheus/Grafana stack is provisioned for this sandbox, leaving operators blind to GPU VRAM/thermal spikes, Slurm queue stalls, and vLLM/LiteLLM latency or token throughput regressions.

## Decision

Formally **supersede M1 §4.9 ("exporters only")** and deploy a self-contained, local observability stack (`kube-prometheus-stack`: Prometheus, Grafana, Alertmanager, `kube-state-metrics`, and `node-exporter`) inside a dedicated `monitoring` namespace with the following hard placement and isolation invariants:

1. **Services-Tier Pinning (`ai-worker1`):** Prometheus, Alertmanager, Grafana, Prometheus Operator, `kube-state-metrics`, and the Wave 1 Mailpit SMTP sink MUST be pinned to `ai-worker1` (`nodeSelector: kubernetes.io/hostname: ai-worker1`) with explicit Slinky toleration (`slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`) and bounded CPU/memory requests & limits. Zero monitoring control-plane pods may schedule on `ai-worker2`, `ai-worker3`, `ai-sandbox-gpu-vm`, or `ai-sandbox-gpu02`.
2. **Local Disk TSDB (Never NFS):** Prometheus active TSDB MUST use `local-path` PVC (`rancher.io/local-path` on `ai-worker1`, `20Gi`, `30d` retention / `15GB` size cap). Active TSDB WAL and block compaction MUST NEVER run on `/mnt/storage` NFSv4.
3. **Lightweight Node & GPU Exporters:**
   - `node-exporter` runs as a tiny DaemonSet across all 6 nodes (tolerating Slinky taints).
   - Standalone `dcgm-exporter` runs as a DaemonSet restricted to `nodeSelector: accelerator=nvidia-gpu` (`runtimeClassName: nvidia`, Slinky toleration, **no** `nvidia.com/gpu` resource claim) so both `ai-sandbox-gpu-vm` (L40) and `ai-sandbox-gpu02` (RTX 3060 Ti) are monitored without consuming GPU allocation slots.
   - Slurm exposes native OpenMetrics via `slurmctld` (`controller.metrics.enabled: true` in `k8s/values.yaml`) — no third-party `slurm-exporter` sidecar.
4. **Least-Privilege Network & Auth Isolation:**
   - NetworkPolicies in `services` are minimally extended to allow Ingress ONLY from `namespaceSelector: kubernetes.io/metadata.name=monitoring` + `podSelector: app.kubernetes.io/name=prometheus` on the exact metrics ports (`vllm-fast:8000`, `vllm-smart:8001`, `litellm:4000`). LiteLLM sets `require_auth_for_metrics_endpoint: false` strictly relying on this NetworkPolicy isolation.
   - The `monitoring` namespace enforces default-deny Ingress (`06-networkpolicy.yaml`), permitting only `slurm/hpc-portal` → Grafana (`:3000`) and intra-`monitoring` scraping/alerting.
   - Grafana is routed at `/grafana` on `websecure` (`:443`) ONLY via Traefik (`traefik-security-config`) using Grafana's built-in secret-backed admin login (isolated from student SSO so monitoring remains accessible even during a Portal/SSO outage).
   - `hpc-portal` `/metrics` is cluster-internal only and blocked at Traefik edge (`403 Forbidden` on both `web` and `websecure`) so students cannot access internal telemetry.

## Alternatives Considered

1. **Keep M1 §4.9 (Exporters Only + External University Stack):** Rejected because no external Prometheus/Grafana server is available for the sandbox, leaving zero historical visibility or alerting ahead of the WP18 student pilot.
2. **Store Prometheus TSDB on `/mnt/storage` NFS:** Rejected because Prometheus TSDB uses memory-mapped files and POSIX file locking that corrupt or stall on NFSv4 (same architectural constraint as ADR 0007 banning SQLite on NFS).
3. **Deploy NVIDIA GPU Operator for DCGM:** Rejected as over-engineering — the cluster already runs lightweight `nvidia-device-plugin` DaemonSets (ADR 0008); a standalone `dcgm-exporter` DaemonSet avoids GPU Operator overhead and driver management conflicts.

## Consequences

- **Easier:** Immediate full-stack visibility across all 6 nodes, both heterogeneous GPUs, Slurm queues, vLLM/LiteLLM inference, and Portal health; lays the CRD foundation (`ServiceMonitor`, `PrometheusRule`, Grafana provisioning) for Wave 2 (Loki/Alloy).
- **Harder:** `ai-worker1` now hosts both central AI services and observability (~2–4 GiB additional RAM, ~0.5–1.0 vCPU typical). If `ai-worker1` local disk fills, Prometheus `retentionSize: 15GB` caps TSDB growth before node disk pressure occurs.
- **Revisit trigger:** If `ai-worker1` sustained RAM exceeds 75% (`>24 GiB`) or multi-month metric retention is required, offload long-term blocks via Thanos/VictoriaMetrics or move `monitoring` to a dedicated node.

## Wave 2 Addendum — Loki Hybrid Local-WAL + Cold-NFS Storage (WP13-C)

Date: 2026-12-22

To support 180-day (`4320h`) full-semester centralized log retention with Grafana Loki (SingleBinary pinned to `ai-worker1`) without exhausting `ai-worker1` local disk or exposing mutable WAL/index locks to NFSv4, Wave 2 introduces a narrow **Hybrid Storage Exception** to Decision §2:

1. **Hot / Mutable Paths Remain on `local-path`:** Loki's `commonConfig.path_prefix` (`/var/loki`), ingester WAL (`/var/loki/wal`), compactor working directory (`/var/loki/compactor`), and TSDB shipper active index/cache (`/var/loki/tsdb-index`, `/var/loki/tsdb-cache`) MUST stay on a `5Gi` `local-path` PVC on `ai-worker1`.
2. **Cold Write-Once Chunks & Rules on NFS (`/mnt/storage/monitoring/loki`):** Immutable compressed Loki chunks (`/mnt/loki-chunks/chunks`) and rules (`/mnt/loki-chunks/rules`) are stored on the shared NFSv4 volume via a static `PersistentVolume` (`loki-chunks-pv`, `100Gi`, `storageClassName: manual`, `persistentVolumeReclaimPolicy: Retain`) bound exclusively to `loki-chunks-pvc` in the `monitoring` namespace.
3. **Isolation Preserved:** Per ADR 0002, student pods in `workload` never mount `/mnt/storage/monitoring`. All Loki distributed/auxiliary subcharts remain disabled so no non-DaemonSet monitoring pod schedules outside `ai-worker1`.

## Wave 3 Addendum — Kernel-Level eBPF Forensics via Tetragon (WP13-D)

Date: 2026-12-22

To provide tamper-proof, kernel-level forensic visibility into untrusted student sessions in the `workload` namespace without introducing dual-engine eBPF overhead (Falco is explicitly excluded), Wave 3 deploys **Cilium Tetragon (`cilium/tetragon` `1.8.0`)** in `monitoring` under the following placement, cardinality, and security invariants:

1. **DaemonSet Placement (Workers + GPUs, Excluding `ai-control`):** The Tetragon agent DaemonSet runs with `hostNetwork: true`, wildcard tolerations (`{ operator: Exists }`) for Slinky-tainted nodes, and `affinity.nodeAffinity` excluding `node-role.kubernetes.io/control-plane` (`DoesNotExist`).
2. **Operator Pinning (`ai-worker1`):** `tetragon-operator` (`replicas: 1`) is pinned strictly to `ai-worker1` with the exact Slinky `NoExecute` toleration (`slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`), bounded CPU/memory limits, and `prometheus.serviceMonitor.enabled: false`, preserving Decision §1 (`test_monitoring_control_plane_pods_pinned_to_worker1`).
3. **Workload-Only Export & Alloy Reuse:** `tetragon.enablePolicyFilter: true`, `export.mode: "stdout"`, `exportRateLimit: 3000`, and line-separated JSON `exportAllowList`/`exportDenyList` restrict exported events strictly to `namespace: ["workload"]` (`PROCESS_EXEC`, `PROCESS_KPROBE`) while dropping health checks and non-workload namespaces (`kube-system`, `services`, `slurm`, `monitoring`). The existing Wave 2 Grafana Alloy DaemonSet ships `container="export-stdout"` directly to Loki (180-day NFS retention), with a narrow `stage.match { selector = "{app!=\"tetragon\"}" }` exemption around `/healthz|/metrics` drop so student commands referencing those paths are never lost.
4. **Prometheus Cardinality Cap & Host UFW Guardrail:** Tetragon Prometheus metrics (`:2112`, `scrapeInterval: 15s`) enforce `metricsLabelFilter: "namespace,workload"` (excluding high-cardinality `pod`/`binary` labels; full event details live in Loki). Because Tetragon uses `hostNetwork: true`, host UFW on worker/GPU nodes MUST permit `2112/tcp` only from `ai-worker1` / K3s pod CIDR (`10.42.0.0/16`), never from the shared university VLAN (`10.35.123.0/24`).
5. **Strictly Observe-Only Posture:** All `TracingPolicyNamespaced` policies in `workload` (`workload-tcp-connect` via `tcp_connect` and `workload-sensitive-file-read` via pre-DAC `sys_openat`) emit forensic telemetry only and forbid enforcement actions (`Sigkill`, `Override`, `Signal`, `NotifyEnforcer`).
