# OS module evaluation test
#
# This test verifies that the OS module evaluates correctly with various
# configuration options. It doesn't boot a VM (which would require disko
# to actually partition disks), but validates the module's NixOS options
# and configuration generation.
#
# Build: nix build .#checks.x86_64-linux.os-evaluation
#
{
  pkgs,
  lib,
  self,
}:
# This is a simple evaluation test, not a VM test
# We verify the module evaluates without errors for various configurations
let
  nixosSystem = import "${pkgs.path}/nixos/lib/eval-config.nix";

  eval =
    name: modules:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ]
        ++ modules;
      };
      servicesJson = builtins.toJSON (builtins.attrNames result.config.systemd.services);
      socketsJson = builtins.toJSON (builtins.attrNames result.config.systemd.sockets);
    in
    pkgs.runCommand "eval-${name}" { } ''
      echo "Evaluating ${name}..."
      echo "  Services: ${servicesJson}"
      echo "  Sockets: ${socketsJson}"
      touch $out
    '';

  # Evaluate a module set and assert keystone.os.adminUsername resolves
  # to `expected`. Pins the auto-derivation from the admin flag.
  assertAdminUsername =
    name: expected: modules:
    let
      result = (import "${pkgs.path}/nixos/lib/eval-config.nix") {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ]
        ++ modules;
      };
      actual = result.config.keystone.os.adminUsername;
    in
    pkgs.runCommand "admin-username-${name}" { } ''
      if [ "${actual}" != "${expected}" ]; then
        echo "FAIL: ${name}: expected adminUsername=${expected}, got ${actual}" >&2
        exit 1
      fi
      echo "OK: ${name}: adminUsername=${actual}"
      touch $out
    '';

  # Evaluate a module set and assert at least one failing assertion contains
  # `expectedText`. adminUsername itself still resolves (to its default) —
  # the assertion list is what flags the invalid config.
  assertHasFailingAssertion =
    name: expectedText: modules:
    let
      result = (import "${pkgs.path}/nixos/lib/eval-config.nix") {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ]
        ++ modules;
      };
      failing = builtins.filter (a: !a.assertion) result.config.assertions;
      matched = builtins.any (a: lib.hasInfix expectedText a.message) failing;
    in
    pkgs.runCommand "admin-assertion-${name}" { } ''
      ${
        if matched then
          ''echo "OK: ${name}: assertion containing '${expectedText}' fired"''
        else
          ''
            echo "FAIL: ${name}: expected a failing assertion containing '${expectedText}'" >&2
            exit 1
          ''
      }
      touch $out
    '';

  assertConsoleMode =
    name: expected: modules:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ]
        ++ modules;
      };
      actual = result.config.boot.loader.systemd-boot.consoleMode;
    in
    pkgs.runCommand "systemd-boot-console-mode-${name}" { } ''
      if [ "${actual}" != "${expected}" ]; then
        echo "FAIL: ${name}: expected consoleMode=${expected}, got ${actual}" >&2
        exit 1
      fi
      echo "OK: ${name}: consoleMode=${actual}"
      touch $out
    '';

  assertKernelPolicy =
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ];
      };
      kernelPackages = result.config.boot.kernelPackages;
      zfsPackage = result.config.boot.zfs.package;
      zfsModule = kernelPackages.${zfsPackage.kernelModuleAttribute};
      patched =
        (result.extendModules {
          modules = [
            {
              boot.kernelPatches = [
                {
                  name = "zfs-final-kernel-regression";
                  patch = null;
                  structuredExtraConfig.DEBUG_INFO_BTF = lib.mkForce lib.kernel.no;
                }
              ];
            }
          ];
        }).config.boot.kernelPackages;
      valid =
        patched.kernel.drvPath != kernelPackages.kernel.drvPath
        && patched.zfs_2_4.kernel.drvPath == patched.kernel.drvPath
        && kernelPackages.kernel.version == "7.2.8"
        && zfsPackage.version == "2.4.4"
        && !(zfsModule.meta.broken or false);
    in
    pkgs.runCommand "linux-7-2-zfs-kernel-policy" { } ''
      ${lib.optionalString (!valid) ''
        echo 'FAIL: expected Linux 7.2.8 with a buildable OpenZFS 2.4.4 module' >&2
        echo 'kernel=${kernelPackages.kernel.version}' >&2
        echo 'zfs=${zfsPackage.version}' >&2
        echo 'module=${zfsModule.name}' >&2
        exit 1
      ''}
      echo 'OK: kernel=${kernelPackages.kernel.version} zfs=${zfsPackage.version} module=${zfsModule.name}'
      touch $out
    '';

  assertNixChannelPolicy =
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ];
      };
      channelEnabled = result.config.nix.channel.enable;
      hasLegacyChannelPath = builtins.elem "/nix/var/nix/profiles/per-user/root/channels" result.config.nix.nixPath;
    in
    pkgs.runCommand "nix-channel-policy" { } ''
      ${lib.optionalString channelEnabled ''
        echo 'FAIL: legacy Nix channels are enabled' >&2
        exit 1
      ''}
      ${lib.optionalString hasLegacyChannelPath ''
        echo 'FAIL: NIX_PATH contains the legacy root channel path' >&2
        exit 1
      ''}
      echo 'OK: legacy Nix channels and their search path are disabled'
      touch $out
    '';

  assertDiskBootstrapPassword =
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            nixpkgs.overlays = [ self.overlays.default ];
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            networking.hostId = "12345678";
            keystone.os = {
              enable = true;
              storage = {
                type = "lvm";
                devices = [ "/dev/disk/by-id/test-disk" ];
              };
            };
          }
        ];
      };
      actual = result.config.keystone.os.storage.luksPasswordFile;
      diskoFile = result.config.disko.devices.disk.root.content.partitions.root.content.passwordFile;
      staticFileGone = !(builtins.pathExists ../../modules/os/scripts/credstore-password);
      hasOnboard = builtins.any (
        p: (p.name or "") == "keystone-onboard"
      ) result.config.environment.systemPackages;
    in
    pkgs.runCommand "disk-bootstrap-password" { } ''
      if [ ${lib.escapeShellArg actual} != /run/keystone-disk-unlock ]; then
        echo 'FAIL: luksPasswordFile does not default to /run/keystone-disk-unlock' >&2
        exit 1
      fi
      if [ ${lib.escapeShellArg diskoFile} != /run/keystone-disk-unlock ]; then
        echo 'FAIL: disko LUKS passwordFile does not point to /run/keystone-disk-unlock' >&2
        exit 1
      fi
      ${lib.optionalString (!staticFileGone) ''
        echo 'FAIL: legacy static modules/os/scripts/credstore-password still exists' >&2
        exit 1
      ''}
      ${lib.optionalString (!hasOnboard) ''
        echo 'FAIL: keystone-onboard is not installed when TPM is enabled' >&2
        exit 1
      ''}
      echo 'OK: root-disk LUKS passwordFile is runtime /run/keystone-disk-unlock and keystone-onboard is present'
      touch $out
    '';

  assertPowerPolicy =
    name: hostKind: expectPolicy:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os = {
              enable = true;
              inherit hostKind;
              power.suspendThenHibernate.enable = true;
              storage = {
                type = "lvm";
                devices = [ "/dev/vda" ];
                swap.size = "16G";
                hibernate.enable = true;
              };
              users.testuser = {
                fullName = "Test User";
                initialPassword = "testpass";
                admin = true;
              };
            };
            fileSystems."/" = {
              device = lib.mkForce "/dev/pool/root";
              fsType = lib.mkForce "ext4";
            };
          }
        ];
      };
      sleepSettings = result.config.systemd.sleep.settings.Sleep;
      hasPolicy = sleepSettings ? HibernateDelaySec;
      marker = result.config.environment.etc ? "keystone/suspend-then-hibernate";
      valid =
        hasPolicy == expectPolicy
        && marker == expectPolicy
        && (!expectPolicy || sleepSettings.HibernateDelaySec == "2h")
        && (!expectPolicy || sleepSettings.HibernateOnACPower == false);
    in
    pkgs.runCommand "power-policy-${name}" { } ''
      ${lib.optionalString (!valid) ''
        echo 'FAIL: ${name}: unexpected suspend-then-hibernate policy' >&2
        exit 1
      ''}
      echo "OK: ${name}: policy=${if expectPolicy then "enabled" else "disabled"}"
      touch $out
    '';

  assertConsoleSleepPolicy =
    name: extraModule: expectEnabled: expectedHostKind:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os = {
              enable = true;
              storage.enable = false;
              users.testuser = {
                fullName = "Test User";
                initialPassword = "testpass";
                admin = true;
              };
            };
            fileSystems."/" = {
              device = lib.mkForce "/dev/vda1";
              fsType = lib.mkForce "ext4";
            };
          }
          extraModule
        ];
      };
      hasKernelParam = builtins.elem "consoleblank=60" result.config.boot.kernelParams;
      hasService = result.config.systemd.services ? keystone-console-dpms-sleep;
      svc = result.config.systemd.services.keystone-console-dpms-sleep or { };
      serviceValid =
        !expectEnabled
        || (
          hasService
          && (svc.serviceConfig.Environment or "") == "TERM=linux"
          && (svc.serviceConfig.StandardInput or "") == "file:/dev/tty1"
          && (svc.serviceConfig.StandardOutput or "") == "tty"
          && (svc.serviceConfig.TimeoutStartSec or "") == "10s"
          && (svc.serviceConfig.TTYPath or "") == "/dev/tty1"
          && (svc.unitConfig.ConditionPathExists or "") == "/dev/tty1"
          && lib.hasInfix "--powersave powerdown" (svc.serviceConfig.ExecStart or "")
        );
      logLevelValid = !expectEnabled || result.config.boot.consoleLogLevel == 3;
      hostKindValid = result.config.keystone.os.hostKind == expectedHostKind;
      valid =
        hostKindValid
        && result.config.keystone.os.power.consoleSleep.enable == expectEnabled
        && hasKernelParam == expectEnabled
        && hasService == expectEnabled
        && serviceValid
        && logLevelValid;
    in
    pkgs.runCommand "console-sleep-${name}" { } ''
      ${lib.optionalString (!valid) ''
        echo 'FAIL: ${name}: unexpected consoleSleep policy (expectEnabled=${lib.boolToString expectEnabled}, actual=${lib.boolToString result.config.keystone.os.power.consoleSleep.enable}, hasKernelParam=${lib.boolToString hasKernelParam}, hasService=${lib.boolToString hasService})' >&2
        exit 1
      ''}
      echo "OK: ${name}: consoleSleep=${if expectEnabled then "enabled" else "disabled"}"
      touch $out
    '';

  assertLvmHibernateLayout =
    let
      result = (import "${pkgs.path}/nixos/lib/eval-config.nix") {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os = {
              enable = true;
              storage = {
                type = "lvm";
                devices = [ "/dev/vda" ];
                swap.size = "16G";
                hibernate.enable = true;
              };
              users.testuser = {
                fullName = "Test User";
                initialPassword = "testpass";
                admin = true;
              };
            };
          }
        ];
      };
      luksNames = builtins.attrNames result.config.boot.initrd.luks.devices;
      resumeDevice = result.config.boot.resumeDevice;
    in
    pkgs.runCommand "lvm-hibernate-layout" { } ''
      ${lib.optionalString (luksNames != [ "cryptroot" ]) ''
        echo 'FAIL: expected one LUKS device named cryptroot, got ${builtins.toJSON luksNames}' >&2
        exit 1
      ''}
      ${lib.optionalString (resumeDevice != "/dev/pool/swap") ''
        echo 'FAIL: expected resume device /dev/pool/swap, got ${resumeDevice}' >&2
        exit 1
      ''}
      echo "OK: one LUKS device contains the root and resume LVs"
      touch $out
    '';

  # The recovery specialisation clears the unlock hints on every initrd LUKS
  # target, so assert it for both storage backends: each names its container
  # differently (lvm -> cryptroot, zfs -> credstore) and the module derives
  # the names from the initrd table rather than from the backend.
  assertPassphraseRecovery =
    let
      mkCase =
        {
          type,
          luksName,
        }:
        let
          config' =
            (nixosSystem {
              system = "x86_64-linux";
              modules = [
                self.nixosModules.operating-system
                ({ config, ... }: {
                  system.stateVersion = "25.05";
                  nixpkgs.overlays = [ self.overlays.default ];
                  boot.initrd.luks.devices.${luksName}.bypassWorkqueues = true;
                  # Use makeInitrdNG's normal symlink layout without building
                  # a kernel and full initrd in this module evaluation check.
                  system.build.initialRamdisk = lib.mkForce (
                    pkgs.makeInitrdNG {
                      name = "passphrase-recovery-test-${type}";
                      compressor = "gzip";
                      contents = [
                        {
                          source = config.boot.initrd.systemd.contents."/etc/crypttab".source;
                          target = "/etc/crypttab";
                        }
                      ];
                    }
                  );
                  keystone = {
                    os = {
                      enable = true;
                      storage = {
                        inherit type;
                        devices = [ "/dev/vda" ];
                      };
                      tpm.enable = true;
                    };
                    # Recorded enrollment state is what makes hardware-keys
                    # contribute fido2-device=auto, the cross-module hint the
                    # specialisation has to clear.
                    hardwareKeys.yubi-test = "12345";
                    hardwareKeyLuksTargets = [ luksName ];
                    hardwareKeyState.luks.${luksName} = {
                      uuid = "00000000-0000-0000-0000-000000000001";
                      enrollments.yubi-test.token = 1;
                    };
                  };
                })
              ];
            }).config;
          device = config'.boot.initrd.luks.devices.${luksName};
          normalOptions = device.crypttabExtraOpts;
          normalInitrd = "${config'.system.build.initialRamdisk}/initrd";
          recoveryInitrd = "${config'.system.build.passphraseRecoveryInitrd}/initrd";
          recoveryCrypttab = config'.system.build.passphraseRecoveryCrypttab;
          builderCommands = config'.system.systemBuilderCommands or config'.system.extraSystemBuilderCmds;
          expectedCrypttab = "${luksName} ${device.device} - ${lib.optionalString device.allowDiscards "discard,"}no-read-workqueue,no-write-workqueue";
        in
        # FIDO2 and TPM hints come from different modules, so check both
        # are enabled for normal boot before asserting recovery clears them.
        lib.optionalString
          (
            !lib.all (hint: lib.elem hint normalOptions) [
              "fido2-device=auto"
              "tpm2-device=auto"
            ]
          )
          ''
            echo 'FAIL: ${type} normal boot lost its automatic unlock options: ${builtins.toJSON normalOptions}' >&2
            exit 1
          ''
        +
          lib.optionalString
            (
              (config'.specialisation ? passphrase-recovery)
              || !lib.hasInfix "$out/specialisation/passphrase-recovery/initrd" builderCommands
              || !lib.hasInfix (builtins.unsafeDiscardStringContext recoveryInitrd) builderCommands
            )
            ''
              echo 'FAIL: ${type} recovery entry is not wired to its initrd by the system builder' >&2
              exit 1
            ''
        + ''
          mkdir base overlay
          gzip -dc ${normalInitrd} | (cd base && cpio --quiet -id)
          test -L base/etc/crypttab
          grep -F 'fido2-device=auto' ${config'.boot.initrd.systemd.contents."/etc/crypttab".source}
          grep -F 'tpm2-device=auto' ${config'.boot.initrd.systemd.contents."/etc/crypttab".source}
          printf '%s\n' ${lib.escapeShellArg expectedCrypttab} | diff -u - ${recoveryCrypttab}
          size=$(stat -c %s ${normalInitrd})
          cmp -n "$size" ${normalInitrd} ${recoveryInitrd}
          dd if=${recoveryInitrd} iflag=skip_bytes skip="$(( (size + 3) / 4 * 4 ))" status=none |
            (cd overlay && cpio --quiet -id)
          test -f overlay/etc/crypttab
          test ! -L overlay/etc/crypttab
          cmp ${recoveryCrypttab} overlay/etc/crypttab
          rm -r base overlay
        '';
    in
    pkgs.runCommand "passphrase-recovery-specialisation" { nativeBuildInputs = [ pkgs.cpio ]; } ''
      ${mkCase {
        type = "lvm";
        luksName = "cryptroot";
      }}
      ${mkCase {
        type = "zfs";
        luksName = "credstore";
      }}
      echo "OK: normal boot uses hardware unlock and recovery boot uses the passphrase"
      touch $out
    '';

  # Minimal storage + fs so the OS module evaluates far enough to populate
  # users and assertions. Shared by every admin-flag test below.
  adminBase = {
    keystone.os = {
      enable = true;
      storage = {
        type = "zfs";
        devices = [ "/dev/vda" ];
      };
    };
    networking.hostId = "deadbeef";
    fileSystems."/" = {
      device = lib.mkForce "rpool/crypt/system";
      fsType = lib.mkForce "zfs";
    };
  };

  assertZfsArcPolicy =
    let
      evaluate =
        arcMax:
        nixosSystem {
          system = "x86_64-linux";
          modules = [
            self.nixosModules.operating-system
            {
              system.stateVersion = "25.05";
              keystone.os = {
                enable = true;
                storage = {
                  enable = false;
                  type = "zfs";
                  zfs.arcMax = arcMax;
                };
              };
            }
          ];
        };
      automatic = (evaluate null).config;
      explicit = (evaluate "8G").config;
      hasArcParameter = cfg: builtins.any (lib.hasPrefix "zfs.zfs_arc_max=") cfg.boot.kernelParams;
      valid =
        !hasArcParameter automatic
        && !(builtins.hasAttr "keystone-zfs-arc-limit" automatic.systemd.services)
        && !(builtins.hasAttr "keystone-zfs-arc-limit" explicit.systemd.services)
        && builtins.elem "zfs.zfs_arc_max=8589934592" explicit.boot.kernelParams;
    in
    pkgs.runCommand "zfs-arc-policy" { } ''
      ${lib.optionalString (!valid) ''
        echo 'FAIL: automatic and explicit ZFS ARC policies do not match the option contract' >&2
        exit 1
      ''}
      echo 'OK: null leaves ARC sizing to OpenZFS; explicit limits use a kernel parameter'
      touch $out
    '';

  # Evaluate a module set and assert the named user's group membership.
  # The assertion is scoped to the `includes`/`excludes` lists — the user
  # MUST have every group in `includes` and MUST NOT have any group in
  # `excludes`, but MAY have additional groups not listed in either.
  # Pins _autoUserGroups sink wiring from the capability modules.
  assertUserGroups =
    name: username: includes: excludes: modules:
    let
      result = (import "${pkgs.path}/nixos/lib/eval-config.nix") {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
          }
        ]
        ++ modules;
      };
      userGroups = result.config.users.users.${username}.extraGroups;
      missing = builtins.filter (g: !(builtins.elem g userGroups)) includes;
      unexpected = builtins.filter (g: builtins.elem g userGroups) excludes;
      ok = missing == [ ] && unexpected == [ ];
      groupsJson = builtins.toJSON userGroups;
      missingJson = builtins.toJSON missing;
      unexpectedJson = builtins.toJSON unexpected;
    in
    pkgs.runCommand "user-groups-${name}" { } ''
      ${
        if ok then
          ''
            echo "OK: ${name}: ${username} groups = ${groupsJson}"
          ''
        else
          ''
            echo "FAIL: ${name}: ${username} groups = ${groupsJson}" >&2
            echo "  missing: ${missingJson}" >&2
            echo "  unexpected: ${unexpectedJson}" >&2
            exit 1
          ''
      }
      touch $out
    '';

  assertHypervisorMode =
    name:
    {
      server,
      client ? null,
      expectedClient,
      expectedLocalAutoconnect ? false,
    }:
    let
      result = (import "${pkgs.path}/nixos/lib/eval-config.nix") {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          self.nixosModules.desktop
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.desktop.enable = true;
            keystone.os = {
              enable = true;
              storage = {
                type = "lvm";
                devices = [ "/dev/vda" ];
              };
              hypervisor = {
                enable = server;
                defaultUri = "qemu+ssh://admin@ocean/system";
                connections = [
                  "qemu:///system"
                  "qemu+ssh://admin@workstation/system"
                ];
              }
              // lib.optionalAttrs (client != null) { client.enable = client; };
              users.testuser = {
                fullName = "Test User";
                initialPassword = "testpass";
                admin = true;
                desktop.enable = true;
              };
            };
            fileSystems."/" = {
              device = lib.mkForce "/dev/pool/root";
              fsType = lib.mkForce "ext4";
            };
          }
        ];
      };
      serviceNames = builtins.attrNames result.config.systemd.services;
      socketNames = builtins.attrNames result.config.systemd.sockets;
      hasLibvirtUnits = builtins.any (unit: lib.hasPrefix "libvirt" unit) (serviceNames ++ socketNames);
      actualServer = result.config.virtualisation.libvirtd.enable;
      actualClient = result.config.programs.virt-manager.enable;
      hasEmbeddedHm = result.options ? home-manager;
      connections =
        if hasEmbeddedHm then
          result.config.home-manager.users.testuser.dconf.settings."org/virt-manager/virt-manager/connections"
        else
          { autoconnect = [ ]; };
      actualAutoconnect =
        if hasEmbeddedHm && expectedClient then toString connections.autoconnect else "";
      ok =
        actualServer == server
        && hasLibvirtUnits == server
        && actualClient == expectedClient
        && (
          !hasEmbeddedHm
          || (
            (!expectedClient || lib.hasInfix "qemu+ssh://admin@ocean/system" actualAutoconnect)
            && (!expectedClient || lib.hasInfix "qemu+ssh://admin@workstation/system" actualAutoconnect)
            && lib.hasInfix "qemu:///system" actualAutoconnect == expectedLocalAutoconnect
          )
        );
    in
    pkgs.runCommand "hypervisor-${name}" { } ''
      ${lib.optionalString (!ok) ''
        echo "FAIL: hypervisor ${name} mode did not match its expected state" >&2
        echo 'server=${builtins.toJSON actualServer}' >&2
        echo 'client=${builtins.toJSON actualClient}' >&2
        echo 'libvirtUnits=${builtins.toJSON hasLibvirtUnits}' >&2
        echo 'autoconnect=${builtins.toJSON actualAutoconnect}' >&2
        exit 1
      ''}
      echo "OK: hypervisor ${name} mode"
      touch $out
    '';

  assertMdnsOwnership =
    name:
    {
      avahiEnable,
      resolvedEnable,
      networkManagerEnable,
    }:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os.services = {
              avahi.enable = avahiEnable;
              resolved.enable = resolvedEnable;
            };
            networking.networkmanager.enable = networkManagerEnable;
          }
        ];
      };
      avahi = result.config.services.avahi;
      publish = avahi.settings.publish;
      avahiWarnings = lib.filter (lib.hasInfix "services.avahi.publish.") result.config.warnings;
      actualResolved = result.config.services.resolved.enable;
      actualResolvedMdns = result.config.services.resolved.settings.Resolve.MulticastDNS;
      actualNetworkManagerDns = result.config.networking.networkmanager.dns;
      expectedNetworkManagerDns = if resolvedEnable then "systemd-resolved" else "default";
      hasNetworkManagerConfig = builtins.hasAttr "NetworkManager/NetworkManager.conf" result.config.environment.etc;
      networkManagerConfig =
        if hasNetworkManagerConfig then
          result.config.environment.etc."NetworkManager/NetworkManager.conf".source
        else
          null;
      ok =
        avahi.enable == avahiEnable
        && publish.publish-addresses == avahiEnable
        && publish.publish-domain == avahiEnable
        && publish.publish-hinfo == avahiEnable
        && publish.publish-workstation == avahiEnable
        && publish.disable-publishing != avahiEnable
        && publish.disable-user-service-publishing != avahiEnable
        && avahiWarnings == [ ]
        && actualResolved == resolvedEnable
        && actualResolvedMdns == false
        && actualNetworkManagerDns == expectedNetworkManagerDns
        && hasNetworkManagerConfig == networkManagerEnable;
    in
    pkgs.runCommand "mdns-ownership-${name}" { } ''
      ${lib.optionalString (!ok) ''
        echo "FAIL: mDNS ownership ${name} did not match its expected state" >&2
        echo 'avahi=${builtins.toJSON avahi.enable}' >&2
        echo 'avahiPublish=${builtins.toJSON publish}' >&2
        printf '%s\n' ${lib.escapeShellArg (builtins.toJSON avahiWarnings)} >&2
        echo 'resolved=${builtins.toJSON actualResolved}' >&2
        echo 'resolvedMdns=${builtins.toJSON actualResolvedMdns}' >&2
        echo 'networkManagerDns=${builtins.toJSON actualNetworkManagerDns}' >&2
        echo 'hasNetworkManagerConfig=${builtins.toJSON hasNetworkManagerConfig}' >&2
        exit 1
      ''}
      ${lib.optionalString networkManagerEnable ''
        if ! grep -Fqx 'connection.mdns=0' ${networkManagerConfig}; then
          echo 'FAIL: rendered NetworkManager [connection] policy lacks connection.mdns=0' >&2
          cat ${networkManagerConfig} >&2
          exit 1
        fi
        if grep -Fqx 'mdns=0' ${networkManagerConfig}; then
          echo 'FAIL: rendered NetworkManager policy contains the ineffective unqualified mdns key' >&2
          cat ${networkManagerConfig} >&2
          exit 1
        fi
      ''}
      echo "OK: mDNS ownership ${name}"
      touch $out
    '';

  assertReleaseBootstrap =
    name: enable:
    let
      fixturePassword = "ephemeral-eval-fixture-only";
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os.releaseBootstrap = {
              inherit enable;
              password = lib.mkIf enable fixturePassword;
            };
          }
        ];
      };
      root = result.config.users.users.root;
      ssh = result.config.services.openssh.settings;
      passwordIsBootstrap = (root.initialPassword or null) == fixturePassword;
      passwordSshEnabled = ssh.PermitRootLogin == "yes" && ssh.PasswordAuthentication;
      ok =
        if enable then
          passwordIsBootstrap && passwordSshEnabled
        else
          (root.initialPassword or null) == null && !passwordSshEnabled;
    in
    pkgs.runCommand "release-bootstrap-${name}" { } ''
      ${lib.optionalString (!ok) ''
        echo "FAIL: release bootstrap ${name} has the wrong root SSH policy" >&2
        exit 1
      ''}
      echo "OK: release bootstrap ${name}"
      touch $out
    '';

  assertZfsUserHomeBootstrap =
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            boot.loader.systemd-boot.enable = true;
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
            };
          }
        ];
      };
      createHome = result.config.users.users.alice.createHome;
      before = result.config.systemd.services.create-user-homes.before;
      beforeHomeManager = builtins.elem "ks-home-apply@alice.service" before;
    in
    pkgs.runCommand "zfs-user-home-bootstrap" { } ''
      ${lib.optionalString (!createHome || !beforeHomeManager) ''
        echo 'FAIL: ZFS user home is not created before Home Manager' >&2
        exit 1
      ''}
      echo 'OK: ZFS user home is created before Home Manager'
      touch $out
    '';

  assertSmartMetricsWarning =
    name:
    {
      alloy,
      node,
      external ? false,
      warning,
    }:
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            system.stateVersion = "25.05";
            keystone.os.observability.smartMetrics = {
              enable = true;
              externalCollector = external;
            };
            services.alloy.enable = alloy;
            services.prometheus.exporters.node.enable = node;
          }
        ];
      };
      hasWarning = lib.any (lib.hasInfix "keystone.os.observability.smartMetrics is enabled") result.config.warnings;
    in
    assert lib.assertMsg (hasWarning == warning) "Unexpected SMART metrics warning state for ${name}";
    pkgs.runCommand "smart-metrics-warning-${name}" { } ''
      touch "$out"
    '';

  assertInstallerWrapper =
    let
      result = nixosSystem {
        system = "x86_64-linux";
        modules = [
          self.nixosModules.operating-system
          adminBase
          {
            networking.hostName = "installer-test";
            nixpkgs.overlays = [ self.overlays.default ];
            system.stateVersion = "25.05";
            # This fixture cannot evaluate the ISO. The host package must
            # still evaluate and build without accessing the installer inputs.
            keystone.os.installer._keystoneInputs = lib.mkForce { };
          }
        ];
      };
      wrapper = lib.findFirst (
        pkg: (pkg.name or "") == "build-iso"
      ) (throw "Expected the installed build-iso wrapper") result.config.environment.systemPackages;
      fakeNix = pkgs.writeShellScriptBin "nix" ''
        printf '%s\n' "$@" > invocation
      '';
    in
    pkgs.runCommand "installer-wrapper" { nativeBuildInputs = [ fakeNix ]; } ''
      unset KS_FLAKE
      iso_attr=nixosConfigurations.installer-test.config.keystone.os.installer.isoImage
      ${wrapper}/bin/build-iso --dry-run
      printf '%s\n' build "${result.config.keystone.systemFlake.path}#$iso_attr" -o installer-iso --dry-run > expected
      diff -u expected invocation

      KS_FLAKE=path:/fleet ${wrapper}/bin/build-iso
      printf '%s\n' build "path:/fleet#$iso_attr" -o installer-iso > expected
      diff -u expected invocation

      KS_FLAKE=path:/fleet ${wrapper}/bin/build-iso --verbose --flake "path:/another fleet" --host custom-key
      printf '%s\n' build "path:/another fleet#nixosConfigurations.custom-key.config.keystone.os.installer.isoImage" -o installer-iso --verbose > expected
      diff -u expected invocation
      touch "$out"
    '';

  tests = {
    installer-wrapper = assertInstallerWrapper;
    release-bootstrap-enabled = assertReleaseBootstrap "enabled" true;
    release-bootstrap-disabled = assertReleaseBootstrap "disabled" false;
    systemd-boot-console-mode-default = assertConsoleMode "default" "max" [ adminBase ];
    systemd-boot-console-mode-override = assertConsoleMode "override" "keep" [
      adminBase
      { boot.loader.systemd-boot.consoleMode = "keep"; }
    ];
    laptop-power-policy = assertPowerPolicy "laptop" "laptop" true;
    workstation-power-policy = assertPowerPolicy "workstation" "workstation" false;
    server-power-policy = assertPowerPolicy "server" "server" false;
    mdns-ownership-enabled = assertMdnsOwnership "enabled" {
      avahiEnable = true;
      resolvedEnable = true;
      networkManagerEnable = true;
    };
    mdns-ownership-disabled = assertMdnsOwnership "disabled" {
      avahiEnable = false;
      resolvedEnable = false;
      networkManagerEnable = false;
    };
    smart-metrics-warning-alloy = assertSmartMetricsWarning "alloy" {
      alloy = true;
      node = false;
      warning = false;
    };
    smart-metrics-warning-node = assertSmartMetricsWarning "node" {
      alloy = false;
      node = true;
      warning = false;
    };
    smart-metrics-warning-no-local-collector = assertSmartMetricsWarning "no-local-collector" {
      alloy = false;
      node = false;
      warning = true;
    };
    smart-metrics-warning-external-collector = assertSmartMetricsWarning "external-collector" {
      alloy = false;
      node = false;
      external = true;
      warning = false;
    };
    zfs-power-policy-rejected =
      assertHasFailingAssertion "zfs-power-policy" "Suspend-then-hibernate requires non-ZFS LVM storage."
        [
          adminBase
          {
            keystone.os = {
              hostKind = "laptop";
              power.suspendThenHibernate.enable = true;
              users.alice = {
                fullName = "Alice";
                initialPassword = "pw";
                admin = true;
              };
            };
          }
        ];
    hypervisor-server = assertHypervisorMode "server" {
      server = true;
      expectedClient = true;
      expectedLocalAutoconnect = true;
    };

    hypervisor-client-only = assertHypervisorMode "client-only" {
      server = false;
      client = true;
      expectedClient = true;
    };

    hypervisor-disabled = assertHypervisorMode "disabled" {
      server = false;
      client = false;
      expectedClient = false;
    };

    minimal-zfs = eval "minimal-zfs" [
      {
        keystone.os = {
          enable = true;
          storage = {
            type = "zfs";
            devices = [ "/dev/vda" ];
          };
          users.testuser = {
            fullName = "Test User";
            initialPassword = "testpass";
            admin = true;
          };
        };
        networking.hostId = "deadbeef";
        fileSystems."/" = {
          device = lib.mkForce "rpool/crypt/system";
          fsType = lib.mkForce "zfs";
        };
      }
    ];

    full-zfs = eval "full-zfs" [
      {
        keystone.os = {
          enable = true;
          storage = {
            type = "zfs";
            devices = [
              "/dev/vda"
              "/dev/vdb"
            ];
            mode = "mirror";
            swap.size = "16G";
            zfs = {
              compression = "zstd";
              arcMax = "8G";
              autoScrub = true;
            };
          };
          secureBoot.enable = true;
          tpm = {
            enable = true;
            pcrs = [
              1
              7
            ];
          };
          remoteUnlock = {
            enable = true;
            authorizedKeys = [ "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest123 test@localhost" ];
            port = 2222;
          };
          ssh.enable = true;
          users.admin = {
            fullName = "Admin User";
            email = "admin@example.com";
            admin = true;
            initialPassword = "adminpass";
            terminal.enable = true;
            zfs.quota = "100G";
          };
        };
        networking.hostId = "deadbeef";
        fileSystems."/" = {
          device = lib.mkForce "rpool/crypt/system";
          fsType = lib.mkForce "zfs";
        };
      }
    ];

    zfs-arc-policy = assertZfsArcPolicy;

    lvm-simple = eval "lvm-simple" [
      {
        keystone.os = {
          enable = true;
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
          device = lib.mkForce "/dev/pool/root";
          fsType = lib.mkForce "ext4";
        };
      }
    ];

    lvm-hibernate = eval "lvm-hibernate" [
      {
        keystone.os = {
          enable = true;
          storage = {
            type = "lvm";
            devices = [ "/dev/vda" ];
            swap.size = "16G";
            hibernate.enable = true;
          };
          users.testuser = {
            fullName = "Test User";
            initialPassword = "testpass";
            admin = true;
          };
        };
        fileSystems."/" = {
          device = lib.mkForce "/dev/pool/root";
          fsType = lib.mkForce "ext4";
        };
      }
    ];

    # Experimental zram module: defaults pin zstd/50%/swappiness=150.
    zram-experimental =
      let
        evalZram =
          extraModule:
          (import "${pkgs.path}/nixos/lib/eval-config.nix") {
            system = "x86_64-linux";
            modules = [
              self.nixosModules.operating-system
              {
                system.stateVersion = "25.05";
                boot.loader.systemd-boot.enable = true;
                keystone.os = {
                  enable = true;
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
                  device = lib.mkForce "/dev/pool/root";
                  fsType = lib.mkForce "ext4";
                };
              }
            ]
            ++ [ extraModule ];
          };
        result = evalZram { keystone.os.zram.enable = true; };
        defaultResult = evalZram { keystone.experimental = true; };
        z = result.config.zramSwap;
        defaultZram = defaultResult.config.zramSwap;
        swappiness = result.config.boot.kernel.sysctl."vm.swappiness";
      in
      pkgs.runCommand "zram-experimental" { } ''
        fail=0
        ${lib.optionalString defaultZram.enable ''
          echo "FAIL: zramSwap.enable expected false by default" >&2
          fail=1
        ''}
        ${lib.optionalString (!z.enable) ''
          echo "FAIL: zramSwap.enable expected true" >&2
          fail=1
        ''}
        if [ "${z.algorithm}" != "zstd" ]; then
          echo "FAIL: zramSwap.algorithm expected zstd, got ${z.algorithm}" >&2
          fail=1
        fi
        if [ "${toString z.memoryPercent}" != "50" ]; then
          echo "FAIL: zramSwap.memoryPercent expected 50, got ${toString z.memoryPercent}" >&2
          fail=1
        fi
        if [ "${toString swappiness}" != "150" ]; then
          echo "FAIL: vm.swappiness expected 150, got ${toString swappiness}" >&2
          fail=1
        fi
        if [ "$fail" -ne 0 ]; then exit 1; fi
        echo "OK: zram defaults pinned (zstd, 50%, swappiness=150)"
        touch $out
      '';

    # ZFS backup sender — host with backups declared in keystone.hosts
    zfs-backup-sender = eval "zfs-backup-sender" [
      {
        keystone.hosts = {
          workstation = {
            hostname = "workstation";
            role = "client";
            hostPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest123 workstation";
            zfs = {
              backups.rpool.targets = [
                "ocean:ocean"
                "maia:lake"
              ];
            };
          };
          ocean = {
            hostname = "ocean";
            role = "server";
            sshTarget = "ocean.ts";
            hostPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOcean ocean";
          };
          maia = {
            hostname = "maia";
            role = "server";
            sshTarget = "maia.ts";
            hostPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMaia maia";
          };
        };
        keystone.os = {
          enable = true;
          storage = {
            type = "zfs";
            devices = [ "/dev/vda" ];
          };
          users.testuser = {
            fullName = "Test User";
            initialPassword = "testpass";
            admin = true;
          };
        };
        networking.hostName = "workstation";
        networking.hostId = "deadbeef";
        fileSystems."/" = {
          device = lib.mkForce "rpool/crypt/system";
          fsType = lib.mkForce "zfs";
        };
      }
    ];

    # ZFS backup receiver — host targeted by another host's backups
    zfs-backup-receiver = eval "zfs-backup-receiver" [
      {
        keystone.hosts = {
          workstation = {
            hostname = "workstation";
            role = "client";
            hostPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest123 workstation";
            zfs = {
              backups.rpool.targets = [
                "ocean:ocean"
              ];
            };
          };
          ocean = {
            hostname = "ocean";
            role = "server";
            hostPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOcean ocean";
          };
        };
        keystone.os = {
          enable = true;
          storage = {
            type = "zfs";
            devices = [ "/dev/vda" ];
          };
          users.testuser = {
            fullName = "Test User";
            initialPassword = "testpass";
            admin = true;
          };
        };
        networking.hostName = "ocean";
        networking.hostId = "deadbeef";
        fileSystems."/" = {
          device = lib.mkForce "rpool/crypt/system";
          fsType = lib.mkForce "zfs";
        };
      }
    ];

    # Single admin flag → adminUsername derives to that user.
    admin-username-single-admin = assertAdminUsername "single-admin" "alice" [
      adminBase
      {
        keystone.os.users.alice = {
          fullName = "Alice";
          initialPassword = "pw";
          admin = true;
        };
        keystone.os.users.bob = {
          fullName = "Bob";
          initialPassword = "pw";
        };
      }
    ];

    # Explicit adminUsername matching the admin flag → valid.
    admin-username-explicit-matches = assertAdminUsername "explicit-matches" "alice" [
      adminBase
      {
        keystone.os.adminUsername = "alice";
        keystone.os.users.alice = {
          fullName = "Alice";
          initialPassword = "pw";
          admin = true;
        };
      }
    ];

    # No admin-flagged user → "requires an administrator" assertion fires.
    admin-username-no-admin-fails = assertHasFailingAssertion "no-admin" "requires an administrator" [
      adminBase
      {
        keystone.os.users.alice = {
          fullName = "Alice";
          initialPassword = "pw";
        };
      }
    ];

    # Two admin-flagged users → "Multiple users are flagged" assertion fires.
    admin-username-multi-admin-fails =
      assertHasFailingAssertion "multi-admin" "Multiple users are flagged"
        [
          adminBase
          {
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
              admin = true;
            };
            keystone.os.users.bob = {
              fullName = "Bob";
              initialPassword = "pw";
              admin = true;
            };
          }
        ];

    # Explicit adminUsername disagreeing with the admin flag → mismatch assertion fires.
    admin-username-mismatch-fails = assertHasFailingAssertion "mismatch" "not flagged admin = true" [
      adminBase
      {
        keystone.os.adminUsername = "bob";
        keystone.os.users.alice = {
          fullName = "Alice";
          initialPassword = "pw";
          admin = true;
        };
      }
    ];

    # --- _autoUserGroups sink: capability-driven admin groups ---
    #
    # Admin with containers.enable (default on) gets podman. dialout and
    # media are admin-auto even with no capability flags, because they
    # land in adminOnly unconditionally.
    auto-groups-admin-containers =
      assertUserGroups "admin-containers" "alice"
        [
          "wheel"
          "podman"
          "dialout"
          "media"
          "zfs"
        ]
        [ ]
        [
          adminBase
          {
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
              admin = true;
            };
          }
        ];

    # Admin with hypervisor.enable gets libvirtd in addition to the
    # unconditional admin groups.
    auto-groups-admin-hypervisor =
      assertUserGroups "admin-hypervisor" "alice"
        [
          "wheel"
          "libvirtd"
          "podman"
          "dialout"
          "media"
          "zfs"
        ]
        [ ]
        [
          adminBase
          {
            keystone.os.hypervisor.enable = true;
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
              admin = true;
            };
          }
        ];

    # Non-admin wheel user does NOT inherit admin-scoped groups. They
    # get wheel (because they declared it) and zfs (allUsers when ZFS
    # storage is in use) — nothing else. Hardware/service access
    # follows admin = true, not sudo.
    auto-groups-non-admin-wheel =
      assertUserGroups "non-admin-wheel" "bob" [ "wheel" "zfs" ]
        [
          "podman"
          "libvirtd"
          "dialout"
          "media"
        ]
        [
          adminBase
          {
            keystone.os.hypervisor.enable = true;
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
              admin = true;
            };
            keystone.os.users.bob = {
              fullName = "Bob";
              initialPassword = "pw";
              extraGroups = [ "wheel" ];
            };
          }
        ];

    # TODO: add a shadow-warning regression test. Reading
    # result.config.warnings from an eval-config result cascades into
    # full home-manager evaluation (systemd.services.home-manager-*
    # → claudeJsonConfig.data), which fails
    # under the local keystone-conventions derivation invalidation
    # issue. The shadow-warning code itself is simple and covered by
    # the sink wiring tests; wire the warning test once the cascade
    # is disentangled or once we can emit warnings via a narrower
    # option.

    # Containers disabled → admin does NOT get podman, but still gets
    # the unconditional admin groups (dialout, media).
    auto-groups-admin-no-containers =
      assertUserGroups "admin-no-containers" "alice"
        [
          "wheel"
          "dialout"
          "media"
          "zfs"
        ]
        [ "podman" ]
        [
          adminBase
          {
            keystone.os.containers.enable = false;
            keystone.os.users.alice = {
              fullName = "Alice";
              initialPassword = "pw";
              admin = true;
            };
          }
        ];

    console-sleep-server = assertConsoleSleepPolicy "server" {
      keystone.os.hostKind = "server";
    } true "server";

    console-sleep-server-role-auto = assertConsoleSleepPolicy "server-role-auto" {
      networking.hostName = "ocean";
      keystone.hosts.ocean = {
        hostname = "ocean";
        role = "server";
      };
    } true "server";

    console-sleep-workstation = assertConsoleSleepPolicy "workstation" {
      keystone.os.hostKind = "workstation";
    } false "workstation";

    console-sleep-laptop = assertConsoleSleepPolicy "laptop" {
      keystone.os.hostKind = "laptop";
    } false "laptop";

    console-sleep-laptop-kind-from-hosts = assertConsoleSleepPolicy "laptop-kind-from-hosts" {
      networking.hostName = "thinkpad";
      keystone.hosts.thinkpad = {
        hostname = "thinkpad";
        role = "client";
        kind = "laptop";
      };
    } false "laptop";

    console-sleep-server-opt-out = assertConsoleSleepPolicy "server-opt-out" {
      keystone.os.hostKind = "server";
      keystone.os.power.consoleSleep.enable = false;
    } false "server";
  };
in
pkgs.runCommand "test-os-evaluation"
  {
    nativeBuildInputs = (lib.attrValues tests) ++ [
      assertLvmHibernateLayout
      assertDiskBootstrapPassword
      assertKernelPolicy
      assertNixChannelPolicy
      assertPassphraseRecovery
      assertZfsUserHomeBootstrap
    ];
  }
  ''
    echo "OS module evaluation tests"
    echo "========================="
    echo ""
    echo "This test verifies that the OS module options are correctly defined"
    echo "and can be evaluated with various configurations."
    echo ""
    echo "Configurations tested:"
    echo "  - minimal-zfs: Minimal ZFS setup"
    echo "  - full-zfs: Full ZFS with all options"
    echo "  - lvm-simple: LVM-backed ext4 setup"
    echo "  - lvm-hibernate: LVM-backed ext4 with hibernation enabled"
    echo "  - kernel-policy: Linux 7.2.8 with a buildable OpenZFS 2.4.4 module"
    echo "  - nix-channel-policy: Legacy Nix channels and their search path are disabled"
    echo "  - passphrase-recovery: Recovery boot omits FIDO2 and TPM unlock options"
    echo "  - zfs-arc-policy: native OpenZFS default with an explicit override"
    echo "  - zfs-user-home-bootstrap: User homes exist before Home Manager"
    echo "  - zram-experimental: experimental keystone.os.zram defaults"
    echo ""
    echo "All configurations evaluated successfully!"
    touch $out
  ''
