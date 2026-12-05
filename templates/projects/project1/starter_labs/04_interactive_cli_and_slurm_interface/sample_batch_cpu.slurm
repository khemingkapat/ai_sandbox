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
mkdir -p "${WORKSPACE_DIR}/logs"

echo "Starting batch-cpu job ${SLURM_JOB_ID:-local} on $(hostname)"
echo "Workspace: ${WORKSPACE_DIR}"

apptainer exec --bind /mnt/storage:/mnt/storage \
    /mnt/storage/containers/python-ml.sif \
    python3 "${WORKSPACE_DIR}/debug_sample.py"

echo "Job ${SLURM_JOB_ID:-local} completed."
