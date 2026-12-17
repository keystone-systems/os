#!/usr/bin/env bash
# Keystone TPM Enrollment: Standalone TPM Enrollment
# For advanced users who have already configured recovery credentials manually

set -euo pipefail

# Configuration (substituted by NixOS module)
CREDSTORE_DEVICE="@credstoreDevice@"
TPM_PCRS="@tpmPCRs@"

# Parse arguments
AUTO_MODE=false
WITH_PIN=false
ALLOW_PIN_DOWNGRADE=false
WIPE_SLOT="empty"
while [ $# -gt 0 ]; do
    case "$1" in
        --auto)
            AUTO_MODE=true
            ;;
        --pin)
            WITH_PIN=true
            ;;
        --allow-pin-downgrade)
            ALLOW_PIN_DOWNGRADE=true
            ;;
        --re-enroll|--wipe-slot=tpm2)
            WIPE_SLOT="tpm2"
            ;;
        --pcrs)
            shift
            if [ $# -eq 0 ] || [ -z "$1" ]; then
                echo "[ERROR] --pcrs requires a PCR specification (e.g. 1+7 or 0+1+2+7)" >&2
                exit 1
            fi
            TPM_PCRS="$1"
            ;;
        --pcrs=*)
            TPM_PCRS="${1#--pcrs=}"
            if [ -z "$TPM_PCRS" ]; then
                echo "[ERROR] --pcrs requires a PCR specification (e.g. 1+7 or 0+1+2+7)" >&2
                exit 1
            fi
            ;;
        --device)
            shift
            if [ $# -eq 0 ] || [ -z "$1" ]; then
                echo "[ERROR] --device requires a block device path" >&2
                exit 1
            fi
            CREDSTORE_DEVICE="$1"
            ;;
        --device=*)
            CREDSTORE_DEVICE="${1#--device=}"
            if [ -z "$CREDSTORE_DEVICE" ]; then
                echo "[ERROR] --device requires a block device path" >&2
                exit 1
            fi
            ;;
        --help|-h)
            cat <<EOF
Keystone TPM Enrollment: Standalone TPM Configuration

Usage: keystone-enroll-tpm [options]

Options:
  --auto                  Automatically execute TPM enrollment
  --pin                   Require a TPM2 PIN on unlock (--tpm2-with-pin=yes)
  --allow-pin-downgrade   Allow replacing a PIN-protected TPM2 token without --pin
  --re-enroll             Wipe existing TPM2 slot instead of only empty slots (--wipe-slot=tpm2)
  --wipe-slot=tpm2        Alias for --re-enroll
  --pcrs <spec>           Override TPM2 PCR specification (default: $TPM_PCRS)
  --device <path>         Override LUKS credstore device (default: $CREDSTORE_DEVICE)
  --help, -h              Show this help message

This is for advanced users who have manually configured recovery credentials.
Most users should use keystone-enroll-recovery or keystone-enroll-password instead.

Without --auto, shows commands that would be executed.
With --auto, enrolls TPM automatically (assumes non-default password exists).
EOF
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $1"
            echo "Use --help for usage information"
            exit 1
            ;;
    esac
    shift
done

echo "=== Keystone TPM Enrollment: Standalone TPM Configuration ==="
echo ""
echo "[!] WARNING: This assumes you have ALREADY replaced the default"
echo "    \"keystone\" password with your own recovery credential."
echo ""

# Run prerequisite checks
echo "[Prerequisites]"

# Accept user or deployed mode: both mean the platform key is enrolled and
# enforcement is on; deployed additionally sets the deployed-mode bit, which
# is strictly stronger. Found live on ks-test-delltop (2026-08-07): firmware
# came up "enabled (deployed)" and the user-only match refused a valid state.
if ! @bootctl@ status 2>/dev/null | grep -qE "Secure Boot:.*enabled.*(user|deployed)"; then
  echo "[ERROR] Secure Boot is not enabled (user or deployed mode required)"
  exit 1
fi
echo "[OK] Secure Boot enabled"

if ! @systemd_cryptenroll@ --tpm2-device=list &>/dev/null; then
  echo "[ERROR] No TPM2 device found"
  exit 2
fi
echo "[OK] TPM2 device detected"

if [[ ! -b "$CREDSTORE_DEVICE" ]]; then
  echo "[ERROR] Credstore volume not found: $CREDSTORE_DEVICE"
  exit 3
fi
echo "[OK] Credstore volume found: $CREDSTORE_DEVICE"

echo ""

ENROLL_ARGS=(
  "$CREDSTORE_DEVICE"
  --tpm2-device=auto
  --tpm2-pcrs="$TPM_PCRS"
  --wipe-slot="$WIPE_SLOT"
)
if [ "$WITH_PIN" = true ]; then
  ENROLL_ARGS+=(--tpm2-with-pin=yes)
fi

# Show commands
cat <<EOF
[Commands to Execute]

  [1] Enroll TPM (PCRs: $TPM_PCRS):
      $ systemd-cryptenroll ${ENROLL_ARGS[*]} --unlock-key-file=<(echo -n "<your-password>")

      Note: Replace <your-password> with your current LUKS password (NOT "keystone").

  [2] Verify enrollment:
      $ cryptsetup luksDump $CREDSTORE_DEVICE | grep systemd-tpm2

EOF

# If not auto mode, exit with instructions
if [ "$AUTO_MODE" = false ]; then
    cat <<EOF
[Manual Execution]

To execute these commands manually, copy them from above.
To execute automatically, run:
  $ sudo keystone-enroll-tpm --auto

Note: You will be prompted for your current LUKS password (not "keystone").

EOF
    exit 0
fi

# Fail-closed PIN downgrade guard: inspect LUKS2 JSON metadata directly (works
# even when cryptsetup's text-dump plugin path lacks systemd's token plugin).
if [ "$WITH_PIN" = false ] && [ "$ALLOW_PIN_DOWNGRADE" = false ]; then
  if ! luks_json="$(@cryptsetup@ luksDump --dump-json-metadata "$CREDSTORE_DEVICE")"; then
    echo "[ERROR] Failed to inspect LUKS2 metadata on $CREDSTORE_DEVICE; refusing to enroll without verifying TPM2 PIN state (pass --allow-pin-downgrade to override)." >&2
    exit 6
  fi
  pin_check_rc=0
  printf '%s' "$luks_json" | @python3@ -c '
import json, sys
meta = json.load(sys.stdin)
active = {str(k) for k, v in (meta.get("keyslots") or {}).items() if isinstance(v, dict) and v.get("type", "luks2") == "luks2"}
for tok in (meta.get("tokens") or {}).values():
    if not isinstance(tok, dict) or tok.get("type") != "systemd-tpm2":
        continue
    if any(str(s) in active for s in (tok.get("keyslots") or [])) and tok.get("tpm2-pin") is True:
        sys.exit(10)
' || pin_check_rc=$?
  if [ "$pin_check_rc" -eq 10 ]; then
    echo "[ERROR] $CREDSTORE_DEVICE currently has a PIN-protected TPM2 token; re-run with --pin to preserve PIN protection (or --allow-pin-downgrade to intentionally remove it)." >&2
    exit 6
  elif [ "$pin_check_rc" -ne 0 ]; then
    echo "[ERROR] Failed to parse LUKS2 JSON metadata on $CREDSTORE_DEVICE (rc=$pin_check_rc); refusing to enroll." >&2
    exit 6
  fi
fi

# Check if default password still active
if @systemd_cryptenroll@ "$CREDSTORE_DEVICE" 2>/dev/null | grep -qE "^\s*0\s+password"; then
  echo "[!] WARNING: Keyslot 0 (usually default password) is still active"
  echo ""
  echo "This may mean the default \"keystone\" password has not been replaced."
  echo ""
  read -rp "Continue anyway? (y/N): " -n 1 force_continue
  echo ""
  if [[ ! "$force_continue" =~ ^[Yy]$ ]]; then
    echo "Enrollment cancelled."
    echo ""
    echo "Recommended: Use keystone-enroll-recovery or keystone-enroll-password"
    exit 0
  fi
  echo ""
fi

echo "[Auto-Execution Mode]"
echo ""

echo "[Step 1/2] Enrolling TPM with PCRs: $TPM_PCRS..."
echo "$ systemd-cryptenroll ${ENROLL_ARGS[*]}"
echo ""
echo "Note: You will be prompted for your LUKS password (the one that replaced \"keystone\")"
echo ""

# Let systemd-cryptenroll prompt for password interactively
if ! @systemd_cryptenroll@ "${ENROLL_ARGS[@]}"; then
  echo "[ERROR] TPM enrollment failed"
  exit 4
fi
echo "[OK] TPM enrolled successfully"
echo ""

echo "[Step 2/2] Verifying TPM enrollment..."

if ! @cryptsetup@ luksDump "$CREDSTORE_DEVICE" | grep -q "systemd-tpm2"; then
  echo "[ERROR] TPM token not found in LUKS header after enrollment"
  exit 5
fi

echo "TPM configuration:"
@cryptsetup@ luksDump "$CREDSTORE_DEVICE" | grep -A 4 "systemd-tpm2" | sed 's/^/  /'
echo "[OK] TPM enrollment verified"
echo ""

cat <<'EOF'
+-------------------------------------------------------------------------+
|  TPM ENROLLMENT COMPLETE                                                |
+-------------------------------------------------------------------------+
|                                                                         |
|  Your system will now unlock automatically during boot when TPM         |
|  measurements match the enrolled PCR values.                            |
|                                                                         |
|  Test with: sudo reboot                                                |
|                                                                         |
+-------------------------------------------------------------------------+

EOF

echo "TPM automatic unlock is now configured."
