# Verify keystone.os.tailscale.encryptState defaults to keystone.os.tpm.enable
# and passes --encrypt-state to tailscaled accordingly.
{
  pkgs,
  lib,
  self,
}:
let
  nixosSystem = import "${pkgs.path}/nixos/lib/eval-config.nix";

  evalTailscale =
    {
      tpmEnable ? null,
      encryptState ? null,
    }:
    nixosSystem {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          networking.hostName = "tailscale-tpm-test";

          keystone.hosts.tailscale-tpm-test = {
            hostname = "tailscale-tpm-test";
            role = "client";
          };

          keystone.os = {
            enable = true;
            tailscale = {
              enable = true;
            }
            // lib.optionalAttrs (encryptState != null) {
              inherit encryptState;
            };
            storage = {
              type = "lvm";
              devices = [ "/dev/vda" ];
            };
            users.testuser = {
              fullName = "Test User";
              initialPassword = "testpass";
              admin = true;
            };
          }
          // lib.optionalAttrs (tpmEnable != null) {
            tpm.enable = tpmEnable;
          };

          fileSystems."/" = {
            device = lib.mkForce "/dev/vda2";
            fsType = lib.mkForce "ext4";
          };
        }
      ];
    };

  defaultTpm = evalTailscale { };
  noTpm = evalTailscale { tpmEnable = false; };
  explicitOptOut = evalTailscale {
    tpmEnable = true;
    encryptState = false;
  };
  explicitOptIn = evalTailscale {
    tpmEnable = false;
    encryptState = true;
  };

  hasEncryptState =
    cfg: builtins.elem "--encrypt-state" cfg.config.services.tailscale.extraDaemonFlags;
in
assert lib.assertMsg (
  defaultTpm.config.keystone.os.tailscale.encryptState && hasEncryptState defaultTpm
) "Tailscale must enable --encrypt-state by default when keystone.os.tpm.enable is true";
assert lib.assertMsg (
  !noTpm.config.keystone.os.tailscale.encryptState && !(hasEncryptState noTpm)
) "Tailscale must disable --encrypt-state by default when keystone.os.tpm.enable is false";
assert lib.assertMsg (
  !explicitOptOut.config.keystone.os.tailscale.encryptState && !(hasEncryptState explicitOptOut)
) "Tailscale must allow opting out of --encrypt-state when keystone.os.tpm.enable is true";
assert lib.assertMsg (
  explicitOptIn.config.keystone.os.tailscale.encryptState && hasEncryptState explicitOptIn
) "Tailscale must allow opting in to --encrypt-state when keystone.os.tpm.enable is false";
pkgs.runCommand "tailscale-tpm-evaluation" { } ''
  touch "$out"
''
