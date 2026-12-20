#!/usr/bin/env bash
# ==============================================================================
# verify-wp09b-wave2.sh
# Stage 2 live cluster probe for WP09-B Wave 2:
#   1. litellm-postgres StatefulSet & litellm Deployment Ready
#   2. Unauthenticated GET /v1/models returns 401
#   3. Random Bearer fake-$i flood hits Traefik IP rate limit (429)
#   4. Admin routes (/ui, /key/generate) are unreachable externally
#   5. NetworkPolicy isolation: workload namespace -> litellm-postgres:5432 blocked
# ==============================================================================
set -euo pipefail

GATEWAY_URL="${GATEWAY_URL:-https://ai-sandbox.local}"
SERVICES_NS="${SERVICES_NS:-services}"
WORKLOAD_NS="${WORKLOAD_NS:-workload}"
PROBE_POD="wp09b-wave2-netpol-probe"
PASS=0
FAIL=0

ok() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL: $1" >&2; FAIL=$((FAIL + 1)); }

cleanup() {
    kubectl -n "${WORKLOAD_NS}" delete pod "${PROBE_POD}" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "=== WP09-B Wave 2 Live Verification (${GATEWAY_URL}) ==="

# 1. Pod/rollout readiness
echo "[1/5] Checking litellm-postgres and litellm readiness..."
if kubectl -n "${SERVICES_NS}" rollout status statefulset/litellm-postgres --timeout=60s >/dev/null 2>&1; then
    ok "statefulset/litellm-postgres is Ready"
else
    bad "statefulset/litellm-postgres is NOT Ready"
fi

if kubectl -n "${SERVICES_NS}" rollout status deployment/litellm --timeout=60s >/dev/null 2>&1; then
    ok "deployment/litellm is Ready"
else
    bad "deployment/litellm is NOT Ready"
fi

# 2. Unauthenticated /v1/models -> 401
echo "[2/5] Checking unauthenticated GET /v1/models -> 401..."
code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 "${GATEWAY_URL}/v1/models" || echo "000")
if [ "${code}" = "401" ]; then
    ok "unauthenticated /v1/models returned 401"
else
    bad "unauthenticated /v1/models returned ${code} (expected 401)"
fi

# 3. Admin routes (/ui, /key/generate) unreachable externally
echo "[3/5] Checking /ui and /key/generate are not routed to LiteLLM..."
for route in "/ui" "/key/generate"; do
    body_code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 "${GATEWAY_URL}${route}" || echo "000")
    if [ "${body_code}" = "404" ] || [ "${body_code}" = "401" ] || [ "${body_code}" = "403" ] || [ "${body_code}" = "302" ]; then
        ok "${route} returned ${body_code} (not exposing LiteLLM admin endpoint)"
    else
        bad "${route} returned unexpected HTTP ${body_code}"
    fi
done

# 4. Random Bearer fake-$i flood triggers Traefik IP 429
echo "[4/5] Flooding /v1/models with random Bearer tokens to verify IP rate limit (429)..."
saw_429=0
for i in $(seq 1 40); do
    c=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 \
        -H "Authorization: Bearer fake-${i}" \
        "${GATEWAY_URL}/v1/models" || echo "000")
    if [ "${c}" = "429" ]; then
        saw_429=1
        break
    fi
done
if [ "${saw_429}" -eq 1 ]; then
    ok "random Bearer flood triggered Traefik IP rate limit (429)"
else
    bad "random Bearer flood did NOT trigger 429 within 40 requests"
fi

# 5. NetworkPolicy isolation: workload -> litellm-postgres:5432 blocked
echo "[5/5] Checking NetworkPolicy isolation (workload -> litellm-postgres:5432 blocked)..."
if kubectl -n "${WORKLOAD_NS}" run "${PROBE_POD}" \
    --image=busybox:1.36 \
    --restart=Never \
    --rm -i --quiet \
    --command -- nc -zw3 "litellm-postgres.${SERVICES_NS}.svc.cluster.local" 5432 >/dev/null 2>&1; then
    bad "workload pod connected to litellm-postgres:5432 (NetworkPolicy leak!)"
else
    ok "workload -> litellm-postgres:5432 blocked by NetworkPolicy"
fi

echo "=== Summary: ${PASS} passed, ${FAIL} failed ==="
[ "${FAIL}" -eq 0 ]
