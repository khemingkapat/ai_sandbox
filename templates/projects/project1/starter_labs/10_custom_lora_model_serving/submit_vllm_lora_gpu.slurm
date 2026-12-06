#!/bin/bash
#SBATCH --job-name=vllm-lora
#SBATCH --partition=batch-gpu
#SBATCH --gres=gpu:1
#SBATCH --mem=10G
#SBATCH --cpus-per-task=2
#SBATCH --time=00:30:00
#SBATCH --output=vllm_lora_%j.out

set -euo pipefail

export WORKSPACE="${WORKSPACE:-$HOME}"
ADAPTER_DIR="${WORKSPACE}/adapters/imdb_review_lora"
SIF_IMAGE="${SIF_IMAGE:-/mnt/storage/common/software/vllm-gpu.sif}"
PORT="${VLLM_PORT:-8000}"

release_port() {
    if [ -n "${SLURM_JOB_ID:-}" ]; then
        curl -s -X POST http://portal:8080/api/internal/release-port \
            -H "Content-Type: application/json" \
            -d "{\"job_id\": \"${SLURM_JOB_ID}\"}" >/dev/null || true
    fi
}

if [ -n "${SLURM_JOB_ID:-}" ]; then
    NODE_IP=$(hostname -I | awk '{print $1}')
    NODE_HOSTNAME=$(hostname)
    PORTAL_RESP=$(curl -s -X POST http://portal:8080/api/internal/allocate-port \
        -H "Content-Type: application/json" \
        -d "{\"job_id\": \"${SLURM_JOB_ID}\", \"username\": \"${USER:-student}\", \"node_hostname\": \"${NODE_HOSTNAME}\", \"node_ip\": \"${NODE_IP}\", \"app_type\": \"vllm\"}")
    ALLOCATED_PORT=$(python3 -c "import sys, json; print(json.loads(sys.stdin.read()).get('port', ''))" <<< "${PORTAL_RESP}" || true)
    if [ -z "${ALLOCATED_PORT}" ]; then
        echo "ERROR: Failed to allocate vLLM proxy port. Response: ${PORTAL_RESP}" >&2
        exit 1
    fi
    PORT="${ALLOCATED_PORT}"
    trap release_port EXIT
fi

echo "Starting bounded vLLM LoRA server on 0.0.0.0:${PORT} ($(hostname)) with adapter ${ADAPTER_DIR}"

apptainer exec --nv --bind /mnt/storage:/mnt/storage \
    "${SIF_IMAGE}" \
    vllm serve Qwen/Qwen3.5-0.8B \
      --host 0.0.0.0 \
      --port "${PORT}" \
      --dtype auto \
      --max-model-len 2048 \
      --gpu-memory-utilization 0.85 \
      --max-num-seqs 16 \
      --enforce-eager \
      --enable-lora \
      --lora-modules "imdb-review-lora=${ADAPTER_DIR}"
