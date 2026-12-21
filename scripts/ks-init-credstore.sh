#!/usr/bin/env bash
set -euo pipefail

POOL=""
DATASET="crypt"
APPLY=0
ENROLL_TPM2=1
ENROLL_RECOVERY=1
ENROLL_FIDO2=0
TPM2_PCRS="1,7"

usage() {
  cat <<'EOF'
Usage: ks-init-credstore.sh --pool POOL [--dataset NAME] [--dry-run | --apply]
                           [--no-tpm2] [--no-recovery-key] [--enroll-fido2]
                           [--tpm2-pcrs PCRS]

Create POOL/credstore (100 MiB LUKS2 + ext4 zvol) and POOL/NAME (default
crypt), an encrypted ZFS filesystem keyed from that credstore. NAME is
a direct child of POOL. Existing datasets are refused. If initialization
fails after creating a dataset, inspect it before retrying.

Dry run is the default. Apply requires root and interactive enrollment.
Recovery and TPM2 enrollment (PCRs 1,7) are enabled by default.
Configure the host unlock service to mount the credstore at /run/POOL-credstore.
EOF
}

while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --dry-run) APPLY=0 ;;
    --apply) APPLY=1 ;;
    --no-tpm2) ENROLL_TPM2=0 ;;
    --no-recovery-key) ENROLL_RECOVERY=0 ;;
    --enroll-fido2) ENROLL_FIDO2=1 ;;
    --pool|--dataset|--tpm2-pcrs)
      if [[ -z "${2:-}" || "$2" == -* ]]; then
        echo "error: $1 requires a value" >&2
        exit 2
      fi
      case "$1" in
        --pool) POOL="$2" ;;
        --dataset) DATASET="$2" ;;
        --tpm2-pcrs) TPM2_PCRS="$2" ;;
      esac
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

if [[ ! "$POOL" =~ ^[a-zA-Z][a-zA-Z0-9_.-]*$ ||
      ! "$DATASET" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ||
      "$DATASET" == credstore ]]; then
  echo "error: supply a pool name and a dataset child name distinct from credstore" >&2
  exit 2
fi

CREDSTORE_DS="$POOL/credstore"
CREDSTORE_DEV="/dev/zvol/$CREDSTORE_DS"
CRYPT_DS="$POOL/$DATASET"
KEY_NAME="zfs-$POOL-$DATASET.key"
RUNTIME_KEY="/run/$POOL-credstore/$KEY_NAME"

if ! zpool list -H -o name "$POOL" >/dev/null 2>&1; then
  echo "error: ZFS pool '$POOL' is not imported on this host." >&2
  exit 1
fi

if zfs list -H -o name "$CREDSTORE_DS" >/dev/null 2>&1; then
  echo "error: $CREDSTORE_DS already exists; refusing to overwrite existing credstore." >&2
  exit 1
fi

if zfs list -H -o name "$CRYPT_DS" >/dev/null 2>&1; then
  echo "error: $CRYPT_DS already exists; refusing to recreate existing dataset." >&2
  exit 1
fi

if [[ "$APPLY" -eq 0 ]]; then
  echo "Planned actions on $(hostname):"
  echo "  1. zfs create -V 100M -o com.sun:auto-snapshot=false $CREDSTORE_DS"
  echo "  2. cryptsetup luksFormat --type luks2 --label keystone-creds $CREDSTORE_DEV"
  if [[ "$ENROLL_RECOVERY" -eq 1 ]]; then
    echo "  3. systemd-cryptenroll --recovery-key $CREDSTORE_DEV"
  fi
  if [[ "$ENROLL_TPM2" -eq 1 ]]; then
    echo "  4. systemd-cryptenroll --tpm2-device=auto --tpm2-pcrs=$TPM2_PCRS $CREDSTORE_DEV"
  fi
  if [[ "$ENROLL_FIDO2" -eq 1 ]]; then
    echo "  5. systemd-cryptenroll --fido2-device=auto $CREDSTORE_DEV"
  fi
  echo "  6. Open LUKS volume, format ext4, generate 32-byte raw key at $KEY_NAME"
  echo "  7. zfs create -o encryption=aes-256-gcm -o keyformat=raw -o keylocation=file://$RUNTIME_KEY -o mountpoint=none -o atime=off -o compression=lz4 $CRYPT_DS"
  echo "  8. Unmount the credstore filesystem and close the LUKS mapping"
  echo "Re-run with sudo and --apply to execute."
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "error: --apply must be run as root." >&2
  exit 1
fi

MOUNT_DIR=$(mktemp -d /run/ks-credstore.XXXXXXXX)
MAPPER="${MOUNT_DIR##*/}"
KEY_FILE="$MOUNT_DIR/$KEY_NAME"

cleanup() {
  local status="$?"
  if mountpoint -q "$MOUNT_DIR" && ! umount "$MOUNT_DIR"; then
    echo "error: unmount $MOUNT_DIR before closing $MAPPER" >&2
    exit 1
  fi
  if [[ -e "/dev/mapper/$MAPPER" ]] && ! cryptsetup close "$MAPPER"; then
    echo "error: could not close $MAPPER" >&2
    status=1
  fi
  rmdir "$MOUNT_DIR" || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "[1/7] Creating 100M zvol $CREDSTORE_DS..."
zfs create -V 100M -o com.sun:auto-snapshot=false "$CREDSTORE_DS"

udevadm settle --timeout=15 || true
for ((attempt = 0; attempt < 30; attempt++)); do
  [[ -b "$CREDSTORE_DEV" ]] && break
  sleep 0.5
done
if [[ ! -b "$CREDSTORE_DEV" ]]; then
  echo "error: timed out waiting for $CREDSTORE_DEV" >&2
  exit 1
fi

echo "[2/7] Formatting $CREDSTORE_DEV as LUKS2 (enter strong passphrase for Slot 0)..."
cryptsetup luksFormat --type luks2 --label keystone-creds "$CREDSTORE_DEV"

if [[ "$ENROLL_RECOVERY" -eq 1 ]]; then
  echo "[3/7] Enrolling recovery key (save this in your password manager!)..."
  systemd-cryptenroll --recovery-key "$CREDSTORE_DEV"
fi

if [[ "$ENROLL_TPM2" -eq 1 ]]; then
  echo "[4/7] Enrolling TPM2 slot (PCRs $TPM2_PCRS) for unattended boot..."
  systemd-cryptenroll --tpm2-device=auto --tpm2-pcrs="$TPM2_PCRS" "$CREDSTORE_DEV"
fi

if [[ "$ENROLL_FIDO2" -eq 1 ]]; then
  echo "[5/7] Enrolling FIDO2 YubiKey slot..."
  systemd-cryptenroll --fido2-device=auto "$CREDSTORE_DEV"
fi

echo "[6/7] Formatting ext4 inside $CREDSTORE_DS and generating 32-byte raw ZFS key..."
if [[ "$ENROLL_TPM2" -eq 1 ]]; then
  systemd-cryptsetup attach "$MAPPER" "$CREDSTORE_DEV" none tpm2-device=auto,headless=true \
    || systemd-cryptsetup attach "$MAPPER" "$CREDSTORE_DEV" none tries=3
else
  systemd-cryptsetup attach "$MAPPER" "$CREDSTORE_DEV" none tries=3
fi

mkfs.ext4 -q -L keystone-creds "/dev/mapper/$MAPPER"
mount -t ext4 -o nosuid,nodev,noexec "/dev/mapper/$MAPPER" "$MOUNT_DIR"

umask 0377
dd if=/dev/urandom of="$KEY_FILE" bs=32 count=1 status=none
chmod 0400 "$KEY_FILE"
sync

echo "[7/7] Creating encrypted ZFS dataset $CRYPT_DS..."
zfs create \
  -o encryption=aes-256-gcm \
  -o keyformat=raw \
  -o "keylocation=file://$KEY_FILE" \
  -o mountpoint=none \
  -o atime=off \
  -o compression=lz4 \
  "$CRYPT_DS"

# Persist the runtime path used by the deployment unlock service.
zfs set "keylocation=file://$RUNTIME_KEY" "$CRYPT_DS"

echo ""
echo "Success! Enrolled LUKS2 slots on $CREDSTORE_DEV:"
cryptsetup luksDump "$CREDSTORE_DEV" | grep -E '^(Keyslots:|  [0-9]+: luks2|Tokens:|  [0-9]+: systemd-)' || true
echo ""
echo "Dataset state:"
zfs list -o name,encryption,keystatus,keylocation,mountpoint "$CRYPT_DS"
echo ""
echo "You can enroll additional YubiKeys anytime with:"
echo "  sudo systemd-cryptenroll --fido2-device=auto $CREDSTORE_DEV"
echo "Configure the host unlock service to load the key from $RUNTIME_KEY."
