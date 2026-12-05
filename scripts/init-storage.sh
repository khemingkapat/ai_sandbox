#!/bin/bash
# scripts/init-storage.sh
# Initializes the unified directory hierarchy and sets up POSIX permissions for multi-tenant isolation.
# Implements the WP3-1-7 specification from docs/CENTRAL_STORAGE.md.

set -e

STORAGE_ROOT="${STORAGE_ROOT:-/mnt/storage}"
if [ ! -d "$STORAGE_ROOT" ] && [ -d "$(pwd)/storage" ]; then
    STORAGE_ROOT="$(pwd)/storage"
fi

echo "📂 Initializing storage layout under $STORAGE_ROOT..."

# 1. Base Shared Infrastructure
mkdir -p "$STORAGE_ROOT/common/etc"
mkdir -p "$STORAGE_ROOT/common/software"
mkdir -p "$STORAGE_ROOT/registry"

# 2. Central Read-Only Models Hub
mkdir -p "$STORAGE_ROOT/models/huggingface/hub"
mkdir -p "$STORAGE_ROOT/models/torch"
mkdir -p "$STORAGE_ROOT/models/ollama"

# 3. Central Read-Only Curated Datasets
mkdir -p "$STORAGE_ROOT/datasets/kaggle/competitions"
mkdir -p "$STORAGE_ROOT/datasets/kaggle/public"
mkdir -p "$STORAGE_ROOT/datasets/vision"
mkdir -p "$STORAGE_ROOT/datasets/nlp"

# 4. Ephemeral Scratch Space & Central Read-Only Curriculum Labs
mkdir -p "$STORAGE_ROOT/scratch"
mkdir -p "$STORAGE_ROOT/labs"

# 5. Multi-Tenant Student Private Workspaces
mkdir -p "$STORAGE_ROOT/projects/project1/.cache/huggingface"
mkdir -p "$STORAGE_ROOT/projects/project1/.cache/kagglehub"
mkdir -p "$STORAGE_ROOT/projects/project1/.kaggle"
mkdir -p "$STORAGE_ROOT/projects/project2/.cache/huggingface"
mkdir -p "$STORAGE_ROOT/projects/project2/.cache/kagglehub"
mkdir -p "$STORAGE_ROOT/projects/project3/.cache/huggingface"
mkdir -p "$STORAGE_ROOT/projects/project3/.cache/kagglehub"
mkdir -p "$STORAGE_ROOT/projects/project3/.kaggle"

# 6. Central Services Storage (MLflow)
mkdir -p "$STORAGE_ROOT/mlflow/postgres"
mkdir -p "$STORAGE_ROOT/mlflow/artifacts"

# Seed starter project templates and central curriculum labs if available
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_DIR="$SCRIPT_DIR/../templates/projects/project1"
if [ -d "$TEMPLATE_DIR" ]; then
    cp -rn "$TEMPLATE_DIR"/* "$STORAGE_ROOT/projects/project1/" 2>/dev/null || cp -r "$TEMPLATE_DIR"/* "$STORAGE_ROOT/projects/project1/" 2>/dev/null || true
    if [ -d "$TEMPLATE_DIR/starter_labs" ]; then
        # Place each starter lab module folder under /mnt/storage/labs/<stem>/
        # so JupyterLab opens an isolated folder per lab and cloning includes sibling scripts.
        for mod_dir in "$TEMPLATE_DIR/starter_labs"/*/; do
            [ -d "$mod_dir" ] || continue
            stem="$(basename "$mod_dir")"
            mkdir -p "$STORAGE_ROOT/labs/$stem"
            cp -rn "$mod_dir"/. "$STORAGE_ROOT/labs/$stem/" 2>/dev/null || cp -r "$mod_dir"/. "$STORAGE_ROOT/labs/$stem/" 2>/dev/null || true
        done
        # Fallback for any standalone flat notebooks
        for nb in "$TEMPLATE_DIR/starter_labs"/*.ipynb; do
            [ -f "$nb" ] || continue
            stem="$(basename "$nb" .ipynb)"
            mkdir -p "$STORAGE_ROOT/labs/$stem"
            cp -n "$nb" "$STORAGE_ROOT/labs/$stem/" 2>/dev/null || cp "$nb" "$STORAGE_ROOT/labs/$stem/" 2>/dev/null || true
        done
    fi
fi

echo "🔐 Setting permissions and ownership boundaries..."

# Root owned shared infrastructure (755)
chown -R 0:0 "$STORAGE_ROOT/common" "$STORAGE_ROOT/models" "$STORAGE_ROOT/datasets" "$STORAGE_ROOT/registry"
chmod 755 "$STORAGE_ROOT/common" "$STORAGE_ROOT/common/etc" "$STORAGE_ROOT/common/software"
chmod 755 "$STORAGE_ROOT/models" "$STORAGE_ROOT/models/huggingface" "$STORAGE_ROOT/models/huggingface/hub" "$STORAGE_ROOT/models/torch" "$STORAGE_ROOT/models/ollama"
chmod 755 "$STORAGE_ROOT/datasets" "$STORAGE_ROOT/datasets/kaggle" "$STORAGE_ROOT/datasets/kaggle/competitions" "$STORAGE_ROOT/datasets/kaggle/public" "$STORAGE_ROOT/datasets/vision" "$STORAGE_ROOT/datasets/nlp"
chmod 755 "$STORAGE_ROOT/registry"

# Ephemeral Scratch with POSIX Sticky Bit (1777)
chown 0:0 "$STORAGE_ROOT/scratch"
chmod 1777 "$STORAGE_ROOT/scratch"

# Central Curriculum Labs (0:2999, setgid 2775 for staff RW / student RO via K8s VolumeMount)
chown -R 0:2999 "$STORAGE_ROOT/labs"
find "$STORAGE_ROOT/labs" -type d -exec chmod 2775 {} +
find "$STORAGE_ROOT/labs" -type f -exec chmod 0664 {} +

# Collaborative student project directories (2770, setgid)
# project1 -> Owner 1001:2001 (user1, user2)
chown -R 1001:2001 "$STORAGE_ROOT/projects/project1"
chmod 2770 "$STORAGE_ROOT/projects/project1"

# project2 -> Owner 1002:2002 (user2, user3)
chown -R 1002:2002 "$STORAGE_ROOT/projects/project2"
chmod 2770 "$STORAGE_ROOT/projects/project2"

# project3 -> Owner 1004:2003 (user4)
chown -R 1004:2003 "$STORAGE_ROOT/projects/project3"
chmod 2770 "$STORAGE_ROOT/projects/project3"

# MLflow Central Service Storage
# Postgres: Directory permissions for container pgdata creation over NFS4
chmod 777 "$STORAGE_ROOT/mlflow/postgres"
# Artifacts: World-writable directory for proxied tracking server streaming
chown -R 0:0 "$STORAGE_ROOT/mlflow/artifacts"
chmod 777 "$STORAGE_ROOT/mlflow/artifacts"

echo "✅ Storage initialization complete under $STORAGE_ROOT."
