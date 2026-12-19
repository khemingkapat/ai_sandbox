#!/usr/bin/env bash
# scripts/bootstrap-k3s-worker.sh
# Repeatable Proxmox K3s worker onboarding, ai-control authorization, and peer Flannel VXLAN UFW mesh.

set -euo pipefail

CTRL_IP="${CTRL_IP:-10.35.123.50}"
SSH_USER="${SSH_USER:-admin_ai}"
K3S_VERSION="${K3S_VERSION:-v1.36.4+k3s1}"
NFS_EXPORT_PATH="${NFS_EXPORT_PATH:-/srv/shared-storage}"
NFS_MOUNT_POINT="${NFS_MOUNT_POINT:-/mnt/storage}"

usage() {
  cat <<'EOF'
Usage:
  bootstrap-k3s-worker.sh --control-authorize <WORKER_IP>
  bootstrap-k3s-worker.sh --mesh-ufw "<IP1 IP2 ...>"
  bootstrap-k3s-worker.sh --join-worker <WORKER_IP> <HOSTNAME> [--partitions interactive,batch-cpu] [--scrub-clone]
  bootstrap-k3s-worker.sh --help

Modes:
  --control-authorize <WORKER_IP>
      On ai-control (default 10.35.123.50), idempotently add /32 UFW rules
      (6443/tcp, 10250/tcp, 8472/udp, 2049/tcp) and /etc/exports /32 entry
      for /srv/shared-storage, then run exportfs -ra.

  --mesh-ufw "<IP1 IP2 ...>"
      On every listed IP (space- or comma-separated), idempotently open
      8472/udp (Flannel VXLAN) from every other listed /32 IP so cross-node
      worker pod traffic is never dropped.

  --join-worker <WORKER_IP> <HOSTNAME> [--partitions <LIST>] [--scrub-clone]
      Installs nfs-common + libnss-extrausers, mounts NFSv4 /mnt/storage via
      /etc/fstab, verifies findmnt -t nfs4 /mnt/storage and
      /mnt/storage/common/etc/passwd BEFORE starting K3s, optionally scrubs
      cloned VM identity (--scrub-clone), installs k3s-agent (v1.36.4+k3s1)
      using K3S_TOKEN from env, and applies Slinky node labels & annotations.

Environment variables:
  SSH_KEY          Path to SSH private key (uses -i "$SSH_KEY" -o IdentitiesOnly=yes)
  KUBECONFIG       Path to kubeconfig for kubectl label/annotate calls
  K3S_TOKEN        K3s cluster join token (required for --join-worker; never echoed)
  CTRL_IP          Control-plane IP (default: 10.35.123.50)
  SSH_USER         SSH username (default: admin_ai)
  K3S_VERSION      K3s agent version (default: v1.36.4+k3s1)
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

validate_ipv4() {
  local ip="$1"
  if [[ ! "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
    echo "ERROR: Invalid IPv4 address: $ip" >&2
    exit 1
  fi
}

control_authorize() {
  local worker_ip="$1"
  validate_ipv4 "$worker_ip"

  echo "[control-authorize] Authorizing ${worker_ip}/32 on ai-control (${CTRL_IP})..."
  ssh_exec "$CTRL_IP" bash -s -- "$worker_ip" "$NFS_EXPORT_PATH" <<'REMOTE_EOF'
set -euo pipefail
worker_ip="$1"
export_path="$2"

# 1. Idempotent /32 UFW rules on ai-control
sudo -n ufw allow from "${worker_ip}/32" to any port 6443 proto tcp comment "k3s-api-${worker_ip}"
sudo -n ufw allow from "${worker_ip}/32" to any port 10250 proto tcp comment "kubelet-${worker_ip}"
sudo -n ufw allow from "${worker_ip}/32" to any port 8472 proto udp comment "flannel-vxlan-${worker_ip}"
sudo -n ufw allow from "${worker_ip}/32" to any port 2049 proto tcp comment "nfs4-${worker_ip}"

# 2. Idempotent /etc/exports /32 entry
if grep -qE "^${export_path}[[:space:]]+${worker_ip}/32\(" /etc/exports; then
  echo "[ai-control] /etc/exports already authorizes ${worker_ip}/32 for ${export_path}"
else
  # Mirror existing export options if present, otherwise use standard NFSv4 options
  opts="$(awk -v p="$export_path" '$1 == p && $2 ~ /\(/ { sub(/^[^(]*\(/, "", $2); sub(/\).*$/, "", $2); print $2; exit }' /etc/exports || true)"
  if [[ -z "$opts" ]]; then
    opts="rw,sync,no_subtree_check,no_root_squash"
  fi
  echo "${export_path} ${worker_ip}/32(${opts})" | sudo -n tee -a /etc/exports >/dev/null
  echo "[ai-control] Added ${export_path} ${worker_ip}/32(${opts}) to /etc/exports"
fi

sudo -n exportfs -ra
echo "[ai-control] exportfs -ra complete."
REMOTE_EOF
  echo "[control-authorize] Done for ${worker_ip}."
}

mesh_ufw() {
  local raw_ips="$1"
  local normalized="${raw_ips//,/ }"
  local -a ips=()
  local ip
  for ip in $normalized; do
    validate_ipv4 "$ip"
    ips+=("$ip")
  done

  if (( ${#ips[@]} < 2 )); then
    echo "ERROR: --mesh-ufw requires at least 2 IP addresses." >&2
    exit 1
  fi

  echo "[mesh-ufw] Opening 8472/udp (Flannel VXLAN) mesh across ${#ips[@]} nodes: ${ips[*]}"
  local node_ip peer_ip
  for node_ip in "${ips[@]}"; do
    local -a peers=()
    for peer_ip in "${ips[@]}"; do
      if [[ "$peer_ip" != "$node_ip" ]]; then
        peers+=("$peer_ip")
      fi
    done

    echo "[mesh-ufw] Configuring ${node_ip} for ${#peers[@]} peers..."
    ssh_exec "$node_ip" bash -s -- "${peers[@]}" <<'REMOTE_EOF'
set -euo pipefail
for peer_ip in "$@"; do
  sudo -n ufw allow from "${peer_ip}/32" to any port 8472 proto udp comment "flannel-vxlan-mesh" >/dev/null
done
echo "[$(hostname)] Opened 8472/udp for $# peers."
REMOTE_EOF
  done
  echo "[mesh-ufw] Peer Flannel VXLAN mesh complete."
}

join_worker() {
  local worker_ip="$1"
  local hostname="$2"
  local partitions="$3"
  local scrub_clone="$4"

  validate_ipv4 "$worker_ip"
  if [[ -z "$hostname" ]]; then
    echo "ERROR: HOSTNAME must not be empty." >&2
    exit 1
  fi
  if [[ -z "${K3S_TOKEN:-}" ]]; then
    echo "ERROR: K3S_TOKEN environment variable must be set for --join-worker." >&2
    exit 1
  fi

  echo "[join-worker] Bootstrapping ${hostname} (${worker_ip}) with partitions=${partitions} (scrub_clone=${scrub_clone})..."

  # Pass K3S_TOKEN via stdin (never in process args or logs) while passing the script via bash -c.
  local remote_script
  remote_script="$(cat <<'REMOTE_EOF'
set -euo pipefail
worker_ip="$1"
target_hostname="$2"
ctrl_ip="$3"
export_path="$4"
mount_point="$5"
k3s_version="$6"
scrub_clone="$7"

IFS= read -r k3s_token
if [[ -z "$k3s_token" ]]; then
  echo "ERROR: Empty K3S_TOKEN received on worker." >&2
  exit 1
fi

if [[ "$scrub_clone" == "true" ]]; then
  echo "[worker] Scrubbing cloned VM identity -> ${target_hostname}..."
  sudo -n hostnamectl set-hostname "$target_hostname"
  if grep -qE '^127\.0\.1\.1[[:space:]]' /etc/hosts; then
    sudo -n sed -i -E "s|^127\.0\.1\.1[[:space:]].*|127.0.1.1 ${target_hostname}|" /etc/hosts
  else
    echo "127.0.1.1 ${target_hostname}" | sudo -n tee -a /etc/hosts >/dev/null
  fi
  sudo -n truncate -s 0 /etc/machine-id
  sudo -n rm -f /var/lib/dbus/machine-id
  sudo -n systemd-machine-id-setup
  sudo -n rm -rf /etc/rancher
fi

echo "[worker] Installing nfs-common and libnss-extrausers..."
sudo -n apt-get update -qq
sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-common libnss-extrausers

echo "[worker] Configuring NFSv4 mount ${ctrl_ip}:${export_path} -> ${mount_point}..."
sudo -n mkdir -p "$mount_point"
fstab_entry="${ctrl_ip}:${export_path} ${mount_point} nfs4 _netdev,nfsvers=4 0 0"
if ! grep -qE "^${ctrl_ip}:${export_path}[[:space:]]+${mount_point}[[:space:]]" /etc/fstab; then
  echo "$fstab_entry" | sudo -n tee -a /etc/fstab >/dev/null
fi

if ! findmnt -t nfs4 "$mount_point" >/dev/null 2>&1; then
  sudo -n mount "$mount_point"
fi

echo "[worker] Verifying NFSv4 mount and extrausers passwd BEFORE starting K3s..."
findmnt -t nfs4 "$mount_point" >/dev/null
if [[ ! -r "${mount_point}/common/etc/passwd" ]]; then
  echo "ERROR: ${mount_point}/common/etc/passwd is missing or unreadable!" >&2
  exit 1
fi
echo "[worker] NFSv4 mount and ${mount_point}/common/etc/passwd verified."

if systemctl is-active --quiet k3s-agent 2>/dev/null; then
  echo "[worker] k3s-agent is already active; skipping reinstall."
else
  echo "[worker] Installing k3s-agent (${k3s_version})..."
  curl -sfL https://get.k3s.io | \
    INSTALL_K3S_VERSION="$k3s_version" \
    K3S_URL="https://${ctrl_ip}:6443" \
    K3S_TOKEN="$k3s_token" \
    K3S_NODE_NAME="$target_hostname" \
    sudo -n -E sh -s - agent --node-ip="$worker_ip"
fi
REMOTE_EOF
)"
  printf '%s\n' "$K3S_TOKEN" | ssh_exec "$worker_ip" bash -c "$(printf '%q' "$remote_script")" _ \
    "$worker_ip" "$hostname" "$CTRL_IP" "$NFS_EXPORT_PATH" "$NFS_MOUNT_POINT" "$K3S_VERSION" "$scrub_clone"

  echo "[join-worker] Waiting for node ${hostname} to register in Kubernetes..."
  local attempt
  for attempt in $(seq 1 30); do
    if kubectl get node "$hostname" >/dev/null 2>&1; then
      break
    fi
    if (( attempt == 30 )); then
      echo "ERROR: Timed out waiting for node ${hostname} to appear in kubectl." >&2
      exit 1
    fi
    sleep 2
  done

  echo "[join-worker] Applying Slinky labels and partition annotation to ${hostname}..."
  kubectl label node "$hostname" \
    workload-role=cpu-compute \
    scheduler.slinky.slurm.net/external-node=true \
    --overwrite
  kubectl annotate node "$hostname" \
    "scheduler.slinky.slurm.net/external-node-partitions=${partitions}" \
    --overwrite

  echo "[join-worker] ${hostname} (${worker_ip}) joined and labeled cleanly."
}

main() {
  if (( $# == 0 )); then
    usage
    exit 1
  fi

  build_ssh_opts

  local mode="$1"
  shift

  case "$mode" in
    -h|--help)
      usage
      exit 0
      ;;
    --control-authorize)
      if (( $# != 1 )); then
        echo "ERROR: --control-authorize requires exactly 1 argument: <WORKER_IP>" >&2
        exit 1
      fi
      control_authorize "$1"
      ;;
    --mesh-ufw)
      if (( $# != 1 )); then
        echo "ERROR: --mesh-ufw requires exactly 1 argument: \"<IP1 IP2 ...>\"" >&2
        exit 1
      fi
      mesh_ufw "$1"
      ;;
    --join-worker)
      if (( $# < 2 )); then
        echo "ERROR: --join-worker requires <WORKER_IP> <HOSTNAME>" >&2
        exit 1
      fi
      local worker_ip="$1"
      local hostname="$2"
      shift 2
      local partitions="interactive,batch-cpu"
      local scrub_clone="false"
      while (( $# > 0 )); do
        case "$1" in
          --partitions)
            if (( $# < 2 )); then
              echo "ERROR: --partitions requires a value" >&2
              exit 1
            fi
            partitions="$2"
            shift 2
            ;;
          --scrub-clone)
            scrub_clone="true"
            shift
            ;;
          *)
            echo "ERROR: Unknown option for --join-worker: $1" >&2
            exit 1
            ;;
        esac
      done
      join_worker "$worker_ip" "$hostname" "$partitions" "$scrub_clone"
      ;;
    *)
      echo "ERROR: Unknown mode: $mode" >&2
      usage
      exit 1
      ;;
  esac
}

main "$@"
