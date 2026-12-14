# AI Sandbox: Proxmox Multi-Worker Capacity & Empirical Stress-Test Report (M3)

**Document Status:** Empirical Verification & Capacity Report (Wave 3 / Unit U6)  
**Date:** 2026-12-14  
**Cluster Snapshot:** 6-Node Proxmox Fair-Share 4-Tier Topology (`k3s v1.36.4+k3s1`, Slinky Slurm Operator `1.2.2`, `hpc-portal:local`)  
**Target Audience:** Faculty Supervisors, Department Head, and Platform Engineering — Computer Engineering Department

---

## 1. Executive Summary & Empirically Proven `N_max` Verdict

> **Verdict:** On the live 6-node Proxmox fair-share cluster (`36 vCPU / 144 GiB` across `ai-control` + `ai-worker1..3`, ~28% of the 2-host Proxmox budget, plus external dual-GPU nodes), the **empirically proven zero-failure concurrent interactive capacity is `N_max = 12` simultaneous JupyterLab pods** (`6` on `ai-worker2` + `6` on `ai-worker3`, `0%` scheduling failures, `100%` ready within Portal's `20 s` `/launch` SLO). At our 5-user step granularity, `N=5` (`5/5`) and `N=10` (`10/10`) passed with `0%` failure, `N=15` sustained `12/15` (`80%`, `3` unscheduled), and `N=20` hit `12/20` (`60%`, `8` unscheduled), triggering the harness's `>20%` failure abort guardrail.
>
> **Identified #1 Bottleneck:** The ceiling at `12` pods is **not a physical CPU, RAM, or NFS bottleneck** — it is a **scheduler accounting bottleneck**. Even though Portal configures Burstable QoS (`Requests: 1 CPU / 1Gi RAM`, `Limits: 2 CPU / 2G RAM`), Slinky `slurm-bridge` v1.2.2 maps Pod **`Limits.CPU` (`2 vCPU`)** rather than `Requests.CPU` (`1 vCPU`) to Slurm TRES (`sacct` verified `ReqCPUS=2, AllocCPUS=2, ReqMem=1907M`). Consequently, the 24-vCPU `interactive` pool (`ai-worker2` + `ai-worker3`) caps at `24 / 2 = 12` slots while actual worker utilization sits at **`1%` CPU (`139m–175m`)** and **`1%` RAM (`831–840 MiB`, `96.5% MemAvailable`)**.

### M1 Bare-Metal Planning Baseline vs. Actual Proxmox 1/3 Fair-Share Footprint

The original M1 assessment (`docs/reports/M1_SYSTEM_ASSESSMENT_AND_PLANNING_REPORT.md`) sized the platform for 50–100 concurrent students on dedicated bare-metal Xeon/EPYC servers. The current deployment validates the full architecture within a shared departmental Proxmox cluster under a strict **1/3 fair-share budget** (`<= 42 vCPU / 168 GiB RAM`):

| Dimension | M1 Bare-Metal Baseline (Planned) | Live Proxmox 4-Tier Deployment (Measured) | Delta / Impact |
|---|---|---|---|
| **CPU Compute Pool** | `5×` Intel Xeon E5-2698 v3 (`160` physical cores / `1,280 GB` RAM) | `ai-control` (`4c/16G`) + `ai-worker1..3` (`8c/32G`, `12c/48G`, `12c/48G`) = **`36 vCPU / 144 GiB`** (~28% of 2-host Proxmox) | `4.4×` fewer cores, `8.9×` less RAM; stays safely under `42c / 168G` 1/3 fair-share cap |
| **Interactive Pool** | Shared across 5 Xeon nodes (`160` cores × `3:1` overcommit = `480` vCPU) | Dedicated `ai-worker2` + `ai-worker3` (`24 vCPU / 96 GiB`, `0` overcommit in Slurm) | `ai-worker1` isolated for Postgres/MLflow/Qdrant; `0` spillover verified |
| **GPU Architecture** | `1` EPYC host with `2× NVIDIA L40` (`48 GB` each; GPU #1 inference, GPU #2 time-sliced) | External dual-GPU split (ADR 0008): `.40` **`1× NVIDIA L40` (`48 GB`)** inference + `.41` **`1× RTX 3060 Ti` (`8 GB`)** exclusive `batch-gpu` | Central LLM inference matches M1 L40 spec; batch GPU uses 8 GB exclusive node (`12Gi` pod cap) |
| **Concurrent Students (`N_max`)** | `100` (theoretical, assuming `3:1` CPU / `2:1` RAM overcommit) | **`12` proven hard slots** (`0%` fail) on current `2 vCPU` TRES; **`24–36` achievable** on same VMs via software lever (§5) | Bottlenecked by `slurm-bridge` `Limits.CPU=2` TRES mapping, not hardware saturation |
| **Central LLM QoS (L40)** | Target: TTFT P95 `< 400 ms`, TPOT P95 `< 35 ms/tok`, `>= 28 tok/s` | **TTFT P95 `303.9 ms`**, **TPOT P95 `3.4 ms/tok`**, **`193.6 tok/s`** (`Qwen/Qwen3.5-0.8B`) | Exceeds all M1/Phase 3 SLO targets; Traefik `vllm-inflight: 15` is the first gateway cap |

---

## 2. Verified 6-Node 4-Tier Hardware & Fair-Share Budget

All 6 nodes were verified `Ready` before and after stress testing (`v1.36.4+k3s1` on control/CPU/gpu02; `v1.36.5+k3s1` on `ai-sandbox-gpu-vm`), interconnected via a full 6-node peer UFW Flannel VXLAN (`8472/udp`) mesh and NFSv4 `/mnt/storage` (`10.35.123.50:/srv/shared-storage`).

| Tier | Node Name | IP | Host | vCPU | RAM (Nominal / Kernel) | OS / Kernel | Role & Slurm Partition Membership |
|---|---|---|---|---:|---|---|---|
| **Tier 1 — Control Plane** | `ai-control` | `10.35.123.50` | `sandbox01` | `4` | `16 GiB` / `15 GiB` | Ubuntu 24.04.5 / `6.8.0-139` | K3s control-plane, `slurmctld`, `slurmdbd`, `slurmrestd`, MariaDB, `hpc-portal:local`, NFSv4 server |
| **Tier 2 — Central Services + Batch** | `ai-worker1` | `10.35.123.51` | `sandbox01` | `8` | `32 GiB` / `31 GiB` | Ubuntu 24.04.5 / `6.8.0-139` | MLflow, PostgreSQL 16 (`mlflow-postgres-0`), Qdrant, `slurmd-cpu-0` (`batch-cpu` **only**; excluded from `interactive`) |
| **Tier 3 — Interactive + Batch Pool** | `ai-worker2` | `10.35.123.52` | `sandbox02` | `12` | `48 GiB` / `47 GiB` | Ubuntu 24.04.5 / `6.8.0-139` | `interactive` (12 CPUs) + `slurmd-cpu-1` (`batch-cpu`, 8 CPUs); `external-node-partitions=interactive,batch-cpu` |
| **Tier 3 — Interactive + Batch Pool** | `ai-worker3` | `10.35.123.53` | `sandbox01` | `12` | `48 GiB` / `47 GiB` | Ubuntu 24.04.5 / `6.8.0-139` | `interactive` (12 CPUs) + `slurmd-cpu-2` (`batch-cpu`, 12 CPUs); `external-node-partitions=interactive,batch-cpu` |
| **Tier 4 — GPU Inference** | `ai-sandbox-gpu-vm` | `10.35.123.40` | External | `16` | `32 GiB` / `31 GiB` | Ubuntu 24.04.3 / `7.0.0-44` | `NVIDIA L40` (48 GB); dedicated 100% to `services/vllm` (`inference` tier) |
| **Tier 4 — GPU Compute** | `ai-sandbox-gpu02` | `10.35.123.41` | External | `8` | `16 GiB` / `15 GiB` | Ubuntu 24.04.2 / `7.0.0-44` | `NVIDIA RTX 3060 Ti` (8 GB); exclusive `slurmd-gpu-0` (`batch-gpu`, `gres/gpu=1`, `12Gi` memory cap) |

**Proxmox Fair-Share Accounting (Tiers 1–3 on `sandbox01` + `sandbox02`):**
- **Allocated:** `4 + 8 + 12 + 12 = 36 vCPU` and `16 + 32 + 48 + 48 = 144 GiB` nominal RAM (`~28%` of the 2-host Proxmox cluster).
- **Fair-Share Cap:** `<= 42 vCPU / 168 GiB` (`1/3` departmental budget) — **compliant with `6 vCPU / 24 GiB` headroom remaining**.
- **Slinky Placement Hygiene:** `nodesets.slurmd-cpu.oversubscribeNode: false` enforces 1 `slurmd-cpu-*` pod per CPU worker (`slurmd-cpu-0` on `ai-worker1`, `slurmd-cpu-1` on `ai-worker2`, `slurmd-cpu-2` on `ai-worker3`).

---

## 3. ADR 0008 Dual-GPU Split-Responsibility Provenance Receipts

Following Wave 1 L40 kernel module recovery (`linux-modules-nvidia-595-open-7.0.0-44-generic` on `.40`, zero reboot) and Wave 2 pinned Slinky `1.2.2` Helm rollout (`revision 6`, preserving `ConfigMap/slurm-config-extra` `gres.conf: NodeName=slurmd-gpu-0 Name=gpu File=/dev/nvidia0`), both GPU tiers passed independent and simultaneous provenance checks:

| GPU Tier | Node / IP | Model | Verified Hardware UUID | Driver Version | VRAM | K8s / Slurm State |
|---|---|---|---|---|---:|---|
| **Inference (Always-On)** | `ai-sandbox-gpu-vm` (`10.35.123.40`) | `NVIDIA L40` | `GPU-5e298b95-2740-6838-3cb7-13bf2bd1037e` | `595.112.07` | `46068 MiB` | `allocatable.nvidia.com/gpu=4`; `services/vllm` `1/1 Running` (`Qwen/Qwen3.5-0.8B`) |
| **Compute (`batch-gpu`)** | `ai-sandbox-gpu02` (`10.35.123.41`) | `NVIDIA GeForce RTX 3060 Ti` | `GPU-c0e20fd5-73ec-3113-8c0d-11bedbf1d2f1` | `580.196.07` | `8192 MiB` | `slurm-worker-slurmd-gpu-0` `2/2 Running` (`gres/gpu=1`, `12Gi` cap) |

**Automated Verification Gate Receipts:**
1. **`scripts/verify-gpu02.sh`:** Passed **`8/8`** (`exit 0`) both in Wave 1 (Slurm Job `351`) and post-U4 rollout (Slurm Job `362`, `COMPLETED` on RTX 3060 Ti).
2. **`scripts/verify-dual-gpu-split.sh`:** Passed **all 3 ADR 0008 proofs (`exit 0`)** both in Wave 1 and post-U4 rollout:
   - Proof 1: Disjoint NVIDIA device plugins and `12Gi` memory cap on `slurmd-gpu-0`.
   - Proof 2 (Simultaneous Overlap): Concurrent L40 `4× HTTP 200` inference requests alongside live RTX 3060 Ti `batch-gpu` execution (Jobs `354` and `367`) with distinct GPU UUIDs and zero cross-impact.
   - Proof 3 (Negative Guard): Second concurrent `batch-gpu` request (Jobs `355` and `368`) held cleanly in `PENDING (Resources)`, proving exclusive GPU scheduling on `.41` and zero spillover onto `.40`.
3. **`scripts/verify-llm.sh`:** All live L40/vLLM/Traefik/NFS/inference checks passed (`20/21` pass; sole failure was local repository file mode `-rw-rw-r--` on `scripts/ingest-model.sh`, unrelated to live cluster health).

---

## 4. Step-Load Empirical Results & L40 vLLM Gateway QoS Profile

### 4.1 Live Classroom Step-Load Matrix (`scripts/stress-test-classroom.py`)

Executed against the live 6-node cluster (`2026-12-14T15:09:48Z`, `--steps 5,10,15,20,25,30`, `90 s` hold per step, lab target `01_hello_sandbox/01_hello_sandbox.ipynb`). Each step concurrently launched `N` interactive JupyterLab sessions via Portal `POST /jobs/submit` (polling each session's proxied Jupyter `/api` endpoint against Portal's `20 s` `/launch` SLO), submitted parallel Slurm `batch-cpu` + `2× batch-gpu` jobs, executed an in-pod CPU/RAM/NFS 1 MiB read-write micro-workload, and fired `N` concurrent probes each against Qdrant, MLflow, and L40 vLLM through Traefik HTTPS.

| Step (`N`) | Interactive Ready `<=20s` (302-eq) | Timed Out / Unsched (504-eq) | Portal `5xx` | Ready Latency p50 / p95 / max (ms) | Placement (`w2` / `w3` / `unsched`) | Placement Violations | `w2` / `w3` CPU & RAM (`kubectl top`) | `ai-control` Min `MemAvail%` / Max `iowait%` | NFS 1 MiB R/W p50 / max (ms) | Slurm Batch (`cpu+gpu` Done / Time) | Qdrant `200` (p50 / p95 ms) | MLflow `200` (p50 / p95 ms) | vLLM `200 / 429 / 5xx` (p50 / p95 ms) |
|---:|---:|---:|---:|---|---|---:|---|---|---|---|---|---|---|
| **5** | `5` (`100%`) | `0` | `0` | `8360.7` / `8871.1` / `8873.0` | `5` / `0` / `0` | `0` | `202m (1%), 758Mi` / `88m (0%), 388Mi` | `87.54%` / `1.03%` | `35.99` / `43.91` | `7/7` (`18.42 s`) | `5/5` (`129.8` / `136.2`) | `5/5` (`156.4` / `173.0`) | `5 / 0 / 0` (`200.8` / `209.2`) |
| **10** | `10` (`100%`) | `0` | `0` | `10009.2` / `11021.6` / `11027.5` | `6` / `4` / `0` | `0` | `242m (2%), 828Mi` / `217m (1%), 690Mi` | `87.30%` / `4.55%` | `43.79` / `45.18` | `8/8` (`21.74 s`) | `10/10` (`195.9` / `201.5`) | `10/10` (`231.0` / `252.5`) | `10 / 0 / 0` (`254.2` / `261.9`) |
| **15** | `12` (`80%`) | `3` | `0` | `11730.1` / `13214.8` / `13257.1` | `6` / `6` / `3` | `0` | `145m (1%), 834Mi` / `149m (1%), 838Mi` | `86.98%` / `7.06%` | `61.60` / `70.17` | `8/8` (`21.74 s`) | `15/15` (`237.1` / `248.0`) | `15/15` (`285.3` / `356.6`) | `15 / 0 / 0` (`309.1` / `318.5`) |
| **20** | `12` (`60%`) | `8` | `0` | `14233.2` / `16547.1` / `16555.1` | `6` / `6` / `8` | `0` | `139m (1%), 831Mi` / `175m (1%), 840Mi` | `86.81%` / `1.60%` | `56.64` / `64.08` | `8/8` (`18.49 s`) | `20/20` (`284.3` / `358.6`) | `20/20` (`338.4` / `399.7`) | **`15 / 5 / 0`** (`367.2` / `383.7`) |

**Key Observations from Step-Load Telemetry:**
- **Zero Placement Violations:** Across all 50 launched interactive pods (`N=5..20`), **0 pods** spilled onto `ai-control`, `ai-worker1` (MLflow/Postgres/Qdrant), `ai-sandbox-gpu-vm` (L40), or `ai-sandbox-gpu02` (RTX 3060 Ti).
- **Exact 12-Slot Ceiling (`6 + 6`):** At `N=10`, `ai-worker2` filled to `6` pods and spilled `4` onto `ai-worker3`. At `N=15` and `N=20`, both `ai-worker2` and `ai-worker3` capped at exactly `6` pods each; excess pods (`3` at `N=15`, `8` at `N=20`) remained `Pending` with `FailedScheduling: no nodes assigned to job`.
- **Ample Physical Headroom:** At peak load (`N=20`), `ai-control` stayed at `721m` (`18%` CPU) and `86.81%` `MemAvailable`, `ai-worker1` stayed at `197m` (`2%` CPU) and `94.63%` `MemAvailable`, and `ai-worker2`/`ai-worker3` stayed at **`1%` CPU** and **`96.5%` `MemAvailable`**.
- **Traefik `429` vs. L40 GPU Capacity Split:** At `N=20`, vLLM returned **`15` HTTP `200`s, `5` HTTP `429`s, and `0` L40 `5xx` errors** (`p50 367.2 ms`, `p95 383.7 ms`). The `5` HTTP `429` responses are strictly Traefik's global `vllm-inflight: 15` middleware (`k8s/traefik-security-configmap.yaml`), not L40 saturation.
- **Zero Micro-Workload or Batch Failures:** All `20/20` sampled in-pod NFS micro-workloads completed with `0` errors (`35.99–61.60 ms` p50), and all `31/31` concurrent Slurm `batch-cpu` + `batch-gpu` jobs completed within `18.4–21.7 s`.

### 4.2 L40 vLLM Gateway QoS Benchmark (`scripts/benchmark-qos.py`)

Executed against `Qwen/Qwen3.5-0.8B` on `ai-sandbox-gpu-vm` via Traefik HTTPS (`svc/portal:443`; completed in `9.5 s`, all 5 stages PASS):

| Benchmark Stage | Measured Result | Target / SLO | Status |
|---|---|---|---|
| **1. Gateway Auth & Security** | `6/6` checks (`401` on unauth/tampered/expired/wrong-aud; `200` on valid HMAC in `180.5 ms`; `X-User-Id` spoof stripped) | Fail-closed `401` + header strip | **PASS** |
| **2. Per-User Rate Limit & Anti-Starvation** | `student_alice` burst throttled after `6` reqs (`6` `200 OK` / `19` `429`); `student_bob` served **`200 OK` in `69.1 ms`** concurrently | Per-user isolation, zero starvation | **PASS** |
| **3. Streaming TTFT (10 samples)** | **P50 = `160.1 ms`** \| **P95 = `303.9 ms`** (range `102.1–303.9 ms`) | P95 `< 400 ms` | **PASS** |
| **3. Streaming TPOT (10 samples)** | **P50 = `2.9 ms/tok`** \| **P95 = `3.4 ms/tok`** (range `2.8–3.4 ms/tok`) | P95 `< 35 ms/tok` | **PASS** |
| **3. Mean Decode Throughput** | **`193.6 tok/s`** (range `142.1–237.4 tok/s`, 72 tokens/sample) | `>= 28 tok/s` | **PASS** |
| **4. KV Prefix Caching** | Cold TTFT **`203.4 ms`** ──▶ Warm TTFT **`167.1 ms`** (**`1.22×` speedup**) | Warm `<=` Cold | **PASS** |
| **5. In-Flight Concurrency (`C=15`)** | **`15/15` HTTP `200`** in `0.27 s` (`Min 252.2 ms` \| `Avg 258.0 ms` \| `Max 264.0 ms`) | `15/15` within `vllm-inflight: 15` | **PASS** |

---

## 5. PDB-Safe Failure Drill, #1 Bottleneck & Next Scaling Levers

### 5.1 PDB-Safe 1-Worker Failure Drill (`ai-worker2`)

Because `nodesets.slurmd-cpu` enforces `workloadDisruptionProtection: true` (creating PDB `slurm-workers-pdb-slurm` with `maxUnavailable: 0`), an unbounded `kubectl drain ai-worker2` hangs indefinitely. We executed and verified the PDB-safe maintenance drill:

1. **Isolate `ai-worker2`:** Executed `kubectl cordon ai-worker2` and `scontrol update NodeName=slurmd-cpu-1 State=DRAIN Reason=drill`.
   - *Observed:* `slurm-bridge` automatically transitioned `ai-worker2` in Slurm `interactive` to `STATE=drained (slurm-bridge: Corres...)`, and `slurmd-cpu-1` cleanly entered `STATE=drained (drill)` with zero PDB hang.
2. **Evict `workload` Pods:** `kubectl delete pod -n workload --field-selector spec.nodeName=ai-worker2 --timeout=60s` completed cleanly.
3. **Verify Blast-Radius Isolation:** During the drain, `mlflow-6d8bcfb4df-hff8c`, `mlflow-postgres-0`, and `qdrant-0` on `ai-worker1`, `vllm-65db74bfbd-tzfz6` on `ai-sandbox-gpu-vm`, and `slurm-worker-slurmd-gpu-0` on `ai-sandbox-gpu02` remained `Running` with **`0` restarts**. Cross-node probes from `ai-worker3` (`slurmd-cpu-2`) returned `OK` from MLflow (`:5000/health`) and `all shards are ready` from Qdrant (`:6333/readyz`).
4. **Verify Failover Routing (`GET /launch`):** Fired a live Portal deep-link `GET /launch?lab=01_hello_sandbox/01_hello_sandbox.ipynb` as `user1`/`project1`:
   - *Observed:* Returned **`HTTP 302` in `7401.5 ms`** (`Location: /user1/jupyterlab/1797261634219-9a652abd/lab/tree/labs/01_hello_sandbox/01_hello_sandbox.ipynb`), and `session-1797261634219-9a652abd` scheduled and reached `1/1 Running` on **`ai-worker3` (`10.42.8.20`)**.
5. **Restore & Post-Test Cluster Hygiene:** Uncordoned `ai-worker2`, resumed `slurmd-cpu-1` (`State=RESUME`), and removed the drill session resources. Final verification confirmed:
   - **6/6 K3s nodes `Ready`** (none `SchedulingDisabled`), **`sinfo` all partitions `idle`**, **`squeue` = `0` jobs**.
   - **`vllm` `1/1 Running`**, **`slurmd-gpu-0` `2/2 Running`**, **`slurmd-cpu-[0-2]` `2/2 Running`**.
   - **Zero leftover `stress-*` pods/services/ingresses/scratch files**, and Postgres `portal_users` unchanged at **`5` rows** (exact pre-test baseline).

### 5.2 Root-Cause Proof of #1 Bottleneck

Inspecting Slurm accounting (`sacct --allusers -r interactive`) for the step-load pods directly proves why capacity capped at `12`:

```text
JobID   User   Partition    ReqCPUS  AllocCPUS  ReqMem  NodeList    State
424     user1  interactive        2          2   1907M  ai-worker2  CANCELLED+
433     user1  interactive        2          2   1907M  ai-worker3  CANCELLED+
```

- `jupyterlab/manifest.yaml` sets `cpus-per-task: "2"`, `mem: "2G"`.
- Portal (`portal/session_manager.go`) sets Burstable QoS `Requests: 1 CPU / 1Gi`, `Limits: 2 CPU / 2G`.
- Slinky `slurm-bridge` v1.2.2 translates **`Limits` (`2 CPU / 1907M`)** into Slurm job TRES rather than `Requests`, while `interactive` has `24` total CPUs across `ai-worker2` (`12`) + `ai-worker3` (`12`) with `OverSubscribe=NO`.
- Result: `24 / 2 = 12` hard concurrent slots, even though actual worker load at 12 running JupyterLab pods was **`1%` CPU** and **`1%` RAM**.

### 5.3 Recommended Next Scaling Levers (Ordered by ROI)

1. **Lever 1 — Immediate Software Tuning (Zero Hardware Cost, `2×–3×` Capacity ──▶ `24–36` Students):**
   - Lower `jupyterlab/manifest.yaml` `cpus-per-task` from `"2"` to `"1"` (matching actual `1%` CPU utilization and `1 CPU` Request), **or** enable Slurm CPU overcommit (`OverSubscribe=FORCE:2` or `FORCE:3` on `PartitionName=interactive` in `k8s/values.yaml`, aligning with M1 §3.1's `3:1` interactive CPU overcommit strategy).
   - *Expected Impact:* Immediately unlocks **`24` concurrent sessions** (`1 vCPU` TRES or `2:1` overcommit) to **`36` sessions** (`3:1` overcommit) on the existing `ai-worker2` + `ai-worker3` VMs (`96 GiB` RAM easily holds `36 × ~150 MiB` active JupyterLab working sets).
2. **Lever 2 — Raise Traefik `vllm-inflight` Middleware (`15` ──▶ `30`):**
   - Update `k8s/traefik-security-configmap.yaml` `vllm-inflight` from `15` to `30` once interactive capacity passes `15`. At `C=15`, L40 processed all 15 concurrent streams in `258 ms` avg with `0` 5xx errors and `193.6 tok/s` decode throughput.
3. **Lever 3 — Horizontal Worker Expansion (Within/Beyond Proxmox Fair-Share):**
   - Within the current `1/3` fair-share cap (`6 vCPU / 24 GiB` remaining), or upon transitioning to M1 bare-metal compute nodes for 50–100 concurrent students, onboard additional Tier 3 interactive workers using `scripts/bootstrap-k3s-worker.sh` + `scripts/transfer-images-proxmox.sh --stage-local`.
