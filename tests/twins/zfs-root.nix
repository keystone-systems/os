# A Keystone ZFS root for a test VM.
#
# A real host gets `rpool` from the installer: Disko partitions the disk and
# creates the encrypted `rpool/crypt` hierarchy. A test VM boots with an empty
# disk, so the initrd creates the pool before the root import instead. The
# dataset names and the `zfsutil` mounts are the ones `modules/os/storage.nix`
# declares; encryption and the credstore are left out.
#
# `/nix/store` stays on the test driver's shared store.
{
  config,
  lib,
  utils,
  ...
}:
let
  # The test driver's root disk, which it leaves empty here.
  disk = "/dev/vda";
  diskUnit = "${utils.escapeSystemdPath disk}.device";
  # `/nix` is absent: the test driver owns that mount.
  mounts = {
    "/" = "rpool/crypt/system";
    "/var" = "rpool/crypt/system/var";
  };
in
{
  boot.supportedFilesystems = [ "zfs" ];
  # ZFS refuses to import a pool another host ID last used.
  networking.hostId = builtins.substring 0 8 (
    builtins.hashString "sha256" config.networking.hostName
  );
  boot.zfs = {
    devNodes = "/dev";
    forceImportRoot = false;
  };

  virtualisation = {
    useDefaultFilesystems = false;
    fileSystems = lib.mapAttrs (_: device: {
      inherit device;
      fsType = "zfs";
      options = [ "zfsutil" ];
    }) mounts;
  };

  boot.initrd.systemd.services.twin-create-rpool = {
    description = "Create the Keystone root pool on the empty test disk";
    requiredBy = [ "zfs-import-rpool.service" ];
    before = [ "zfs-import-rpool.service" ];
    after = [
      "systemd-modules-load.service"
      diskUnit
    ];
    requires = [ diskUnit ];
    unitConfig.DefaultDependencies = false;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ config.boot.zfs.package ];
    script = ''
      # A reboot finds the pool the first boot created.
      if zpool import -d /dev -N rpool; then
        zpool export rpool
        exit 0
      fi
      zpool create -f \
        -O mountpoint=none -O compression=lz4 -O acltype=posixacl -O xattr=sa \
        rpool ${disk}
      zfs create -o mountpoint=none rpool/crypt
      ${lib.concatStrings (
        lib.mapAttrsToList (mountpoint: dataset: ''
          zfs create -o mountpoint=${mountpoint} -o canmount=noauto ${dataset}
        '') mounts
      )}
      zpool export rpool
    '';
  };

  # Leave the VM's memory to the cluster.
  keystone.os.storage.zfs.arcMax = "512M";
}
