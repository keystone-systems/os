# Keystone OS Storage Module
#
# Handles disk partitioning and encryption via disko:
# - ZFS pools (single disk, mirror, stripe, raidz1/2/3)
# - ext4 root and swap logical volumes inside one LUKS container
# - Credstore pattern for key management
# - SystemD initrd services for secure boot unlock
#
# See conventions/os.zfs-backup.md
# Implements REQ-001 FR-005 (Copy-on-Write Storage), FR-006 (Storage Backend Selection)
#
{
  lib,
  config,
  options,
  pkgs,
  utils,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  cfg = osCfg.storage;

  # Helper to check if swap is enabled
  enableSwap = cfg.swap.size != "0" && cfg.swap.size != "";

  # Helper to get first device (for single disk or lead device in multi-disk)
  firstDevice = if cfg.devices != [ ] then elemAt cfg.devices 0 else "/dev/null";

  # Compute device directory for ZFS import (matches devNodes)
  importDir = builtins.dirOf firstDevice;

  # Convert an explicit arcMax to bytes for the kernel parameter.
  arcMaxBytes =
    let
      # Parse size string like "4G" or "8G"
      parseSize =
        s:
        if hasSuffix "G" s then
          (toInt (removeSuffix "G" s)) * 1024 * 1024 * 1024
        else if hasSuffix "M" s then
          (toInt (removeSuffix "M" s)) * 1024 * 1024
        else
          toInt s;
    in
    parseSize cfg.zfs.arcMax;

  # Build ZFS vdev type based on mode and device count
  zfsVdevType =
    if cfg.mode == "single" then
      ""
    else if cfg.mode == "mirror" then
      "mirror"
    else if cfg.mode == "stripe" then
      ""
    else
      cfg.mode; # raidz1, raidz2, raidz3

  # Generate device list for systemd dependencies
  deviceUnits = map (p: utils.escapeSystemdPath p + ".device") cfg.devices;

  luksDevices = config.boot.initrd.luks.devices;
  enableRecovery =
    osCfg.enable
    && cfg.enable
    && config.boot.initrd.enable
    && !config.boot.isContainer
    && !config.isSpecialisation
    && luksDevices != { };
  # GRUB's install-grub.pl keys initrd secrets archives by specialisation
  # basename, so GRUB hosts retain a real NixOS specialisation with a unique
  # store path while systemd-boot and Lanzaboote use the zero-extra-eval
  # initrd overlay. Keep the GRUB specialisation guard independent of
  # boot.initrd.* so evaluating `specialisation` (from switchable-system.nix)
  # cannot recurse through stage-1.nix -> boot.initrd.luks.devices.
  useInitrdOverlay = enableRecovery && !config.boot.loader.grub.enable;
  useGrubSpecialisation =
    osCfg.enable
    && cfg.enable
    && !config.boot.isContainer
    && !config.isSpecialisation
    && config.boot.loader.grub.enable;

  # The pinned Nixpkgs removed scripted initrd. Its systemd initrd module
  # rejects boot.initrd.systemd.enable = false, so recovery can use crypttab.
  # Match nixpkgs's luksroot.nix stage1Crypttab, omitting crypttabExtraOpts.
  recoveryCrypttab = pkgs.writeText "initrd-passphrase-recovery-crypttab" (
    concatLines (
      mapAttrsToList (
        name: device:
        let
          opts =
            optional device.allowDiscards "discard"
            ++ optionals device.bypassWorkqueues [
              "no-read-workqueue"
              "no-write-workqueue"
            ]
            ++ optional (device.header != null) "header=${device.header}"
            ++ optional (device.keyFileOffset != null) "keyfile-offset=${toString device.keyFileOffset}"
            ++ optional (device.keyFileSize != null) "keyfile-size=${toString device.keyFileSize}"
            ++ optional (device.keyFileTimeout != null) "keyfile-timeout=${toString device.keyFileTimeout}s"
            ++ optional device.tryEmptyPassphrase "try-empty-password=true";
        in
        "${name} ${device.device} ${
          if device.keyFile == null then "-" else device.keyFile
        } ${concatStringsSep "," opts}"
      ) luksDevices
    )
  );

  normalInitrd = "${config.system.build.initialRamdisk}/${config.system.boot.loader.initrdFile}";
  passphraseRecoveryInitrd =
    pkgs.runCommand "initrd-passphrase-recovery" { nativeBuildInputs = [ pkgs.cpio ]; }
      ''
        mkdir -p "$out" etc
        install -m 0644 ${recoveryCrypttab} etc/crypttab
        touch -d '@1' etc/crypttab
        cat ${normalInitrd} > "$out/initrd"
        # Linux accepts an uncompressed newc archive after any compressed
        # member. Align its header and replace makeInitrdNG's crypttab symlink
        # with a regular file, leaving the parent directory untouched.
        size=$(stat -c %s "$out/initrd")
        head -c "$(( (4 - size % 4) % 4 ))" /dev/zero >> "$out/initrd"
        printf '%s\0' etc/crypttab |
          cpio --quiet -o -H newc -R +0:+0 --reproducible --null >> "$out/initrd"
      '';

in
{
  # Both systemd-boot and Lanzaboote discover entries through boot.json.
  # Extend the configured bootspec writer via `apply` rather than assigning
  # `boot.bootspec.writer`, preserving any custom writer supplied by another
  # module or consumer without option-definition conflicts.
  options.boot.bootspec.writer = mkOption {
    apply =
      baseWriter:
      if useInitrdOverlay then
        ''
          ${baseWriter}
          recovery="$out/specialisation/passphrase-recovery"
          (
            shopt -s dotglob
            for entry in "$out"/*; do
              name="''${entry##*/}"
              case "$name" in
                specialisation|initrd|${escapeShellArg config.boot.bootspec.filename}) continue ;;
              esac
              ln -s "../../$name" "$recovery/$name"
            done
          )
          boot_spec="$out/${config.boot.bootspec.filename}"
          recovery_spec="$recovery/${config.boot.bootspec.filename}"
          ${getExe pkgs.buildPackages.jq} --sort-keys \
            --arg recovery "$recovery" --arg initrd ${passphraseRecoveryInitrd}/initrd '
              ."org.nixos.specialisation.v1" = {} |
              ."org.nixos.bootspec.v1" |= (.toplevel = $recovery | .init = ($recovery + "/init") | .initrd = $initrd)
            ' "$boot_spec" > "$recovery_spec"
          ${getExe pkgs.buildPackages.jq} --sort-keys --slurpfile recovery "$recovery_spec" '
            ."org.nixos.specialisation.v1"."passphrase-recovery" = $recovery[0]
          ' "$boot_spec" > "$boot_spec.tmp"
          mv "$boot_spec.tmp" "$boot_spec"
        ''
      else
        baseWriter;
  };

  config = mkMerge [
    # Leave zfs_arc_max unset by default so OpenZFS uses its native automatic
    # sizing. An explicit limit remains available for exceptional hosts.
    (mkIf (osCfg.enable && cfg.type == "zfs" && cfg.zfs.arcMax != null) {
      boot.kernelParams = [
        "zfs.zfs_arc_max=${toString arcMaxBytes}"
      ];
    })

    # Keep a permanent boot path that uses the existing LUKS passphrase. A
    # missing FIDO2 key does not reliably make systemd fall back to a
    # passphrase, so the recovery entry must omit all automatic unlock hints.
    #
    # The targets come from the initrd's own LUKS table rather than from
    # cfg.type: hosts bring their own disko layouts, and the unlock hints are
    # contributed by more than one module (tpm2 here, fido2 from
    # modules/hardware-keys.nix), so guessing a single name misses targets that
    # would still hang waiting on a key. See the same reasoning in tpm.nix.
    (mkIf useInitrdOverlay {
      assertions = [
        {
          assertion = !(config.specialisation ? passphrase-recovery);
          message = "Keystone reserves the passphrase-recovery specialisation for LUKS recovery.";
        }
      ];

      # extraSystemBuilderCmds was renamed in nixpkgs 27.05.
      system.${
        if options.system ? systemBuilderCommands then "systemBuilderCommands" else "extraSystemBuilderCmds"
      } =
        mkAfter ''
          mkdir -p "$out/specialisation/passphrase-recovery"
          ln -s ${passphraseRecoveryInitrd}/initrd "$out/specialisation/passphrase-recovery/initrd"
        '';
    })

    (mkIf useGrubSpecialisation {
      specialisation.passphrase-recovery.configuration = {
        boot.initrd.luks.devices = genAttrs (attrNames config.boot.initrd.luks.devices) (_: {
          crypttabExtraOpts = mkForce [ ];
        });
      };
    })

    # Keep the condition on these values lazy: NixOS also reads
    # system.build.fileSystems while resolving boot.initrd.luks.devices.
    {
      system.build = {
        passphraseRecoveryCrypttab = if useInitrdOverlay then recoveryCrypttab else null;
        passphraseRecoveryInitrd = if useInitrdOverlay then passphraseRecoveryInitrd else null;
      };
    }

    # ZFS configuration
    (mkIf (osCfg.enable && cfg.enable && cfg.type == "zfs") {
      # Ensure ZFS support is enabled
      boot.supportedFilesystems = [ "zfs" ];

      # "latest" follows the fleet-wide Keystone kernel package set. That set
      # carries the matching ZFS module override, so ZFS and non-ZFS hosts boot
      # the same kernel by default.
      boot.kernelPackages =
        if cfg.zfs.kernel == "latest" then
          osCfg.kernelPackages
        else if cfg.zfs.kernel == "default" then
          pkgs.linuxPackages
        else
          cfg.zfs.kernel;

      # Build-time ZFS compatibility assertion
      assertions = [
        {
          assertion =
            let
              zfsAttr = config.boot.zfs.package.kernelModuleAttribute;
              zfsModule = config.boot.kernelPackages.${zfsAttr};
            in
            !(zfsModule.meta.broken or false);
          message = ''
            Kernel ${config.boot.kernelPackages.kernel.version} is incompatible with
            ZFS (${config.boot.zfs.package.version}).
            Pin a compatible kernel via keystone.os.storage.zfs.kernel, e.g.:
              keystone.os.storage.zfs.kernel = pkgs.linuxPackages_6_12;
          '';
        }
      ];

      # Boot loader configuration
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;

      # Complex initrd configuration for ZFS with encrypted credstore
      boot.initrd = {
        # New Nixpkgs makes systemd initrd unconditional and removes enable.
        systemd.enable = mkIf (options.boot.initrd.systemd.enable.type.name == "bool") true;
        systemd.emergencyAccess = lib.mkDefault false;

        # Disable NixOS's default zfs-import service
        systemd.services.zfs-import-rpool.enable = false;

        # Import the ZFS pool without mounting
        systemd.services.import-rpool-bare = {
          after = [ "modprobe@zfs.service" ] ++ deviceUnits;
          requires = [ "modprobe@zfs.service" ];

          # Devices in 'wants' allows degraded import if one times out
          # 'cryptsetup-pre.target' ensures this finishes before cryptsetup
          wants = [ "cryptsetup-pre.target" ] ++ deviceUnits;
          before = [ "cryptsetup-pre.target" ];

          unitConfig.DefaultDependencies = false;
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          path = [ config.boot.zfs.package ];
          enableStrictShellChecks = true;
          script =
            let
              # Validate encryption root to prevent mounting fraudulent filesystems
              shouldCheckFS = fs: fs.fsType == "zfs" && utils.fsNeededForBoot fs;
              checkFS = fs: ''
                encroot="$(zfs get -H -o value encryptionroot ${fs.device})"
                if [ "$encroot" != rpool/crypt ]; then
                  echo ${fs.device} has invalid encryptionroot "$encroot" >&2
                  exit 1
                else
                  echo ${fs.device} has valid encryptionroot "$encroot" >&2
                fi
              '';
            in
            ''
              function cleanup() {
                exit_code=$?
                if [ "$exit_code" != 0 ]; then
                  zpool export rpool
                fi
              }
              trap cleanup EXIT
              zpool import -N -d ${importDir} rpool

              # Check that file systems have correct encryptionroot
              ${lib.concatStringsSep "\n" (
                lib.map checkFS (lib.filter shouldCheckFS config.system.build.fileSystems)
              )}
            '';
        };

        # LUKS credstore configuration
        luks.devices.credstore = {
          device = "/dev/zvol/rpool/credstore";
          crypttabExtraOpts = lib.optionals osCfg.tpm.enable [
            "tpm2-measure-pcr=yes"
            "tpm2-device=auto"
          ];
        };

        # Mount credstore in initrd via fstab
        supportedFilesystems.ext4 = true;
        systemd.contents."/etc/fstab".text = ''
          /dev/mapper/credstore /etc/credstore ext4 defaults,x-systemd.after=systemd-cryptsetup@credstore.service 0 2
        '';

        # Ensure credstore closes before leaving initrd
        systemd.targets.initrd-switch-root = {
          conflicts = [
            "etc-credstore.mount"
            "systemd-cryptsetup@credstore.service"
          ];
          after = [
            "etc-credstore.mount"
            "systemd-cryptsetup@credstore.service"
          ];
        };

        # Load ZFS encryption key from credstore
        systemd.services.rpool-load-key = {
          requiredBy = [ "initrd.target" ];
          before = [
            "sysroot.mount"
            "initrd.target"
          ];
          requires = [ "import-rpool-bare.service" ];
          after = [ "import-rpool-bare.service" ];
          unitConfig.RequiresMountsFor = "/etc/credstore";
          unitConfig.DefaultDependencies = false;
          serviceConfig = {
            Type = "oneshot";
            ImportCredential = "zfs-sysroot.mount";
            RemainAfterExit = true;
            ExecStart = "${config.boot.zfs.package}/bin/zfs load-key -L file://\"\${CREDENTIALS_DIRECTORY}\"/zfs-sysroot.mount rpool/crypt";
          };
        };

        # Fix udev/cryptsetup race condition during initrd transition
        systemd.services.systemd-udevd.before = [ "systemd-cryptsetup@credstore.service" ];
      };

      # Disko configuration
      disko.devices = {
        disk =
          let
            # For single disk, ESP and swap on same disk
            # For multi-disk, ESP only on first disk, swap on last (or separate)
            mkDisk = idx: device: {
              name = "disk${toString idx}";
              value = {
                type = "disk";
                inherit device;
                content = {
                  type = "gpt";
                  partitions = {
                    # ESP only on first disk
                    esp = mkIf (idx == 0) {
                      name = "ESP";
                      size = cfg.esp.size;
                      type = "EF00";
                      content = {
                        type = "filesystem";
                        format = "vfat";
                        mountpoint = "/boot";
                        # The ESP contains Secure Boot artifacts and systemd's
                        # random seed. VFAT has no Unix ownership metadata, so
                        # enforce root-only access through its mount mask.
                        mountOptions = [ "umask=0077" ];
                      };
                    };
                    # ZFS partition - leave room for swap on last disk
                    zfs = {
                      end = if idx == (length cfg.devices - 1) && enableSwap then "-${cfg.swap.size}" else "-0";
                      content = {
                        type = "zfs";
                        pool = "rpool";
                      };
                    };
                    # Swap only on last disk (if enabled)
                    encryptedSwap = mkIf (idx == (length cfg.devices - 1) && enableSwap) {
                      size = "100%";
                      content = {
                        type = "swap";
                        randomEncryption = true;
                      };
                    };
                  };
                };
              };
            };
          in
          builtins.listToAttrs (imap0 mkDisk cfg.devices);

        zpool.rpool = {
          type = "zpool";
          mode = zfsVdevType;
          rootFsOptions = {
            mountpoint = "none";
            compression = cfg.zfs.compression;
            acltype = "posixacl";
            xattr = "sa";
            atime = cfg.zfs.atime;
            "com.sun:auto-snapshot" = "true"; # sanoid honors this for dataset-level opt-in/opt-out
          };
          options.ashift = "12";
          datasets = {
            # Credstore: LUKS-encrypted volume for ZFS key storage.
            #
            # Initialized with a per-host recovery key supplied at install time
            # via cfg.luksPasswordFile (never a hardcoded Nix store passphrase).
            # TPM2 auto-unlock is enrolled during guided onboarding (`keystone-onboard`).
            credstore = {
              type = "zfs_volume";
              size = cfg.credstore.size;
              content = {
                type = "luks";
                name = "credstore";
                passwordFile = cfg.luksPasswordFile;
                content = {
                  type = "filesystem";
                  format = "ext4";
                };
              };
            };
            # Encrypted root dataset
            crypt = {
              type = "zfs_fs";
              options.mountpoint = "none";
              options.encryption = "aes-256-gcm";
              options.keyformat = "raw";
              options.keylocation = "file:///etc/credstore/zfs-sysroot.mount";
              # Generate the key only once: idempotent re-formats (disko's
              # test gauntlet, an aborted install re-run) re-execute this
              # hook without recreating the crypt dataset, and a
              # regenerated key no longer unlocks it.
              preCreateHook = "mount -o X-mount.mkdir /dev/mapper/credstore /etc/credstore && { [ -e /etc/credstore/zfs-sysroot.mount ] || head -c 32 /dev/urandom > /etc/credstore/zfs-sysroot.mount; }";
              postCreateHook = ''
                umount /etc/credstore && cryptsetup luksClose /dev/mapper/credstore
              '';
            };
            "crypt/system" = {
              type = "zfs_fs";
              mountpoint = "/";
            };
            "crypt/system/nix" = {
              type = "zfs_fs";
              mountpoint = "/nix";
              options = {
                "com.sun:auto-snapshot" = "false";
              };
            };
            "crypt/system/var" = {
              type = "zfs_fs";
              mountpoint = "/var";
            };
          };
        };
      };

      # Explicit mount configuration for stage 1 (initrd)
      # Required for ZFS datasets using 'mountpoint=$path' with 'zfsutil' option
      fileSystems = lib.genAttrs [ "/" "/nix" "/var" ] (fs: {
        device = "rpool/crypt/system${lib.optionalString (fs != "/") fs}";
        fsType = "zfs";
        options = [ "zfsutil" ];
      });

      # ZFS boot configuration
      boot.zfs = {
        forceImportRoot = false;
        unsafeAllowHibernation = false;
        devNodes = importDir;
      };

      # Enable ZFS services
      services.zfs = {
        autoScrub = mkIf cfg.zfs.autoScrub {
          enable = true;
          interval = "weekly";
        };
        trim = {
          enable = true;
          interval = "weekly";
        };
      };

      # Ensure proper ZFS module loading
      boot.kernelModules = [ "zfs" ];
      boot.extraModulePackages = [ config.boot.kernelPackages.${pkgs.zfs.kernelModuleAttribute} ];
    })

    # LVM configuration: one LUKS container holds the ext4 root and swap LVs.
    (mkIf (osCfg.enable && cfg.enable && cfg.type == "lvm") {
      # Boot loader configuration
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;

      boot.initrd.systemd.enable = mkIf (options.boot.initrd.systemd.enable.type.name == "bool") true;

      # Disko configuration for LUKS with an LVM volume group.
      disko.devices = {
        disk.root = {
          type = "disk";
          device = firstDevice;
          content = {
            type = "gpt";
            partitions = {
              esp = {
                name = "ESP";
                size = cfg.esp.size;
                type = "EF00";
                content = {
                  type = "filesystem";
                  format = "vfat";
                  mountpoint = "/boot";
                  # Keep the LVM backend's ESP as private as the ZFS backend.
                  # Lanzaboote writes as root and remains compatible with this
                  # VFAT mask.
                  mountOptions = [ "umask=0077" ];
                };
              };
              root = {
                size = "100%";
                content = {
                  type = "luks";
                  name = "cryptroot";
                  passwordFile = cfg.luksPasswordFile;
                  content = {
                    type = "lvm_pv";
                    vg = "pool";
                  };
                };
              };
            };
          };
        };
        lvm_vg.pool = {
          type = "lvm_vg";
          lvs =
            optionalAttrs enableSwap {
              swap = {
                size = cfg.swap.size;
                content = {
                  type = "swap";
                  resumeDevice = cfg.hibernate.enable;
                  discardPolicy = "once";
                };
              };
            }
            // {
              # Disko creates fixed-size LVs before percentage-size LVs.
              root = {
                size = "100%";
                content = {
                  type = "filesystem";
                  format = "ext4";
                  mountpoint = "/";
                  mountOptions = [
                    "defaults"
                    "noatime"
                  ];
                };
              };
            };
        };
      };

      boot.initrd.luks.devices.cryptroot = {
        device = "/dev/disk/by-partlabel/disk-root-root";
        crypttabExtraOpts = lib.optionals osCfg.tpm.enable [
          "tpm2-measure-pcr=yes"
          "tpm2-device=auto"
        ];
      };

    })
  ];
}
