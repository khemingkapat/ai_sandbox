# Unit Spec: WP09-B Wave 1 — Dual-Model vLLM (`v0.35.0`) on L40

Status: done

## Decision
Split central L40 inference (`services` namespace, `ai-sandbox-gpu-vm`) from a single `vllm/vllm-openai:v0.31.0` Deployment into **two separate Deployments + Services** running **`vllm/vllm-openai:v0.35.0`** using the existing `timeSlicing.replicas: 4` device plugin (`k8s/nvidia-device-plugin.yaml`), with **serialized startup** (`vllm-fast` waits on `vllm-smart:8001/health`) to eliminate CUDA initialization races and stay inside `ai-sandbox-gpu-vm`'s `31 GiB` usable host RAM and `45.0 GiB` usable L40 VRAM:
- **`vllm-smart` (`:8001`):** `Qwen/Qwen3.8-27B-FP8` (`28.77 GiB` official FP8, `--gpu-memory-utilization 0.80`, `--max-model-len 32768`, `--kv-cache-dtype fp8`, `--enable-auto-tool-choice`, `--tool-call-parser qwen3_coder`, `--reasoning-parser qwen3`).
- **`vllm-fast` (`:8000`):** `Qwen/Qwen3.5-0.8B` (`1.72 GiB` BF16, `--gpu-memory-utilization 0.10`, `--max-model-len 16384`, `--enforce-eager`).
- Combined VRAM utilization: `0.10 + 0.80 = 0.90` (`~40.5 GiB` of `45.0 GiB` L40 VRAM; `~4.5 GiB` CUDA safety margin).
- Combined host RAM requests: `12Gi` (`vllm-smart`) + `2Gi` (`vllm-fast`) = `14Gi` (`<= 31 GiB` usable on `ai-sandbox-gpu-vm`).

Keep `vllm-service` (`:8000` -> `vllm-fast`) AND add dedicated `vllm-smart-service` (`:8001` -> `vllm-smart`) so existing callers and Traefik keep working cleanly until Wave 2 (LiteLLM). Update `portal/telemetry.go` to probe both `:8000/health` (`vllm_fast`) and `:8001/health` (`vllm_smart`) independently and concurrently (so hung L40 probes never starve the shared 3s probe context).

## Scope
Covers:
- `k8s/vllm-deployment.yaml`: Upgrade image to `vllm/vllm-openai:v0.35.0`; replace single `vllm` Deployment with two independent `Recreate` Deployments (`vllm-smart` and `vllm-fast`), each requesting `nvidia.com/gpu: 1` (backed by existing `timeSlicing.replicas: 4` on `ai-sandbox-gpu-vm`), preserving `slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute` toleration, `HF_HUB_OFFLINE=1`, RO `/mnt/storage/models/huggingface` hostPath, separate `/dev/shm` (`emptyDir`, `medium: Memory`), `terminationGracePeriodSeconds: 30`, and an `initContainer` on `vllm-fast` waiting on `http://vllm-smart-service.services.svc.cluster.local:8001/health` before launching `vllm serve`.
- `k8s/vllm-deployment.yaml` Services: `vllm-service` (`:8000` -> `app.kubernetes.io/name: vllm-fast` for backward compatibility) and `vllm-smart-service` (`:8001` -> `app.kubernetes.io/name: vllm-smart`).
- `portal/telemetry.go`: Probe `vllm_fast` (`VLLM_HEALTH_URL`, default `:8000/health`) and `vllm_smart` (`VLLM_SMART_HEALTH_URL`, default `:8001/health`) independently; report both in `TelemetryResponse.Services`.
- `scripts/verify-dual-gpu-split.sh`: Update checks to inspect both `vllm-fast` and `vllm-smart` Deployments/pods on `ai-sandbox-gpu-vm` (zero pods on `ai-sandbox-gpu02`) and verify both `/v1/models` endpoints.
- `scripts/verify-wp09b-wave1.sh`: Offline Stage 1 manifest validation + live Stage 2 probe (checks `vllm-smart` & `vllm-fast` Ready, `nvidia-smi` free VRAM floor `>= 2 GiB`, `tool_calls` + `reasoning_content` smoke test, `kill -9 1` sibling recovery).
- `docs/MODEL_CATALOG.json`: Add `Qwen/Qwen3.8-27B-FP8` entry with verified metadata (preserving existing entries; note both `Qwen/Qwen3.5-0.8B` and `Qwen/Qwen3.8-27B-FP8` as `central_serving: true`).
- `scripts/test-verify-dual-gpu-split.sh` (or new `scripts/test-wp09b-wave1.sh`): Stage 1 offline checks verifying YAML structure, VRAM util sum `<= 0.90`, host RAM sum `<= 28Gi`, `v0.35.0` tag, serialized initContainer, and toleration/offline invariants.

Explicitly does **NOT** cover:
- Wave 2: LiteLLM Proxy, dedicated `litellm-postgres`, `services` Ingress NetworkPolicies, Traefik cutover, or `LITELLM_API_KEY` Portal provisioning.
- Wave 3: CPU `BAAI/bge-m3` embeddings deployment.
- Editing `k8s/nvidia-device-plugin.yaml`, `k8s/traefik-security-configmap.yaml`, `k8s/mlflow/*`, or `portal/auth.go`/`portal/rbac.go`/`portal/handlers.go`/`portal/session_manager.go`.
- Modifying `SANDBOX_INFERENCE_TOKEN` (kept strictly for `/:user/vllm/*` per-job LoRA proxy per audit finding).
- Modifying `scripts/swap-model.sh` or `scripts/verify-llm.sh` (handled cleanly when Wave 2 lands).

## Files Allowed to Touch (Create / Modify)
| File | Action | Purpose / Specific Changes |
|---|---|---|
| `k8s/vllm-deployment.yaml` | Modify | Split into `vllm-smart` (`:8001`, `Qwen/Qwen3.8-27B-FP8`, `util=0.80`, `v0.35.0`) and `vllm-fast` (`:8000`, `Qwen/Qwen3.5-0.8B`, `util=0.10`, `v0.35.0`, `initContainer` waiting on `vllm-smart-service:8001/health`), with `vllm-service` (`:8000`), `vllm-smart-service` (`:8001`), separate `dshm`, right-sized host RAM requests/limits, `terminationGracePeriodSeconds: 30`, and `HF_HUB_OFFLINE=1`. |
| `portal/telemetry.go` | Modify | Add `VLLM_SMART_HEALTH_URL` (`:8001/health`) probe alongside `VLLM_HEALTH_URL` (`:8000/health`), report `services["vllm_fast"]` and `services["vllm_smart"]`, keep `services["vllm"]` accurate (healthy only when both reachable; keep `yielded_for_batch` logic untouched unless explicitly removed). |
| `docs/MODEL_CATALOG.json` | Modify | Add `Qwen/Qwen3.8-27B-FP8` (verified 2026-12-20 HF `config.json` & safetensors size `28.77 GiB`, Apache-2.0, `central_serving: true`, `estimate_source: "web"` until measured on L40). |
| `scripts/verify-dual-gpu-split.sh` | Modify | Check both `vllm-fast` and `vllm-smart` Deployments/pods on `ai-sandbox-gpu-vm` and both `/v1/models` endpoints (`:8000`, `:8001`); keep compute `ai-sandbox-gpu02` invariant checks intact. |
| `scripts/test-verify-dual-gpu-split.sh` | Modify | Update offline mock fixtures from single `vllm` Pod/Deployment to `vllm-fast` + `vllm-smart` so all 12 tests stay green. |
| `scripts/verify-wp09b-wave1.sh` | Create | Live Stage 2 hardware probe (`concurrency=1`, respects `CLUSTER_GPU_MAINTENANCE`): verifies Ready state, startup KV-cache logs, `nvidia-smi` free VRAM floor `>= 2 GiB`, `qwen3_coder` `tool_calls` + `qwen3` `reasoning_content`, and individual sibling `kill -9 1` recovery. |
| `portal/wp09b_wave1_telemetry_test.go` | Create | Gate C Go unit tests covering independent `vllm_fast` / `vllm_smart` telemetry health reporting (both healthy, smart down -> degraded, fast down -> degraded). |
| `scripts/test-wp09b-wave1.sh` | Create | Gate C offline Stage 1 validator checking `k8s/vllm-deployment.yaml` invariants (2 Deployments, `v0.35.0`, `util` sum `<= 0.90`, RAM request sum `<= 24Gi`, `HF_HUB_OFFLINE=1`, exact toleration, `initContainer` ordering, Services ports `8000`/`8001`, `kubeconform` if installed, `bash -n`). |

## Files NOT to Touch
| File | Reason |
|---|---|
| `k8s/nvidia-device-plugin.yaml` | Already provides `timeSlicing.replicas: 4` on `ai-sandbox-gpu-vm`; do not modify GPU sharing config. |
| `k8s/traefik-security-configmap.yaml` | Wave 2 (LiteLLM cutover) scope. |
| `k8s/mlflow/*`, `k8s/network-policies/*` | Wave 2 scope. |
| `portal/auth.go`, `portal/rbac.go`, `portal/handlers.go`, `portal/session_manager.go` | Wave 2 scope; `SANDBOX_INFERENCE_TOKEN` stays untouched for Module 10 `/:user/vllm/*`. |
| `portal/telemetry_test.go` | Existing tests must remain green untouched. |

## Acceptance Criteria (Given / When / Then)
- [ ] **Happy Path (Dual Deployments & Invariants):** Given `k8s/vllm-deployment.yaml`, when `bash scripts/test-wp09b-wave1.sh` runs offline, then it exits `0` confirming:
  - Exactly two `Deployment`s (`vllm-smart`, `vllm-fast`) in namespace `services` with `strategy.type: Recreate` and image `vllm/vllm-openai:v0.35.0`
  - Both pin `kubernetes.io/hostname: ai-sandbox-gpu-vm`, use exact toleration `slinky.slurm.net/managed-node=slurm-bridge-scheduler:NoExecute`, set `HF_HUB_OFFLINE=1`, and mount `/mnt/storage/models/huggingface` `readOnly: true`
  - Sum of `--gpu-memory-utilization` (`0.80 + 0.10`) is `<= 0.90`
  - Sum of `resources.requests.memory` is `<= 24Gi` and sum of `resources.limits.memory` is `<= 28Gi` (safe inside `31 GiB` usable host RAM)
  - `vllm-fast` has an `initContainer` waiting on `vllm-smart-service.services.svc.cluster.local:8001/health`
  - Separate `emptyDir(medium: Memory)` `/dev/shm` per Deployment (`vllm-smart` `2Gi`, `vllm-fast` `1Gi`)
  - Services expose `:8000` (`vllm-service` -> `vllm-fast`) and `:8001` (`vllm-smart-service` -> `vllm-smart`)
- [ ] **Happy Path (Independent Telemetry):** Given `portal/telemetry.go` probes `VLLMReachable` (`vllm-fast`) and `VLLMSmartReachable` (`vllm-smart`), when both are `true`, then `services["vllm_fast"] == "healthy"`, `services["vllm_smart"] == "healthy"`, and `services["vllm"] == "healthy"`.
- [ ] **Failure / Boundary Rejection (Partial Outage Visibility):** Given `vllm-fast` is reachable (`true`) and `vllm-smart` is unreachable (`false`) (and `BatchGPURunning == false`), when `computeTelemetry` runs, then `services["vllm_fast"] == "healthy"`, `services["vllm_smart"] == "error"`, `services["vllm"] == "error"`, and root `status == "degraded"` (no false-green health!).
- [ ] **Failure / Boundary Rejection (Offline Validator Negative Proof):** Given a mutated copy of `k8s/vllm-deployment.yaml` whose `--gpu-memory-utilization` sums to `0.95` or drops `HF_HUB_OFFLINE=1` or uses `v0.31.0`, `scripts/test-wp09b-wave1.sh` exits non-zero.
- [ ] **Integration / Build Check (Stage 1):** `cd portal && go vet ./... && golangci-lint run && go test -race -v ./...`, `bash -n scripts/*.sh`, `bash scripts/lint-k8s.sh`, and `bash scripts/test-wp09b-wave1.sh` all exit `0`.
- [ ] **Pending Stage 2 (Live Cluster Gate — run when VPN/L40 is back):** `bash scripts/verify-dual-gpu-split.sh` and `bash scripts/verify-wp09b-wave1.sh` pass with measured KV tokens, concurrency at 16K/32K, and sibling `kill -9 1` recovery recorded in Bolt Log.
- [ ] No changes to files outside "Files Allowed to Touch".

## Design Rationale
Splitting `vllm-fast` and `vllm-smart` into two separate `Recreate` Deployments (leveraging the existing `timeSlicing.replicas: 4` device plugin on `ai-sandbox-gpu-vm`) eliminates single-pod fate-sharing, isolates `/dev/shm` and host RAM limits, and lets us swap or tune `vllm-smart` (`Qwen3.8-27B-FP8` vs. W4A16/INT4) without restarting `vllm-fast`. Serializing startup via `initContainer` prevents the concurrent `free_memory >= total * util` startup race on L40.

## Open Questions
None (Wave 2 LiteLLM uses a separate `litellm-postgres` StatefulSet per lead decision; Wave 3 adds CPU `BAAI/bge-m3`).

## Bolt Log
- 2026-12-20: Inception & dual `pro` architectural audit completed; Wave 1 spec approved (Gate A+B) and Gate C tests locked.
- 2026-12-20: Implementation (`b69ea99`) + Gate D audit fixes (`37f3b86`) completed; all Stage 1 checks green (`go test -race`, `test-verify-dual-gpu-split.sh` 12/12, `test-wp09b-wave1.sh`, `lint-k8s.sh` 27/27). Gate D accepted locally; Stage 2 live L40 verification pending VPN/cluster access.
