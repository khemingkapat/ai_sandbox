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
echo "Running QLoRA fine-tuning on $(hostname) with WORKSPACE=$WORKSPACE"

python3 finetune_qlora.py
