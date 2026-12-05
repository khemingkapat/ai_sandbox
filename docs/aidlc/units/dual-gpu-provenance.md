# Unit: Dual-GPU Split-Responsibility Provenance (`dual-gpu-provenance`)

- **Parent GitHub WP:** #4 / #5 / #9 (ADR 0008 Verification)
- **Status:** done
- **Exploratory?:** No

## Decision
Build `scripts/verify-dual-gpu-split.sh` to empirically prove all 4 pillars of ADR 0008's heterogeneous dual-GPU split (`ai-sandbox-gpu-vm` `.40` L40 for `vllm` inference vs. `ai-sandbox-gpu02` `.41` RTX 3060 Ti for `batch-gpu` Slurm compute), wire it into `scripts/verify-ci-hardware.sh` **before** `test-student-golden-path.sh` when both GPU roles are allocatable, and verify both scripts offline via a mocked `kubectl` test harness (`scripts/test-verify-dual-gpu-split.sh`) while L40 remains in maintenance.

## Scope
This unit covers:
1. `scripts/verify-dual-gpu-split.sh`: A standalone, idempotent Stage 2 verification probe (using ambient `KUBECONFIG` / `${KUBECONFIG:-$HOME/.kube/config}`) with:
   - **Pre-flight Readiness Check:** Verifies `ai-sandbox-gpu-vm` and `ai-sandbox-gpu02` are `Ready` with expected `gpu-role`/`gpu-model` labels, `slurm-worker-slurmd-gpu-0` is `2/2 Running` (`slurmd` `ready=true`), `sinfo -h -p batch-gpu` shows partition `up` (`idle`/`mix`), `vllm` pod (`app.kubernetes.io/name=vllm`) is `1/1 Running & ready=true` on `ai-sandbox-gpu-vm`, and `deploy/hpc-portal` has `readyReplicas >= 1`.
   - **(1) Disjoint Device Plugins, Capacities, 12 GiB Cap & No Double-Registration (ADR 0008 #1–#4):**
     - `kube-system/nvidia-device-plugin-daemonset` (`nodeSelector.gpu-model=l40`, pods `name=nvidia-device-plugin-ds`) has `1` Running pod on `ai-sandbox-gpu-vm` and `0` on `ai-sandbox-gpu02`, with L40 `allocatable.nvidia.com/gpu >= 2` (time-slicing `replicas: 4`).
     - `kube-system/nvidia-device-plugin-compute` (`nodeSelector.gpu-model=rtx3060ti`, pods `name=nvidia-device-plugin-compute-ds`) has `1` Running pod on `ai-sandbox-gpu02` and `0` on `ai-sandbox-gpu-vm`, with RTX 3060 Ti `allocatable.nvidia.com/gpu == 1` (exclusive, no time-slicing).
     - `slurm-worker-slurmd-gpu-0` (`ns: slurm`, container `slurmd`) is on `ai-sandbox-gpu02` with `resources.limits.memory == "12Gi"`.
     - `node/ai-sandbox-gpu02` does **not** carry `scheduler.slinky.slurm.net/external-node=true`, and `sinfo -h -p batch-gpu -o "%N|%G"` reports only `slurmd-gpu-0` with `gpu:1`.
   - **(2) Simultaneous Dual-Load Provenance:**
     - Discovers `SERVED_MODEL` dynamically from `GET http://vllm-service.services.svc.cluster.local:8000/v1/models` via `deploy/hpc-portal -c portal`.
     - Queries L40 GPU UUID/model inside the `vllm` pod (`-c vllm`) using `nvidia-smi --query-gpu=uuid,name --format=csv,noheader` with Python `pynvml` / `torch.cuda` fallback, normalizing UUIDs (`gpu-<hex>` lowercase).
     - Submits Job #1 (`sbatch --parsable --partition=batch-gpu --gres=gpu:1 --time=00:02:00 --output=/mnt/storage/scratch/dual-gpu-burn-$$.out`) on `slurm-controller-0 -c slurmctld` to print RTX 3060 Ti `nvidia-smi` UUID/model (flushed immediately) and hold the GPU for `DUAL_GPU_HOLD_SEC` (default `60`s; `python3` `libcuda.so.1` hold if available + `sleep`).
     - Polls `squeue` until Job #1 is `RUNNING` (bounded timeout) and reads `$JOB_OUT` via `slurm-worker-slurmd-gpu-0 -c slurmd`.
     - Submits Job #2 (`sbatch --parsable --partition=batch-gpu --gres=gpu:1 --time=00:01:00 --output=/dev/null --wrap="sleep 5"`) while Job #1 holds the GPU.
     - Fires 4 concurrent `POST http://vllm-service.services.svc.cluster.local:8000/v1/chat/completions` requests via `deploy/hpc-portal -c portal` (direct ClusterIP, avoiding Traefik `burst: 5` rate-limit), asserting HTTP `200` and latency `<= DUAL_GPU_MAX_LATENCY_SEC` (default `15`s) for all 4 requests.
     - Asserts both GPU UUIDs are non-empty and distinct, L40 model matches `L40`, RTX 3060 Ti model matches `3060 Ti`, and **Job #1 is still `RUNNING`** after the `vllm` burst (proving true temporal overlap).
   - **(3) Bi-Directional Negative Placement Proofs:**
     - *Inference -> Compute guard:* `Deployment/vllm` `spec.template.spec.nodeSelector` pins `kubernetes.io/hostname: ai-sandbox-gpu-vm` and `0` `vllm` pods exist on `ai-sandbox-gpu02`.
     - *Compute -> Inference guard:* Polls `squeue` across `DUAL_GPU_PENDING_CHECKS` (default `3`, interval `DUAL_GPU_POLL_SEC` default `2`s) and asserts Job #2 remains `PENDING` with `Reason=Resources` (never `RUNNING` and never spilled onto `ai-sandbox-gpu-vm`), while Job #1 is still `RUNNING`.
   - **Cleanup Trap:** `trap cleanup EXIT INT TERM` always runs `scancel` on Job #1 and Job #2 and removes `/mnt/storage/scratch/dual-gpu-burn-*` via `slurm-worker-slurmd-gpu-0 -c slurmd`.
   - **Testability Knobs:** Env overrides `DUAL_GPU_HOLD_SEC`, `DUAL_GPU_POLL_SEC`, `DUAL_GPU_PENDING_CHECKS`, `DUAL_GPU_MAX_LATENCY_SEC`, `DUAL_GPU_BURST_COUNT` allow fast (<2s) deterministic mocked testing.
2. `scripts/verify-ci-hardware.sh`:
   - In the `INFERENCE_GPUS -ge 1` branch, if `[ "$COMPUTE_GPUS" -ge 1 ]`, execute `bash scripts/verify-dual-gpu-split.sh` **before** `bash scripts/test-student-golden-path.sh` (so `vllm` is warm and `batch-gpu` is `UP`).
   - If `INFERENCE_GPUS -ge 1` and `COMPUTE_GPUS -eq 0`, log an explicit warning (`⚠️  SKIPPED: dual-gpu-split probe requires compute GPU (COMPUTE_GPUS=0)`) and continue.
3. `CLUSTER_GPU_MAINTENANCE=false` Return Checklist (documented below).
4. `scripts/test-verify-dual-gpu-split.sh`: Offline bash test suite using a temp `PATH` with mocked `kubectl` (dispatching `get`/`exec`) to verify happy-path pass, all negative/failure cases (and `scancel` cleanup on failure), plus `verify-ci-hardware.sh` branching.

**Out of Scope:**
- Live remediation of `ai-sandbox-gpu-vm` (L40 maintenance) or `slurm-worker-slurmd-gpu-0` (`CrashLoopBackOff` on `ai-sandbox-gpu02`).
- Modifying Kubernetes manifests (`k8s/*`, `helm/*`), Go code (`portal/*`), or `.github/workflows/*.yaml`.
- Refactoring legacy `scripts/verify-backend-complete.sh` or `scripts/test-student-golden-path.sh` (tracked separately).

## Files Allowed to Touch (Create / Modify)
| File | Action | Purpose / Specific Changes |
|---|---|---|
| `docs/aidlc/units/dual-gpu-provenance.md` | Create / Update | Unit specification, audit diff, Gate status, and `CLUSTER_GPU_MAINTENANCE=false` return checklist |
| `scripts/verify-dual-gpu-split.sh` | Create | Executable (`chmod +x`) dual-GPU split-responsibility provenance probe |
| `scripts/test-verify-dual-gpu-split.sh` | Create | Executable (`chmod +x`) offline mocked test suite for `verify-dual-gpu-split.sh` and `verify-ci-hardware.sh` (Gate C locked test) |
| `scripts/verify-ci-hardware.sh` | Modify | Run `bash scripts/verify-dual-gpu-split.sh` in `INFERENCE_GPUS -ge 1` branch (when `COMPUTE_GPUS -ge 1`) before `test-student-golden-path.sh`; warn/skip if `COMPUTE_GPUS -eq 0` |
| `docs/aidlc/UNITS.md` | Modify (Gate D only) | Record `dual-gpu-provenance` completion status on Gate D acceptance |

## Files NOT to Touch
| File | Reason |
|---|---|
| `k8s/*`, `helm/*` | Infrastructure manifests are out of scope; ADR 0008 is already applied |
| `portal/*` | Go portal is unrelated to this shell probe |
| `.github/workflows/stage2-cluster-ci.yaml` | Already delegates to `scripts/verify-ci-hardware.sh` with `CLUSTER_GPU_MAINTENANCE` |
| `scripts/verify-gpu02.sh`, `scripts/verify-llm.sh`, `scripts/test-student-golden-path.sh` | Existing probes remain untouched |

## Acceptance Criteria (Given / When / Then)
- [ ] **AC #1 (Happy Path — Full Dual-GPU Provenance):** Given mocked (or live) cluster state matching ADR 0008 (disjoint `nvidia-device-plugin-ds` on `ai-sandbox-gpu-vm` with `>=2` GPUs and `nvidia-device-plugin-compute-ds` on `ai-sandbox-gpu02` with `1` GPU, `slurmd-gpu-0` `12Gi` limit, no `external-node=true` on `gpu02`, `vllm` pinned to `ai-sandbox-gpu-vm`, distinct L40 & RTX 3060 Ti UUIDs, 4 concurrent `/v1/chat/completions` HTTP 200 within latency threshold while Job #1 stays `RUNNING`, and Job #2 `PENDING` with `Reason=Resources`), when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `0` and logs both GPU UUIDs/models and all proof sections passing.
- [ ] **AC #2 (Failure — Disjoint Plugin / Capacity / 12Gi Violation):** Given `nvidia-device-plugin-compute-ds` scheduled on `ai-sandbox-gpu-vm` (or `nvidia-device-plugin-ds` on `ai-sandbox-gpu02`, or `slurmd-gpu-0` missing `12Gi` limit), when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `1` reporting the violation.
- [ ] **AC #3a (Failure — Same-UUID Collision):** Given Job #1 returning the same GPU UUID as `vllm`, when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `1` and `scancel`s submitted Slurm jobs.
- [ ] **AC #3b (Failure — Inference Degradation):** Given `/v1/chat/completions` returning HTTP `503` (or exceeding `DUAL_GPU_MAX_LATENCY_SEC`), when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `1` and `scancel`s submitted Slurm jobs.
- [ ] **AC #4a (Failure — `vllm` Placed on `ai-sandbox-gpu02`):** Given `vllm` pod or `nodeSelector` targeting `ai-sandbox-gpu02`, when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `1`.
- [ ] **AC #4b (Failure — 2nd `batch-gpu` Job Spills / Runs Instead of `PENDING`):** Given Job #2 entering `RUNNING` while Job #1 is active, when `bash scripts/verify-dual-gpu-split.sh` runs, then it exits `1` and `scancel`s both jobs.
- [ ] **AC #5 (Stage 2 CI Wiring):** Given mocked `verify-ci-hardware.sh` with `INFERENCE_GPUS >= 1` and `COMPUTE_GPUS >= 1`, it invokes `verify-dual-gpu-split.sh` before `test-student-golden-path.sh`; with `INFERENCE_GPUS >= 1` and `COMPUTE_GPUS == 0`, it skips `verify-dual-gpu-split.sh` with a warning; with `INFERENCE_GPUS == 0` and `CLUSTER_GPU_MAINTENANCE=true`, it exits `0` without invoking `verify-dual-gpu-split.sh`.
- [ ] **AC #6 (Lint & Offline Test Suite):** `bash -n scripts/*.sh`, `shellcheck -S error scripts/verify-dual-gpu-split.sh scripts/test-verify-dual-gpu-split.sh scripts/verify-ci-hardware.sh`, and `bash scripts/test-verify-dual-gpu-split.sh` all exit `0`.
- [ ] No changes to files outside "Files Allowed to Touch".

## Design Rationale
1. **Ordered Before `test-student-golden-path.sh`:** `test-student-golden-path.sh` still reflects pre-ADR-0008 assumptions (scales `vllm` to 0 and deactivates `batch-gpu` on exit). Running `verify-dual-gpu-split.sh` first ensures `vllm` is warm and `batch-gpu` is `UP`.
2. **Zero-Dependency Hold + `pynvml`/`torch.cuda` Fallback:** `slurmd-custom:latest` lacks PyTorch and `vllm` may lack `nvidia-smi`, so `nvidia-smi` + `sleep` (with `libcuda.so.1` if present) on Slurm and `nvidia-smi` -> `pynvml`/`torch.cuda` fallback on `vllm` avoid brittle image assumptions.
3. **Mocked `kubectl` Harness for Gate C/D:** Because L40 is offline in maintenance, env-overridable timings (`DUAL_GPU_HOLD_SEC`, etc.) + a `kubectl` mock script enable fast, deterministic, falsifiable offline testing.

## Audit Ping-Pong Diff (Pre-Gate A+B)
- **Critique (Stage 2 CI Ordering):** `test-student-golden-path.sh` scales `vllm` to 0 and sets `batch-gpu` `INACTIVE` on cleanup. **Adjustment:** Wired `verify-dual-gpu-split.sh` *before* `test-student-golden-path.sh` and caveated the return checklist.
- **Critique (Missing ADR 0008 #3/#4 & Label Mismatches):** Draft omitted `12Gi` memory cap and `external-node` absence checks, used wrong device-plugin pod labels, assumed `nvidia-smi` in `vllm`, and read `/mnt/storage` from `slurmctld`. **Adjustment:** Fixed pod labels (`name=nvidia-device-plugin-ds`, `name=nvidia-device-plugin-compute-ds`), L40 capacity (`>= 2`), `-c portal`/`-c vllm`/`-c slurmd` containers, `pynvml`/`torch.cuda` fallback, and added ADR 0008 #3/#4 assertions.
- **Critique (Overlap Race & `shellcheck`):** 15s hold risked Job #1 finishing before Job #2/`vllm` burst completed, and Stage 1 CI enforces `shellcheck`. **Adjustment:** Increased default hold to `60s` (with `scancel` cleanup), added post-burst Job #1 `RUNNING` assertion, and added `shellcheck -S error` to AC #6.

## Open Questions
None.

## `CLUSTER_GPU_MAINTENANCE=false` Return Checklist (Pre-Flip Runbook)
When the NVIDIA L40 (`ai-sandbox-gpu-vm`, `10.35.123.40`) returns from maintenance, complete these steps before flipping `CLUSTER_GPU_MAINTENANCE` to `false`:
1. **Verify L40 host & device plugin (`.40`):**
   - `kubectl get node ai-sandbox-gpu-vm` is `Ready` with `gpu-role=inference,gpu-model=l40` and `status.allocatable.nvidia.com/gpu >= 2`.
   - `kubectl get pods -n kube-system -l name=nvidia-device-plugin-ds` is `1/1 Running` on `ai-sandbox-gpu-vm`.
2. **Verify `vllm` recovery (`services`):**
   - `kubectl rollout status deploy/vllm -n services --timeout=300s` succeeds and `vllm` pod is `1/1 Running` on `ai-sandbox-gpu-vm`.
3. **Resolve `slurm-worker-slurmd-gpu-0` on `ai-sandbox-gpu02` (`.41`):**
   - *(Flagged 2026-12-05)* `slurm-worker-slurmd-gpu-0` was observed `1/2 CrashLoopBackOff` (`slurmd` container `ready=false`) on `ai-sandbox-gpu02`. Inspect `kubectl describe pod slurm-worker-slurmd-gpu-0 -n slurm` / node logs, restore `2/2 Running`, and confirm `bash scripts/verify-gpu02.sh` passes `8/8`.
4. **Run Dual-GPU Provenance Probe:**
   - Execute `bash scripts/verify-dual-gpu-split.sh` and confirm all proof sections pass with distinct L40 & RTX 3060 Ti UUIDs.
5. **Flip GitHub Variable & Trigger Stage 2 CI:**
   - Set GitHub repository variable `CLUSTER_GPU_MAINTENANCE=false`.
   - Trigger `.github/workflows/stage2-cluster-ci.yaml` (`workflow_dispatch`) and confirm `verify-ci-hardware.sh` runs `verify-gpu02.sh`, `verify-llm.sh`, and `verify-dual-gpu-split.sh` cleanly. *(Note: legacy `scripts/test-student-golden-path.sh` still expects ADR 0003 single-L40 `batch-gpu` yield and requires its own ADR 0008 remediation unit before full Stage 2 CI can pass end-to-end.)*

## Test / Verification Plan (Locked at Gate C)
- **Locked Test File:** `scripts/test-verify-dual-gpu-split.sh` (SHA-256 locked in `.aidlc/gate_c_dual-gpu-provenance.manifest`)
- **Offline Command:** `bash scripts/test-verify-dual-gpu-split.sh`
- **Syntax Check:** `bash -n scripts/*.sh`

## Bolt Log (Updated at Gate D)
- **2026-12-05:** Gate A+B spec approved (`7315985`); Gate C test harness SHA-256 locked (`6f3fd5d`); `verify-dual-gpu-split.sh` + `verify-ci-hardware.sh` implemented (`cdc0e56`); Gate D live-cluster audit blockers fixed (`25604d7`).
- **Verification:** `bash -n scripts/*.sh` exit `0`; `bash scripts/test-verify-dual-gpu-split.sh` **11/11 passed**; `check-gate-d.py` `"ok": true`; `pro` Result Auditor verdict **🟢 CLEAN**. Live-cluster run deferred until `ai-sandbox-gpu-vm` (L40) returns from maintenance and `slurm-worker-slurmd-gpu-0` is restored.
