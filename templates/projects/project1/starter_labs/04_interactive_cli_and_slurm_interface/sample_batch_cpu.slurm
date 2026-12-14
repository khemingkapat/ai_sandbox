#!/usr/bin/env bash
#SBATCH --job-name=sample-batch-cpu
#SBATCH --partition=batch-cpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=2G
#SBATCH --time=00:10:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --error=logs/%x-%j.err

set -euo pipefail

WORKSPACE_DIR="${WORKSPACE:-$PWD}"
SIF_IMAGE="${SIF_IMAGE:-/mnt/storage/common/software/python-gpu.sif}"
SCRIPT_PATH="${WORKSPACE_DIR}/debug_sample.py"
if [ ! -f "${SCRIPT_PATH}" ] && [ -f "${PWD}/debug_sample.py" ]; then
    SCRIPT_PATH="${PWD}/debug_sample.py"
fi
mkdir -p "${WORKSPACE_DIR}/logs"

echo "Starting batch-cpu job ${SLURM_JOB_ID:-local} on $(hostname)"
echo "Workspace: ${WORKSPACE_DIR}"

apptainer exec --bind /mnt/storage:/mnt/storage \
    "${SIF_IMAGE}" \
    python3 "${SCRIPT_PATH}"

echo "Job ${SLURM_JOB_ID:-local} completed."
