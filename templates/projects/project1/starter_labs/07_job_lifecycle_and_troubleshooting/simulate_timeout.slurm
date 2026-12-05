#!/usr/bin/env bash
#SBATCH --job-name=sim-timeout
#SBATCH --partition=batch-cpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=256M
#SBATCH --time=00:00:10
#SBATCH --output=logs/%x-%j.out
#SBATCH --error=logs/%x-%j.err

# Intentional TIMEOUT demonstration:
# Requests a 10-second walltime (--time=00:00:10) and sleeps for 60 seconds.
# Slurm will terminate the job with state TIMEOUT.

set -euo pipefail
mkdir -p logs

echo "Starting intentional TIMEOUT test (walltime limit: 10s)..."
sleep 60
echo "This line will never be reached."
