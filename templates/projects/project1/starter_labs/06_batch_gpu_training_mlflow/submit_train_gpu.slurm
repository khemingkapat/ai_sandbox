#!/bin/bash
#SBATCH --job-name=m06-imdb-train
#SBATCH --partition=batch-gpu
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=10G
#SBATCH --time=00:30:00
#SBATCH --requeue
#SBATCH --output=%x_%j.out
#SBATCH --error=%x_%j.err

# Hardware Envelope:
# - Partition: batch-gpu (NVIDIA RTX 3060 Ti, 8 GB VRAM, 12 GiB RAM limit)
# - --mem=10G stays safely below the 12 GiB container RAM limit.
# - Interactive JupyterLab sessions run on CPU; submit GPU jobs via Portal or Slurm.

set -euo pipefail

WORKSPACE="${WORKSPACE:-$HOME}"
mkdir -p "$WORKSPACE/logs" "$WORKSPACE/checkpoints"

SIF_IMAGE="${SIF_IMAGE:-/mnt/storage/common/software/python.sif}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "[m06] Starting GPU training job $SLURM_JOB_ID on $(hostname) at $(date -u)"
apptainer exec --nv --bind /mnt/storage:/mnt/storage \
    "$SIF_IMAGE" \
    python3 "$SCRIPT_DIR/train_sentiment.py" \
        --epochs 10 \
        --batch-size 32 \
        --checkpoint-dir "$WORKSPACE/checkpoints" \
        --resume
echo "[m06] Finished job $SLURM_JOB_ID at $(date -u)"
