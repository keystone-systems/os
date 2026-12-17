# Declarative secondary encrypted ZFS pool unlock (<pool>/credstore -> <pool>/crypt).
# Mirrors rpool/credstore's ephemeral LUKS2 -> ZFS key lifecycle for secondary
# HDD/NVMe data pools (e.g., KS NAS data arrays), with TPM2-first unattended
# unlock, FIDO2 YubiKey / passphrase fallback, immediate unmount+detach, and
# automatic staging before keystone-zfs-fleet-datasets.service and k3s.service.
{
  config,
  lib,
  pkgs,
  ...
}:
with lib;
let
  cfg = config.keystone.os.storage.encryptedPools;
  enabledPools = filterAttrs (_: pool: pool.enable) cfg;

  mkPoolService =
    name: pool:
    let
      stageUnits =
        optional (!pool.optional) "keystone-zfs-fleet-datasets.service"
        ++ optional (pool.stageBeforeK3s && !pool.optional) "k3s.service";
      importDeps = optional (pool.importService != null) pool.importService;
    in
    nameValuePair pool.serviceName {
      description = "Unlock encrypted ${pool.encryptedDataset} ZFS dataset from ${pool.credstoreDataset} LUKS2 zvol";
      wantedBy = optional (!pool.optional) "multi-user.target";
      requiredBy = stageUnits;
      requires = importDeps;
      after = (if pool.optional then [ "multi-user.target" ] else [ "local-fs.target" ]) ++ importDeps;
      before = stageUnits;
      restartIfChanged = false;
      stopIfChanged = false;
      unitConfig = optionalAttrs (pool.conditionPathExists != [ ]) {
        ConditionPathExists = pool.conditionPathExists;
      };
      path = [
        pkgs.coreutils
        pkgs.systemd
        pkgs.util-linux
        config.boot.zfs.package
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = !pool.optional;
        RuntimeDirectory = "${name}-credstore";
        RuntimeDirectoryMode = "0700";
      }
      // optionalAttrs pool.optional {
        TimeoutStartSec = "2min";
      };
      enableStrictShellChecks = true;
      script = ''
        set -euo pipefail
        dataset=${escapeShellArg pool.encryptedDataset}
        credstore_ds=${escapeShellArg pool.credstoreDataset}
        credstore_dev="/dev/zvol/$credstore_ds"
        mapper=${escapeShellArg pool.mapperName}
        mount_dir="$RUNTIME_DIRECTORY"
        key_file="$mount_dir/${pool.keyFile}"

        ${optionalString (pool.importPool && pool.importService == null) ''
          pool_name=${escapeShellArg name}
          if ! zpool list "$pool_name" >/dev/null 2>&1; then
            zpool import -N -d /dev/disk/by-id "$pool_name"
          fi
        ''}

        if ! zfs list -H -o name "$dataset" >/dev/null 2>&1; then
          echo "Encrypted dataset $dataset does not exist yet." >&2
          exit 1
        fi

        enc="$(zfs get -H -o value encryption "$dataset")"
        if [ "$enc" = "off" ]; then
          echo "Refusing to proceed: $dataset exists without ZFS encryption" >&2
          exit 1
        fi

        keystatus="$(zfs get -H -o value keystatus "$dataset")"
        if [ "$keystatus" != "available" ]; then
          if ! zfs list -H -o name "$credstore_ds" >/dev/null 2>&1; then
            echo "Cannot unlock $dataset: LUKS credstore zvol $credstore_ds is missing" >&2
            exit 1
          fi

          udevadm settle --timeout=15 || true
          for _ in $(seq 1 30); do
            [ -b "$credstore_dev" ] && break
            sleep 0.5
          done
          if [ ! -b "$credstore_dev" ]; then
            echo "Timed out waiting for block device $credstore_dev" >&2
            exit 1
          fi

          opened=false
          mounted=false
          cleanup() {
            if "$mounted" && mountpoint -q "$mount_dir" 2>/dev/null; then
              umount "$mount_dir" || true
              mounted=false
            fi
            if "$opened" && [ -e "/dev/mapper/$mapper" ]; then
              systemd-cryptsetup detach "$mapper" || true
              opened=false
            fi
          }
          trap cleanup EXIT

          if [ ! -b "/dev/mapper/$mapper" ]; then
            # Prefer unattended TPM2 unlock first; fall back to FIDO2 YubiKey / passphrase.
            if ! systemd-cryptsetup attach "$mapper" "$credstore_dev" none tpm2-device=auto,headless=true; then
              systemd-cryptsetup attach "$mapper" "$credstore_dev" none fido2-device=auto,token-timeout=15,tries=3
            fi
            opened=true
          fi

          mount -t ext4 -o ro,nosuid,nodev,noexec "/dev/mapper/$mapper" "$mount_dir"
          mounted=true

          if [ ! -r "$key_file" ]; then
            echo "Key file $key_file not found inside $credstore_ds" >&2
            exit 1
          fi

          zfs load-key -L "file://$key_file" "$dataset"
          cleanup
          trap - EXIT
        fi

        ${optionalString pool.mountChildren ''
          datasets="$(zfs list -H -r -o name,canmount,mountpoint,mounted "$dataset")"
          while IFS=$'\t' read -r child canmount mountpoint is_mounted; do
            if [ "$canmount" = on ] && [ "$is_mounted" = no ] \
              && [ "$mountpoint" != none ] && [ "$mountpoint" != legacy ]; then
              zfs mount "$child"
            fi
          done <<< "$datasets"
        ''}

        systemctl start --no-block keystone-trust-collector.service 2>/dev/null || true
      '';
    };

  mkPoolTimer =
    _name: pool:
    nameValuePair pool.serviceName {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = pool.bootDelay;
        AccuracySec = "1s";
      };
    };

  mkHotplugUdevRules =
    pool:
    concatMapStringsSep "\n" (
      devPath:
      ''ACTION=="add|change", SUBSYSTEM=="block", ENV{DEVLINKS}=="*${devPath}*", TAG+="systemd", ENV{SYSTEMD_WANTS}+="${pool.serviceName}.service"''
    ) pool.conditionPathExists;

  hotplugUdevRules = concatStringsSep "\n" (
    mapAttrsToList (_: mkHotplugUdevRules) (
      filterAttrs (_: pool: pool.optional && pool.conditionPathExists != [ ]) enabledPools
    )
  );
in
{
  options.keystone.os.storage.encryptedPools = mkOption {
    type = types.attrsOf (
      types.submodule (
        { name, config, ... }:
        {
          options = {
            enable = mkOption {
              type = types.bool;
              default = true;
              description = "Enable declarative LUKS2 credstore unlock for secondary ZFS pool '${name}'.";
            };

            serviceName = mkOption {
              type = types.str;
              default = "${name}-crypt-load-key";
              description = "Systemd service (and optional timer) base name.";
            };

            credstoreDataset = mkOption {
              type = types.str;
              default = "${name}/credstore";
              description = "LUKS2 credstore zvol holding the raw ZFS encryption key.";
            };

            encryptedDataset = mkOption {
              type = types.str;
              default = "${name}/crypt";
              description = "Encrypted ZFS root dataset to unlock via `zfs load-key`.";
            };

            keyFile = mkOption {
              type = types.str;
              default = "zfs-${name}-crypt.key";
              description = "Filename of the raw ZFS key inside the credstore ext4 volume.";
            };

            mapperName = mkOption {
              type = types.str;
              default = "${name}-credstore";
              description = "Device-mapper name for the temporarily attached LUKS2 credstore.";
            };

            importService = mkOption {
              type = types.nullOr types.str;
              default = null;
              description = "Optional systemd service that imports the ZFS pool before unlock (e.g., keystone-device-backup-import-<pool>.service).";
            };

            importPool = mkOption {
              type = types.bool;
              default = false;
              description = "Run `zpool import -N -d /dev/disk/by-id <pool>` inside the unlock service when importService is null.";
            };

            conditionPathExists = mkOption {
              type = types.listOf types.str;
              default = [ ];
              description = "Optional `ConditionPathExists` paths so removable/detached pools skip cleanly.";
            };

            optional = mkOption {
              type = types.bool;
              default = false;
              description = "Run asynchronously after multi-user.target via a boot timer so missing disks never block boot.";
            };

            bootDelay = mkOption {
              type = types.str;
              default = "30s";
              description = "Timer `OnBootSec` delay when `optional = true`.";
            };

            stageBeforeK3s = mkOption {
              type = types.bool;
              default = !config.optional;
              defaultText = literalExpression "!optional";
              description = "Order and require this unlock before `k3s.service` (so OpenEBS ZFS LocalPV sees unlocked datasets). Ignored when `optional = true`.";
            };

            mountChildren = mkOption {
              type = types.bool;
              default = false;
              description = "Mount eligible child datasets (`canmount=on`, non-legacy) under `encryptedDataset` after unlocking.";
            };
          };
        }
      )
    );
    default = { };
    description = ''
      Secondary encrypted ZFS pools unlocked from self-contained `<pool>/credstore`
      LUKS2 zvols (TPM2-first with FIDO2/passphrase fallback, immediate unmount/detach,
      and optional K3s/OpenEBS staging).
    '';
  };

  config = mkIf (enabledPools != { }) {
    keystone.os.trustCollector.volumes = mapAttrsToList (_: pool: {
      name = pool.credstoreDataset;
      device = "/dev/zvol/${pool.credstoreDataset}";
      primary = false;
      optional = pool.optional;
      afterService = if pool.optional then null else "${pool.serviceName}.service";
    }) enabledPools;
    systemd.services = mapAttrs' mkPoolService enabledPools;
    systemd.timers = mapAttrs' mkPoolTimer (filterAttrs (_: pool: pool.optional) enabledPools);
    services.udev.extraRules = mkIf (hotplugUdevRules != "") hotplugUdevRules;
  };
}
