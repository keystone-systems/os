# Keystone OS - Unified Operating System Module
#
# Implements REQ-001 (Keystone OS)
#
# This module consolidates all OS-level configuration for Keystone:
# - Storage (ZFS or LUKS with LVM-backed ext4)
# - Secure Boot (Lanzaboote)
# - TPM enrollment
# - Remote unlock (initrd SSH)
# - User management (NixOS users + home-manager + ZFS homes)
#
# Usage:
#   keystone.os = {
#     enable = true;
#     storage.devices = [ "/dev/disk/by-id/..." ];
#     users.alice = {
#       fullName = "Alice";
#       email = "alice@example.com";
#       admin = true;  # Exactly one user MUST be flagged admin.
#     };
#   };
#
{
  lib,
  config,
  pkgs,
  options,
  ...
}:
with lib;
let
  cfg = config.keystone.os;
  suspendThenHibernateActive = cfg.power.suspendThenHibernate.enable && cfg.hostKind == "laptop";
  consoleSleepActive = cfg.power.consoleSleep.enable;
  consoleBlankMinutes = min 60 (max 1 ((cfg.power.consoleSleep.blankSeconds + 59) / 60));

  kernelZfs = import ../../lib/kernel-zfs.nix { inherit pkgs; };

  # Resolved registry metadata for this host (role, kind, baremetal, etc.).
  currentHost = config.keystone.currentHost;
  isBaremetal = currentHost != null && currentHost.baremetal;

  binaryCache = import ../../lib/binary-caches.nix { inherit lib; };

  enabledExtraBinaryCaches = attrValues (filterAttrs (_: binaryCache.usable) cfg.binaryCaches.extra);

  # Users explicitly flagged as the fleet administrator.
  #
  # CRITICAL: adminUsername and downstream path derivations (systemFlake.path,
  # admin home directory) need a single unambiguous admin. The users.nix
  # assertions enforce that exactly one user has admin = true; the derivation
  # below reads this list without touching adminUsername so there is no cycle
  # between the option and its consumers.
  adminFlaggedUserNames = filter (n: cfg.users.${n}.admin or false) (attrNames cfg.users);

  fullNameFor = name: config.keystone.os.users.${name}.fullName;

  # User submodule type definition
  userSubmodule = types.submodule (
    { name, ... }:
    {
      options = {
        uid = mkOption {
          type = types.nullOr types.int;
          default = null;
          description = "User ID. If null, NixOS will auto-assign.";
        };

        fullName = mkOption {
          type = types.str;
          description = "Full name of the user (used for GECOS and git config)";
          example = "Alice Smith";
        };

        email = mkOption {
          type = types.nullOr types.str;
          default =
            let
              domain = config.keystone.domain;
              # "Alice Smith" → "alice.smith"
              localPart = builtins.replaceStrings [ " " ] [ "." ] (lib.toLower (fullNameFor name));
            in
            if domain != null then "${localPart}@${domain}" else null;
          defaultText = literalExpression ''"''${toLower fullName}@''${keystone.domain}"'';
          description = "Email address (used for git config and mail). Auto-derived from fullName + keystone.domain.";
          example = "alice.smith@example.com";
        };

        extraGroups = mkOption {
          type = types.listOf types.str;
          default = [ ];
          description = "Additional groups the user should be a member of";
          example = [
            "wheel"
            "networkmanager"
          ];
        };

        admin = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Designate this user as the fleet administrator.

            Exactly one user across keystone.os.users MUST have admin = true.
            Admin users are automatically added to the wheel group, and their
            username becomes the default for keystone.os.adminUsername.

            Give additional users that need sudo but are not the canonical
            admin their own extraGroups = [ "wheel" ] — admin-ness is an
            identity fact (path derivations, home directory), not an
            authorization fact.
          '';
        };

        initialPassword = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = "Initial plaintext password. WARNING: Stored in Nix store. Use hashedPassword for production.";
        };

        hashedPassword = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = "Hashed password (generate with mkpasswd -m sha-512)";
        };

        terminal = {
          enable = mkOption {
            type = types.bool;
            default = true;
            description = "Enable terminal development environment (zsh, helix, zellij, starship, git)";
          };
        };

        capabilities = mkOption {
          type = types.listOf (
            types.enum [
              "ks"
              "ks-dev"
              "assistant"
              "notes"
              "project"
              "engineer"
              "product"
              "project-manager"
              "executive-assistant"
            ]
          );
          default = [ ];
          description = ''
            Extra Keystone AI workflow capabilities for this user. These
            capabilities are merged with default terminal capabilities and
            determine what the generated `/ks` and `/ks-dev` commands may do.
          '';
          example = [
            "notes"
            "executive-assistant"
          ];
        };

        sshAutoLoad = {
          enable = mkOption {
            type = types.bool;
            default = false;
            description = "Auto-load SSH key into ssh-agent at login using a sops-managed passphrase";
          };
        };

        desktop = {
          enable = mkOption {
            type = types.bool;
            default = false;
            description = "Enable desktop environment (Hyprland, waybar, etc.)";
          };

          # screenshotSync was removed with the Rust ks CLI: `ks screenshots
          # sync` was its only implementation and no host enabled it.

          # hyprland.{modifierKey,capslockAsControl} were removed in the
          # ks.systems/desktop extraction: keybinds/input config now lives in
          # the user's stowed dotfiles (desktop flake templates), so the
          # options had no remaining consumer.
        };

        home = {
          enable = mkOption {
            type = types.bool;
            default = true;
            description = ''
              Enable out-of-band Home Manager reconciliation for this user via
              `ks-home-apply@<user>.service`.
            '';
          };

          flake = mkOption {
            type = types.nullOr types.str;
            default = null;
            example = "github:ncrmro/dotfiles#ncrmro@linux-terminal";
            description = ''
              Flake reference reconciled out-of-band for this user by
              `ks-home-apply@<user>.service`.

              When null (default), Keystone OS resolves the upstream product
              flake from the host's local Nix flake registry:
              - `ks-desktop` when `desktop.enable = true` (desktop hosts)
              - `ks-terminal` when `terminal.enable = true` (headless hosts)

              Personal dotfiles flakes (e.g. `github:ncrmro/dotfiles#<profile>`)
              are strictly per-user overrides.
            '';
          };

          offline = mkOption {
            type = types.nullOr types.bool;
            default = null;
            description = ''
              Pass `--offline` when evaluating and building this user's home
              flake. Defaults to `keystone.os.homeManager.airgap.enable`.
            '';
          };

          stateVersion = mkOption {
            type = types.str;
            default = config.system.stateVersion;
            defaultText = literalExpression "config.system.stateVersion";
            description = "Home Manager stateVersion used when evaluating dynamic product flakes (`ks-desktop` / `ks-terminal`).";
          };

          backupFileExtension = mkOption {
            type = types.str;
            default = "hm-backup";
            description = "Backup file extension passed to Home Manager (`HOME_MANAGER_BACKUP_EXT`) on file collisions.";
          };
        };

        zfs = {
          quota = mkOption {
            type = types.nullOr types.str;
            default = null;
            description = "ZFS quota for user's home dataset (e.g., '100G', '1T')";
            example = "100G";
          };

          compression = mkOption {
            type = types.enum [
              "off"
              "on"
              "lz4"
              "gzip"
              "zstd"
              "zstd-fast"
              "lzjb"
            ];
            default = "lz4";
            description = "Compression algorithm for user's home dataset";
          };

          recordsize = mkOption {
            type = types.nullOr types.str;
            default = null;
            description = "Block size for the dataset (128K default, 1M for large files, 16K for databases)";
          };

          atime = mkOption {
            type = types.enum [
              "on"
              "off"
            ];
            default = "off";
            description = "Whether to update access time on file reads";
          };
        };
      };
    }
  );
in
{
  imports = [
    ../keys.nix
    ../hardware-keys.nix
    ../devices.nix
    ../secrets.nix
    ./storage.nix
    ./zfs-datasets.nix
    ./zfs-encrypted-pools.nix
    ./device-backups.nix
    ./secure-boot.nix
    ./tpm.nix
    ./trust-collector.nix
    ./zram.nix
    ./nvme-endurance.nix
    ./hardware-key.nix
    ./privileged-approval.nix
    ./remote-administration.nix
    ./fleet-activation.nix
    ./operator-fleet.nix
    ./remote-unlock.nix
    ./users.nix
    ./home-manager.nix
    ./signed-cache.nix
    ./dotfiles-preflight.nix
    ./ssh.nix
    ./airplay.nix
    ./hypervisor.nix
    ./iphone-tether.nix
    ./tailscale.nix
    ./containers.nix
    ./smart-metrics.nix
    ./zfs-backup.nix
  ];

  options.keystone.os = {
    enable = mkEnableOption "Keystone OS - secure storage, boot, and user management";

    releaseBootstrap = {
      enable = mkEnableOption ''
        temporary root password SSH bootstrap (disabled by default; never use a public password)
      '';

      password = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Temporary plaintext password for the root account when releaseBootstrap
          is explicitly enabled. Must be set to a unique non-default value (never
          "changeme" or "keystone") and disabled immediately after onboarding.
        '';
      };
    };

    kernelPackages = mkOption {
      type = types.raw;
      default = kernelZfs.kernelPackages;
      defaultText = literalExpression "Linux 7.2.8 with OpenZFS 2.4.4";
      description = ''
        Fleet-wide Linux kernel package set. Keystone defaults every host to
        Linux 7.2.8 with the supported OpenZFS 2.4.4 module. Override this only when a host has a demonstrated hardware or
        kernel compatibility requirement.
      '';
    };

    networks.headscale = mkOption {
      type = types.listOf types.str;
      default = [
        "100.64.0.0/10"
        "fd7a:115c:a1e0::/48"
      ];
      description = "IP networks assigned to the current Headscale tailnet.";
    };

    hostKind = mkOption {
      type = types.enum [
        "laptop"
        "workstation"
        "server"
      ];
      default = if currentHost != null then currentHost.kind else "workstation";
      defaultText = literalExpression ''if config.keystone.currentHost != null then config.keystone.currentHost.kind else "workstation"'';
      description = "Host hardware class for OS power and hardware policies. Defaults from keystone.hosts.<this-host>.kind when registered.";
    };

    power.suspendThenHibernate = {
      enable = mkEnableOption "suspend-then-hibernate on hibernation-capable laptops";
      hibernateDelay = mkOption {
        type = types.str;
        default = "2h";
        description = "Time between suspend and hibernate.";
      };
    };

    power.consoleSleep = {
      enable = mkOption {
        type = types.bool;
        default = cfg.hostKind == "server";
        defaultText = literalExpression ''config.keystone.os.hostKind == "server"'';
        description = "Blank and DPMS-powerdown the Linux virtual console on idle so attached monitors and KVMs can sleep.";
      };
      blankSeconds = mkOption {
        type = types.ints.positive;
        default = 60;
        description = "Seconds of VT inactivity before the kernel blanks the console (`consoleblank=`).";
      };
      powerdownMinutes = mkOption {
        type = types.ints.between 1 60;
        default = 1;
        description = "Minutes after blanking before `setterm --powersave powerdown` drops DPMS sync on `/dev/tty1`.";
      };
    };

    # Storage configuration
    storage = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable storage/disk management. Disable for testing environments with external storage.";
      };

      type = mkOption {
        type = types.enum [
          "zfs"
          "lvm"
        ];
        default = "zfs";
        description = ''
          Filesystem type for the root pool.
          - zfs: Full features (snapshots, compression, checksums, native encryption)
          - lvm: One LUKS container with an ext4 root LV and an optional swap LV
        '';
      };

      devices = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "/dev/disk/by-id/nvme-Samsung_SSD_980_PRO_2TB" ];
        description = ''
          Disk devices for the storage pool. Use by-id paths for stability.
          For multi-disk configurations, specify multiple devices and set mode.
        '';
      };

      mode = mkOption {
        type = types.enum [
          "single"
          "mirror"
          "stripe"
          "raidz1"
          "raidz2"
          "raidz3"
        ];
        default = "single";
        description = ''
          Redundancy mode for multi-disk ZFS configurations:
          - single: No redundancy (single disk or concatenated)
          - mirror: All disks mirror each other (RAID1)
          - stripe: Data striped across disks (RAID0, no redundancy)
          - raidz1: Single parity (RAID5 equivalent, min 3 disks)
          - raidz2: Double parity (RAID6 equivalent, min 4 disks)
          - raidz3: Triple parity (min 5 disks)
        '';
      };

      esp = {
        size = mkOption {
          type = types.str;
          default = "1G";
          description = "EFI System Partition size";
        };
      };

      swap = {
        size = mkOption {
          type = types.str;
          default = "8G";
          description = "Swap partition size. Set to '0' to disable swap.";
        };
      };

      hibernate = {
        enable = mkEnableOption "hibernation support (LVM only)";
      };

      credstore = {
        size = mkOption {
          type = types.str;
          default = "100M";
          description = "LUKS credstore volume size (only for ZFS). Stores encryption keys.";
        };
      };

      luksPasswordFile = mkOption {
        type = types.str;
        default = "/run/keystone-disk-unlock";
        description = ''
          Runtime path to the per-host LUKS recovery key file provided to disko
          during installation (for example via nixos-anywhere --disk-encryption-keys
          or the unified SSH installer). Never point this at a static public
          passphrase in the Nix store.
        '';
      };

      zfs = {
        compression = mkOption {
          type = types.enum [
            "off"
            "lz4"
            "zstd"
            "gzip"
            "gzip-1"
            "gzip-9"
          ];
          default = "zstd";
          description = "Default compression algorithm for ZFS datasets";
        };

        atime = mkOption {
          type = types.enum [
            "on"
            "off"
          ];
          default = "off";
          description = "Whether to update access time on file reads";
        };

        arcMax = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = ''
            Explicit maximum ARC cache size (e.g. "4G"). Null leaves the
            limit unset so OpenZFS uses its native automatic sizing.
          '';
          example = "4G";
        };

        autoScrub = mkOption {
          type = types.bool;
          default = true;
          description = "Enable weekly ZFS integrity scrub";
        };

        kernel = mkOption {
          type = types.either (types.enum [
            "default"
            "latest"
          ]) types.raw;
          default = "latest";
          description = ''
            Kernel package selection for ZFS hosts:
            - "default": NixOS default kernel (linuxPackages)
            - "latest": Keystone's fleet-wide kernel package set
            - Or a kernel packages set (e.g., pkgs.linuxPackages_6_12)
          '';
        };
      };
    };

    # Secure Boot configuration
    secureBoot = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Secure Boot with Lanzaboote";
      };
    };

    # TPM configuration
    tpm = {
      experimentalVM = mkOption {
        type = types.bool;
        default = false;
        description = "INSECURE experimental VM-only TPM convenience unlock without authenticated Secure Boot. Requires keystone.experimental; production enrollment tools still require Secure Boot.";
      };
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable TPM-based automatic disk unlock";
      };

      pcrs = mkOption {
        type = types.listOf types.int;
        default = [
          1
          7
        ];
        description = ''
          TPM PCRs to bind disk unlock to:
          - PCR 1: Firmware configuration
          - PCR 7: Secure Boot state
          Common alternatives: [7] for Secure Boot only (more update-resilient)
        '';
      };

      requirePin = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Whether this host declares a TPM2 PIN requirement on LUKS unlock.
          Exported via `keystone_trust_declared_tpm_pin_required` so monitoring
          and enrollment tooling can detect PIN drift.
        '';
      };

      credentialPcrs = mkOption {
        type = types.str;
        default = "7+15";
        description = ''
          Default TPM2 PCR specification used by `keystone-seal-credential`
          when sealing `systemd-creds` credentials (e.g. `"7+15"` or
          `"0+1+2+7+15"`).
        '';
      };

      credstoreDevice = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          LUKS device the enrollment tooling operates on. When null, it is
          derived from `boot.initrd.luks.devices`: the target named
          `credstore` if one exists, otherwise the host's single LUKS device.
          A host with several LUKS devices and none named `credstore` must
          set this explicitly.
        '';
      };
    };

    # Remote unlock (initrd SSH)
    remoteUnlock = {
      enable = mkEnableOption "SSH remote disk unlock in initrd";

      authorizedKeys = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = ''
          SSH public keys for remote unlock.
          If empty, keys are collected from all configured users.
        '';
      };

      port = mkOption {
        type = types.port;
        default = 22;
        description = "SSH port for initrd remote unlock";
      };

      networkModule = mkOption {
        type = types.str;
        default = "virtio_net";
        description = "Network driver module to load in initrd";
        example = "e1000e";
      };

      dhcp = mkOption {
        type = types.bool;
        default = true;
        description = "Use DHCP for network configuration in initrd";
      };
    };

    # SSH server configuration
    ssh = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable SSH server for remote administration";
      };

      trustedUserCaKeys = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleCaPublicKey openbao-ssh-ca"
        ];
        description = ''
          SSH Certificate Authority (CA) public keys trusted to sign short-lived
          user certificates (for example, from OpenBao's SSH secrets engine).
          When non-empty, configures OpenSSH `TrustedUserCAKeys` with a generated
          CA public keys file. Existing static `keystone.hardwareKey.rootKeys`
          remain untouched as an offline break-glass fallback.
        '';
      };
    };

    # System services (moved from server module)
    services = {
      avahi = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Enable Avahi/mDNS for network discovery (.local hostnames)";
        };
      };

      firewall = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Enable basic firewall (SSH port is opened automatically)";
        };
      };

      # Previously defaulted to true for both server and desktop, but this conflicts
      # with AdGuard Home (and other DNS servers) binding to port 53. The desktop
      # module enables this automatically when needed for Tailscale MagicDNS.
      resolved = {
        enable = mkOption {
          type = types.bool;
          default = false;
          description = "Enable systemd-resolved for DNS resolution (enabled automatically by desktop module for Tailscale MagicDNS)";
        };
      };
    };

    # Shared Prometheus textfile collector directory
    metrics = {
      textfileDirectory = mkOption {
        type = types.path;
        default = "/var/lib/prometheus-node-exporter";
        description = "Shared directory for Prometheus node-exporter textfile collector metrics.";
      };
    };

    # Apple device integration
    apple = {
      enable = mkEnableOption "Apple device integration (iPhone USB tethering and Time Machine backups)";
    };

    # iPhone USB tethering (gated by keystone.os.apple.enable, off by default on servers)
    iphoneTether = {
      enable = mkOption {
        type = types.bool;
        default = cfg.apple.enable && cfg.hostKind != "server";
        defaultText = literalExpression ''config.keystone.os.apple.enable && config.keystone.os.hostKind != "server"'';
        description = "Enable iOS USB tethering/hotspot support via libimobiledevice and usbmuxd (requires keystone.os.apple.enable = true)";
      };
    };

    # Shared binary caches
    binaryCaches = {
      ksSystems = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Enable the shared Keystone Cachix cache on all Keystone systems by default.";
        };

        url = mkOption {
          type = types.str;
          default = "https://ks-systems.cachix.org";
          example = "https://my-team.cachix.org";
          description = "Cachix substituter URL for the shared Keystone systems cache.";
        };

        publicKey = mkOption {
          type = types.str;
          default = "ks-systems.cachix.org-1:Abbd38auzcLIfJUtX7kSD6zdGUU4v831Sb2KfajR5Mo=";
          description = "Public key used to verify binaries from the shared Keystone systems cache.";
        };
      };

      extra = mkOption {
        type = types.attrsOf (
          types.submodule (
            { name, ... }:
            {
              options = {
                enable = mkEnableOption "the ${name} signed binary cache";

                url = mkOption {
                  type = types.nullOr types.str;
                  default = null;
                  example = "https://cache.example.com/nix-cache";
                  description = "HTTPS substituter URL for this binary cache.";
                };

                publicKey = mkOption {
                  type = types.nullOr types.str;
                  default = null;
                  example = "example-cache-1:AAAA...=";
                  description = "Public key used to verify store paths from this binary cache.";
                };
              };
            }
          )
        );
        default = { };
        description = "Additional signed binary caches used across the fleet.";
      };
    };

    # Nix configuration
    nix = {
      optimiseStore = mkOption {
        type = types.bool;
        default = true;
        description = "Enable automatic Nix store optimisation (deduplication)";
      };

      nh = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Enable nh for intelligent generation pruning";
        };
        clean = {
          keepSince = mkOption {
            type = types.str;
            default = "30d";
            description = "Keep generations newer than this duration";
          };
          keepGenerations = mkOption {
            type = types.int;
            default = 10;
            description = "Always keep at least this many generations";
          };
        };
      };

      flakes = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Nix flakes and nix-command";
      };
    };

    # User configuration
    adminUsername = mkOption {
      type = types.str;
      default = "admin";
      defaultText = literalExpression ''
        The name of the keystone.os.users.<name> entry with admin = true.
        Falls back to the literal "admin" only when no user is flagged —
        which is itself a configuration error caught by assertion.
      '';
      description = ''
        Unix username for the administrator account.

        By default this derives from the user flagged
        keystone.os.users.<name>.admin = true. An explicit assignment still
        wins (via mkDefault), but MUST name the admin-flagged user —
        otherwise evaluation fails with an assertion pointing at the drift.

        Set via admin.username in mkSystemFlake.
      '';
      example = "noah";
    };

    users = mkOption {
      type = types.attrsOf userSubmodule;
      default = { };
      description = ''
        Users with automatic NixOS user creation, home-manager integration,
        and ZFS home directories with delegated permissions.
      '';
      example = literalExpression ''
        {
          alice = {
            fullName = "Alice Smith";
            email = "alice@example.com";
            extraGroups = [ "networkmanager" ];
            terminal.enable = true;
            desktop.enable = true;
            zfs.quota = "100G";
          };
        }
      '';
    };
  };

  config = mkMerge [
    (mkIf cfg.enable {
      keystone.security.privilegedApproval.enable = mkDefault true;

      boot.kernelPackages = mkDefault cfg.kernelPackages;
      # Installer and hardware-specific kernel overrides retain their matching
      # nixpkgs userspace. Never mix the fleet module with older ZFS tooling.
      boot.zfs.package = mkDefault (
        if config.boot.kernelPackages.zfs_2_4.version == kernelZfs.zfs.version then
          kernelZfs.zfs
        else
          pkgs.zfs
      );

      # Ask systemd-boot to select the highest-resolution firmware console mode
      # before handing the display to the kernel. Consumers can retain the
      # firmware-selected mode with an explicit `consoleMode = "keep"` override.
      boot.loader.systemd-boot.consoleMode = mkDefault "max";

      # Recover unattended servers and workstations when PID 1 stops feeding an
      # available watchdog. Keep native systemd options available for host policy.
      systemd.settings.Manager.RuntimeWatchdogSec = mkIf (elem cfg.hostKind [
        "server"
        "workstation"
      ]) (mkDefault "5min");

      systemd.sleep.settings.Sleep = mkIf suspendThenHibernateActive {
        HibernateDelaySec = cfg.power.suspendThenHibernate.hibernateDelay;
        HibernateOnACPower = false;
      };

      environment.etc."keystone/suspend-then-hibernate" = mkIf suspendThenHibernateActive {
        text = "enabled\n";
      };

      boot.kernelParams = mkIf consoleSleepActive [
        "consoleblank=${toString cfg.power.consoleSleep.blankSeconds}"
      ];

      # Keep routine kernel warnings in journald so printk does not repeatedly
      # unblank tty1 and wake attached monitors on idle servers.
      boot.consoleLogLevel = mkIf consoleSleepActive (mkDefault 3);

      systemd.services.keystone-console-dpms-sleep = mkIf consoleSleepActive {
        description = "Configure VT console DPMS powerdown so attached monitors sleep";
        wantedBy = [ "multi-user.target" ];
        after = [ "getty@tty1.service" ];
        unitConfig.ConditionPathExists = "/dev/tty1";
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          Environment = "TERM=linux";
          # setterm issues TIOCLINUX on stdin. Open the VT as a device so
          # systemd never waits for getty or a login to release its controlling tty.
          StandardInput = "file:/dev/tty1";
          TimeoutStartSec = "10s";
          StandardOutput = "tty";
          TTYPath = "/dev/tty1";
          # Prefix with '-' so headless VMs/VPSes without KMS/DRM DPMS support
          # do not enter a degraded state when setterm's powersave ioctl is unsupported.
          ExecStart = "-${pkgs.util-linux}/bin/setterm --blank ${toString consoleBlankMinutes} --powersave powerdown --powerdown ${toString cfg.power.consoleSleep.powerdownMinutes}";
        };
      };

      # Derive adminUsername from the user flagged admin = true.
      # mkDefault keeps explicit assignments winning; consistency with the
      # admin flag is validated by assertions in modules/os/users.nix.
      keystone.os.adminUsername = mkIf (adminFlaggedUserNames != [ ]) (
        mkDefault (head adminFlaggedUserNames)
      );

      # Offline enrollment must not evaluate the fleet flake during the ceremony.
      environment.etc."keystone/admin-username".text = "${cfg.adminUsername}\n";

      nix.settings.substituters = mkBefore (
        optional (binaryCache.usable cfg.binaryCaches.ksSystems) cfg.binaryCaches.ksSystems.url
        ++ map (cache: cache.url) enabledExtraBinaryCaches
      );
      nix.settings.trusted-public-keys = mkBefore (
        optional (binaryCache.usable cfg.binaryCaches.ksSystems) cfg.binaryCaches.ksSystems.publicKey
        ++ map (cache: cache.publicKey) enabledExtraBinaryCaches
      );

      # Single authoritative tmpfiles rule for the shared Prometheus textfile directory.
      systemd.tmpfiles.rules = [
        "d ${toString cfg.metrics.textfileDirectory} 0755 root root -"
      ];

      # Assertions for configuration validation
      assertions = [
        # Storage assertions (only when storage is enabled)
        {
          assertion = !cfg.storage.enable || cfg.storage.devices != [ ];
          message = "keystone.os.storage.devices must contain at least one disk device";
        }
        {
          assertion = !cfg.binaryCaches.ksSystems.enable || binaryCache.hasUrl cfg.binaryCaches.ksSystems;
          message = "keystone.os.binaryCaches.ksSystems.url must be set when the cache is enabled";
        }
        {
          assertion =
            !cfg.binaryCaches.ksSystems.enable || binaryCache.hasPublicKey cfg.binaryCaches.ksSystems;
          message = "keystone.os.binaryCaches.ksSystems.publicKey must be set when the cache is enabled";
        }
        {
          assertion =
            !cfg.binaryCaches.ksSystems.enable
            || binaryCache.credentialFreeHttpsUrl cfg.binaryCaches.ksSystems.url;
          message = "keystone.os.binaryCaches.ksSystems.url must use credential-free HTTPS without URI user-info or credential query parameters";
        }
      ]
      ++ concatLists (
        mapAttrsToList (name: cache: [
          {
            assertion = !cache.enable || binaryCache.hasUrl cache;
            message = "keystone.os.binaryCaches.extra.${name}.url must be set when the cache is enabled";
          }
          {
            assertion = !cache.enable || binaryCache.hasPublicKey cache;
            message = "keystone.os.binaryCaches.extra.${name}.publicKey must be set when the cache is enabled";
          }
          {
            assertion = !cache.enable || cache.url == null || binaryCache.credentialFreeHttpsUrl cache.url;
            message = "keystone.os.binaryCaches.extra.${name}.url must use credential-free HTTPS without URI user-info or credential query parameters";
          }
        ]) cfg.binaryCaches.extra
      )
      ++ [
        {
          assertion =
            !cfg.storage.enable
            || cfg.storage.type == "lvm"
            || cfg.storage.mode == "single"
            || length cfg.storage.devices >= 2;
          message = "Multi-disk modes (mirror, stripe, raidz*) require at least 2 devices";
        }
        {
          assertion = !cfg.storage.enable || cfg.storage.mode != "raidz1" || length cfg.storage.devices >= 3;
          message = "raidz1 requires at least 3 devices";
        }
        {
          assertion = !cfg.storage.enable || cfg.storage.mode != "raidz2" || length cfg.storage.devices >= 4;
          message = "raidz2 requires at least 4 devices";
        }
        {
          assertion = !cfg.storage.enable || cfg.storage.mode != "raidz3" || length cfg.storage.devices >= 5;
          message = "raidz3 requires at least 5 devices";
        }
        {
          assertion = !cfg.storage.enable || cfg.storage.type == "lvm" -> cfg.storage.mode == "single";
          message = "LVM only supports single-disk mode";
        }
        # Non-storage assertions
        {
          assertion =
            !cfg.releaseBootstrap.enable
            || (
              cfg.releaseBootstrap.password != null
              && cfg.releaseBootstrap.password != ""
              && !(elem (toLower cfg.releaseBootstrap.password) [
                "changeme"
                "keystone"
              ])
            );
          message = "keystone.os.releaseBootstrap.enable requires a unique non-default password (not null, empty, 'changeme', or 'keystone')";
        }
        {
          assertion = cfg.remoteUnlock.enable -> (cfg.remoteUnlock.authorizedKeys != [ ] || cfg.users != { });
          message = "Remote unlock requires authorizedKeys or at least one configured user with keys in keystone.keys";
        }
        {
          assertion =
            cfg.tpm.enable
            -> (cfg.secureBoot.enable || (cfg.tpm.experimentalVM && config.keystone.experimental));
          message = "TPM enrollment requires Secure Boot, except explicitly insecure experimental VM convenience mode";
        }
        {
          assertion = all (pcr: pcr >= 0 && pcr <= 23) cfg.tpm.pcrs;
          message = "TPM PCR values must be in the range 0-23";
        }
        # Hibernation assertions
        {
          assertion = !suspendThenHibernateActive || cfg.storage.type == "lvm";
          message = "Suspend-then-hibernate requires non-ZFS LVM storage.";
        }
        {
          assertion = !suspendThenHibernateActive || cfg.storage.hibernate.enable;
          message = "Suspend-then-hibernate requires keystone.os.storage.hibernate.enable.";
        }
        {
          assertion = !cfg.storage.hibernate.enable || cfg.storage.type == "lvm";
          message = "Hibernation requires the LVM storage backend. ZFS cannot support hibernation because dirty writes after freeze corrupt pools.";
        }
        {
          assertion =
            !cfg.storage.hibernate.enable || cfg.storage.swap.size != "0" && cfg.storage.swap.size != "";
          message = "Hibernation requires swap to be enabled (storage.swap.size must not be '0' or empty)";
        }
      ];

      # Avahi/mDNS configuration
      services.avahi = mkIf cfg.services.avahi.enable {
        enable = true;
        nssmdns4 = true;
        nssmdns6 = true;
        settings.publish = {
          disable-publishing = mkDefault false;
          disable-user-service-publishing = mkDefault false;
          publish-addresses = true;
          publish-domain = true;
          publish-hinfo = true;
          publish-workstation = true;
        };
      };

      # Firewall configuration
      networking.firewall.enable = cfg.services.firewall.enable;

      # Keep systemd-resolved as the DNS integration point without letting it
      # compete with Avahi for multicast DNS.  Avahi is Keystone's sole mDNS
      # responder.
      services.resolved = {
        enable = cfg.services.resolved.enable;
        settings.Resolve.MulticastDNS = false;
      };

      # NetworkManager must not opt individual connections back into mDNS when
      # Avahi owns discovery for the host.
      networking.networkmanager.connectionConfig."connection.mdns" =
        mkIf config.networking.networkmanager.enable 0;

      # Nix configuration
      # Keystone systems are flake-managed. Disable the legacy channel machinery
      # so Nix does not retain a nonexistent root channel in NIX_PATH.
      nix.channel.enable = mkDefault false;
      nix.settings.experimental-features = mkIf cfg.nix.flakes [
        "nix-command"
        "flakes"
      ];
      nix.settings.auto-optimise-store = cfg.nix.optimiseStore;

      # nh clean replaces nix.gc with generation-count awareness:
      # nix.gc only prunes by age, so a burst of rebuilds can leave zero rollback
      # generations. nh always retains keepGenerations regardless of age.
      programs.nh = mkIf cfg.nix.nh.enable {
        enable = true;
        clean = {
          enable = true;
          extraArgs = "--keep-since ${cfg.nix.nh.clean.keepSince} --keep ${toString cfg.nix.nh.clean.keepGenerations}";
        };
      };

      # Laptops follow the local timezone as their location changes. A host with
      # an explicit timezone must disable this service before setting one.
      services.automatic-timezoned.enable = mkDefault (cfg.hostKind == "laptop");

      # Leave laptop timezones to automatic-timezoned (or a consumer override).
      time.timeZone = mkIf (cfg.hostKind != "laptop") (mkDefault "UTC");
      i18n.defaultLocale = lib.mkDefault "en_US.UTF-8";

      environment.systemPackages = [
        pkgs.sops
        pkgs.ssh-to-age
      ]
      ++ lib.optionals isBaremetal [
        pkgs.lm_sensors
        pkgs.usbutils
      ];
    })

    (mkIf (cfg.enable && config.services.automatic-timezoned.enable) {
      # The system demo agent must work before login, even when GNOME
      # disables the session demo agent. Keep the option's default agents.
      services.geoclue2.whitelistedAgents = options.services.geoclue2.whitelistedAgents.default ++ [
        "geoclue-demo-agent"
      ];

      systemd.services.automatic-timezoned.serviceConfig = {
        Restart = mkDefault "on-failure";
        RestartSec = mkDefault "30s";
      };
    })

    (optionalAttrs (options ? home-manager) {
      home-manager.backupFileExtension = mkIf cfg.enable (mkDefault "hm-backup");
    })
  ];
}
