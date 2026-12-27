# A Keystone ZFS root for a test VM.
#
# A real host gets `rpool` from the installer: Disko partitions the disk and
# creates the encrypted `rpool/crypt` hierarchy. A test VM boots with an empty
# disk, so the initrd creates the pool before the root import instead. The
# dataset names and the `zfsutil` mounts are the ones `modules/os/storage.nix`
# declares; encryption and the credstore are left out.
#
# The pool takes the host's vdev mode (`mirror`, `raidz*`) when the VM has an
# empty disk for every device the host declares: the test driver's root disk
# plus `virtualisation.emptyDiskImages`. A host that declares more devices
# than the VM has gets a one-disk pool.
#
# `/nix/store` stays on the test driver's shared store.
{
  config,
  lib,
  utils,
  ...
}:
let
  storage = config.keystone.os.storage;
  # The test driver's root disk, which it leaves empty here, then one disk per
  # `emptyDiskImages` entry.
  vmDisks = lib.imap0 (index: _: "/dev/vd${builtins.elemAt letters index}") (
    [ null ] ++ config.virtualisation.emptyDiskImages
  );
  letters = lib.stringToCharacters "abcdefghijklmnopqrstuvwxyz";
  declared = builtins.length storage.devices;
  hasDiskPerDevice = declared > 1 && declared <= builtins.length vmDisks;
  disks = if hasDiskPerDevice then lib.take declared vmDisks else [ "/dev/vda" ];
  # `single` and `stripe` are a plain list of disks to `zpool create`.
  vdev =
    if
      hasDiskPerDevice
      && !(builtins.elem storage.mode [
        "single"
        "stripe"
      ])
    then
      storage.mode
    else
      "";
  diskUnits = map (disk: "${utils.escapeSystemdPath disk}.device") disks;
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
    description = "Create the Keystone root pool on the empty test disks";
    requiredBy = [ "zfs-import-rpool.service" ];
    before = [ "zfs-import-rpool.service" ];
    after = [ "systemd-modules-load.service" ] ++ diskUnits;
    requires = diskUnits;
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
        rpool ${vdev} ${lib.concatStringsSep " " disks}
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
