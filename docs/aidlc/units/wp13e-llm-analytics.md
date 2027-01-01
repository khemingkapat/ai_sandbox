# Unit: WP13-E — Wave 4: LLM Interaction Analytics & Flagging (Arize Phoenix)

**Parent GitHub WP:** #107 (under #19 `[WP3-1-13] Monitoring & Observability`)
**Branch:** `feat/wp13e-llm-analytics`
**Related ADR:** `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md` (extended with Wave 4 Addendum)

---

## 1. What & Why (Spec)

### Intent
Provide non-blocking, near real-time LLM prompt/response observability and rule-based flagging for the shared university inference gateway (`LiteLLM` → `vLLM`) without altering or delaying student inference. Extends the Wave 1–3 observability stack with self-hosted **Arize Phoenix** (`arizephoenix/phoenix:version-23.5.0-nonroot`) pinned to `ai-worker1` (`monitoring` namespace), backed by a dedicated `local-path` PostgreSQL 16 database, admin-only `/phoenix` Traefik routing, a LiteLLM async sanitizing OTLP callback, bounded 180-day / 80%-PVC-cap retention pruning, and updated student AUP disclosure.

### Data Flow & Exact Routing
```
Student ──▶ Traefik websecure :443 (/v1) ──▶ LiteLLM (services, ai-worker1) ──▶ vLLM (100% untouched raw prompt & response)
                                                   │
                                                   └──▶ async fail-open callback (phoenix_callback.py via BatchSpanProcessor)
                                                          ├─▶ Regex PII/secret scrubber (on copy only)
                                                          ├─▶ User ID resolver (direct user_id; HMAC toggle via PHOENIX_HASH_USER_ID)
                                                          ├─▶ Rule-based flags (pii_redacted, prompt_injection_suspected, error, high_latency)
                                                          └──▶ OTLP HTTP POST http://phoenix.monitoring.svc.cluster.local:6006/v1/traces
                                                                 (Authorization: Bearer <PHOENIX_ADMIN_SECRET>, 3s timeout)
                                                                 └──▶ Arize Phoenix (:6006, monitoring, ai-worker1)
                                                                        ├─▶ Dedicated PostgreSQL 16 (15Gi local-path, ai-worker1)
                                                                        ├─▶ Daily Retention CronJob (180d cutoff + bounded 20% oldest-first when >80% cap + VACUUM ANALYZE)
                                                                        └─▶ Admin-only Web UI via Traefik websecure :443 (/phoenix ──▶ phoenix-stripprefix ──▶ :6006/)
```

- **External URLs (via Traefik `websecure` `:443`):** Traefik matches `PathPrefix("/phoenix")`, applies `phoenix-stripprefix` (strips `/phoenix`), and forwards `/`, `/v1/...`, `/healthz` to `http://phoenix.monitoring.svc.cluster.local:6006`. Phoenix sets `PHOENIX_HOST_ROOT_PATH=/phoenix` so Starlette/UI emits `/phoenix`-prefixed asset and navigation URLs while serving routes natively at `/`, `/v1/traces`, `/v1/projects`, `/healthz`.
- **Internal Cluster URLs (LiteLLM & Stage 2 port-forward):** Call `http://phoenix.monitoring.svc.cluster.local:6006/v1/traces` (OTLP HTTP) and `/v1/projects` / `/healthz` directly without the `/phoenix` prefix.

### Exact Secret Contracts (Out-of-Band K8s Secrets)
1. `monitoring/phoenix-postgres-secret`: `POSTGRES_DB` (`phoenix`), `POSTGRES_USER` (`phoenix`), `POSTGRES_PASSWORD`.
2. `monitoring/phoenix-secret`: `PHOENIX_SQL_DATABASE_URL` (`postgresql://phoenix:<pw>@phoenix-postgres.monitoring.svc.cluster.local:5432/phoenix`), `PHOENIX_SECRET` (≥32 chars, ≥1 digit, ≥1 lowercase), `PHOENIX_ADMIN_SECRET` (distinct ≥32 chars, ≥1 digit, ≥1 lowercase).
3. `services/litellm-phoenix-secret`: `PHOENIX_ADMIN_SECRET` (matching `monitoring/phoenix-secret`), `PHOENIX_USER_HASH_SALT` (optional, used only when `PHOENIX_HASH_USER_ID=true`). Referenced with `optional: true` in `04-deployment.yaml` so LiteLLM stays fail-open if absent.

### Scope (In)
1. **Arize Phoenix & Dedicated Postgres (`monitoring` namespace, pinned to `ai-worker1`):**
   - `k8s/monitoring/11-phoenix-postgres.yaml`: `postgres:16-alpine` StatefulSet (`phoenix-postgres`), `15Gi` `local-path` PVC (`phoenix-postgres-pvc`), ClusterIP Service `:5432`, `nodeSelector: kubernetes.io/hostname: ai-worker1`, exact ADR 0009 Slinky `NoExecute` toleration (`operator: Equal`, `value: slurm-bridge-scheduler`), `securityContext: { privileged: false, allowPrivilegeEscalation: false }`, bounded CPU/memory (`requests: 100m/256Mi`, `limits: 500m/1Gi`), `pg_isready` probes, secret ref `phoenix-postgres-secret`.
   - `k8s/monitoring/12-phoenix.yaml`: `arizephoenix/phoenix:version-23.5.0-nonroot` Deployment (`phoenix`, `replicas: 1`) + ClusterIP Service `:6006`, pinned to `ai-worker1`, exact Slinky `NoExecute` toleration, `securityContext: { privileged: false, allowPrivilegeEscalation: false }`, bounded CPU/memory (`requests: 200m/512Mi`, `limits: 1/1536Mi`), `PHOENIX_ENABLE_AUTH="true"`, `PHOENIX_HOST_ROOT_PATH="/phoenix"`, `PHOENIX_DEFAULT_RETENTION_POLICY_DAYS="180"`, HTTP readiness/liveness probes on `/healthz:6006`, secret refs from `phoenix-secret`.
   - `k8s/monitoring/13-phoenix-retention-cronjob.yaml`: Daily `CronJob` (`phoenix-retention-prune`, `schedule: "15 3 * * *"`, `concurrencyPolicy: Forbid`, `successfulJobsHistoryLimit: 1`, `failedJobsHistoryLimit: 1`, `activeDeadlineSeconds: 600`, `image: postgres:16-alpine`, pinned to `ai-worker1`, exact Slinky `NoExecute` toleration, `securityContext: { privileged: false, allowPrivilegeEscalation: false }`, bounded resources `requests: 50m/64Mi`, `limits: 250m/256Mi`, secret ref `phoenix-postgres-secret`). Executes a **single bounded pass** per run:
     1. Delete traces older than 180 days (`DELETE FROM traces WHERE start_time < NOW() - INTERVAL '180 days'`).
     2. Check `pg_database_size(current_database())`: if `> 12884901888` bytes (`80%` of `15Gi`), delete the oldest **20%** of remaining `traces` in one bounded statement (`LIMIT GREATEST(1, (SELECT COUNT(*) / 5 FROM traces))`, exiting cleanly if 0 rows) — **never** an unbounded `while pg_database_size > 70%` loop and **never** `VACUUM FULL`.
     3. Run non-locking `VACUUM ANALYZE traces; VACUUM ANALYZE spans;` so dead tuples are immediately reusable on disk.
2. **Least-Privilege Network & Traefik Admin Routing:**
   - `k8s/monitoring/06-networkpolicy.yaml`: Add `allow-portal-to-phoenix` (`slurm/hpc-portal` → `phoenix:6006`) and `allow-litellm-to-phoenix` (`services` pod `app.kubernetes.io/name: litellm` → `phoenix:6006`). Preserve `default-deny-monitoring-ingress` and `allow-monitoring-internal`.
   - `k8s/traefik-security-configmap.yaml`: Add `websecure`-only router `phoenix` (`PathPrefix("/phoenix")`, `priority: 50`, `middlewares: [phoenix-stripprefix]`), `phoenix-stripprefix` middleware (`/phoenix`), and `phoenix-backend` service (`http://phoenix.monitoring.svc.cluster.local:6006`). No unencrypted `web` router.
3. **Non-Blocking LiteLLM Sanitizing OTLP Callback:**
   - `k8s/litellm/phoenix_callback.py`: Self-contained Python module (`PhoenixSanitizingLogger`) with guarded/lazy imports of `litellm` and `opentelemetry` so Stage 1 `uv run pytest -m unit` imports and tests it without adding heavy dependencies to `pyproject.toml`:
     - **Non-blocking & fail-open:** Uses `BatchSpanProcessor(OTLPSpanExporter(..., timeout=3))` (background thread export; `async_log_success_event`/`async_log_failure_event` only enqueue in memory and catch all exceptions). When `PHOENIX_COLLECTOR_ENDPOINT` or `PHOENIX_ADMIN_SECRET` is empty, logs a **single one-time warning** and becomes a silent no-op (zero 401 spam).
     - **Never mutates** live LLM request/response payloads passed to/from vLLM.
     - **Regex scrubbing on async copy:** Redacts API keys (`sk-...`), Bearer tokens, JWTs (`eyJ...`), email addresses, phone numbers, and 13-digit Thai National IDs into `[REDACTED_SECRET]`, `[REDACTED_EMAIL]`, `[REDACTED_PHONE]`, `[REDACTED_THAI_ID]`.
     - **Identity:** Emits direct `user_id` by default; when `PHOENIX_HASH_USER_ID=true`, emits deterministic 12-char `HMAC-SHA256(PHOENIX_USER_HASH_SALT, user_id)[:12]`.
     - **Rule-based flags:** Attaches `sandbox.flags` (JSON list) and boolean attributes `sandbox.flag.pii_redacted`, `sandbox.flag.prompt_injection_suspected`, `sandbox.flag.error`, `sandbox.flag.high_latency` (default threshold `PHOENIX_HIGH_LATENCY_MS=15000`).
   - `k8s/litellm/03-configmap.yaml`: Embed `phoenix_callback.py` declaratively as a second data key in `ConfigMap/litellm-config` (atomic apply with `config.yaml`, parity enforced by Stage 1 unit test) and register `"phoenix_callback.phoenix_proxy_handler"` in `litellm_settings.callbacks` alongside `"prometheus"`.
   - `k8s/litellm/04-deployment.yaml`: Mount `phoenix_callback.py` from `litellm-config` at `/app/phoenix_callback.py` (`subPath: phoenix_callback.py`, `readOnly: true`), set `PYTHONPATH=/app`, `PHOENIX_COLLECTOR_ENDPOINT=http://phoenix.monitoring.svc.cluster.local:6006/v1/traces`, `PHOENIX_PROJECT_NAME=ai-sandbox-llm`, `PHOENIX_HASH_USER_ID=false`, `PHOENIX_HIGH_LATENCY_MS=15000`, and optional secret refs `PHOENIX_ADMIN_SECRET` & `PHOENIX_USER_HASH_SALT` from `litellm-phoenix-secret`.
4. **Governance & Documentation:**
   - `docs/security/STUDENT_MONITORING_AUP_NOTICE.md`: Disclose asynchronous observe-only LLM gateway prompt logging (admin-only, up to 180 days / storage cap), automatic regex redaction of common secrets/PII on storage, and guidance advising students to avoid sensitive real data or apply their own data masking/NER before calling the shared LLM.
   - `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md`: Append Wave 4 Addendum documenting Arize Phoenix placement, local-path Postgres, bounded 180d/80%-cap retention, and fail-open LiteLLM callback invariants.
   - `docs/aidlc/UNITS.md`: Add `WP13-E` row and mark `done` at Gate D closure.

### Non-Goals (Out of Scope)
- LLM-as-a-Judge automated scoring or live blocking/guardrails (strictly observe-only).
- Langfuse v3 (ClickHouse/Redis/MinIO) deployment.
- Modifying Wave 1–3 telemetry (`WP13-B`, `WP13-C`, `WP13-D`) or LiteLLM quota `SpendLogs` schema.
- Running Phoenix Postgres on `/mnt/storage` NFSv4 (forbidden by ADR 0007 / 0009).

### Constraints & Invariants
- **ADR 0009 Placement:** `phoenix`, `phoenix-postgres`, and `phoenix-retention-prune` MUST be pinned strictly to `ai-worker1` with exact Slinky `NoExecute` toleration. Zero pods on `ai-worker2`, `ai-worker3`, `ai-sandbox-gpu-vm`, or `ai-sandbox-gpu02`.
- **ADR 0007 / 0009 Storage:** `phoenix-postgres-pvc` MUST use `storageClassName: local-path` (`15Gi`, never NFSv4).
- **Security:** `PHOENIX_ENABLE_AUTH=true`; `/phoenix` exposed only on `websecure` (`:443`); unauthenticated API requests to Phoenix (`/v1/projects`) MUST be rejected (`401`/`403`).
- **Pre-existing Suites:** All Stage 1 (`make lint`, `make test-unit`, `make test-go`, `bash scripts/lint-k8s.sh`) and existing Stage 2 observability suites (`test_observability_isolation.py`, `test_observability_metrics.py`) must remain green.

---

## 2. Acceptance Criteria (Given / When / Then)

- **AC-1 (Manifests, Placement, Parity & Bounded Retention — Happy Path):**
  Given `k8s/monitoring/11-phoenix-postgres.yaml`, `12-phoenix.yaml`, `13-phoenix-retention-cronjob.yaml`, and `k8s/litellm/03-configmap.yaml` + `04-deployment.yaml`, when validated by Stage 1 unit tests and `scripts/lint-k8s.sh`, then all three monitoring workloads are pinned to `ai-worker1` with exact Slinky `NoExecute` toleration, `privileged: false`, `allowPrivilegeEscalation: false`, and bounded resources; `phoenix-postgres-pvc` uses `storageClassName: local-path` (`15Gi`); `phoenix` uses pinned tag `arizephoenix/phoenix:version-23.5.0-nonroot` with `PHOENIX_ENABLE_AUTH="true"`, `PHOENIX_HOST_ROOT_PATH="/phoenix"`, and `PHOENIX_DEFAULT_RETENTION_POLICY_DAYS="180"`; the CronJob enforces 180-day cutoff + single bounded oldest-20% batch on >80% DB size + `VACUUM ANALYZE` (never `VACUUM FULL`); and `03-configmap.yaml["data"]["phoenix_callback.py"]` matches `k8s/litellm/phoenix_callback.py` byte-for-byte.

- **AC-2 (Network & Traefik Isolation — Security Boundary):**
  Given `k8s/monitoring/06-networkpolicy.yaml` and `k8s/traefik-security-configmap.yaml`, when inspected offline and probed live, then `monitoring` keeps `default-deny-monitoring-ingress`, allows ingress to `phoenix:6006` only from `slurm/hpc-portal` and `services/litellm`, exposes `/phoenix` only on `websecure` with `phoenix-stripprefix`, and rejects unauthenticated requests to Phoenix REST API (`/v1/projects`) with HTTP `401`/`403`.

- **AC-3 (Callback Scrubbing, Non-Mutation, Identity Toggle, Flags & Fail-Open — Unit + Negative Proof):**
  Given `k8s/litellm/phoenix_callback.py`:
  1. When given a prompt containing an API key (`sk-...`), email, phone number, 13-digit Thai ID, and prompt-injection phrase (`ignore previous instructions`), then the exported span text has all PII/secrets replaced with `[REDACTED_*]` placeholders, the original input dict is **unmutated**, and `sandbox.flags` includes `pii_redacted` and `prompt_injection_suspected`.
  2. When `PHOENIX_HASH_USER_ID=false` (default), `user.id` equals the raw `user_id`; when `PHOENIX_HASH_USER_ID=true`, `user.id` equals the deterministic 12-char `HMAC-SHA256` digest and never contains the raw `user_id`.
  3. When a call fails or exceeds `PHOENIX_HIGH_LATENCY_MS`, `sandbox.flags` includes `error` or `high_latency` respectively.
  4. **Negative / Fail-Open Proof:** When `PHOENIX_ADMIN_SECRET` or `PHOENIX_COLLECTOR_ENDPOINT` is empty, the handler logs one warning and performs zero exports (silent no-op). When an exporter raises a network/timeout error, `async_log_success_event` / `async_log_failure_event` swallows the exception cleanly without propagating it to LiteLLM.

- **AC-4 (AUP Notice & ADR Documentation):**
  Given `docs/security/STUDENT_MONITORING_AUP_NOTICE.md`, when checked by Stage 1 unit tests, then it retains all WP13-D clauses and explicitly documents shared LLM gateway logging, regex redaction of common secret/PII patterns, 180-day/storage-cap retention, admin-only access, and student data-masking/NER guidance.

- **AC-5 (Live End-to-End Integration on Cluster):**
  Given Phoenix, `phoenix-postgres`, updated Traefik config, and updated LiteLLM deployed live on `ai-worker1`, when `tests/integration/test_observability_llm_analytics.py` runs:
  1. `phoenix` and `phoenix-postgres` pods are Ready on `ai-worker1`; `test_observability_isolation.py` passes.
  2. Unauthenticated `GET /v1/projects` on Phoenix returns `401`/`403`; authenticated `GET /v1/projects` with `Bearer <PHOENIX_ADMIN_SECRET>` returns `200`; HTTPS `/phoenix` via Traefik returns `200`/`302` (not `404`/`502`).
  3. Unless `CLUSTER_GPU_MAINTENANCE=true`, a real chat completion request through LiteLLM containing a synthetic email + 13-digit Thai ID + prompt-injection marker returns HTTP `200` (non-blocking) AND within 30s appears as a span in Phoenix with the student `user_id`, redacted placeholders (`[REDACTED_EMAIL]`, `[REDACTED_THAI_ID]` — raw PII absent), and flags `pii_redacted` and `prompt_injection_suspected`.

---

## 3. Files Allowed to Touch (Exact Scope)

- `docs/aidlc/units/wp13e-llm-analytics.md`
- `docs/aidlc/UNITS.md`
- `docs/aidlc/decisions/0009-local-observability-stack-on-services-tier.md`
- `docs/security/STUDENT_MONITORING_AUP_NOTICE.md`
- `k8s/monitoring/06-networkpolicy.yaml`
- `k8s/monitoring/11-phoenix-postgres.yaml`
- `k8s/monitoring/12-phoenix.yaml`
- `k8s/monitoring/13-phoenix-retention-cronjob.yaml`
- `k8s/traefik-security-configmap.yaml`
- `k8s/litellm/phoenix_callback.py`
- `k8s/litellm/03-configmap.yaml`
- `k8s/litellm/04-deployment.yaml`
- `tests/unit/test_llm_analytics_manifests.py`
- `tests/unit/test_phoenix_callback.py`
- `tests/integration/test_observability_llm_analytics.py`

---

## 4. Risks & Mitigations

| Risk | Mitigation |
| :--- | :--- |
| `ai-worker1` sum of memory limits is currently 99% (actual usage 22%) | Tight realistic requests/limits (`phoenix-postgres`: `256Mi/1Gi`, `phoenix`: `512Mi/1536Mi`); K8s schedules on *requests* (only 22% used, ~24 GiB headroom). |
| Phoenix downtime or slow OTLP export blocks student LLM inference | `BatchSpanProcessor` background thread with `3s` timeout + `try/except` fail-open + silent no-op when secret absent. |
| Phoenix Postgres fills `ai-worker1` local disk | `15Gi` `local-path` PVC + `PHOENIX_DEFAULT_RETENTION_POLICY_DAYS=180` + daily `phoenix-retention-prune` CronJob deleting oldest 20% batch when >80% + `VACUUM ANALYZE`. |
| ConfigMap drift from `k8s/litellm/phoenix_callback.py` | Stage 1 unit test enforces byte-for-byte parity between `k8s/litellm/phoenix_callback.py` and `03-configmap.yaml["data"]["phoenix_callback.py"]`. |

---

## 5. Bolt Log

- **Date:** 2027-01-01
- **Mode:** AI-DLC `milestone` (`ab` & `c` delegated to independent fresh-context reviewers; Gate D human-approved)
- **Branch:** `feat/wp13e-llm-analytics`
- **Commits:**
  1. `505741b` — `docs(aidlc): approve WP13-E LLM interaction analytics unit spec`
  2. `550a7cf` — `test(observability): lock Gate C unit and integration tests for WP13-E`
  3. `e72fcb9` — `feat(observability): deploy WP13-E Arize Phoenix LLM interaction analytics`
  4. `47d134c` — `fix(observability): split psql VACUUM ANALYZE statements in phoenix retention cronjob`
- **Empirical Verification Receipts:**
  - Stage 1: `make lint && make test-unit && make test-go && bash scripts/lint-k8s.sh` — exit `0` (`ruff`, `pyright`, `go test -race`, `108/108` unit tests, `49/49` K8s manifests + `KubeLinter 0.7.2`).
  - Stage 2 Live: `uv run pytest tests/integration/test_observability_llm_analytics.py tests/security/test_observability_isolation.py tests/integration/test_observability_metrics.py -v` — exit `0` (`10/10` passed, including live LiteLLM → vLLM → Phoenix scrubbed & flagged trace).
  - Live CronJob Smoke Test: `wp13e-prune-smoke` (`DELETE 0`, `VACUUM`, `VACUUM`, exit `0`).
  - Cluster Invariants (`cluster-inspector`): All 6 nodes Ready, `ai-worker1` at `9%` CPU / `23%` RAM, `phoenix` + `phoenix-postgres` Ready on `ai-worker1`, `15Gi` `local-path` PVC Bound, 0 misplaced monitoring pods.
- **Key Lessons Learned:**
  - Kubernetes injects `PHOENIX_PORT=tcp://<ip>:6006` for a Service named `phoenix`; setting explicit `PHOENIX_PORT="6006"` in `12-phoenix.yaml` prevents startup parse failure.
  - PostgreSQL wraps multi-statement `psql -c "VACUUM ANALYZE a; VACUUM ANALYZE b;"` in an implicit transaction block; separate `-c` flags are required so each `VACUUM ANALYZE` runs in autocommit mode.
