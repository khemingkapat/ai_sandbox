#!/usr/bin/env bash
# scripts/transfer-images-proxmox.sh
# Streams locally built Docker images into K3s containerd (k8s.io namespace)
# over SSH without requiring an external container registry.
# Supports --stage-local (root:root 0700 NFS staging on ai-control + parallel LAN import),
# --portal-only (fast hpc-portal:local push), and backward-compatible default mode.

set -euo pipefail

CTRL_IP="${CTRL_IP:-10.35.123.50}"
WORKER_IPS="${WORKER_IPS:-10.35.123.51}"
GPU02_IP="${GPU02_IP:-10.35.123.41}"
SSH_USER="${SSH_USER:-admin_ai}"
MIN_FREE_GB="${MIN_FREE_GB:-20}"

STAGE_DIR=""

usage() {
  cat <<'EOF'
Usage:
  transfer-images-proxmox.sh [--help]
  transfer-images-proxmox.sh --portal-only
  transfer-images-proxmox.sh --stage-local --targets <IP1,IP2,...>

Modes:
  (default)
      Streams control-plane images to ai-control (CTRL_IP), worker images to
      WORKER_IPS (space- or comma-separated, default 10.35.123.51), and
      slurmd-custom:latest ONLY to GPU02_IP (10.35.123.41).

  --portal-only
      Fast-pushes only hpc-portal:local to ai-control (10.35.123.50).

  --stage-local --targets <IP1,IP2,...>
      1. Checks free space on /mnt/storage on ai-control (>= MIN_FREE_GB).
      2. Creates a root:root 0700 temp dir /mnt/storage/common/.image-sync-XXXXXX
         on ai-control with an EXIT cleanup trap (never uses /mnt/storage/scratch/).
      3. Streams local Docker images (slurmd-custom:latest, interactive-jupyter:latest,
         interactive-codeserver:latest, interactive-bash:latest, plus localhost:5000/*
         aliases if present locally) ONCE into that 0700 staging dir.
      4. Imports them in parallel via LAN on every target worker (skipping
         interactive-jupyter on 10.35.123.41).
      5. Removes the staging dir on exit.

Environment variables:
  SSH_KEY       Path to SSH private key (uses -i "$SSH_KEY" -o IdentitiesOnly=yes)
  CTRL_IP       Control-plane IP (default: 10.35.123.50)
  WORKER_IPS    Default-mode worker IPs (default: 10.35.123.51)
  GPU02_IP      Compute GPU node IP (default: 10.35.123.41)
  SSH_USER      SSH username (default: admin_ai)
  MIN_FREE_GB   Minimum free GiB required on /mnt/storage for --stage-local (default: 20)
EOF
}

build_ssh_opts() {
  SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10)
  if [[ -n "${SSH_KEY:-}" ]]; then
    SSH_OPTS+=(-i "$SSH_KEY" -o IdentitiesOnly=yes)
  fi
}

ssh_exec() {
  local target_ip="$1"
  shift
  ssh "${SSH_OPTS[@]}" "${SSH_USER}@${target_ip}" "$@"
}

cleanup_stage_dir() {
  if [[ -n "${STAGE_DIR:-}" ]]; then
    echo "🧹 Cleaning up staging directory ${STAGE_DIR} on ${CTRL_IP}..."
    ssh_exec "$CTRL_IP" "sudo -n rm -rf '${STAGE_DIR}'" || true
    STAGE_DIR=""
  fi
}

stream_image() {
  local image="$1"
  local target_ip="$2"
  echo "📦 Streaming ${image} -> ${target_ip}..."
  docker save "$image" | ssh_exec "$target_ip" "sudo -n k3s ctr -n k8s.io images import -"
}

run_portal_only() {
  echo "============================================================"
  echo "🚀 Fast Portal Image Push -> ai-control (${CTRL_IP})"
  echo "============================================================"
  stream_image "hpc-portal:local" "$CTRL_IP"
  echo "✅ hpc-portal:local imported into ${CTRL_IP} K3s containerd!"
}

run_stage_local() {
  local raw_targets="$1"
  local normalized="${raw_targets//,/ }"
  local -a targets=()
  local ip
  for ip in $normalized; do
    targets+=("$ip")
  done

  if (( ${#targets[@]} == 0 )); then
    echo "ERROR: --stage-local requires --targets <IP1,IP2,...>" >&2
    exit 1
  fi

  echo "============================================================"
  echo "🚀 Secure Root-Only NFS Staging & Parallel LAN Image Sync"
  echo "============================================================"
  echo "Staging Host: ${SSH_USER}@${CTRL_IP}"
  echo "Target Nodes: ${targets[*]}"
  echo ""

  # 1. Pre-check free space on /mnt/storage
  local avail_gb
  avail_gb="$(ssh_exec "$CTRL_IP" "df -BG --output=avail /mnt/storage | tail -n1 | tr -dc '0-9'")"
  if [[ -z "$avail_gb" ]] || (( avail_gb < MIN_FREE_GB )); then
    echo "ERROR: Insufficient free space on /mnt/storage on ${CTRL_IP}: ${avail_gb:-0}G available (< ${MIN_FREE_GB}G required)." >&2
    exit 1
  fi
  echo "✅ Free space check passed: ${avail_gb}G available on /mnt/storage (>= ${MIN_FREE_GB}G)."

  # 2. Create root:root 0700 staging dir under /mnt/storage/common/ (NEVER /mnt/storage/scratch/)
  trap cleanup_stage_dir EXIT
  STAGE_DIR="$(ssh_exec "$CTRL_IP" "d=\$(sudo -n mktemp -d /mnt/storage/common/.image-sync-XXXXXX) && sudo -n chown root:root \"\$d\" && sudo -n chmod 0700 \"\$d\" && printf '%s\n' \"\$d\"")"
  if [[ -z "$STAGE_DIR" || "$STAGE_DIR" != /mnt/storage/common/.image-sync-* ]]; then
    echo "ERROR: Failed to create secure staging directory under /mnt/storage/common/." >&2
    exit 1
  fi
  echo "🔒 Created root:root 0700 staging dir: ${STAGE_DIR}"

  # 3. Stream local Docker images ONCE into the 0700 staging dir
  local -a base_images=(
    "slurmd-custom:latest"
    "interactive-jupyter:latest"
    "interactive-codeserver:latest"
    "interactive-bash:latest"
  )
  local -a staged_tars=()
  local img tar_name
  for img in "${base_images[@]}"; do
    if ! docker image inspect "$img" >/dev/null 2>&1; then
      echo "⚠️  Local Docker image '${img}' not found; skipping."
      continue
    fi

    local -a save_refs=("$img")
    if docker image inspect "localhost:5000/${img}" >/dev/null 2>&1; then
      save_refs+=("localhost:5000/${img}")
    fi

    tar_name="${img//[:\/]/_}.tar"
    echo "📦 Staging ${save_refs[*]} -> ${STAGE_DIR}/${tar_name}..."
    docker save "${save_refs[@]}" | ssh_exec "$CTRL_IP" "sudo -n sh -c 'cat > \"${STAGE_DIR}/${tar_name}\" && chmod 0600 \"${STAGE_DIR}/${tar_name}\"'"
    staged_tars+=("${tar_name}")
  done

  if (( ${#staged_tars[@]} == 0 )); then
    echo "ERROR: No local Docker images were found to stage." >&2
    exit 1
  fi

  # 4. Import in parallel via LAN on every target worker
  echo ""
  echo "⚡ Importing ${#staged_tars[@]} staged tarballs in parallel across ${#targets[@]} targets..."
  local -a pids=()
  local target
  for target in "${targets[@]}"; do
    (
      for tar_name in "${staged_tars[@]}"; do
        # Hard boundary: NEVER push interactive-jupyter to GPU02 (10.35.123.41)
        if [[ "$target" == "$GPU02_IP" && "$tar_name" == interactive-jupyter* ]]; then
          echo "⏭️  [${target}] Skipping ${tar_name} on GPU02 (${GPU02_IP})."
          continue
        fi
        echo "📥 [${target}] Importing ${tar_name}..."
        ssh_exec "$target" "sudo -n k3s ctr -n k8s.io images import '${STAGE_DIR}/${tar_name}'"
      done
      echo "✅ [${target}] All imports complete."
    ) &
    pids+=("$!")
  done

  local failed=0
  local pid
  for pid in "${pids[@]}"; do
    if ! wait "$pid"; then
      failed=1
    fi
  done

  if (( failed != 0 )); then
    echo "ERROR: One or more target worker imports failed." >&2
    exit 1
  fi

  echo ""
  echo "✅ Secure staged image sync complete across: ${targets[*]}"
}

run_default_mode() {
  local normalized_workers="${WORKER_IPS//,/ }"
  local -a workers=()
  local ip
  for ip in $normalized_workers; do
    workers+=("$ip")
  done

  echo "============================================================"
  echo "🚀 Slinky Image Side-Loader for Proxmox K3s"
  echo "============================================================"
  echo "Target Control Plane: ${SSH_USER}@${CTRL_IP}"
  echo "Target Worker Nodes:  ${workers[*]}"
  echo "Target GPU02 Node:    ${SSH_USER}@${GPU02_IP}"
  echo ""

  stream_image "slurmctld-custom:latest" "$CTRL_IP"
  stream_image "slurmrestd-custom:latest" "$CTRL_IP"
  stream_image "hpc-portal:local" "$CTRL_IP"

  for ip in "${workers[@]}"; do
    stream_image "slurmd-custom:latest" "$ip"
    if [[ "$ip" != "$GPU02_IP" ]]; then
      stream_image "interactive-jupyter:latest" "$ip"
    fi
  done

  # Compute GPU node only: skip interactive-jupyter to save root disk
  stream_image "slurmd-custom:latest" "$GPU02_IP"

  echo ""
  echo "✅ All custom images successfully imported into K3s containerd!"
}

main() {
  build_ssh_opts

  local mode="default"
  local targets=""

  while (( $# > 0 )); do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --portal-only)
        mode="portal-only"
        shift
        ;;
      --stage-local)
        mode="stage-local"
        shift
        ;;
      --targets)
        if (( $# < 2 )); then
          echo "ERROR: --targets requires a comma-separated list of IPs" >&2
          exit 1
        fi
        targets="$2"
        shift 2
        ;;
      *)
        echo "ERROR: Unknown argument: $1" >&2
        usage
        exit 1
        ;;
    esac
  done

  case "$mode" in
    portal-only)
      run_portal_only
      ;;
    stage-local)
      run_stage_local "$targets"
      ;;
    default)
      run_default_mode
      ;;
  esac
}

main "$@"
