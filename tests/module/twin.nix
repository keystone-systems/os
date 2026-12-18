# Fast Tier-0 eval tests for `lib.mkTwin` and `nixosModules.twin`.
# Verifies that reduced-resource twins preserve real ZFS vdev topologies
# (including 5-disk raidz2, 2-disk stripe, and 2-disk mirror) while scaling
# disk sizes, refreservations, swap, ARC, and kubelet system-reserved headroom
# without clobbering `keystone.os.twin.enable` or starving dataset quotas.
{
  pkgs,
  lib ? pkgs.lib,
  self,
}:
let
  evalHost =
    extraModule:
    (import "${pkgs.path}/nixos/lib/eval-config.nix") {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          networking.hostId = "deadbeef";
          keystone.os = {
            enable = true;
            users.admin = {
              fullName = "Test Admin";
              initialPassword = "test";
              admin = true;
            };
          };
        }
        extraModule
      ];
    };

  mkZfsMemberDisk = device: pool: {
    type = "disk";
    inherit device;
    content = {
      type = "gpt";
      partitions.zfs = {
        size = "100%";
        content = {
          type = "zfs";
          inherit pool;
        };
      };
    };
  };

  # 1. Ocean-shaped legacy Disko host: 1 NVMe rpool + 5-disk raidz2 data pool.
  oceanBase = evalHost {
    networking.hostName = "ocean";
    keystone.os.storage.enable = false;
    boot.loader.systemd-boot.enable = true;
    fileSystems."/" = {
      device = lib.mkForce "rpool/crypt/system";
      fsType = lib.mkForce "zfs";
    };
    disko.devices = {
      disk = {
        disk1 = {
          type = "disk";
          device = "/dev/disk/by-id/nvme-metal-0";
          content = {
            type = "gpt";
            partitions.zfs = {
              end = "-64G";
              content = {
                type = "zfs";
                pool = "rpool";
              };
            };
          };
        };
        ocean0 = mkZfsMemberDisk "/dev/disk/by-id/hdd-0" "ocean";
        ocean1 = mkZfsMemberDisk "/dev/disk/by-id/hdd-1" "ocean";
        ocean2 = mkZfsMemberDisk "/dev/disk/by-id/hdd-2" "ocean";
        ocean3 = mkZfsMemberDisk "/dev/disk/by-id/hdd-3" "ocean";
        ocean4 = mkZfsMemberDisk "/dev/disk/by-id/hdd-4" "ocean";
      };
      zpool = {
        rpool = {
          type = "zpool";
          datasets = {
            reserved = {
              type = "zfs_fs";
              options.refreservation = "50G";
            };
            "crypt/system/nix" = {
              type = "zfs_fs";
              options.refquota = "350G";
            };
            "crypt/containerd" = {
              type = "zfs_fs";
              options.refquota = "200G";
            };
          };
        };
        ocean = {
          type = "zpool";
          mode = "raidz2";
        };
      };
    };
  };

  oceanTwin = self.lib.mkTwin {
    nixosConfiguration = oceanBase;
    diskSize = "16G";
  };

  # 2. Workstation-shaped keystone.os.storage host: 2-disk stripe, thin zvols,
  #    metal kubelet system-reserved, Secure Boot + TPM enabled on metal.
  workstationBase = evalHost {
    networking.hostName = "workstation";
    keystone.os.storage = {
      type = "zfs";
      mode = "stripe";
      devices = [
        "/dev/disk/by-id/nvme-ws-0"
        "/dev/disk/by-id/nvme-ws-1"
      ];
      swap.size = "64G";
    };
    disko.devices.zpool.rpool.datasets = {
      reserved = {
        type = "zfs_fs";
        options.refreservation = "100G";
      };
      "crypt/windows11" = {
        type = "zfs_volume";
        size = "512G";
        options.refreservation = "none";
      };
    };
    services.k3s.extraFlags = [
      "--kubelet-arg=system-reserved=cpu=8,memory=46Gi"
      "--node-taint=workstation=true:NoSchedule"
    ];
  };

  workstationTwin = self.lib.mkTwin {
    nixosConfiguration = workstationBase;
  };

  # 3. String-valued services.k3s.extraFlags + swapless host (`swap.size = "0"`).
  stringFlagsBase = evalHost {
    networking.hostName = "string-flags";
    keystone.os.storage = {
      type = "zfs";
      devices = [ "/dev/disk/by-id/nvme-str-0" ];
      swap.size = "0";
    };
    services.k3s.extraFlags = "--kubelet-arg=system-reserved=cpu=4,memory=16Gi --disable=traefik";
  };

  stringFlagsTwin = self.lib.mkTwin {
    nixosConfiguration = stringFlagsBase;
  };

  # 4. Maia-shaped host: 1-disk rpool + 2-disk mirror secondary pool (`disk2`/`disk3`),
  #    plus SOPS-backed `keystone.secrets.provided` automatically materialized in twin mode.
  maiaBase = evalHost {
    imports = [ self.nixosModules.server ];
    networking.hostName = "maia";
    keystone.secrets = {
      dir = ./.;
      provided.k3s-agent-token.scope = "service:k3s-maia";
      provided.custom-api-key = {
        scope = "host";
        mode = "0440";
        owner = "nonexistent-metal-user";
        group = "nonexistent-metal-group";
      };
    };
    keystone.os.storage.enable = false;
    boot.loader.systemd-boot.enable = true;
    fileSystems."/" = {
      device = lib.mkForce "rpool/crypt/system";
      fsType = lib.mkForce "zfs";
    };
    disko.devices = {
      disk = {
        disk1 = mkZfsMemberDisk "/dev/disk/by-id/ssd-0" "rpool";
        disk2 = mkZfsMemberDisk "/dev/disk/by-id/hdd-lake-0" "lake";
        disk3 = mkZfsMemberDisk "/dev/disk/by-id/hdd-lake-1" "lake";
      };
      zpool.lake = {
        type = "zpool";
        mode = "mirror";
      };
    };
  };

  maiaTwin = self.lib.mkTwin {
    nixosConfiguration = maiaBase;
    secretValues.k3s-agent-token = "shared-twin-k3s-token";
  };

  oceanPoolMembers = builtins.filter (
    name:
    (lib.attrByPath [
      "content"
      "partitions"
      "zfs"
      "content"
      "pool"
    ] null oceanTwin.config.disko.devices.disk.${name}) == "ocean"
  ) (builtins.attrNames oceanTwin.config.disko.devices.disk);

  checks = [
    # Ocean: 6 disks mapped deterministically, 5 raidz2 members preserved,
    # legacy ARC capped, refreservation scaled, refquota untouched.
    (builtins.length (builtins.attrNames oceanTwin.config.disko.devices.disk) == 6)
    (builtins.length oceanPoolMembers == 5)
    (oceanTwin.config.disko.devices.disk.disk1.device == "/dev/vda")
    (oceanTwin.config.disko.devices.disk.ocean0.device == "/dev/vdb")
    (oceanTwin.config.disko.devices.disk.ocean4.device == "/dev/vdf")
    (oceanTwin.config.disko.devices.disk.ocean0.imageSize == "16G")
    (oceanTwin.config.disko.devices.disk.disk1.content.partitions.zfs.end == "-2G")
    (oceanTwin.config.disko.devices.zpool.ocean.mode == "raidz2")
    (oceanTwin.config.keystone.os.storage.zfs.arcMax == "1G")
    (oceanTwin.config.disko.devices.zpool.rpool.datasets.reserved.options.refreservation == "64M")
    (oceanTwin.config.disko.devices.zpool.rpool.datasets."crypt/containerd".options.refquota == "200G")
    (oceanTwin.config.keystone.os.twin.enable)
    (oceanTwin.config.disko.testMode)
    (!oceanTwin.config.keystone.os.secureBoot.enable)
    (!oceanTwin.config.keystone.os.tpm.enable)
    (!oceanTwin.config.services.smartd.enable)
    (lib.hasInfix "virtio-TWIN%k" oceanTwin.config.boot.initrd.services.udev.rules)

    # Workstation (keystone.os.storage = true): twin contract MUST stay enabled!
    (workstationTwin.config.keystone.os.twin.enable)
    (workstationTwin.config.disko.testMode)
    (!workstationTwin.config.keystone.os.secureBoot.enable)
    (!workstationTwin.config.keystone.os.tpm.enable)
    (!workstationTwin.config.services.smartd.enable)
    (workstationTwin.config.boot.loader.systemd-boot.enable)
    (workstationTwin.config.keystone.os.storage.mode == "stripe")
    (
      workstationTwin.config.keystone.os.storage.devices == [
        "/dev/vda"
        "/dev/vdb"
      ]
    )
    (workstationTwin.config.disko.devices.disk.disk0.content.partitions.zfs.end == "-0")
    (workstationTwin.config.keystone.os.storage.swap.size == "2G")
    (workstationTwin.config.keystone.os.storage.zfs.arcMax == "1G")
    (workstationTwin.config.disko.devices.zpool.rpool.datasets.reserved.options.refreservation == "64M")
    (
      workstationTwin.config.disko.devices.zpool.rpool.datasets."crypt/windows11".options.refreservation
      == "none"
    )
    (builtins.elem "--kubelet-arg=system-reserved=cpu=250m,memory=256Mi" workstationTwin.config.services.k3s.extraFlags)
    (builtins.elem "--node-taint=workstation=true:NoSchedule" workstationTwin.config.services.k3s.extraFlags)

    # String-valued extraFlags normalized + swapless host stays swapless.
    (stringFlagsTwin.config.keystone.os.twin.enable)
    (stringFlagsTwin.config.keystone.os.storage.swap.size == "0")
    (builtins.elem "--kubelet-arg=system-reserved=cpu=250m,memory=256Mi" stringFlagsTwin.config.services.k3s.extraFlags)
    (builtins.elem "--disable=traefik" stringFlagsTwin.config.services.k3s.extraFlags)

    # Maia: 2-disk mirror preserved (`disk2`/`disk3`), automatic twin secrets backend active,
    # missing metal owner falls back to root, and tailscale encryptState is disabled.
    (maiaTwin.config.disko.devices.zpool.lake.mode == "mirror")
    (maiaTwin.config.disko.devices.disk.disk1.device == "/dev/vda")
    (maiaTwin.config.disko.devices.disk.disk2.device == "/dev/vdb")
    (maiaTwin.config.disko.devices.disk.disk3.device == "/dev/vdc")
    (!maiaTwin.config.keystone.os.tailscale.encryptState)
    (maiaTwin.config.sops.secrets == { })
    (maiaTwin.config.keystone.secrets.provided.k3s-agent-token.path == "/run/secrets/k3s-agent-token")
    (maiaTwin.config.keystone.secrets.provided.custom-api-key.path == "/run/secrets/custom-api-key")
    (lib.hasInfix "-m 0400 -o root -g root" maiaTwin.config.system.activationScripts.twinSecrets.text)
    (lib.hasInfix "/run/secrets/k3s-agent-token" maiaTwin.config.system.activationScripts.twinSecrets.text)
    (lib.hasInfix "-m 0440 -o root -g root" maiaTwin.config.system.activationScripts.twinSecrets.text)
    (lib.hasInfix "/run/secrets/custom-api-key" maiaTwin.config.system.activationScripts.twinSecrets.text)
  ];

  allPassed = builtins.all (x: x) checks;
in
assert allPassed;
pkgs.runCommand "test-module-twin" { } ''
  echo "All ${toString (builtins.length checks)} lib.mkTwin assertions passed" > $out
''
