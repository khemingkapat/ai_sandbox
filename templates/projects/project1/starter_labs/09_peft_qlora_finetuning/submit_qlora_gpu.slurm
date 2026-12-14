#!/bin/bash
#SBATCH --job-name=qlora-imdb
#SBATCH --partition=batch-gpu
#SBATCH --gres=gpu:1
#SBATCH --mem=10G
#SBATCH --cpus-per-task=2
#SBATCH --time=00:20:00
#SBATCH --output=qlora_%j.out

set -euo pipefail

export WORKSPACE="${WORKSPACE:-$HOME}"
SIF_IMAGE="${SIF_IMAGE:-/mnt/storage/common/software/python-gpu.sif}"
SCRIPT_DIR="${SLURM_SUBMIT_DIR:-$PWD}"
echo "Running QLoRA fine-tuning on $(hostname) with WORKSPACE=$WORKSPACE"

apptainer exec --nv --bind /mnt/storage:/mnt/storage \
    "${SIF_IMAGE}" \
    python3 "${SCRIPT_DIR}/finetune_qlora.py"
