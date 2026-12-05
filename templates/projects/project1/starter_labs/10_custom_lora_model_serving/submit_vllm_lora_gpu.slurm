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
PORT="${VLLM_PORT:-8000}"

echo "Starting bounded vLLM LoRA server on $(hostname):${PORT} with adapter ${ADAPTER_DIR}"

vllm serve Qwen/Qwen3.5-0.8B \
  --host 127.0.0.1 \
  --port "${PORT}" \
  --dtype auto \
  --max-model-len 2048 \
  --enable-lora \
  --lora-modules "imdb-review-lora=${ADAPTER_DIR}"
