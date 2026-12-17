# Verify keystone.os.storage.encryptedPools generates properly staged boot
# services for required K3s pools and non-blocking timer services for optional pools.
{
  pkgs,
  lib,
  self,
}:
let
  nixosSystem = import "${pkgs.path}/nixos/lib/eval-config.nix";

  evalPools =
    pools:
    nixosSystem {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          networking.hostName = "pool-test";

          keystone.hosts.pool-test = {
            hostname = "pool-test";
            role = "server";
          };

          keystone.os = {
            enable = true;
            storage = {
              type = "lvm";
              devices = [ "/dev/vda" ];
              encryptedPools = pools;
            };
            users.testuser = {
              fullName = "Test User";
              initialPassword = "testpass";
              admin = true;
            };
          };

          fileSystems."/" = {
            device = lib.mkForce "/dev/vda2";
            fsType = lib.mkForce "ext4";
          };
        }
      ];
    };

  staged = evalPools {
    ocean = {
      importService = "keystone-device-backup-import-ocean.service";
    };
  };

  optionalPool = evalPools {
    lake = {
      optional = true;
      importPool = true;
      mountChildren = true;
      keyFile = "zfs-lake.mount";
      conditionPathExists = [ "/dev/disk/by-id/test-disk" ];
    };
  };

  oceanSvc = staged.config.systemd.services.ocean-crypt-load-key;
  lakeSvc = optionalPool.config.systemd.services.lake-crypt-load-key;
  lakeTimer = optionalPool.config.systemd.timers.lake-crypt-load-key;
in
assert lib.assertMsg (
  builtins.elem "k3s.service" oceanSvc.requiredBy
  && builtins.elem "k3s.service" oceanSvc.before
  && builtins.elem "keystone-zfs-fleet-datasets.service" oceanSvc.requiredBy
  && builtins.elem "keystone-device-backup-import-ocean.service" oceanSvc.requires
) "Required secondary encrypted pool must stage after import and before fleet datasets + k3s";
assert lib.assertMsg (
  !(staged.config.systemd.timers ? ocean-crypt-load-key)
) "Required secondary encrypted pool must not create a boot timer";
assert lib.assertMsg (
  lakeSvc.wantedBy == [ ]
  && lakeSvc.requiredBy == [ ]
  && lakeSvc.serviceConfig.RemainAfterExit == false
  && builtins.elem "multi-user.target" lakeSvc.after
  && lakeTimer.timerConfig.OnBootSec == "30s"
  && lib.hasInfix ''ENV{DEVLINKS}=="*/dev/disk/by-id/test-disk*"'' optionalPool.config.services.udev.extraRules
  && lib.hasInfix ''ENV{SYSTEMD_WANTS}+="lake-crypt-load-key.service"'' optionalPool.config.services.udev.extraRules
) "Optional secondary encrypted pool must run via non-blocking timer and udev hot-plug rule";
pkgs.runCommand "encrypted-pools-evaluation" { } ''
  test -d ${staged.config.systemd.units."ocean-crypt-load-key.service".unit}
  test -d ${optionalPool.config.systemd.units."lake-crypt-load-key.service".unit}
  touch "$out"
''
