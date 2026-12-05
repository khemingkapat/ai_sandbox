#!/usr/bin/env bash
#SBATCH --job-name=imdb-etl-cpu
#SBATCH --partition=batch-cpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=4G
#SBATCH --time=00:15:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --error=logs/%x-%j.err

set -euo pipefail

mkdir -p logs

echo "=== Job Info ==="
echo "Job ID      : ${SLURM_JOB_ID:-local}"
echo "Node        : $(hostname)"
echo "Partition   : ${SLURM_JOB_PARTITION:-batch-cpu}"
echo "CPUs        : ${SLURM_CPUS_PER_TASK:-4}"
echo "Workspace   : ${WORKSPACE:-$PWD}"

python3 etl_imdb.py
