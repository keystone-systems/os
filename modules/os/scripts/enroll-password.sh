#!/usr/bin/env bash
# Adds a custom LUKS passphrase and delegates TPM 2.0 enrollment to `keystone-onboard`.
set -euo pipefail

CREDSTORE_DEVICE="@credstoreDevice@"
MIN_LENGTH=12
MAX_LENGTH=64
AUTO_MODE=false
UNLOCK_KEY_FILE=""

while (($#)); do
  case "$1" in
  --auto) AUTO_MODE=true ;;
  --unlock-key-file)
    shift
    UNLOCK_KEY_FILE="${1:?--unlock-key-file requires a path}"
    ;;
  --unlock-key-file=*) UNLOCK_KEY_FILE="${1#--unlock-key-file=}" ;;
  -h | --help)
    cat <<EOF
Usage: sudo keystone-enroll-password [--auto] [--unlock-key-file PATH]

Adds a custom LUKS passphrase (${MIN_LENGTH}-${MAX_LENGTH} chars) to $CREDSTORE_DEVICE
and enrolls TPM 2.0 via \`keystone-onboard\`.
EOF
    exit 0
    ;;
  *)
    echo "[ERROR] Unknown option: $1" >&2
    exit 2
    ;;
  esac
  shift
done

if [[ "$AUTO_MODE" == false ]]; then
  echo "Run \`sudo keystone-enroll-password --auto\` to add a custom LUKS passphrase,"
  echo "or \`sudo keystone-onboard\` for the recommended per-host recovery key flow."
  exit 0
fi

[[ "$(id -u)" -eq 0 ]] || { echo "[ERROR] Requires root (run with sudo)" >&2; exit 1; }
[[ -b "$CREDSTORE_DEVICE" ]] || { echo "[ERROR] LUKS device not found: $CREDSTORE_DEVICE" >&2; exit 3; }

while true; do
  read -rsp "Enter new LUKS password (${MIN_LENGTH}-${MAX_LENGTH} chars): " p1
  echo ""
  if ((${#p1} < MIN_LENGTH || ${#p1} > MAX_LENGTH)); then
    echo "[ERROR] Length must be between ${MIN_LENGTH} and ${MAX_LENGTH} characters." >&2
    continue
  fi
  if [[ "${p1,,}" == "keystone" || "${p1,,}" == "changeme" ]]; then
    echo "[ERROR] Public default passphrases are not allowed." >&2
    continue
  fi
  read -rsp "Confirm password: " p2
  echo ""
  [[ "$p1" == "$p2" ]] && break
  echo "[ERROR] Passwords do not match." >&2
done

tmp_dir="$(mktemp -d /run/keystone-enroll-password.XXXXXX)"
chmod 700 "$tmp_dir"
trap 'rm -rf "$tmp_dir"' EXIT
new_key_file="$tmp_dir/new.key"
(umask 077 && printf '%s' "$p1" >"$new_key_file")
unset p1 p2

add_args=(luksAddKey "$CREDSTORE_DEVICE")
[[ -n "$UNLOCK_KEY_FILE" ]] && add_args+=(--key-file "$UNLOCK_KEY_FILE")
@cryptsetup@ "${add_args[@]}" "$new_key_file"
echo "[OK] Custom LUKS passphrase added."

exec keystone-onboard --re-enroll --non-interactive --unlock-key-file "$new_key_file"
