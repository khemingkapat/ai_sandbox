#!/usr/bin/env bash
# ==============================================================================
# verify-wp09b-wave1.sh
# Stage 2 live hardware probe for WP09-B Wave 1 (Dual-Model vLLM v0.35.0 on L40).
# Concurrency: 1 (mutates running pods via sibling kill -9 1 recovery check).
# Respects CLUSTER_GPU_MAINTENANCE=true.
# ==============================================================================
set -euo pipefail

export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

MIN_FREE_VRAM_MIB="${MIN_FREE_VRAM_MIB:-2048}"
RECOVERY_TIMEOUT_SEC="${RECOVERY_TIMEOUT_SEC:-660}"
WAIT_POLL_SEC="${WAIT_POLL_SEC:-5}"

fail() {
  echo "❌ [FAIL] $*" >&2
  exit 1
}

if [[ "${CLUSTER_GPU_MAINTENANCE:-false}" == "true" ]]; then
  echo "⏭️  [SKIP] CLUSTER_GPU_MAINTENANCE=true — skipping live Stage 2 L40 probe."
  exit 0
fi

wait_for_pod_ready() {
  local label="$1"
  local container="$2"
  local timeout_sec="$3"
  local deadline=$(( $(date +%s) + timeout_sec ))
  while true; do
    local pod phase ready
    pod=$(kubectl get pods -n services -l "app.kubernetes.io/name=${label}" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [[ -n "$pod" ]]; then
      phase=$(kubectl get pod "$pod" -n services -o jsonpath='{.status.phase}' 2>/dev/null || true)
      ready=$(kubectl get pod "$pod" -n services -o jsonpath="{.status.containerStatuses[?(@.name==\"${container}\")].ready}" 2>/dev/null || true)
      if [[ "$phase" == "Running" && "$ready" == "true" ]]; then
        echo "$pod"
        return 0
      fi
    fi
    if (( $(date +%s) >= deadline )); then
      fail "Timed out after ${timeout_sec}s waiting for ${label} (${container}) to become Ready"
    fi
    sleep "$WAIT_POLL_SEC"
  done
}

echo "=============================================================================="
echo "🔬 [WP09-B Wave 1] Dual-Model vLLM v0.35.0 L40 Verification Probe"
echo "=============================================================================="

# ------------------------------------------------------------------------------
# 1. Pod Readiness & Placement
# ------------------------------------------------------------------------------
echo "📋 [1/5] Checking vllm-smart and vllm-fast readiness on ai-sandbox-gpu-vm..."
SMART_POD=$(wait_for_pod_ready "vllm-smart" "vllm-smart" 120)
FAST_POD=$(wait_for_pod_ready "vllm-fast" "vllm-fast" 120)

for spec in "${SMART_POD}:vllm-smart" "${FAST_POD}:vllm-fast"; do
  IFS=':' read -r pod name <<< "$spec"
  node=$(kubectl get pod "$pod" -n services -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)
  [[ "$node" == "ai-sandbox-gpu-vm" ]] || fail "Pod $pod ($name) scheduled on '$node' (expected 'ai-sandbox-gpu-vm')"
done
echo "  ✅ Ready: vllm-smart=${SMART_POD}, vllm-fast=${FAST_POD} (both on ai-sandbox-gpu-vm)."

# ------------------------------------------------------------------------------
# 2. Startup KV-Cache Logs
# ------------------------------------------------------------------------------
echo "📊 [2/5] Recording startup KV-cache logs..."
for spec in "${SMART_POD}:vllm-smart" "${FAST_POD}:vllm-fast"; do
  IFS=':' read -r pod name <<< "$spec"
  kv_lines=$(kubectl logs -n services "$pod" -c "$name" --tail=500 2>/dev/null \
    | grep -iE 'kv cache|available kv|maximum concurrency|gpu kv cache' || true)
  if [[ -z "$kv_lines" ]]; then
    echo "  ⚠️  No KV-cache summary lines found in last 500 lines of ${pod} (${name})."
  else
    echo "  ── ${name} (${pod}) KV-cache log lines:"
    echo "$kv_lines" | sed 's/^/     /'
  fi
done

# ------------------------------------------------------------------------------
# 3. Free VRAM Floor (>= 2 GiB)
# ------------------------------------------------------------------------------
echo "🧠 [3/5] Checking L40 free VRAM floor (>= ${MIN_FREE_VRAM_MIB} MiB)..."
free_mib=$(kubectl exec -n services "$SMART_POD" -c vllm-smart -- \
  nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null \
  | head -n1 | tr -d '[:space:]' || true)
total_mib=$(kubectl exec -n services "$SMART_POD" -c vllm-smart -- \
  nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null \
  | head -n1 | tr -d '[:space:]' || true)
[[ "$free_mib" =~ ^[0-9]+$ ]] || fail "Could not parse nvidia-smi memory.free: '${free_mib}'"
if (( free_mib < MIN_FREE_VRAM_MIB )); then
  fail "Free VRAM ${free_mib} MiB is below floor ${MIN_FREE_VRAM_MIB} MiB (total: ${total_mib:-?} MiB)"
fi
echo "  ✅ L40 free VRAM: ${free_mib} MiB / ${total_mib:-?} MiB (>= ${MIN_FREE_VRAM_MIB} MiB floor)."

# ------------------------------------------------------------------------------
# 4. Parser Smoke Tests (qwen3_coder tool_calls + qwen3 reasoning_content)
# ------------------------------------------------------------------------------
echo "🧪 [4/5] Running vllm-smart parser smoke tests (tool_calls + reasoning_content)..."

TOOL_PAYLOAD='{"model":"Qwen/Qwen3.8-27B-FP8","messages":[{"role":"user","content":"What is the weather in Tokyo? Use the get_weather tool."}],"tools":[{"type":"function","function":{"name":"get_weather","description":"Get current weather for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}],"tool_choice":"auto","max_tokens":1024}'
tool_resp=$(kubectl exec -n slurm deploy/hpc-portal -c portal -- \
  curl -sf -X POST http://vllm-smart-service.services.svc.cluster.local:8001/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d "$TOOL_PAYLOAD" 2>/dev/null || true)
[[ -n "$tool_resp" ]] || fail "Empty response from vllm-smart tool_calls smoke test"

python3 - "$tool_resp" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
msg = data["choices"][0]["message"]
tool_calls = msg.get("tool_calls") or []
if not tool_calls:
    print(f"FAIL: missing tool_calls in response message: {msg}", file=sys.stderr)
    sys.exit(1)
fn_name = (tool_calls[0].get("function") or {}).get("name")
print(f"  ✅ qwen3_coder tool_calls OK (function={fn_name}, count={len(tool_calls)}).")
PY

REASON_PAYLOAD='{"model":"Qwen/Qwen3.8-27B-FP8","messages":[{"role":"user","content":"Solve: if 3x + 5 = 20, what is x? Show brief reasoning."}],"max_tokens":512}'
reason_resp=$(kubectl exec -n slurm deploy/hpc-portal -c portal -- \
  curl -sf -X POST http://vllm-smart-service.services.svc.cluster.local:8001/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d "$REASON_PAYLOAD" 2>/dev/null || true)
[[ -n "$reason_resp" ]] || fail "Empty response from vllm-smart reasoning smoke test"

python3 - "$reason_resp" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
msg = data["choices"][0]["message"]
reasoning = msg.get("reasoning") or msg.get("reasoning_content")
if not reasoning:
    print(f"FAIL: missing reasoning / reasoning_content in response message: {msg}", file=sys.stderr)
    sys.exit(1)
print(f"  ✅ qwen3 reasoning OK (len={len(reasoning)} chars).")
PY

# ------------------------------------------------------------------------------
# 5. Individual Sibling kill -9 1 Recovery
# ------------------------------------------------------------------------------
echo "🔁 [5/5] Testing individual sibling kill -9 1 recovery..."

get_restarts() {
  local pod="$1" container="$2" val
  val=$(kubectl get pod "$pod" -n services -o jsonpath="{.status.containerStatuses[?(@.name==\"${container}\")].restartCount}" 2>/dev/null || true)
  [[ "$val" =~ ^[0-9]+$ ]] || fail "Could not read restartCount for ${pod} (${container}): '${val}'"
  echo "$val"
}

wait_for_restart_and_ready() {
  local label="$1" container="$2" prev_restarts="$3" timeout_sec="$4"
  local deadline=$(( $(date +%s) + timeout_sec ))
  while true; do
    local pod phase ready cur_restarts
    pod=$(kubectl get pods -n services -l "app.kubernetes.io/name=${label}" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [[ -n "$pod" ]]; then
      phase=$(kubectl get pod "$pod" -n services -o jsonpath='{.status.phase}' 2>/dev/null || true)
      ready=$(kubectl get pod "$pod" -n services -o jsonpath="{.status.containerStatuses[?(@.name==\"${container}\")].ready}" 2>/dev/null || true)
      cur_restarts=$(kubectl get pod "$pod" -n services -o jsonpath="{.status.containerStatuses[?(@.name==\"${container}\")].restartCount}" 2>/dev/null || true)
      if [[ "$phase" == "Running" && "$ready" == "true" && "$cur_restarts" =~ ^[0-9]+$ ]] && (( cur_restarts > prev_restarts )); then
        echo "$pod"
        return 0
      fi
    fi
    if (( $(date +%s) >= deadline )); then
      fail "Timed out after ${timeout_sec}s waiting for ${label} (${container}) to restart (> ${prev_restarts}) and become Ready"
    fi
    sleep "$WAIT_POLL_SEC"
  done
}

# 5a. Kill vllm-fast PID 1, verify vllm-fast actually restarted and vllm-smart stayed untouched.
smart_restarts_before=$(get_restarts "$SMART_POD" "vllm-smart")
fast_restarts_before=$(get_restarts "$FAST_POD" "vllm-fast")

echo "  ▶️  Sending kill -9 1 to vllm-fast (${FAST_POD})..."
kubectl exec -n services "$FAST_POD" -c vllm-fast -- sh -c 'kill -9 1' >/dev/null 2>&1 || true
FAST_POD=$(wait_for_restart_and_ready "vllm-fast" "vllm-fast" "$fast_restarts_before" "$RECOVERY_TIMEOUT_SEC")
fast_restarts_after=$(get_restarts "$FAST_POD" "vllm-fast")
smart_restarts_after=$(get_restarts "$SMART_POD" "vllm-smart")
(( fast_restarts_after > fast_restarts_before )) || fail "vllm-fast restartCount did not increment (${fast_restarts_before} -> ${fast_restarts_after})"
[[ "$smart_restarts_after" == "$smart_restarts_before" ]] || fail "vllm-smart restarted unexpectedly (${smart_restarts_before} -> ${smart_restarts_after}) when vllm-fast was killed"
echo "  ✅ vllm-fast recovered (${fast_restarts_before} -> ${fast_restarts_after} restarts); vllm-smart untouched (${smart_restarts_after} restarts)."

# 5b. Kill vllm-smart PID 1, verify vllm-smart actually restarted and vllm-fast stayed untouched.
fast_restarts_before=$(get_restarts "$FAST_POD" "vllm-fast")
smart_restarts_before=$(get_restarts "$SMART_POD" "vllm-smart")

echo "  ▶️  Sending kill -9 1 to vllm-smart (${SMART_POD})..."
kubectl exec -n services "$SMART_POD" -c vllm-smart -- sh -c 'kill -9 1' >/dev/null 2>&1 || true
SMART_POD=$(wait_for_restart_and_ready "vllm-smart" "vllm-smart" "$smart_restarts_before" "$RECOVERY_TIMEOUT_SEC")
smart_restarts_after=$(get_restarts "$SMART_POD" "vllm-smart")
fast_restarts_after=$(get_restarts "$FAST_POD" "vllm-fast")
(( smart_restarts_after > smart_restarts_before )) || fail "vllm-smart restartCount did not increment (${smart_restarts_before} -> ${smart_restarts_after})"
[[ "$fast_restarts_after" == "$fast_restarts_before" ]] || fail "vllm-fast restarted unexpectedly (${fast_restarts_before} -> ${fast_restarts_after}) when vllm-smart was killed"
echo "  ✅ vllm-smart recovered (${smart_restarts_before} -> ${smart_restarts_after} restarts); vllm-fast untouched (${fast_restarts_after} restarts)."

echo "=============================================================================="
echo "✅ [SUCCESS] WP09-B Wave 1 Live Stage 2 Verification Passed!"
echo "=============================================================================="
