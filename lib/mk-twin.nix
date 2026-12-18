# Derive a reduced-resource digital twin from an evaluated NixOS host
# configuration without duplicating host modules or collapsing ZFS vdev
# topologies (`single`, `stripe`, `mirror`, `raidz1`, `raidz2`, `raidz3`).
#
# Because `mkTwin` inspects the already-evaluated `nixosConfiguration` before
# calling `.extendModules`, it avoids module-system infinite recursion when
# remapping `disko.devices.disk`, scaling ZFS `refreservation` headroom, and
# rewriting metal kubelet `system-reserved` flags.
#
# Note: `diskSize` sets Disko's `imageSize` (used by `mkVMImage` / image builds;
# Disko's `makeDiskoTest` uses its own harness disk size).
{ lib }:
let
  vdLetters = lib.stringToCharacters "abcdefghijklmnopqrstuvwxyz";

  vdPathForIndex =
    idx:
    if idx < builtins.length vdLetters then
      "/dev/vd${builtins.elemAt vdLetters idx}"
    else
      throw "mkTwin: host declares more than ${toString (builtins.length vdLetters)} Disko disks";

  normalizeFlags =
    raw: lib.filter (s: s != "") (lib.splitString " " (lib.concatStringsSep " " (lib.toList raw)));

  rewriteKubeletFlag =
    kubeletSystemReserved: flag:
    if lib.hasPrefix "--kubelet-arg=system-reserved=" flag then
      "--kubelet-arg=system-reserved=${kubeletSystemReserved}"
    else
      flag;
in
{
  nixosConfiguration,
  diskSize ? "24G",
  swapSize ? "2G",
  arcMax ? "1G",
  reservedSize ? "64M",
  kubeletSystemReserved ? "cpu=250m,memory=256Mi",
  secretValues ? { },
  extraModules ? [ ],
}:
let
  baseCfg = nixosConfiguration.config;
  baseDisks = baseCfg.disko.devices.disk or { };
  # `builtins.attrNames` is already lexicographically sorted in Nix.
  diskNames = builtins.attrNames baseDisks;
  diskCount = builtins.length diskNames;

  # Deterministic 1:1 mapping from every declared disk key to /dev/vd{a,b,...}.
  # Preserves disk keys (e.g. legacy `disk1`, `disk2`/`disk3`, `disk0`/`disk1`)
  # and exact leaf disk count.
  diskDeviceMap = lib.listToAttrs (
    lib.imap0 (idx: name: {
      inherit name;
      value = vdPathForIndex idx;
    }) diskNames
  );

  usesKeystoneStorage = baseCfg.keystone.os.storage.enable or false;
  storageType = baseCfg.keystone.os.storage.type or null;
  storageDevices = baseCfg.keystone.os.storage.devices or [ ];
  storageDeviceCount = builtins.length storageDevices;
  baseSwapSize = baseCfg.keystone.os.storage.swap.size or "0";
  hasKeystoneSwap = baseSwapSize != "0" && baseSwapSize != "";

  # Derive `keystone.os.storage.devices` directly from `diskDeviceMap` so
  # storage device lists and `disko.devices.disk` never diverge even when
  # extra disks or >=10 disks are present.
  remappedStorageDevices =
    if storageType == "lvm" && diskDeviceMap ? root then
      [ diskDeviceMap.root ]
    else
      lib.genList (
        idx:
        let
          key = "disk${toString idx}";
        in
        diskDeviceMap.${key} or (vdPathForIndex idx)
      ) storageDeviceCount;

  remappedDisks = lib.mapAttrs (
    name: diskCfg:
    let
      rawZfsEnd = lib.attrByPath [ "content" "partitions" "zfs" "end" ] null diskCfg;
      # Only shrink explicit non-zero negative swap tails on legacy Disko hosts;
      # keystone.os.storage computes its own partition ends from `swap.size`.
      shrinkLegacySwapTail =
        !usesKeystoneStorage
        && builtins.isString rawZfsEnd
        && lib.hasPrefix "-" rawZfsEnd
        && rawZfsEnd != "-0";
    in
    {
      device = lib.mkForce diskDeviceMap.${name};
      imageSize = lib.mkForce diskSize;
    }
    // lib.optionalAttrs shrinkLegacySwapTail {
      content.partitions.zfs.end = lib.mkForce "-${swapSize}";
    }
  ) baseDisks;

  # Scale metal-scale `refreservation` headroom without altering pool names,
  # vdev modes, mountpoints, encryption, or `refquota`/`quota` (ZFS permits
  # quotas larger than the pool, whereas shrinking them to 1G starves K3s/containerd).
  # Preserve explicit `refreservation = "none"` / `"0"` on thin zvols.
  basePools = baseCfg.disko.devices.zpool or { };
  hasZfs = storageType == "zfs" || basePools != { };
  scaledPools = lib.mapAttrs (
    _poolName: poolCfg:
    let
      datasets = poolCfg.datasets or { };
      scaledDatasets = lib.mapAttrs (
        dsName: dsCfg:
        let
          opts = dsCfg.options or { };
          rawRes = opts.refreservation or null;
          hasNonZeroRes = rawRes != null && rawRes != "none" && rawRes != "0";
          isThickNonCredstoreZvol =
            (dsCfg.type or null) == "zfs_volume" && dsName != "credstore" && rawRes == null;
          scaledOpts =
            lib.optionalAttrs hasNonZeroRes {
              refreservation = lib.mkForce reservedSize;
            }
            // lib.optionalAttrs isThickNonCredstoreZvol {
              refreservation = lib.mkForce "none";
            };
        in
        lib.optionalAttrs (scaledOpts != { }) {
          options = scaledOpts;
        }
      ) datasets;
      nonEmptyDatasets = lib.filterAttrs (_: v: v != { }) scaledDatasets;
    in
    lib.optionalAttrs (nonEmptyDatasets != { }) {
      datasets = nonEmptyDatasets;
    }
  ) basePools;
  nonEmptyPools = lib.filterAttrs (_: v: v != { }) scaledPools;

  baseK3sFlags = normalizeFlags (baseCfg.services.k3s.extraFlags or [ ]);
  hasSystemReserved = builtins.any (lib.hasPrefix "--kubelet-arg=system-reserved=") baseK3sFlags;
  scaledK3sFlags = map (rewriteKubeletFlag kubeletSystemReserved) baseK3sFlags;
in
nixosConfiguration.extendModules {
  modules = [
    ../modules/os/twin.nix
    (
      { lib, ... }:
      lib.mkMerge [
        {
          keystone.os.twin = {
            enable = true;
            inherit secretValues;
          };
          disko.devices =
            lib.optionalAttrs (diskCount > 0) {
              disk = remappedDisks;
            }
            // lib.optionalAttrs (nonEmptyPools != { }) {
              zpool = nonEmptyPools;
            };
        }
        (lib.mkIf hasZfs {
          keystone.os.storage.zfs.arcMax = lib.mkForce arcMax;
        })
        (lib.mkIf (usesKeystoneStorage && hasKeystoneSwap) {
          keystone.os.storage.swap.size = lib.mkForce swapSize;
        })
        (lib.mkIf (usesKeystoneStorage && storageDeviceCount > 0) {
          keystone.os.storage.devices = lib.mkForce remappedStorageDevices;
        })
        (lib.mkIf hasSystemReserved {
          services.k3s.extraFlags = lib.mkForce scaledK3sFlags;
        })
      ]
    )
  ]
  ++ extraModules;
}
