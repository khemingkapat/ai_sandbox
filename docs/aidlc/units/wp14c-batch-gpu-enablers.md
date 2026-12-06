# Unit Spec: WP14-C — Batch GPU & Serving Enablers

Status: tests-locked

## Decision
Enable end-to-end execution of starter curriculum Modules 4–10 on the dual-GPU cluster (ADR 0008) by:
1. Adding dual-mode `POST /jobs/submit` (supporting both form and JSON payloads for `app_id` manifest mode OR workspace-confined `script_path` for `.slurm`/`.sbatch` scripts) with automatic Apptainer `--nv` injection on GPU jobs (`batch-gpu` partition or `gres` containing `gpu`), `gres`/`mem`/`time` mapping onto `V0042JobDescMsg` (`TresPerNode`, `MemoryPerNode`, `TimeLimit`), and unified `applySlurmArgsToJobDesc` helper.
2. Auto-injecting `SANDBOX_INFERENCE_TOKEN` (from `makeInferenceToken(username)`) into interactive student pods in `portal/session_manager.go` and batch `jobDesc.Environment` in `portal/handlers.go`, using a testable key-loading helper shared with `verifyInferenceToken` (without weakening production `/etc/slurm/jwt_hs256.key` enforcement).
3. Adding split Apptainer GPU recipes (`images/apptainer/python-gpu.def` for PyTorch/PEFT/QLoRA/MLflow + `openai`/`httpx` client, and `images/apptainer/vllm-gpu.def` for Module 10 `vllm serve` LoRA) plus a ShellCheck-clean `scripts/build-apptainer-gpu.sh`, and standardizing starter lab `.slurm` scripts to `/mnt/storage/common/software/{python-gpu,vllm-gpu}.sif` with `apptainer exec --nv`.
4. Generalizing `PortManager` (`portal/port_manager.go`) with `sync.Mutex`, atomic `dynamic-routes.yml` writes, idempotent SQLite `app_type` migration (`jupyter` | `vllm`), and Traefik `StripPrefix` middleware (`vllm-strip-<jobID>`) on `"web"` entrypoint only; updating `jobStatus` to use `lease.AppType`; allowing `/:user/vllm/*` proxy auth to also accept `SANDBOX_INFERENCE_TOKEN` (`sub == :user`); validating `/api/internal/allocate-port` & `/api/internal/release-port` inputs; and updating `submit_vllm_lora_gpu.slurm` to lease a dynamic port, bind `0.0.0.0:${PORT}`, and bound vLLM memory for the 8 GB RTX 3060 Ti.

## Scope
Covers:
- `portal/auth.go`: Testable `loadSlurmKey()` helper (replacing global `sync.Once` cache trap in tests) used identically by `makeInferenceToken` and `verifyInferenceToken` (requiring non-empty key; no production fallback to `getUniversitySecret()`).
- `portal/session_manager.go`: `CreateSession` env injection of `SANDBOX_INFERENCE_TOKEN` (gracefully omitted with warning log only if signing key is unavailable).
- `portal/handlers.go`:
  - Dual-mode `submitJob` (`app_id` or `script_path` ending in `.slurm`/`.sbatch`, rejecting both or neither with `400`).
  - Workspace confinement (`getProjectsDir()` + `filepath.Abs` + `filepath.EvalSymlinks` + trailing `filepath.Separator` + `!info.IsDir()` + `identityManager` membership check when non-nil).
  - `#SBATCH` parser (`parseSbatchDirectives`) + newline/key-injection sanitization on `slurm_*` overrides + unified `applySlurmArgsToJobDesc` mapping `ntasks`, `nodes`, `cpus-per-task`, `partition`, `constraint`, `gres` -> `TresPerNode` (`gres/gpu:...`), `mem` -> `MemoryPerNode` (MiB), `time` -> `TimeLimit` (minutes).
  - Automatic `--nv` in `apptainer exec` when `partition == "batch-gpu"` or `gres` contains `gpu`, plus `filepath.IsAbs(targetApp.ImageFile)` handling.
  - Setting `CurrentWorkingDirectory` to `filepath.Dir(resolvedScriptPath)` in `script_path` mode, and injecting `HF_HUB_CACHE`, `MLFLOW_TRACKING_URI`, `QDRANT_URL`, and `SANDBOX_INFERENCE_TOKEN` (when key is available) into `jobDesc.Environment`.
  - Strict input validation & error propagation in `handleAllocatePort` / `handleReleasePort`, and `lease.AppType`-aware `proxy_url` in `jobStatus`.
- `portal/rbac.go`: Allow `/:user/vllm/*` requests on `proxyGroup` to authenticate via `verifyInferenceToken` (when `sub == c.Param("user")`) in addition to existing Unified JWT / Slurm cookie auth, preserving `TenantIsolationMiddleware` and existing `/:user/:app` behavior.
- `portal/port_manager.go`: `sync.Mutex`, `AppType` on `PortLease`, idempotent `PRAGMA table_info(port_leases)` migration adding `app_type TEXT DEFAULT 'jupyter'`, `AllocatePortForApp(jobID, username, nodeHostname, nodeIP, appType)` (keeping `AllocatePort` wrapper), `Middlewares` on `TraefikConfig`, per-job `vllm-strip-<jobID>` `StripPrefix` middleware, `"web"` entrypoint only, and atomic temp-file + `os.Rename` writes for `dynamic-routes.yml`.
- `portal/wp14c_enablers_test.go`: Gate C unit tests covering all ACs under `go test -v -race`.
- `images/apptainer/python-gpu.def`, `images/apptainer/vllm-gpu.def`, `scripts/build-apptainer-gpu.sh`.
- Starter lab `.slurm` alignment in `templates/projects/project1/starter_labs/` (`04_.../sample_batch_cpu.slurm`, `06_.../submit_train_gpu.slurm`, `09_.../submit_qlora_gpu.slurm`, `10_.../submit_vllm_lora_gpu.slurm`).

Explicitly does **NOT** cover:
- Modifying `k8s/` manifests, NetworkPolicies, or central vLLM (`ai-sandbox-gpu-vm` L40).
- Building `.sif` images inside Stage 1 Cloud CI.
- Modifying starter lab `.py` or `.ipynb` files.

## Files Allowed to Touch (Create / Modify)
| File | Action | Purpose / Specific Changes |
|---|---|---|
| `portal/auth.go` | Modify | Replace `sync.Once`-locked `readSlurmKey` with testable `loadSlurmKey()` (still reading `jwtKeyPath`, overridable in tests) used identically by `makeInferenceToken` and `verifyInferenceToken` with `len(key) == 0` check. |
| `portal/session_manager.go` | Modify | In `CreateSession`, mint `SANDBOX_INFERENCE_TOKEN` via `makeInferenceToken(username)` and append to container `Env` when available. |
| `portal/rbac.go` | Modify | In `UnifiedJWTMiddleware` (or dedicated helper for `/:user/vllm/*`), accept valid `verifyInferenceToken` Bearer token when `sub == c.Param("user")` so Module 10 pods using `SANDBOX_INFERENCE_TOKEN` can query `/<user>/vllm/<jobID>/v1/...` through `portal:443`. |
| `portal/handlers.go` | Modify | Dual-mode `submitJob` (`app_id` / `script_path`), workspace confinement + membership check, `parseSbatchDirectives`, `applySlurmArgsToJobDesc` (`TresPerNode`, `MemoryPerNode`, `TimeLimit`), `--nv` injection, `IsAbs` image path, `jobDesc.Environment` vars, validated `handleAllocatePort`/`handleReleasePort`, and `lease.AppType` in `jobStatus`. |
| `portal/port_manager.go` | Modify | `sync.Mutex`, `AppType` field & SQLite `ALTER TABLE` migration, `AllocatePortForApp`, `TraefikConfig.Middlewares` with `vllm-strip-<jobID>` `StripPrefix`, `"web"` entrypoint only, atomic `os.Rename` write. |
| `portal/wp14c_enablers_test.go` | Create | Gate C black-box unit tests covering all Acceptance Criteria with `-race`. |
| `images/apptainer/python-gpu.def` | Create | CUDA/PyTorch Apptainer definition (`torch`, `transformers`, `peft`, `bitsandbytes`, `accelerate`, `mlflow`, `pyarrow`, `openai`, `httpx`). |
| `images/apptainer/vllm-gpu.def` | Create | CUDA/vLLM Apptainer definition (`vllm`) for Module 10. |
| `scripts/build-apptainer-gpu.sh` | Create | ShellCheck-clean idempotent build script (`apptainer build`) targeting `/mnt/storage/common/software/`. |
| `templates/projects/project1/starter_labs/04_interactive_cli_and_slurm_interface/sample_batch_cpu.slurm` | Modify | Align `SIF_IMAGE` default to `/mnt/storage/common/software/python-gpu.sif` and use `PWD` fallback when `debug_sample.py` is in CWD. |
| `templates/projects/project1/starter_labs/06_batch_gpu_training_mlflow/submit_train_gpu.slurm` | Modify | Align `SIF_IMAGE` default to `/mnt/storage/common/software/python-gpu.sif` and avoid `BASH_SOURCE[0]` spool-dir trap (`SCRIPT_DIR="${SLURM_SUBMIT_DIR:-$PWD}"`). |
| `templates/projects/project1/starter_labs/09_peft_qlora_finetuning/submit_qlora_gpu.slurm` | Modify | Wrap `python3 finetune_qlora.py` with `apptainer exec --nv --bind /mnt/storage:/mnt/storage "${SIF_IMAGE:-/mnt/storage/common/software/python-gpu.sif}"`. |
| `templates/projects/project1/starter_labs/10_custom_lora_model_serving/submit_vllm_lora_gpu.slurm` | Modify | Lease dynamic port via `/api/internal/allocate-port` (`app_type: "vllm"`), bind `0.0.0.0:${PORT}`, wrap `vllm serve` with `apptainer exec --nv` using `vllm-gpu.sif` + `--gpu-memory-utilization 0.85 --max-num-seqs 16 --enforce-eager`, and release port on `EXIT` trap. |

## Files NOT to Touch
| File | Reason |
|---|---|
| `k8s/` manifests & NetworkPolicies | Cluster infrastructure and trust boundaries are out of scope for WP14-C. |
| `portal/identity*.go`, `portal/telemetry*.go`, `portal/labs*.go` | Unrelated subsystems; preserve existing behavior and Swagger surface. |
| `portal/session_manager_test.go` | Existing tests must continue passing untouched. |
| `templates/projects/project1/starter_labs/*/*.py` and `*.ipynb` | Curriculum logic from PR #96 (`0836d9d`) is frozen; only `.slurm` wrapper invocations are aligned. |

## Acceptance Criteria (Given / When / Then)
- [ ] **Happy Path (Manifest `--nv` & Slurm TRES/Mem/Time):** Given an `AppManifest` with `ImageFile: "python-gpu.sif"` and `partition: "batch-gpu"`, `gres: "gpu:1"`, `mem: "10G"`, `time: "00:20:00"`, when `buildBatchScriptAndJobDesc` builds the Slurm payload, then the generated script contains `apptainer exec --nv --bind /mnt/storage:/mnt/storage`, `jobDesc.TresPerNode` is `"gres/gpu:1"`, `jobDesc.MemoryPerNode.Number` is `10240`, and `jobDesc.TimeLimit.Number` is `20`.
- [ ] **Happy Path (Workspace `.slurm` submission):** Given a `.slurm` file inside `<projectsDir>/<project>/my_labs/submit_qlora_gpu.slurm` containing `#SBATCH --partition=batch-gpu` and `#SBATCH --gres=gpu:1`, when `POST /jobs/submit` is called with `script_path`, then `slurmrestd` (`POST /slurm/v0.0.42/job/submit` + `GET /slurm/v0.0.42/job/<id>`) receives `Partition: "batch-gpu"`, `TresPerNode: "gres/gpu:1"`, and `CurrentWorkingDirectory` equal to the script's parent directory, and returns HTTP `200` with `job_id`.
- [ ] **Failure / Boundary Rejection (Path traversal, bad extension, invalid port lease):**
  - Given `script_path` escaping the project workspace (e.g., `../../etc/passwd` or symlink outside workspace), `POST /jobs/submit` returns HTTP `403` with `slurmCalls == 0`.
  - Given `script_path` without `.slurm`/`.sbatch` extension (or both/neither `app_id` and `script_path`), `POST /jobs/submit` returns HTTP `400` with `slurmCalls == 0`.
  - Given `POST /api/internal/allocate-port` with invalid `job_id` (`"abc"` or `"0"`), invalid `username`, or invalid `node_ip`, it returns HTTP `400`.
- [ ] **Happy Path (`SANDBOX_INFERENCE_TOKEN` injection & `vllm` proxy auth):** Given a configured signing key and user `student1`, when `sessionManager.CreateSession` builds the Pod spec, then `Env` contains `SANDBOX_INFERENCE_TOKEN` whose value passes `verifyInferenceToken` for `student1`, and a `GET /student1/vllm/42/v1/models` request with `Authorization: Bearer <token>` passes `UnifiedJWTMiddleware` + `TenantIsolationMiddleware` (while `GET /student2/vllm/42/v1/models` returns `403`).
- [ ] **Happy Path (`PortManager` Module 10 `vllm` proxy & DB migration):** Given an existing pre-WP14-C `leases.db` without `app_type`, when `NewPortManager` opens it and `AllocatePortForApp(42, "student1", "slurm-worker-slurmd-gpu-0", "10.42.1.5", "vllm")` runs concurrently with other leases under `-race`, then `dynamic-routes.yml` parses as valid YAML containing router `vllm-job-42` (`entryPoints: ["web"]`, `PathPrefix(\`/student1/vllm/42\`)`, `middlewares: ["vllm-strip-42"]`), middleware `vllm-strip-42` (`stripPrefix.prefixes: ["/student1/vllm/42"]`), and service `http://10.42.1.5:<port>`.
- [ ] **Integration / Build Check:** `cd portal && go vet ./... && golangci-lint run && go test -v -race ./...` and `bash -n scripts/*.sh` exit `0`.
- [ ] No changes to files outside "Files Allowed to Touch".

## Design Rationale
Supporting both `app_id` (manifest adapter) and workspace-confined `script_path` (`.slurm`/`.sbatch`) in `POST /jobs/submit` preserves backward compatibility for existing Portal apps while enabling students to run Module 4–10 `.slurm` scripts directly without admin `manifest.yaml` edits. Splitting `python-gpu.def` and `vllm-gpu.def` prevents `vllm`'s strict CUDA/PyTorch pin constraints from breaking `bitsandbytes`/`peft` QLoRA jobs, while including `openai`/`httpx` in `python-gpu.def` allows batch GPU jobs to call central vLLM (L40) as an agent-in-the-loop.

## Open Questions
None.
