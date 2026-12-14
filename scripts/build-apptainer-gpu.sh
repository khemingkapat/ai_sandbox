#!/usr/bin/env bash
set -euo pipefail

# Build Apptainer GPU .sif images (python-gpu.sif and vllm-gpu.sif) into
# /mnt/storage/common/software/ (or APPTAINER_TARGET_DIR).
# Idempotent: skips existing .sif files unless --force is passed.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DEF_DIR="${REPO_ROOT}/images/apptainer"
TARGET_DIR="${APPTAINER_TARGET_DIR:-/mnt/storage/common/software}"
FORCE_BUILD=false

for arg in "$@"; do
    case "$arg" in
        --force)
            FORCE_BUILD=true
            ;;
        -h|--help)
            echo "Usage: $0 [--force]"
            echo "Builds python-gpu.sif and vllm-gpu.sif into \$APPTAINER_TARGET_DIR (default: /mnt/storage/common/software)."
            exit 0
            ;;
        *)
            echo "Unknown argument: $arg" >&2
            exit 1
            ;;
    esac
done

if ! command -v apptainer >/dev/null 2>&1; then
    echo "ERROR: apptainer CLI not found in PATH." >&2
    exit 1
fi

mkdir -p "${TARGET_DIR}"

build_sif() {
    local name="$1"
    local def_file="${DEF_DIR}/${name}.def"
    local sif_file="${TARGET_DIR}/${name}.sif"

    if [ ! -f "${def_file}" ]; then
        echo "ERROR: definition file not found: ${def_file}" >&2
        exit 1
    fi

    if [ -f "${sif_file}" ] && [ "${FORCE_BUILD}" = false ]; then
        echo "[skip] ${sif_file} already exists (pass --force to rebuild)."
        return 0
    fi

    local tmp_sif="${TARGET_DIR}/.${name}.sif.tmp.$$"

    echo "[build] Building ${sif_file} from ${def_file}..."
    apptainer build --force "${tmp_sif}" "${def_file}" || { rm -f "${tmp_sif}"; exit 1; }
    chmod 0644 "${tmp_sif}"
    mv -f "${tmp_sif}" "${sif_file}" || { rm -f "${tmp_sif}"; exit 1; }
    echo "[done] Built ${sif_file}"
}

build_sif "python-gpu"
build_sif "vllm-gpu"
