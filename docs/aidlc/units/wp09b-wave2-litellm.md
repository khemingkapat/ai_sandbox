# Unit Spec: WP09-B Wave 2 — Central LiteLLM Gateway, Dedicated Postgres & NetworkPolicies

Status: done

## Decision
Deploy a central **LiteLLM Proxy** (`services` namespace, `ai-worker1`, `:4000`) backed by a **dedicated `litellm-postgres` StatefulSet** (`ai-worker1`, `29.8 GiB` free RAM verified live on 2026-12-20) so LLM `SpendLogs` bursts never risk `mlflow-postgres` (which already hosts MLflow + Portal Identity). Expose real HF model IDs (`Qwen/Qwen3.5-0.8B`, `Qwen/Qwen3.8-27B-FP8`) on `/v1/models`. Seal `services` with Ingress NetworkPolicies so `slurm` batch jobs cannot bypass LiteLLM directly into `vllm-fast`/`vllm-smart`. Switch Traefik `/v1` from `vllm-forwardauth` to IP-based Level 1 flood limiting (`sourceCriterion.ipStrategy`, per ADR 0006) pointing to `litellm-service:4000`. Keep `SANDBOX_INFERENCE_TOKEN` (stateless JWT) strictly for Module 10 `/:user/vllm/*` proxy routes, and add a separate **`LITELLM_API_KEY`** (`sk-...`) provisioned idempotently via `portal/litellm.go` with strict `2s` timeout and fail-open semantics.

## Scope
Covers:
- `k8s/litellm/01-storage.yaml`: `litellm-postgres-pv` / `litellm-postgres-pvc` (`10Gi` RWO, `/mnt/storage/litellm/postgres`).
- `k8s/litellm/02-postgres.yaml`: Dedicated `litellm-postgres` StatefulSet (`postgres:16-alpine`, `ai-worker1`, `requests: 250m/512Mi`, `limits: 1/2Gi`) + `Service/litellm-postgres:5432`, referencing `litellm-postgres-secret` (`secretKeyRef`).
- `k8s/litellm/03-configmap.yaml`: LiteLLM `config.yaml` routing real HF model IDs (`Qwen/Qwen3.5-0.8B` -> `http://vllm-service.services.svc.cluster.local:8000/v1`, `Qwen/Qwen3.8-27B-FP8` -> `http://vllm-smart-service.services.svc.cluster.local:8001/v1`) with `api_key: "EMPTY"`, `drop_params: true`, and `general_settings.disable_spend_logs: false` with bounded retention note.
- `k8s/litellm/04-deployment.yaml`: `litellm` Deployment (`ai-worker1`, `:4000`, `requests: 250m/512Mi`, `limits: 2/2Gi`, `DISABLE_SCHEMA_UPDATE=true` with schema migration `initContainer`, `LITELLM_MASTER_KEY`, `LITELLM_SALT_KEY`, `DATABASE_URL` all via `secretKeyRef` to `litellm-secret`) + `Service/litellm-service:4000`.
- `k8s/network-policies/allow-litellm-postgres-only.yaml`: Ingress policy on `litellm-postgres` allowing TCP `5432` only from `app.kubernetes.io/name: litellm`.
- `k8s/network-policies/allow-vllm-internal.yaml`: Ingress policy on `vllm-fast` (`:8000`) and `vllm-smart` (`:8001`) allowing only `app.kubernetes.io/name: litellm` (`services`) and `app: hpc-portal` (`slurm`, for `telemetry.go` + verify scripts).
- `k8s/network-policies/allow-litellm-portal-only.yaml`: Ingress policy on `litellm` (`:4000`) allowing only `app: hpc-portal` (`slurm`, Traefik sidecar + key provisioning).
- `k8s/traefik-security-configmap.yaml`: Point `vllm-backend` -> `http://litellm-service.services.svc.cluster.local:4000`, keep `PathPrefix('/v1')` strictly (never expose `/ui`, `/key/*`, `/user/*`), remove dead `vllm-strip-user-header` and `vllm-forwardauth`, switch `vllm-ratelimit` `sourceCriterion` to `ipStrategy: {}` (ADR 0006 Level 1 flood defense), and raise `vllm-inflight` to `30` (re-tunable after Stage 2 benchmark).
- `k8s/portal-deployment.yaml`: Wire `LITELLM_URL`, `LITELLM_HEALTH_URL`, and optional `LITELLM_MASTER_KEY` (`secretKeyRef` with `optional: true` so Portal still boots cleanly before the Secret exists).
- `portal/litellm.go`: Minimal, testable `LiteLLMClient` with `2s` HTTP timeout, per-user singleflight/mutex guard, and Postgres-backed idempotent `student_id -> api_key` persistence (`portal_litellm_keys` table when `IdentityManager` DB is available, or in-memory map for unit tests). Never called on `GET /` (`indexPage`). Fails open (logs warning, returns `""`) when LiteLLM is down or unconfigured.
- `portal/handlers.go`: Add `GET /api/tokens/litellm` (read-only lookup of cached key, zero LiteLLM HTTP call) and `POST /api/tokens/litellm` (explicit idempotent create/return `sk-...` key with default budget `max_budget` / `tpm_limit` / `rpm_limit`). Keep `handleGetInferenceToken` / `SANDBOX_INFERENCE_TOKEN` intact for Module 10 `/:user/vllm/*`.
- `portal/main.go`: Register `GET` and `POST /api/tokens/litellm` on the authenticated `ui` group.
- `portal/telemetry.go`: Add `LITELLM_HEALTH_URL` (`http://litellm-service.services.svc.cluster.local:4000/health/liveliness`) probe inside the existing `sync.WaitGroup`, reporting `services["litellm"]`.
- `portal/wp09b_wave2_test.go`: Gate C Go unit tests covering concurrency/idempotency (`10x` concurrent create calls `POST /key/generate` exactly once), `2s` timeout/fail-open, read-only `GET /api/tokens/litellm`, and `telemetry.go` `services["litellm"]` reporting.
- `scripts/test-wp09b-wave2.sh`: Gate C offline Stage 1 validator checking `k8s/litellm/*.yaml`, new NetworkPolicies, `k8s/traefik-security-configmap.yaml` (no `Authorization` rate-limit key, no `vllm-forwardauth`, strict `PathPrefix('/v1')`, `litellm-service:4000` backend, no plaintext secrets), and `kubeconform`.
- `scripts/verify-wp09b-wave2.sh`: Stage 2 live probe checking `litellm-postgres` & `litellm` Ready, unauth `/v1/models` -> `401`, random `Bearer fake-$i` flood hits Traefik IP `429`, `/ui` & `/key/generate` unreachable externally, and `services` NetworkPolicy isolation (`workload` -> `litellm-postgres:5432` blocked).

Explicitly does **NOT** cover:
- Wave 3: CPU `BAAI/bge-m3` embeddings deployment.
- Replacing or modifying `SANDBOX_INFERENCE_TOKEN` / `portal/rbac.go` (kept strictly for Module 10 `/:user/vllm/*`).
- Modifying `portal/session_manager.go` or `portal/labs.go` (`lockUserProject` stays clean; notebooks/pods fetch `LITELLM_API_KEY` via explicit API).
- Changing `k8s/mlflow/*` or `k8s/vllm-deployment.yaml` (already completed in Wave 1).
- Committing real secret values in Git (K8s `Secret`s are provisioned out-of-band on the cluster; manifests use `secretKeyRef` only).

## Files Allowed to Touch (Create / Modify)
| File | Action | Purpose / Specific Changes |
|---|---|---|
| `k8s/litellm/01-storage.yaml` | Create | `litellm-postgres` `10Gi` RWO PV/PVC at `/mnt/storage/litellm/postgres`. |
| `k8s/litellm/02-postgres.yaml` | Create | Dedicated `litellm-postgres` StatefulSet + Service on `ai-worker1` (`secretKeyRef` only). |
| `k8s/litellm/03-configmap.yaml` | Create | LiteLLM `config.yaml` routing real HF model IDs (`Qwen/Qwen3.5-0.8B`, `Qwen/Qwen3.8-27B-FP8`). |
| `k8s/litellm/04-deployment.yaml` | Create | LiteLLM Proxy Deployment + `litellm-service:4000` on `ai-worker1` (`initContainer` schema migration, `secretKeyRef` only). |
| `k8s/network-policies/allow-litellm-postgres-only.yaml` | Create | Allow TCP `5432` on `litellm-postgres` from `litellm` only. |
| `k8s/network-policies/allow-vllm-internal.yaml` | Create | Allow `:8000`/`:8001` on `vllm-fast`/`vllm-smart` from `litellm` + `hpc-portal` only. |
| `k8s/network-policies/allow-litellm-portal-only.yaml` | Create | Allow `:4000` on `litellm` from `hpc-portal` only. |
| `k8s/traefik-security-configmap.yaml` | Modify | Point `vllm-backend` -> `litellm-service:4000`, remove `vllm-forwardauth` & `vllm-strip-user-header`, switch `vllm-ratelimit` to `ipStrategy`, set `vllm-inflight: 30`. |
| `k8s/portal-deployment.yaml` | Modify | Add `LITELLM_URL`, `LITELLM_HEALTH_URL`, and optional `secretKeyRef` `LITELLM_MASTER_KEY`. |
| `portal/litellm.go` | Create | Minimal `LiteLLMClient` with `2s` timeout, singleflight/mutex idempotency, fail-open semantics, and optional Postgres `portal_litellm_keys` store. |
| `portal/handlers.go` | Modify | Add `handleGetLiteLLMKey` (`GET`, read-only) and `handleCreateLiteLLMKey` (`POST`, idempotent create/return); leave `handleGetInferenceToken` / `indexPage` untouched. |
| `portal/main.go` | Modify | Wire `LiteLLMClient` and register `GET`/`POST /api/tokens/litellm`. |
| `portal/telemetry.go` | Modify | Add `LITELLM_HEALTH_URL` probe in `sync.WaitGroup` and report `services["litellm"]`. |
| `portal/wp09b_wave2_test.go` | Create | Gate C Go unit tests for `LiteLLMClient`, handlers, and `telemetry.go` `litellm` health. |
| `scripts/test-wp09b-wave2.sh` | Create | Gate C offline Stage 1 validator for Wave 2 manifests, NetworkPolicies, Traefik config, and `kubeconform`. |
| `scripts/verify-wp09b-wave2.sh` | Create | Stage 2 live probe (auth `401`, IP `429`, admin routes sealed, NetworkPolicy isolation). |

## Files NOT to Touch
| File | Reason |
|---|---|
| `portal/rbac.go`, `portal/auth.go`, `portal/session_manager.go`, `portal/labs.go` | Preserve `SANDBOX_INFERENCE_TOKEN` for Module 10 `/:user/vllm/*` and avoid coupling `lockUserProject` to HTTP calls. |
| `k8s/mlflow/*`, `k8s/network-policies/allow-postgres-services-only.yaml` | Dedicated `litellm-postgres` leaves `mlflow-postgres` and Portal Identity completely untouched. |
| `k8s/vllm-deployment.yaml` | Wave 1 completed and verified offline. |
| `portal/telemetry_test.go`, `portal/wp09b_wave1_telemetry_test.go` | Existing locked/passing tests must stay green untouched. |

## Acceptance Criteria (Given / When / Then)
- [ ] **Happy Path (Idempotent Virtual Key Provisioning):** Given a mock LiteLLM server and authenticated user `student1`, when 10 concurrent `POST /api/tokens/litellm` requests arrive, then LiteLLM `POST /key/generate` is called **exactly once**, all 10 receive the same `sk-...` key, and subsequent `GET /api/tokens/litellm` returns the cached key with **0** LiteLLM HTTP calls.
- [ ] **Failure / Boundary Rejection (Timeout & Fail-Open):** Given LiteLLM returns HTTP `500` or hangs beyond `2s`, when `POST /api/tokens/litellm` runs, then it returns cleanly within `~2.5s` without panicking or blocking unrelated routes. Given an unauthenticated request to `GET`/`POST /api/tokens/litellm`, it returns `401`.
- [ ] **Happy Path (Telemetry):** Given `LITELLM_HEALTH_URL` is reachable/unreachable, `computeTelemetry` reports `services["litellm"] == "healthy"` / `"error"` alongside `vllm_fast` and `vllm_smart`.
- [ ] **Happy Path & Negative Proof (Offline Manifest Validator):** `bash scripts/test-wp09b-wave2.sh` exits `0` confirming:
  - Dedicated `litellm-postgres` + `litellm` Deployments on `ai-worker1` using `secretKeyRef` (no plaintext passwords/keys)
  - 3 new NetworkPolicies (`allow-litellm-postgres-only`, `allow-vllm-internal`, `allow-litellm-portal-only`) present and correctly scoped
  - `traefik-security-configmap.yaml` routes `PathPrefix('/v1')` -> `litellm-service:4000`, has **no** `vllm-forwardauth`, **no** `vllm-strip-user-header`, **no** `requestHeaderName: "Authorization"` rate-limit key, and uses `ipStrategy`
  - `kubeconform` valid on all touched/created manifests
  - Negative proof: mutating Traefik to use `requestHeaderName: "Authorization"` or re-adding `vllm-forwardauth` causes `test-wp09b-wave2.sh` to exit non-zero.
- [ ] **Integration / Build Check (Stage 1):** `cd portal && go vet ./... && golangci-lint run && go test -race -count=1 ./...`, `bash -n scripts/*.sh`, `bash scripts/lint-k8s.sh`, and `bash scripts/test-wp09b-wave2.sh` all exit `0`.
- [ ] **Pending Stage 2 (Live Cluster Gate):** Out-of-band secrets created, `verify-wp09b-wave2.sh` passes live.
- [ ] No changes to files outside "Files Allowed to Touch".

## Design Rationale
Isolating LiteLLM in its own `litellm-postgres` StatefulSet on `ai-worker1` (which currently has `29.8 GiB` free RAM) eliminates the 3-way blast radius against Portal Identity and MLflow for only ~`50–100 MiB` overhead. Keeping `SANDBOX_INFERENCE_TOKEN` for Module 10 `/:user/vllm/*` while introducing explicit `LITELLM_API_KEY` endpoints keeps Portal login, dashboard rendering (`GET /`), and `lockUserProject` completely decoupled from LiteLLM uptime.

## Open Questions
None (live cluster note: `Qwen3.8-27B-FP8` and `bge-m3` are not yet cached in `/mnt/storage/models/huggingface/hub` and must be pre-staged before Wave 1/3 live startup).

## Bolt Log
- 2026-12-20: Live cluster recon verified (`ai-worker1` 29.8 GiB free RAM, 6 nodes Ready, `Qwen3.5-0.8B` cached, `Qwen3.8-27B-FP8` & `bge-m3` not yet cached). Wave 2 spec approved (Gate A+B), Gate C tests locked (`f5bdc40`).
- 2026-12-20: Parallel implementation (`2302669`) + Gate D audit fixes (`6d36159`) completed; all Stage 1 checks green (`go test -race`, `test-wp09b-wave2.sh`, `test-wp09b-wave1.sh`, `lint-k8s.sh` 34/34). Gate D accepted locally; live cluster rollout pending pre-staging `Qwen3.8-27B-FP8` and creating out-of-band Secrets.
