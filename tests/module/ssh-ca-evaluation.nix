# Verify keystone.os.ssh.trustedUserCaKeys in both default (empty) and enabled
# configurations, while preserving static keystone.hardwareKey.rootKeys
# break-glass fallback.
{
  pkgs,
  lib,
  self,
}:
let
  nixosSystem = import "${pkgs.path}/nixos/lib/eval-config.nix";

  caKey1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOpenBaoTestCaKeyOne00000000000000000000001 openbao-ssh-ca-primary";
  caKey2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOpenBaoTestCaKeyTwo00000000000000000000002 openbao-ssh-ca-secondary";
  hardwareRootKey = "sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAITestHardwareKeyFallback00000000000000000000AAAABHNzaDo= yubi-test";

  evalSsh =
    {
      sshConfig ? { },
      extraModules ? [ ],
    }:
    nixosSystem {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          networking.hostName = "ssh-ca-test";

          keystone.hosts.ssh-ca-test = {
            hostname = "ssh-ca-test";
            role = "server";
          };

          keystone.os = {
            enable = true;
            ssh = sshConfig;
            storage = {
              type = "lvm";
              devices = [ "/dev/vda" ];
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
      ]
      ++ extraModules;
    };

  defaultEval = evalSsh { };

  enabledEval = evalSsh {
    sshConfig = {
      trustedUserCaKeys = [
        caKey1
        caKey2
      ];
    };
    extraModules = [
      {
        keystone.keys.testuser.hardwareKeys.yubi-test = {
          publicKey = hardwareRootKey;
        };
        keystone.hardwareKey = {
          enable = true;
          rootKeys = [ "testuser/yubi-test" ];
        };
      }
    ];
  };

  caKeysFile = enabledEval.config.services.openssh.settings.TrustedUserCAKeys;

  sshDisabledWithCaEval = evalSsh {
    sshConfig = {
      enable = false;
      trustedUserCaKeys = [ caKey1 ];
    };
  };
in
assert lib.assertMsg (
  !(defaultEval.config.services.openssh.settings ? TrustedUserCAKeys)
) "TrustedUserCAKeys must be absent by default";
assert lib.assertMsg (
  enabledEval.config.services.openssh.settings ? TrustedUserCAKeys
  && builtins.elem hardwareRootKey enabledEval.config.users.users.root.openssh.authorizedKeys.keys
) "Enabled SSH CA must configure TrustedUserCAKeys and preserve static hardwareKey.rootKeys";
assert lib.assertMsg (
  !sshDisabledWithCaEval.config.services.openssh.enable
  && sshDisabledWithCaEval.config.services.openssh.settings ? TrustedUserCAKeys
) "TrustedUserCAKeys must still be configured when keystone.os.ssh.enable = false";
pkgs.runCommand "ssh-ca-evaluation" { } ''
  test -f ${caKeysFile}
  grep -Fxq ${lib.escapeShellArg caKey1} ${caKeysFile}
  grep -Fxq ${lib.escapeShellArg caKey2} ${caKeysFile}
  touch "$out"
''
