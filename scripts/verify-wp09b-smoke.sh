#!/usr/bin/env bash
# ==============================================================================
# verify-wp09b-smoke.sh
# Non-destructive Stage 2 CI smoke check for WP09-B (Dual vLLM + LiteLLM + bge-m3).
# Full pytest/Locust migration of legacy verify-llm.sh & test-student-golden-path.sh
# is tracked in Issue #100.
# ==============================================================================
set -euo pipefail

export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"
SERVICES_NS="${SERVICES_NS:-services}"
SLURM_NS="${SLURM_NS:-slurm}"

echo "=============================================================================="
echo "🤖 WP09-B Non-Destructive Smoke Check (Dual vLLM + LiteLLM + bge-m3)"
echo "=============================================================================="

# 1. Verify deployments/statefulsets are Ready
for res in deploy/vllm-smart deploy/vllm-fast deploy/litellm sts/litellm-postgres deploy/bge-m3; do
  kubectl -n "$SERVICES_NS" rollout status "$res" --timeout=60s >/dev/null
  echo "  ✅ [PASS] $res Ready"
done

# 2. Fetch LiteLLM master key from cluster secret (never echoed)
MASTER_KEY="$(kubectl -n "$SERVICES_NS" get secret litellm-secret -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d)"
if [ -z "$MASTER_KEY" ]; then
  echo "  ❌ [FAIL] LITELLM_MASTER_KEY missing in secret/litellm-secret" >&2
  exit 1
fi

PORTAL_POD="$(kubectl -n "$SLURM_NS" get pods -l app=hpc-portal --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')"
if [ -z "$PORTAL_POD" ]; then
  echo "  ❌ [FAIL] No running hpc-portal pod found in $SLURM_NS" >&2
  exit 1
fi

# 3. Unauthenticated GET /v1/models via Traefik must return 401
UNAUTH_CODE="$(kubectl -n "$SLURM_NS" exec "$PORTAL_POD" -c portal -- \
  curl -sk -o /dev/null -w '%{http_code}' --max-time 5 https://127.0.0.1/v1/models)"
if [ "$UNAUTH_CODE" != "401" ]; then
  echo "  ❌ [FAIL] Unauthenticated /v1/models returned HTTP $UNAUTH_CODE (expected 401)" >&2
  exit 1
fi
echo "  ✅ [PASS] Unauthenticated /v1/models rejected (HTTP 401)"

# 4. Authenticated GET /v1/models must expose all 3 real HF model IDs
MODELS_JSON="$(kubectl -n "$SLURM_NS" exec "$PORTAL_POD" -c portal -- \
  curl -skf --max-time 10 -H "Authorization: Bearer ${MASTER_KEY}" https://127.0.0.1/v1/models)"
python3 - "$MODELS_JSON" <<'PY'
import json, sys
ids = {m["id"] for m in json.loads(sys.argv[1]).get("data", [])}
expected = {"Qwen/Qwen3.5-0.8B", "Qwen/Qwen3.8-27B-FP8", "BAAI/bge-m3"}
missing = sorted(expected - ids)
if missing:
    print(f"  ❌ [FAIL] Missing models on /v1/models: {missing} (got {sorted(ids)})", file=sys.stderr)
    sys.exit(1)
print(f"  ✅ [PASS] /v1/models exposes all 3 models: {sorted(expected)}")
PY

# 5. Live 1024-dim embedding smoke check via LiteLLM
EMB_JSON="$(kubectl -n "$SLURM_NS" exec "$PORTAL_POD" -c portal -- \
  curl -skf --max-time 15 -X POST https://127.0.0.1/v1/embeddings \
  -H "Authorization: Bearer ${MASTER_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"model":"BAAI/bge-m3","input":"ci smoke test"}')"
python3 - "$EMB_JSON" <<'PY'
import json, sys
dim = len(json.loads(sys.argv[1])["data"][0]["embedding"])
if dim != 1024:
    print(f"  ❌ [FAIL] Expected 1024-dim embedding, got {dim}", file=sys.stderr)
    sys.exit(1)
print(f"  ✅ [PASS] /v1/embeddings (BAAI/bge-m3) returned {dim}-dim vector")
PY

echo "✅ [SUCCESS] WP09-B smoke check passed."
