#!/usr/bin/env bash
#SBATCH --job-name=sim-oom
#SBATCH --partition=batch-cpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=256M
#SBATCH --time=00:02:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --error=logs/%x-%j.err

# Intentional OOM demonstration:
# Requests only 256M (--mem=256M) and then allocates ~1 GiB in Python.
# Slurm cgroups will terminate the process with OUT_OF_MEMORY (exit code 137 / SIGKILL).

set -euo pipefail
mkdir -p logs

echo "Starting intentional OOM test (cgroup limit: 256M)..."
python3 -c "
chunks = []
for i in range(16):
    chunks.append(bytearray(64 * 1024 * 1024))  # 64 MiB per step -> 1 GiB total
    print(f'Allocated {(i + 1) * 64} MiB', flush=True)
"
