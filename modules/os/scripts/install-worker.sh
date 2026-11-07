#!/usr/bin/env bash
# Called only by the predefined systemd job after SSH plan approval. No public command strings.
set -euo pipefail
umask 077
state_dir=${1:?private state directory required}
[[ "$state_dir" == /var/lib/keystone-onboard ]] || { echo 'Unexpected state directory' >&2; exit 1; }
[[ $EUID == 0 ]] || { echo 'Installation requires root' >&2; exit 1; }
exec 9>"$state_dir/worker.lock"
flock -n 9 || { echo 'An installation worker already exists' >&2; exit 1; }
touch "$state_dir/worker-active"
trap 'rm -f "$state_dir/worker-active" /run/keystone-disk-unlock' EXIT
plan="$state_dir/approved-plan.json"
progress() {
  jq -n --arg id "$(jq -er .id "$plan")" --arg phase "$1" --argjson progress "$2" --arg message "$3" \
    '{id:$id,phase:$phase,progress:$progress,message:$message,complete:false,failed:false}' > "$state_dir/job-progress.tmp"
  mv "$state_dir/job-progress.tmp" "$state_dir/job-progress.json"
}
progress preflight 0.05 'Checking the approved disk and preparing configuration'
automatic_boot=false
secure_boot=false
if jq -e '.bootPolicy == "secure-boot-tpm"' "$plan" >/dev/null; then
  python3 -I "$KEYSTONE_SECURE_BOOT_HELPER" preflight --state-directory "$state_dir" --predictor "$KEYSTONE_BOOT_PREDICTOR"
  secure_boot=true
  automatic_boot=true
elif jq -e '.bootPolicy != null' "$plan" >/dev/null; then
  echo 'Unknown boot policy; no disk was changed.' >&2
  exit 1
elif [[ "${KEYSTONE_AUTOMATIC_BOOT:-manual}" == experimental-vm ]]; then
  python3 -I "$KEYSTONE_BOOT_HELPER" preflight
  automatic_boot=true
fi
config_dir="$state_dir/install-config"
mkdir -p "$config_dir"
# Profile and disk data remain JSON data, never interpolated Nix or shell code.
cp "$plan" "$config_dir/approved.json"
disk=$(jq -er '.disk.path' "$plan")
serial=$(jq -er '.disk.serial' "$plan")
bytes=$(jq -er '.disk.bytes' "$plan")
[[ "$disk" == /dev/disk/by-id/* && -b "$disk" ]] || { echo 'Stable disk identifier required' >&2; exit 1; }
[[ "$(lsblk -dn -o SERIAL "$disk" | xargs)" == "$serial" ]] || { echo 'Disk serial changed' >&2; exit 1; }
[[ "$(lsblk -bdn -o SIZE "$disk" | xargs)" == "$bytes" ]] || { echo 'Disk size changed' >&2; exit 1; }
# Include child devices: mounted filesystems and swap make a disk ineligible.
if lsblk -nr -o MOUNTPOINTS "$disk" | grep -q '[^[:space:]]'; then echo 'Disk has active mounts or swap' >&2; exit 1; fi
jq -erj '.diskUnlock | select(length == 64)' "$state_dir/state.json" > /run/keystone-disk-unlock
chmod 600 /run/keystone-disk-unlock
# Preserve trusted source trees as ordinary root-owned configuration. They
# are imported through Nix's normal local-flake workflow, never admitted as
# unsigned binary-cache paths or by weakening store signature checks.
mkdir -p "$config_dir/vendor"
cp -R "$KEYSTONE_SOURCE" "$config_dir/vendor/keystone"
[[ "$(nix hash path "$KEYSTONE_SOURCE")" == "$(nix hash path "$config_dir/vendor/keystone")" ]]
# Generate the target hardware module without copying live-ISO filesystems.
nixos-generate-config --show-hardware-config --no-filesystems > "$config_dir/hardware.nix"
cat > "$config_dir/flake.nix" <<NIX
{
  inputs.keystone.url = "path:./vendor/keystone";
  outputs = { keystone, ... }: {
    nixosConfigurations.keystone = keystone.lib.mkInstalledSystem {
      hardware = ./hardware.nix;
      approved = builtins.fromJSON (builtins.readFile ./approved.json);
      metadata = builtins.fromJSON (builtins.readFile ./metadata.json);
    };
  };
}
NIX
# No recovery private keys or disk secrets enter the build context.
jq --argjson automaticBoot "$automatic_boot" --argjson secureBoot "$secure_boot" '{hostID, experimental: ((.owner.kind == "software-debug") or ($automaticBoot and ($secureBoot | not))), automaticBoot: $automaticBoot, secureBoot: $secureBoot}' "$state_dir/state.json" > "$config_dir/metadata.json"
progress building 0.15 'Building your Keystone system before changing the disk'
# Build BEFORE destruction. Cache/build failures must leave the disk untouched.
nix build --extra-experimental-features 'nix-command flakes' --no-link --print-out-paths "$config_dir#nixosConfigurations.keystone.config.system.build.toplevel" > "$state_dir/system-path"
system_path=$(cat "$state_dir/system-path")
# Build disko from the SAME evaluated NixOS package set. Running the standalone
# disko flake would pull a second toolchain into the RAM-backed live store.
nix build --extra-experimental-features 'nix-command flakes' --no-link --print-out-paths "$config_dir#nixosConfigurations.keystone.config.system.build.destroyFormatMount" > "$state_dir/disko-path"
disko_path=$(cat "$state_dir/disko-path")
# Recheck disk identity and mounted state immediately before disko.
[[ "$(lsblk -dn -o SERIAL "$disk" | xargs)" == "$serial" && "$(lsblk -bdn -o SIZE "$disk" | xargs)" == "$bytes" ]]
if lsblk -nr -o MOUNTPOINTS "$disk" | grep -q '[^[:space:]]'; then exit 1; fi
if [[ "$secure_boot" == true ]]; then
  python3 -I "$KEYSTONE_SECURE_BOOT_HELPER" preflight --state-directory "$state_dir" --predictor "$KEYSTONE_BOOT_PREDICTOR"
  progress preparingKeys 0.45 'Preparing host-local Secure Boot signing keys'
  if [[ ! -f /var/lib/sbctl/keys/db/db.pem ]]; then sbctl create-keys; fi
fi
touch "$state_dir/destructive-started"
progress partitioning 0.55 'Preparing encrypted storage'
# The SSH dispatcher already required the exact reviewed disk/plan confirmation. Do not
# attempt to drive disko's redundant terminal prompt from the background job.
"$disko_path/bin/disko-destroy-format-mount" --yes-wipe-all-disks 9>&-
progress installing 0.65 'Installing your Keystone system'
if [[ "$secure_boot" == true ]]; then
  mkdir -p /mnt/var/lib
  cp -a /var/lib/sbctl /mnt/var/lib/sbctl
  chmod -R go-rwx /mnt/var/lib/sbctl
fi
nixos-install --system "$system_path" --no-root-passwd 9>&-
# Persist the already verified owner, SSH identity and independent recovery
# public credential before changing firmware. A failure after enrollment must
# not leave a bootable target with a new/unexpected SSH identity. Only the
# encrypted root receives private host material; the ESP never does.
mkdir -p /mnt/var/lib/keystone-onboard /mnt/var/lib/keystone-admin
chmod 700 /mnt/var/lib/keystone-onboard /mnt/var/lib/keystone-admin
cp "$state_dir/ssh_host_ed25519_key" "$state_dir/ssh_host_ed25519_key.pub" /mnt/var/lib/keystone-onboard/
cp /var/lib/keystone-admin/credentials.json /mnt/var/lib/keystone-admin/
jq '.recoveryPrivate = null | .diskUnlock = "" | .bootstrapClosed = true | .job.phase = "verifyingHost" | .job.message = "Installation must verify firmware and TPM policy before completion"' "$state_dir/state.json" > /mnt/var/lib/keystone-onboard/state.json
chmod 600 /mnt/var/lib/keystone-onboard/* /mnt/var/lib/keystone-admin/credentials.json
sync
if [[ "$secure_boot" == true ]]; then
  progress signing 0.7 'Verifying signed boot files before firmware enrollment'
  python3 -I "$KEYSTONE_SECURE_BOOT_HELPER" prepare --state-directory "$state_dir" --predictor "$KEYSTONE_BOOT_PREDICTOR" --legacy-helper "$KEYSTONE_BOOT_HELPER"
elif [[ "$automatic_boot" == true ]]; then
  progress boot-setup 0.8 'Enrolling the experimental VM TPM and selecting the installed UEFI boot entry'
  python3 -I "$KEYSTONE_BOOT_HELPER" prepare
fi
progress handoff 0.85 'Preserving ownership and your host identity'
next_phase=awaiting-reboot
next_message='Reboot and unlock at the console'
if [[ "$automatic_boot" == true ]]; then
  next_phase=rebooting
  next_message='Restarting into the installed system with experimental TPM auto-unlock'
  if [[ "$secure_boot" == true ]]; then next_message='Restarting to verify enforced Secure Boot and TPM disk unlock'; fi
fi
mkdir -p /mnt/var/lib/keystone-onboard /mnt/etc/keystone-config
chmod 700 /mnt/var/lib/keystone-onboard /mnt/etc/keystone-config
# Preserve the SSH host identity, root-only credential ledger, and installation
# state as runtime files. No private key or disk secret enters a Nix expression.
cp "$state_dir/ssh_host_ed25519_key" "$state_dir/ssh_host_ed25519_key.pub" /mnt/var/lib/keystone-onboard/
if [[ "$secure_boot" == true ]]; then
  cp "$state_dir/secure-boot.json" /mnt/var/lib/keystone-onboard/
fi
mkdir -p /mnt/var/lib/keystone-admin
chmod 700 /mnt/var/lib/keystone-admin
cp /var/lib/keystone-admin/credentials.json /mnt/var/lib/keystone-admin/
chmod 600 /mnt/var/lib/keystone-admin/credentials.json
jq --arg phase "$next_phase" --arg message "$next_message" '.recoveryPrivate = null | .diskUnlock = "" | .bootstrapClosed = true | .job.phase = $phase | .job.progress = 0.9 | .job.message = $message' "$state_dir/state.json" > /mnt/var/lib/keystone-onboard/state.json
chmod 600 /mnt/var/lib/keystone-onboard/*
# Publish the same handoff into the live job without racing status requests.
(
  flock -x 8
  jq --arg phase "$next_phase" --arg message "$next_message" '.recoveryPrivate = null | .diskUnlock = "" | .job.phase = $phase | .job.progress = 0.9 | .job.message = $message' "$state_dir/state.json" > "$state_dir/state-handoff.tmp"
  mv "$state_dir/state-handoff.tmp" "$state_dir/state.json"
) 8>"$state_dir/lock"
progress "$next_phase" 0.9 "$next_message"
cp -R "$config_dir/." /mnt/etc/keystone-config/
# The root-only vendor trees are copied with this configuration. Future
# rebuilds can import them normally with signature verification unchanged.

sync
if [[ "$automatic_boot" == true ]]; then
  echo 'Installation complete; rebooting to verify the approved UEFI and TPM boot policy.'
  if ! systemctl --no-block reboot; then
    jq '.phase="failed" | .failed=true | .message="Automatic reboot could not be requested; use the VM console"' "$state_dir/job-progress.json" > "$state_dir/job-progress.tmp"
    mv "$state_dir/job-progress.tmp" "$state_dir/job-progress.json"
    exit 1
  fi
else
  echo 'Installation complete. Remove USB, reboot, and unlock using the offline recovery kit.'
fi
