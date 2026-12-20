#!/usr/bin/env bash
# ==============================================================================
# verify-dual-gpu-split.sh
# Empirical Dual-GPU Split-Responsibility Provenance Probe (ADR 0008)
# Proves:
#   1. Disjoint device plugins, capacities, 12Gi cap & no double-registration
#   2. Simultaneous dual-load provenance (L40 vLLM + RTX 3060 Ti batch-gpu)
#   3. Bi-directional negative placement guards
# ==============================================================================
set -euo pipefail

export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/config}"

DUAL_GPU_HOLD_SEC="${DUAL_GPU_HOLD_SEC:-60}"
DUAL_GPU_POLL_SEC="${DUAL_GPU_POLL_SEC:-2}"
DUAL_GPU_PENDING_CHECKS="${DUAL_GPU_PENDING_CHECKS:-3}"
DUAL_GPU_REASON_WAIT_SEC="${DUAL_GPU_REASON_WAIT_SEC:-15}"
DUAL_GPU_MAX_LATENCY_SEC="${DUAL_GPU_MAX_LATENCY_SEC:-15}"
DUAL_GPU_BURST_COUNT="${DUAL_GPU_BURST_COUNT:-4}"

JOB1_ID=""
JOB2_ID=""
JOB_OUT="/mnt/storage/scratch/dual-gpu-burn-$$.out"
burst_dir=""

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  set +e
  if [ -n "$burst_dir" ] && [ -d "$burst_dir" ]; then
    rm -rf "$burst_dir" >/dev/null 2>&1 || true
  fi
  if [ -n "$JOB1_ID" ]; then
    kubectl exec -n slurm slurm-controller-0 -c slurmctld -- scancel "$JOB1_ID" >/dev/null 2>&1 || true
  fi
  if [ -n "$JOB2_ID" ]; then
    kubectl exec -n slurm slurm-controller-0 -c slurmctld -- scancel "$JOB2_ID" >/dev/null 2>&1 || true
  fi
  kubectl exec -n slurm slurm-worker-slurmd-gpu-0 -c slurmd -- sh -c 'rm -f /mnt/storage/scratch/dual-gpu-burn-*' >/dev/null 2>&1 || true
  if [ "$exit_code" -ne 0 ]; then
    echo "❌ [DUAL-GPU] Verification failed (exit code: $exit_code)."
  fi
  exit "$exit_code"
}
trap cleanup EXIT INT TERM

fail() {
  echo "❌ [FAIL] $*"
  exit 1
}

normalize_uuid() {
  local raw="$1"
  echo "$raw" | tr '[:upper:]' '[:lower:]' | sed -nE 's/.*(gpu-[0-9a-f-]+).*/\1/p' | head -n1
}

echo "=============================================================================="
echo "🔬 [DUAL-GPU] ADR 0008 Split-Responsibility Provenance Probe"
echo "=============================================================================="

# ------------------------------------------------------------------------------
# 0. Pre-flight Readiness Check
# ------------------------------------------------------------------------------
echo "📋 [0/3] Pre-flight readiness checks..."

for node_spec in "ai-sandbox-gpu-vm:inference:l40" "ai-sandbox-gpu02:compute:rtx3060ti"; do
  IFS=':' read -r node expected_role expected_model <<< "$node_spec"
  ready_status=$(kubectl get node "$node" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)
  [ "$ready_status" = "True" ] || fail "Node $node is not Ready (status: ${ready_status:-Unknown})"

  actual_role=$(kubectl get node "$node" -o jsonpath='{.metadata.labels.gpu-role}' 2>/dev/null || true)
  actual_model=$(kubectl get node "$node" -o jsonpath='{.metadata.labels.gpu-model}' 2>/dev/null || true)
  [ "$actual_role" = "$expected_role" ] || fail "Node $node gpu-role='$actual_role' (expected '$expected_role')"
  [ "$actual_model" = "$expected_model" ] || fail "Node $node gpu-model='$actual_model' (expected '$expected_model')"
done
echo "  ✅ Nodes ai-sandbox-gpu-vm (inference/l40) and ai-sandbox-gpu02 (compute/rtx3060ti) are Ready."

slurmd_phase=$(kubectl get pod slurm-worker-slurmd-gpu-0 -n slurm -o jsonpath='{.status.phase}' 2>/dev/null || true)
slurmd_ready=$(kubectl get pod slurm-worker-slurmd-gpu-0 -n slurm -o jsonpath='{.status.containerStatuses[?(@.name=="slurmd")].ready}' 2>/dev/null || true)
[ "$slurmd_phase" = "Running" ] || fail "slurm-worker-slurmd-gpu-0 phase='$slurmd_phase' (expected 'Running')"
[ "$slurmd_ready" = "true" ] || fail "slurm-worker-slurmd-gpu-0 container slurmd ready='$slurmd_ready' (expected 'true')"
echo "  ✅ slurm-worker-slurmd-gpu-0 is Running with slurmd ready=true."

batch_gpu_state=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- sinfo -h -p batch-gpu 2>/dev/null || true)
if ! echo "$batch_gpu_state" | grep -qE '(^|[[:space:]])up([[:space:]]|$)' || ! echo "$batch_gpu_state" | grep -qE '(^|[[:space:]])(idle|mix)([[:space:]]|$)'; then
  fail "Partition batch-gpu is not up (idle/mix): '${batch_gpu_state:-empty}'"
fi
echo "  ✅ Slurm partition batch-gpu is up ($batch_gpu_state)."

vllm_fast_pod=$(kubectl get pods -n services -l app.kubernetes.io/name=vllm-fast -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
[ -n "$vllm_fast_pod" ] || fail "No vllm-fast pod found in namespace services."
vllm_fast_phase=$(kubectl get pod "$vllm_fast_pod" -n services -o jsonpath='{.status.phase}' 2>/dev/null || true)
vllm_fast_ready=$(kubectl get pod "$vllm_fast_pod" -n services -o jsonpath='{.status.containerStatuses[?(@.name=="vllm-fast")].ready}' 2>/dev/null || true)
vllm_fast_node=$(kubectl get pod "$vllm_fast_pod" -n services -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)
[ "$vllm_fast_phase" = "Running" ] || fail "vllm-fast pod $vllm_fast_pod phase='$vllm_fast_phase' (expected 'Running')"
[ "$vllm_fast_ready" = "true" ] || fail "vllm-fast pod $vllm_fast_pod container vllm-fast ready='$vllm_fast_ready' (expected 'true')"
[ "$vllm_fast_node" = "ai-sandbox-gpu-vm" ] || fail "vllm-fast pod $vllm_fast_pod scheduled on '$vllm_fast_node' (expected 'ai-sandbox-gpu-vm')"
echo "  ✅ vllm-fast pod $vllm_fast_pod is Running & ready=true on ai-sandbox-gpu-vm."

vllm_smart_pod=$(kubectl get pods -n services -l app.kubernetes.io/name=vllm-smart -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
[ -n "$vllm_smart_pod" ] || fail "No vllm-smart pod found in namespace services."
vllm_smart_phase=$(kubectl get pod "$vllm_smart_pod" -n services -o jsonpath='{.status.phase}' 2>/dev/null || true)
vllm_smart_ready=$(kubectl get pod "$vllm_smart_pod" -n services -o jsonpath='{.status.containerStatuses[?(@.name=="vllm-smart")].ready}' 2>/dev/null || true)
vllm_smart_node=$(kubectl get pod "$vllm_smart_pod" -n services -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)
[ "$vllm_smart_phase" = "Running" ] || fail "vllm-smart pod $vllm_smart_pod phase='$vllm_smart_phase' (expected 'Running')"
[ "$vllm_smart_ready" = "true" ] || fail "vllm-smart pod $vllm_smart_pod container vllm-smart ready='$vllm_smart_ready' (expected 'true')"
[ "$vllm_smart_node" = "ai-sandbox-gpu-vm" ] || fail "vllm-smart pod $vllm_smart_pod scheduled on '$vllm_smart_node' (expected 'ai-sandbox-gpu-vm')"
echo "  ✅ vllm-smart pod $vllm_smart_pod is Running & ready=true on ai-sandbox-gpu-vm."

portal_ready=$(kubectl get deploy hpc-portal -n slurm -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)
if [ -z "$portal_ready" ] || [ "$portal_ready" -lt 1 ]; then
  fail "deploy/hpc-portal readyReplicas='${portal_ready:-0}' (expected >= 1)"
fi
echo "  ✅ deploy/hpc-portal has readyReplicas=$portal_ready."

# ------------------------------------------------------------------------------
# 1. Proof 1: Disjoint Device Plugins, Capacities, 12 GiB Cap & No Double-Reg
# ------------------------------------------------------------------------------
echo "🔌 [1/3] Proof 1: Disjoint device plugins, capacities, 12 GiB cap & Slurm registration..."

inf_ds_pods=$(kubectl get pods -n kube-system -l name=nvidia-device-plugin-ds -o jsonpath='{range .items[*]}{.spec.nodeName}{"|"}{.status.phase}{"\n"}{end}' 2>/dev/null || true)
inf_on_vm=$(echo "$inf_ds_pods" | grep -c '^ai-sandbox-gpu-vm|Running$' || true)
inf_on_gpu02=$(echo "$inf_ds_pods" | grep -c '^ai-sandbox-gpu02|' || true)
[ "$inf_on_vm" -eq 1 ] || fail "Expected 1 Running nvidia-device-plugin-ds pod on ai-sandbox-gpu-vm, got $inf_on_vm"
[ "$inf_on_gpu02" -eq 0 ] || fail "Expected 0 nvidia-device-plugin-ds pods on ai-sandbox-gpu02, got $inf_on_gpu02"

l40_alloc=$(kubectl get node ai-sandbox-gpu-vm -o jsonpath='{.status.allocatable.nvidia\.com/gpu}' 2>/dev/null || true)
if [ -z "$l40_alloc" ] || [ "$l40_alloc" -lt 2 ]; then
  fail "ai-sandbox-gpu-vm allocatable.nvidia.com/gpu='${l40_alloc:-0}' (expected >= 2)"
fi
echo "  ✅ nvidia-device-plugin-ds: 1 Running on ai-sandbox-gpu-vm (allocatable GPUs: $l40_alloc), 0 on ai-sandbox-gpu02."

comp_ds_pods=$(kubectl get pods -n kube-system -l name=nvidia-device-plugin-compute-ds -o jsonpath='{range .items[*]}{.spec.nodeName}{"|"}{.status.phase}{"\n"}{end}' 2>/dev/null || true)
comp_on_gpu02=$(echo "$comp_ds_pods" | grep -c '^ai-sandbox-gpu02|Running$' || true)
comp_on_vm=$(echo "$comp_ds_pods" | grep -c '^ai-sandbox-gpu-vm|' || true)
[ "$comp_on_gpu02" -eq 1 ] || fail "Expected 1 Running nvidia-device-plugin-compute-ds pod on ai-sandbox-gpu02, got $comp_on_gpu02"
[ "$comp_on_vm" -eq 0 ] || fail "Expected 0 nvidia-device-plugin-compute-ds pods on ai-sandbox-gpu-vm, got $comp_on_vm"

rtx_alloc=$(kubectl get node ai-sandbox-gpu02 -o jsonpath='{.status.allocatable.nvidia\.com/gpu}' 2>/dev/null || true)
if [ -z "$rtx_alloc" ] || [ "$rtx_alloc" -ne 1 ]; then
  fail "ai-sandbox-gpu02 allocatable.nvidia.com/gpu='${rtx_alloc:-0}' (expected 1)"
fi
echo "  ✅ nvidia-device-plugin-compute-ds: 1 Running on ai-sandbox-gpu02 (allocatable GPUs: $rtx_alloc), 0 on ai-sandbox-gpu-vm."

slurmd_node=$(kubectl get pod slurm-worker-slurmd-gpu-0 -n slurm -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)
slurmd_mem_limit=$(kubectl get pod slurm-worker-slurmd-gpu-0 -n slurm -o jsonpath='{.spec.containers[?(@.name=="slurmd")].resources.limits.memory}' 2>/dev/null || true)
[ "$slurmd_node" = "ai-sandbox-gpu02" ] || fail "slurm-worker-slurmd-gpu-0 nodeName='$slurmd_node' (expected 'ai-sandbox-gpu02')"
[ "$slurmd_mem_limit" = "12Gi" ] || fail "slurm-worker-slurmd-gpu-0 slurmd memory limit='$slurmd_mem_limit' (expected '12Gi')"
echo "  ✅ slurm-worker-slurmd-gpu-0 on ai-sandbox-gpu02 with 12Gi memory limit."

ext_node_label=$(kubectl get node ai-sandbox-gpu02 -o jsonpath='{.metadata.labels.scheduler\.slinky\.slurm\.net/external-node}' 2>/dev/null || true)
if [ "$ext_node_label" = "true" ]; then
  fail "ai-sandbox-gpu02 unexpectedly carries scheduler.slinky.slurm.net/external-node=true"
fi

sinfo_nodes=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- sinfo -h -p batch-gpu -o "%N|%G" 2>/dev/null || true)
sinfo_line_count=$(echo "$sinfo_nodes" | grep -c '[^[:space:]]' || true)
if [ "$sinfo_line_count" -ne 1 ] || ! echo "$sinfo_nodes" | grep -qE '^slurmd-gpu-0\|.*gpu:1'; then
  fail "Unexpected batch-gpu sinfo nodes/GRES: '$sinfo_nodes' (expected only slurmd-gpu-0 with gpu:1)"
fi
echo "  ✅ No external-node=true on ai-sandbox-gpu02; batch-gpu reports only: $sinfo_nodes"

# ------------------------------------------------------------------------------
# 2. Proof 2: Simultaneous Dual-Load Provenance
# ------------------------------------------------------------------------------
echo "⚡ [2/3] Proof 2: Simultaneous dual-load provenance (L40 vLLM + RTX 3060 Ti batch-gpu)..."

models_fast_json=$(kubectl exec -n slurm deploy/hpc-portal -c portal -- curl -sf http://vllm-service.services.svc.cluster.local:8000/v1/models 2>/dev/null || true)
served_fast_model=$(echo "$models_fast_json" | grep -oE '"id"[[:space:]]*:[[:space:]]*"[^"]+"' | head -n1 | sed -E 's/.*"([^"]+)"$/\1/' || true)
[ -n "$served_fast_model" ] || fail "Failed to discover served model from vllm-fast /v1/models (response: ${models_fast_json:-empty})"
echo "  ✅ Discovered vllm-fast served model (:8000): $served_fast_model"

models_smart_json=$(kubectl exec -n slurm deploy/hpc-portal -c portal -- curl -sf http://vllm-smart-service.services.svc.cluster.local:8001/v1/models 2>/dev/null || true)
served_smart_model=$(echo "$models_smart_json" | grep -oE '"id"[[:space:]]*:[[:space:]]*"[^"]+"' | head -n1 | sed -E 's/.*"([^"]+)"$/\1/' || true)
[ -n "$served_smart_model" ] || fail "Failed to discover served model from vllm-smart /v1/models (response: ${models_smart_json:-empty})"
echo "  ✅ Discovered vllm-smart served model (:8001): $served_smart_model"

l40_raw=$(kubectl exec -n services "$vllm_fast_pod" -c vllm-fast -- nvidia-smi --query-gpu=uuid,name --format=csv,noheader 2>/dev/null || true)
if [ -z "$l40_raw" ]; then
  l40_raw=$(kubectl exec -n services "$vllm_fast_pod" -c vllm-fast -- python3 -c "
try:
    import pynvml
    pynvml.nvmlInit()
    h = pynvml.nvmlDeviceGetHandleByIndex(0)
    u = pynvml.nvmlDeviceGetUUID(h)
    n = pynvml.nvmlDeviceGetName(h)
    if isinstance(u, bytes): u = u.decode()
    if isinstance(n, bytes): n = n.decode()
    print(f'{u}, {n}')
except Exception:
    import torch
    props = torch.cuda.get_device_properties(0)
    u = getattr(props, 'uuid', '')
    print(f'GPU-{u}, {props.name}')
" 2>/dev/null || true)
fi
[ -n "$l40_raw" ] || fail "Failed to query L40 GPU UUID/model inside $vllm_fast_pod"

l40_uuid=$(normalize_uuid "$l40_raw")
l40_model=$(echo "$l40_raw" | cut -d',' -f2- | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
[ -n "$l40_uuid" ] || fail "Failed to normalize L40 GPU UUID from '$l40_raw'"
echo "$l40_model" | grep -qi "L40" || fail "Inference GPU model '$l40_model' does not match 'L40'"
echo "  ✅ Inference GPU (vLLM): UUID=$l40_uuid | Model=$l40_model"

job1_wrap="nvidia-smi --query-gpu=uuid,name --format=csv,noheader; python3 -c 'import ctypes, time; ctypes.CDLL(\"libcuda.so.1\").cuInit(0); time.sleep(${DUAL_GPU_HOLD_SEC})' 2>/dev/null || sleep ${DUAL_GPU_HOLD_SEC}"
JOB1_ID=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- sbatch --parsable --partition=batch-gpu --gres=gpu:1 --time=00:02:00 --output="$JOB_OUT" --wrap="$job1_wrap" 2>/dev/null | tr -d '[:space:]' || true)
[ -n "$JOB1_ID" ] || fail "Failed to submit Slurm Job #1"
echo "  ▶️  Submitted Slurm Job #1 (ID=$JOB1_ID) to hold RTX 3060 Ti for ${DUAL_GPU_HOLD_SEC}s..."

job1_running=false
for _ in $(seq 1 30); do
  j1_state=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- squeue -h -j "$JOB1_ID" -o "%T|%R" 2>/dev/null | cut -d'|' -f1 | tr -d '[:space:]' || true)
  if [ "$j1_state" = "RUNNING" ]; then
    job1_running=true
    break
  fi
  sleep "$DUAL_GPU_POLL_SEC"
done
[ "$job1_running" = "true" ] || fail "Job #1 ($JOB1_ID) did not reach RUNNING state in time"

compute_raw=""
for _ in $(seq 1 10); do
  compute_raw=$(kubectl exec -n slurm slurm-worker-slurmd-gpu-0 -c slurmd -- cat "$JOB_OUT" 2>/dev/null | head -n1 || true)
  if [ -n "$compute_raw" ]; then
    break
  fi
  sleep "$DUAL_GPU_POLL_SEC"
done
[ -n "$compute_raw" ] || fail "Failed to read GPU output from $JOB_OUT for Job #1"

compute_uuid=$(normalize_uuid "$compute_raw")
compute_model=$(echo "$compute_raw" | cut -d',' -f2- | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
[ -n "$compute_uuid" ] || fail "Failed to normalize Compute GPU UUID from '$compute_raw'"
echo "$compute_model" | grep -qi "3060 Ti" || fail "Compute GPU model '$compute_model' does not match '3060 Ti'"
[ "$l40_uuid" != "$compute_uuid" ] || fail "UUID collision! Inference and Compute both reported $l40_uuid"
echo "  ✅ Compute GPU (Slurm Job #$JOB1_ID): UUID=$compute_uuid | Model=$compute_model"

JOB2_ID=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- sbatch --parsable --partition=batch-gpu --gres=gpu:1 --time=00:01:00 --output=/dev/null --wrap="sleep 5" 2>/dev/null | tr -d '[:space:]' || true)
[ -n "$JOB2_ID" ] || fail "Failed to submit Slurm Job #2"
echo "  ▶️  Submitted Slurm Job #2 (ID=$JOB2_ID) while Job #1 holds RTX 3060 Ti..."

burst_dir=$(mktemp -d)
burst_pids=()
payload="{\"model\":\"${served_fast_model}\",\"messages\":[{\"role\":\"user\",\"content\":\"Say ok\"}],\"max_tokens\":8}"

for i in $(seq 1 "$DUAL_GPU_BURST_COUNT"); do
  (
    t_start=$(date +%s)
    raw_out=$(kubectl exec -n slurm deploy/hpc-portal -c portal -- curl -s -o /dev/null -w "\n%{http_code}" \
      -X POST http://vllm-service.services.svc.cluster.local:8000/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d "$payload" 2>/dev/null || echo "000")
    t_end=$(date +%s)
    code=$(echo "$raw_out" | tail -n1 | tr -d '[:space:]')
    latency=$((t_end - t_start))
    echo "${code:-000} ${latency}" > "${burst_dir}/req_${i}"
  ) &
  burst_pids+=($!)
done

for pid in "${burst_pids[@]}"; do
  wait "$pid" || true
done

for i in $(seq 1 "$DUAL_GPU_BURST_COUNT"); do
  res=$(cat "${burst_dir}/req_${i}" 2>/dev/null || echo "000 999")
  code=$(echo "$res" | awk '{print $1}')
  latency=$(echo "$res" | awk '{print $2}')
  [ "$code" = "200" ] || { rm -rf "$burst_dir"; fail "vLLM burst request #$i returned HTTP $code (expected 200)"; }
  within_lat=$(awk -v l="$latency" -v max="$DUAL_GPU_MAX_LATENCY_SEC" 'BEGIN { print (l <= max) ? "1" : "0" }')
  [ "$within_lat" = "1" ] || { rm -rf "$burst_dir"; fail "vLLM burst request #$i latency ${latency}s exceeded ${DUAL_GPU_MAX_LATENCY_SEC}s"; }
done
rm -rf "$burst_dir"
echo "  ✅ All $DUAL_GPU_BURST_COUNT concurrent vLLM requests returned HTTP 200 within ${DUAL_GPU_MAX_LATENCY_SEC}s."

j1_post_state=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- squeue -h -j "$JOB1_ID" -o "%T|%R" 2>/dev/null | cut -d'|' -f1 | tr -d '[:space:]' || true)
[ "$j1_post_state" = "RUNNING" ] || fail "Job #1 ($JOB1_ID) state is '$j1_post_state' after vLLM burst (expected 'RUNNING' for temporal overlap)"
echo "  ✅ Confirmed temporal overlap: Job #1 ($JOB1_ID) still RUNNING after vLLM burst."

# ------------------------------------------------------------------------------
# 3. Proof 3: Bi-Directional Negative Placement Proofs
# ------------------------------------------------------------------------------
echo "🛡️  [3/3] Proof 3: Bi-directional negative placement guards..."

for dep_name in vllm-fast vllm-smart; do
  vllm_selector=$(kubectl get deploy "$dep_name" -n services -o jsonpath='{.spec.template.spec.nodeSelector.kubernetes\.io/hostname}' 2>/dev/null || true)
  [ "$vllm_selector" = "ai-sandbox-gpu-vm" ] || fail "deploy/$dep_name nodeSelector kubernetes.io/hostname='$vllm_selector' (expected 'ai-sandbox-gpu-vm')"

  vllm_pod_nodes=$(kubectl get pods -n services -l "app.kubernetes.io/name=${dep_name}" -o jsonpath='{.items[*].spec.nodeName}' 2>/dev/null || true)
  if echo "$vllm_pod_nodes" | grep -qw "ai-sandbox-gpu02"; then
    fail "Found $dep_name pod placed on compute node ai-sandbox-gpu02 ($vllm_pod_nodes)"
  fi
  echo "  ✅ Inference -> Compute guard: deploy/$dep_name pinned to ai-sandbox-gpu-vm; 0 $dep_name pods on ai-sandbox-gpu02."
done

# Wait briefly for Slurm's scheduler pass to classify a freshly submitted
# PENDING job from transient reason='None' to 'Resources'.
reason_deadline=$(( $(date +%s) + DUAL_GPU_REASON_WAIT_SEC ))
while true; do
  j2_info=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- squeue -h -j "$JOB2_ID" -o "%T|%R" 2>/dev/null | tr -d '[:space:]' || true)
  j2_state=$(echo "$j2_info" | cut -d'|' -f1)
  j2_reason=$(echo "$j2_info" | cut -d'|' -f2)
  j2_reason="${j2_reason#(}"
  j2_reason="${j2_reason%)}"
  [ "$j2_state" = "PENDING" ] || fail "Job #2 ($JOB2_ID) transitioned to state='$j2_state' while waiting for Slurm scheduling reason (expected 'PENDING')"
  if [ "$j2_reason" != "None" ] && [ -n "$j2_reason" ]; then
    break
  fi
  if [ "$(date +%s)" -ge "$reason_deadline" ]; then
    break
  fi
  sleep "$DUAL_GPU_POLL_SEC"
done

for check_idx in $(seq 1 "$DUAL_GPU_PENDING_CHECKS"); do
  j2_info=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- squeue -h -j "$JOB2_ID" -o "%T|%R" 2>/dev/null | tr -d '[:space:]' || true)
  j2_state=$(echo "$j2_info" | cut -d'|' -f1)
  j2_reason=$(echo "$j2_info" | cut -d'|' -f2)
  j2_reason="${j2_reason#(}"
  j2_reason="${j2_reason%)}"
  [ "$j2_state" = "PENDING" ] || fail "Job #2 ($JOB2_ID) check $check_idx/$DUAL_GPU_PENDING_CHECKS: state='$j2_state' (expected 'PENDING')"
  [ "$j2_reason" = "Resources" ] || fail "Job #2 ($JOB2_ID) check $check_idx/$DUAL_GPU_PENDING_CHECKS: reason='$j2_reason' (expected 'Resources')"

  j1_check=$(kubectl exec -n slurm slurm-controller-0 -c slurmctld -- squeue -h -j "$JOB1_ID" -o "%T|%R" 2>/dev/null | cut -d'|' -f1 | tr -d '[:space:]' || true)
  [ "$j1_check" = "RUNNING" ] || fail "Job #1 ($JOB1_ID) stopped running during pending check ($j1_check)"

  if [ "$check_idx" -lt "$DUAL_GPU_PENDING_CHECKS" ]; then
    sleep "$DUAL_GPU_POLL_SEC"
  fi
done
echo "  ✅ Compute -> Inference guard: Job #2 ($JOB2_ID) remained PENDING (Resources) across $DUAL_GPU_PENDING_CHECKS checks while Job #1 held RTX 3060 Ti."

echo "=============================================================================="
echo "✅ [SUCCESS] All ADR 0008 Dual-GPU Split-Responsibility Proofs Passed!"
echo "=============================================================================="
