# Interactive Tutorial Curriculum: AI Sandbox Practical Workloads

Welcome to the AI Sandbox practical curriculum! Each module is a **standalone, end-to-end AI engineering workflow** anchored on the official quickstart documentation of the tools you use in production.

## Curriculum Overview

| Phase | Module | Notebook (`<module>/<module>.ipynb`) | Core Tools & Official Docs | Compute Target |
|---|---|---|---|---|
| **1. Platform Orientation** | M01 | `01_storage_tiers_and_isolation` | POSIX, Storage Tiers | Interactive CPU |
| **1. Platform Orientation** | M02 | `02_containers_and_package_hygiene` | OCI Containers, Apptainer, `pip` | Interactive CPU |
| **2. Interactive Dev** | M03 | `03_interactive_workspaces_portal` | JupyterLab, VS Code, Portal | Interactive CPU |
| **2. Interactive Dev** | M04 | `04_interactive_cli_and_slurm_interface` | Portal Bash, `cProfile`, Slurm | Interactive CPU + Portal |
| **3. Batch Pipelines & Ops** | M05 | `05_batch_cpu_polars_dask_etl` | Polars, Dask, PyArrow | Interactive CPU / `batch-cpu` |
| **3. Batch Pipelines & Ops** | M06 | `06_batch_gpu_training_mlflow` | PyTorch, MLflow | CPU Prototype / `batch-gpu` |
| **3. Batch Pipelines & Ops** | M07 | `07_job_lifecycle_and_troubleshooting` | Slurm Ops, Portal Logs | Portal + Slurm |
| **4. Applied AI & Services** | M08 | `08_central_vllm_qdrant_rag` | Qdrant, LlamaIndex, OpenAI SDK | Interactive CPU + Central vLLM |
| **4. Applied AI & Services** | M09 | `09_peft_qlora_finetuning` | Hugging Face PEFT, QLoRA, MLflow | CPU Prototype / `batch-gpu` |
| **4. Applied AI & Services** | M10 | `10_custom_lora_model_serving` | vLLM OpenAI Server, LoRA | Localhost / `batch-gpu` |

## Storage & Environment Quick Reference

- **Project Workspace (`$WORKSPACE`):** `/mnt/storage/projects/<your_project>` (persistent, read-write, shared with your project team).
- **Curriculum Labs (`$WORKSPACE/labs`):** Read-only shared notebooks. Use **Clone to My Labs** in the Portal to copy a module into `$WORKSPACE/my_labs/` before saving your own edits.
- **Shared Datasets (`/mnt/storage/datasets`):** Read-only benchmark datasets (e.g., `/mnt/storage/datasets/nlp/imdb/train.csv`).
- **Shared Model Cache (`/mnt/storage/models`):** Read-only pre-downloaded Hugging Face and PyTorch weights.
- **Ephemeral Scratch (`/mnt/storage/scratch/$USER`):** Fast shared scratch space (automatically purged after 7 days).
