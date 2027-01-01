{
  description = "Self-sovereign NixOS infrastructure platform";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    terminal = {
      url = "git+https://git.ncrmro.com/ks/terminal.git?ref=main";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
      inputs.crane.follows = "crane";
    };
    lanzaboote = {
      url = "github:nix-community/lanzaboote";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.crane.follows = "crane";
    };
    # Desktop environments (Hyprland session wiring, scripts, menus, theming,
    # dotfile templates). The desktop flake is the single owner of the
    # compositor source and package — deliberately no Hyprland input here.
    desktop = {
      url = "git+https://git.ncrmro.com/ks/desktop.git?ref=main";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
      inputs.terminal.follows = "terminal";
    };
    browser-previews = {
      url = "github:nix-community/browser-previews";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Secret management
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # NixOS tools
    nix-index-database = {
      url = "github:nix-community/nix-index-database";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixos-hardware = {
      url = "github:NixOS/nixos-hardware/master";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Rust build tooling — splits dependency builds for fast incremental rebuilds
    crane.url = "github:ipetkov/crane";

  };

  outputs =
    {
      self,
      nixpkgs,
      crane,
      disko,
      home-manager,
      lanzaboote,
      terminal,
      desktop,
      browser-previews,
      sops-nix,
      nix-index-database,
      nixos-hardware,
      ...
    }:
    let
      releaseVersion = "v0.13.0-rc.2";
      # Retain platform source roots, including the private desktop input, so
      # installation needs no developer Git credentials. Public package inputs
      # remain fetched normally through the locked flake and binary caches.
      installerSources = nixpkgs.legacyPackages.x86_64-linux.writeText "keystone-installer-sources.json" (
        builtins.toJSON [
          self.outPath
          nixpkgs.outPath
          terminal.outPath
          desktop.outPath
        ]
      );

      # Create inputs attrset for keystone modules (named keystoneInputs to avoid
      # shadowing when consumed by other flakes that pass their own `inputs`)
      keystoneInputs = {
        inherit
          nixpkgs
          disko
          lanzaboote
          home-manager
          terminal
          browser-previews
          sops-nix
          nix-index-database
          nixos-hardware
          ;
        self = self;
        keystoneOverlay = self.overlays.default;
      };

      # Shared ISO installer module list — used by both nixosConfigurations.keystoneIso
      # and lib.mkInstallerIso to avoid maintaining parallel module wiring.
      installerModules = system: [
        "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
        ./modules/iso-installer.nix
        {
          # Force kernel 6.12 — must be set here to override minimal CD default
          boot.kernelPackages = nixpkgs.lib.mkForce nixpkgs.legacyPackages.${system}.linuxPackages_6_12;
          # Apply keystone overlay so crane-built packages resolve inside the installer
          nixpkgs.overlays = [ self.overlays.default ];
          keystone.installer.version = releaseVersion;
          keystone.installer.remote.sourceArchive = installerSources;
          # The live store is RAM-backed. Realize the exact target signing
          # runtime before imaging, rather than compiling Rust/toolchains on
          # the user's machine before disk erasure. Common server runtimes
          # share this ISO's locked package set and remain disabled live.
          system.extraDependencies = [
            lanzaboote.packages.${system}.lzbt
            nixpkgs.legacyPackages.${system}.k3s
            nixpkgs.legacyPackages.${system}.tailscale
          ];
        }
      ];

      templateLib = import ./lib/templates.nix {
        inherit
          self
          nixpkgs
          home-manager
          terminal
          desktop
          ;
        lib = nixpkgs.lib;
      };

      fleetSystem = "x86_64-linux";
      fleetPkgs = nixpkgs.legacyPackages.${fleetSystem};
      mkFleet = import ./lib/mk-fleet.nix { inherit nixpkgs; };
      mkTwin = import ./lib/mk-twin.nix { lib = nixpkgs.lib; };
      mkFleetTwin = import ./lib/mk-fleet-twin.nix {
        lib = nixpkgs.lib;
        inherit mkTwin;
      };
      exampleFleet = mkFleet {
        hostsDir = ./examples/hosts;
        baseModules = [ disko.nixosModules.disko ];
        targets = {
          ks-demo-b.machine = {
            sshTarget = "192.168.1.64";
            user = "ncrmro";
          };
          ks-demo-luks.install = { };
        };
      };

      # Every test in the repository, keyed by name. `checks` takes the fast
      # ones; the name lists below send the rest to `buildTests` and `vmTests`.
      tests =
        let
          pkgs = nixpkgs.legacyPackages.x86_64-linux;
          lib = pkgs.lib;
          ksPkgs = import nixpkgs {
            system = "x86_64-linux";
            overlays = [ self.overlays.default ];
          };
          ks = ksPkgs.keystone.ks;
          approveExecScript = import ./tests/module/approve-exec-script.nix {
            pkgs = ksPkgs;
            lib = ksPkgs.lib;
          };
          polkitKeystoneApproveCache = import ./tests/module/polkit-keystone-approve-cache.nix {
            inherit pkgs lib;
            self = self;
          };
          polkitUpdateSessionInhibit = import ./tests/module/polkit-update-session-inhibit.nix {
            inherit pkgs lib;
            self = self;
          };
          twin = import ./tests/module/twin.nix {
            inherit pkgs lib;
            self = self;
          };
          fleetTwin = import ./tests/module/fleet-twin.nix {
            inherit pkgs lib;
            self = self;
          };
          ksHardwareKeyRegister = import ./tests/module/ks-hardware-key-register.nix {
            pkgs = ksPkgs;
          };
          ksDotfiles = import ./tests/module/ks-dotfiles.nix { pkgs = ksPkgs; };
          ksAgeIdentity = import ./tests/module/ks-age-identity.nix {
            pkgs = ksPkgs;
          };
          osEvaluation = import ./tests/module/os-evaluation.nix {
            inherit pkgs lib;
            self = self;
          };
          espPermissionsEvaluation = import ./tests/module/esp-permissions-evaluation.nix {
            inherit pkgs lib;
            self = self;
          };
          zfsDatasetRegistry = import ./tests/module/zfs-dataset-registry.nix {
            inherit pkgs lib;
            self = self;
          };
          zvolStorageEvaluation = import ./tests/module/zvol-storage-evaluation.nix {
            inherit pkgs lib;
            self = self;
          };
          virtualMachineUnit = import ./tests/unit/virtual-machine.nix { inherit pkgs; };
          zfsDatasetMigration = import ./tests/integration/zfs-dataset-migration.nix {
            inherit pkgs;
            self = self;
          };
          zreplBackupEvaluation = import ./tests/module/zrepl-backup-evaluation.nix {
            inherit pkgs lib;
            self = self;
          };
          deviceBackupsEvaluation = import ./tests/module/device-backups-evaluation.nix {
            inherit pkgs lib;
            self = self;
          };
          tailscaleTpmEvaluation = import ./tests/module/tailscale-tpm-evaluation.nix {
            inherit pkgs lib self;
          };
          encryptedPoolsEvaluation = import ./tests/module/encrypted-pools-evaluation.nix {
            inherit pkgs lib self;
          };
          trustCollectorEvaluation = import ./tests/module/trust-collector-evaluation.nix {
            inherit pkgs lib self;
          };
          smartEnduranceEvaluation = import ./tests/module/smart-endurance-evaluation.nix {
            inherit pkgs lib self;
          };
          automaticTimezonedEvaluation = import ./tests/module/automatic-timezoned-evaluation.nix {
            inherit pkgs lib self;
          };
          airplayEvaluation = import ./tests/module/airplay-evaluation.nix {
            inherit pkgs lib self;
          };
          sshCaEvaluation = import ./tests/module/ssh-ca-evaluation.nix {
            inherit pkgs lib self;
          };
          templateEvaluation = import ./tests/module/template-evaluation.nix {
            inherit
              pkgs
              lib
              nixpkgs
              home-manager
              ;
            self = self;
          };
          templateUpdateChannel = import ./tests/module/template-update-channel.nix {
            inherit pkgs lib;
            self = self;
          };
          templateSpecialArgs = import ./tests/module/template-special-args.nix {
            inherit pkgs lib;
            self = self;
          };
          serverEvaluation = import ./tests/module/server-evaluation.nix {
            inherit pkgs nixpkgs;
            self = self;
          };
          # Menu shell scripts moved to ks.systems/desktop; these wiring tests
          # exercise the desktop input's copy against keystone's ks CLI and
          # shared modules (cross-repo coupling stays covered here).
          keystoneSecretsMenu = import ./tests/module/keystone-secrets-menu.nix {
            inherit pkgs lib;
            desktopSrc = desktop;
          };
          keystoneFingerprintMenu = import ./tests/module/keystone-fingerprint-menu.nix {
            inherit pkgs lib;
            desktopSrc = desktop;
          };
          keystoneUpdateApproveFlow = import ./tests/module/keystone-update-approve-flow.nix {
            pkgs = ksPkgs;
            inherit lib ks;
          };
          binaryCacheMerge = import ./tests/module/binary-cache-merge.nix {
            inherit pkgs lib self;
          };

          outOfBandHome = import ./tests/module/out-of-band-home.nix {
            inherit
              pkgs
              lib
              nixpkgs
              home-manager
              ;
            self = self;
          };
          outOfBandHomeVm = import ./tests/integration/out-of-band-home-vm.nix {
            pkgs = fleetPkgs;
            inherit
              lib
              self
              home-manager
              ;
          };
          themeHookTransaction = import ./tests/module/theme-hook-transaction.nix {
            inherit
              pkgs
              lib
              terminal
              home-manager
              ;
          };
        in
        {
          out-of-band-home = outOfBandHome;
          out-of-band-home-vm = outOfBandHomeVm;
          os-evaluation = osEvaluation;
          esp-permissions-evaluation = espPermissionsEvaluation;
          zfs-dataset-registry = zfsDatasetRegistry;
          zvol-storage-evaluation = zvolStorageEvaluation;
          virtual-machine-unit = virtualMachineUnit;
          zfs-dataset-migration = zfsDatasetMigration;
          zrepl-backup-evaluation = zreplBackupEvaluation;
          device-backups-evaluation = deviceBackupsEvaluation;
          tailscale-tpm-evaluation = tailscaleTpmEvaluation;
          encrypted-pools-evaluation = encryptedPoolsEvaluation;
          trust-collector-evaluation = trustCollectorEvaluation;
          smart-endurance-evaluation = smartEnduranceEvaluation;
          automatic-timezoned-evaluation = automaticTimezonedEvaluation;
          airplay-evaluation = airplayEvaluation;
          ssh-ca-evaluation = sshCaEvaluation;
          template-evaluation = templateEvaluation;
          template-update-channel = templateUpdateChannel;
          template-special-args = templateSpecialArgs;
          server-evaluation = serverEvaluation;
          keystone-secrets-menu = keystoneSecretsMenu;
          keystone-fingerprint-menu = keystoneFingerprintMenu;
          keystone-update-approve-flow = keystoneUpdateApproveFlow;
          installer-script =
            pkgs.runCommand "installer-script-tests"
              {
                nativeBuildInputs = [
                  pkgs.python3
                  pkgs.openssh
                  pkgs.openssl
                  pkgs.tzdata
                ];
              }
              ''
                export TZDIR=${pkgs.tzdata}/share/zoneinfo
                export OVMF_REAL_BASELINE=${./tests/fixtures/ovmf/edk2-202408-setup-eventlog.bin}
                python3 ${./tests/module/test-installer.py} ${./modules/os/scripts/installer.py}
                python3 ${./tests/module/test-installer-boot.py} ${./modules/os/scripts/installer-boot.py}
                python3 ${./tests/module/test-boot-security.py} ${./modules/os/scripts/boot-security.py}
                python3 ${./tests/module/test-ovmf-pcr7.py} ${./modules/os/scripts/ovmf-pcr7.py}
                python3 ${./tests/module/test-secure-install-boot.py} ${./modules/os/scripts/secure-install-boot.py}
                touch "$out"
              '';
          installer-manifest =
            pkgs.runCommand "installer-manifest-tests" { nativeBuildInputs = [ pkgs.python3 ]; }
              ''
                python3 ${./scripts/test-onboarding-manifest.py} ${./scripts/publish-onboarding-manifest.py}
                touch "$out"
              '';
          remote-admin-script =
            pkgs.runCommand "remote-admin-script-tests"
              {
                nativeBuildInputs = [
                  pkgs.python3
                  pkgs.openssh
                ];
              }
              ''
                python3 ${./tests/module/test-remote-admin.py} ${./modules/os/scripts/remote-admin.py}
                python3 ${./tests/module/test-device-enrollment.py} ${./modules/os/scripts/remote-admin.py}
                touch $out
              '';
          boot-observer-runtime = import ./tests/module/boot-observer-runtime.nix {
            inherit nixpkgs pkgs;
            module = self.nixosModules.sshInstaller;
          };
          unified-installer = import ./tests/unified-installer.nix { inherit pkgs; };
          root-ca = import ./tests/integration/root-ca.nix { inherit pkgs ks; };
          remote-administration = import ./tests/remote-administration.nix { inherit pkgs; };
          standard-fleet = import ./tests/twins/standard-fleet.nix {
            inherit pkgs lib;
            self = self;
          };
          onboarding-tpm-recovery = import ./tests/twins/onboarding-tpm-recovery.nix {
            inherit pkgs lib;
            self = self;
          };
          nas-2bay = import ./tests/twins/nas-2bay.nix {
            inherit pkgs lib;
            self = self;
          };
          approve-exec-script = approveExecScript;
          polkit-keystone-approve-cache = polkitKeystoneApproveCache;
          polkit-update-session-inhibit = polkitUpdateSessionInhibit;
          twin = twin;
          fleet-twin = fleetTwin;
          fleet-signers = import ./tests/module/fleet-signers.nix { inherit pkgs; };
          operator-fleet =
            let
              mkSignerInitScript =
                keyPath:
                (import ./modules/os/operator-fleet.nix {
                  inherit pkgs lib;
                  config = {
                    networking.hostName = "machine";
                    system.configurationRevision = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
                    nix.package = pkgs.nix;
                    security.sudo.wheelNeedsPassword = true;
                    users.users.operator.isNormalUser = true;
                    keystone.os.storage.zfs.datasets = { };
                    keystone.security.operatorFleet = {
                      enable = true;
                      user = "operator";
                      fleet = "test/fleet";
                      mode = "boot";
                      serviceHandler = null;
                      publicKeys = [ "sk-ssh-ed25519@openssh.com AAAA" ];
                      deviceCertAuthorityPublicKeys = [ ];
                      sudoCertAuthorityPublicKeys = [ ];
                      sudoSignerPublicKeys = [ ];
                      sudoSignerKeyPath = keyPath;
                      sudoSignerRequireTpm = false;
                      allowDeferredBuild = false;
                    };
                  };
                }).config.content.systemd.services.ks-operator-signer-init.content.script;
              existingParentInit = pkgs.writeShellScript "signer-init-existing" (
                mkSignerInitScript "./restrictive/id_ed25519"
              );
              nestedMissingInit = pkgs.writeShellScript "signer-init-nested" (
                mkSignerInitScript "./restrictive-ancestor/sub/id_ed25519"
              );
            in
            pkgs.runCommand "operator-fleet-tests"
              {
                nativeBuildInputs = [
                  pkgs.nodejs
                  pkgs.openssh
                ];
              }
              ''
                node --test ${self}/tests/operator-fleet.test.mjs ${self}/tests/fleet-activation.test.mjs
                # Regression: ks-operator-signer-init must preserve permissions on existing restrictive parent/ancestor dirs.
                work=$(mktemp -d)
                cd "$work"
                mkdir -m 0700 restrictive restrictive-ancestor
                KS_SIGNER_TMPDIR="$work" ${existingParentInit}
                test "$(stat -c '%a' restrictive)" = "700"
                test "$(stat -c '%a' restrictive/id_ed25519)" = "600"
                test "$(stat -c '%a' restrictive/id_ed25519.pub)" = "644"
                KS_SIGNER_TMPDIR="$work" ${nestedMissingInit}
                test "$(stat -c '%a' restrictive-ancestor)" = "700"
                test "$(stat -c '%a' restrictive-ancestor/sub)" = "755"
                test "$(stat -c '%a' restrictive-ancestor/sub/id_ed25519)" = "600"
                touch "$out"
              '';
          operator-fleet-boot = import ./tests/integration/operator-fleet.nix {
            inherit pkgs;
            mode = "boot";
          };
          operator-fleet-switch = import ./tests/integration/operator-fleet.nix {
            inherit pkgs;
            mode = "switch";
          };
          ks-update = import ./tests/integration/ks-update.nix {
            inherit pkgs;
          };
          ks-systest = pkgs.runCommand "ks-systest-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            python3 ${./tests/module/test-ks-systest.py} ${./bin/ks-systest} ${./dashboards/keystone-dashboard-systest.yaml}
            touch "$out"
          '';
          ks-cli =
            pkgs.runCommand "ks-cli-unit-tests"
              {
                nativeBuildInputs = [
                  (pkgs.python3.withPackages (ps: [
                    ps.cryptography
                    pkgs.yubikey-manager
                  ]))
                  pkgs.git
                  pkgs.openssh
                  pkgs.openssl
                ];
              }
              ''
                cd ${self}
                PYTHONPATH=packages/ks:tests/unit python3 -m unittest -v \
                  test_approval_handoff test_flow_and_dry_run test_ks_cli test_ks_flake_check test_ks_publish test_os_signed_cache test_sign_intermediate
                touch "$out"
              '';
          os-signed-cache = import ./tests/module/os-signed-cache.nix {
            inherit pkgs lib;
          };
          keystone-installer =
            pkgs.runCommand "keystone-installer-unit-tests"
              {
                nativeBuildInputs = [
                  pkgs.python3
                  pkgs.bash
                  pkgs.jq
                  pkgs.nix
                ];
              }
              ''
                KEYSTONE_INSTALLER=${./bin/keystone-installer} python3 ${./tests/unit/test_keystone_installer.py} -v
                touch "$out"
              '';
          theme-hook-transaction = themeHookTransaction;
          ks-hardware-key-register = ksHardwareKeyRegister;
          ks-age-identity = ksAgeIdentity;
          ks-dotfiles = ksDotfiles;
          binary-cache-merge = binaryCacheMerge;
        }
        // {
          hardware-keys = import ./tests/hardware-keys.nix {
            inherit nixpkgs;
            pkgs = fleetPkgs;
          };
          hardware-key-audit = import ./tests/hardware-key-audit.nix {
            pkgs = fleetPkgs;
          };
        };
      # Slow to evaluate or build; too slow for `nix flake check`.
      buildTestNames = [ ];
      # NixOS VM tests, which need KVM.
      vmTestNames = [
        "ks-update"
        "nas-2bay"
        "onboarding-tpm-recovery"
        "operator-fleet-boot"
        "operator-fleet-switch"
        "out-of-band-home-vm"
        "remote-administration"
        "root-ca"
        "standard-fleet"
        "theme-hook-transaction"
        "unified-installer"
        "zfs-dataset-migration"
      ];
    in
    {
      formatter.x86_64-linux = nixpkgs.legacyPackages.x86_64-linux.nixfmt;

      lib = templateLib // {
        inherit mkFleet mkTwin mkFleetTwin;
        mkInstalledSystem =
          {
            approved,
            metadata,
            hardware,
          }:
          nixpkgs.lib.nixosSystem {
            system = "x86_64-linux";
            modules = [
              self.nixosModules.operating-system
              self.nixosModules.sshInstaller
              (import ./modules/installed-machine.nix { inherit approved metadata hardware; })
              {
                nixpkgs.overlays = [ self.overlays.default ];
                keystone.installer.remote.sourceArchive = installerSources;
              }
            ];
          };

        # Build an installer ISO with the given SSH keys baked in.
        # Consumer flakes call this instead of duplicating the module wiring.
        mkInstallerIso =
          {
            nixpkgs,
            sshKeys ? [ ],
            system ? "x86_64-linux",
          }:
          (nixpkgs.lib.nixosSystem {
            inherit system;
            modules = installerModules system ++ [
              {
                keystone.installer.sshKeys = sshKeys;
              }
            ];
          }).config.system.build.isoImage;
      };

      # ISO configuration without SSH keys (use lib.mkInstallerIso for keys)
      # Note: Test/dev configurations are in ./tests/flake.nix
      nixosConfigurations = {
        keystoneIso = nixpkgs.lib.nixosSystem {
          system = "x86_64-linux";
          modules = installerModules "x86_64-linux";
        };
      }
      // exampleFleet.nixosConfigurations;

      # Overlay that provides keystone packages.
      # desktop.overlays.default already composes terminal.overlays.default.
      overlays.default = nixpkgs.lib.composeManyExtensions [
        desktop.overlays.default
        (import ./overlays/default.nix {
          inherit
            self
            crane
            browser-previews
            ;
        })
        # Name-stability aliases: keystone's packages export (flake.nix
        # packages.x86_64-linux) and downstream pkgs.keystone.* references
        # keep resolving after the move to ks.systems/desktop.
        (final: prev: {
          keystone = prev.keystone // {
            write-polkit-theme = final.keystone-desktop.write-polkit-theme;
            hyprpolkitagent = final.keystone-desktop.hyprpolkitagent;
          };
        })
      ];

      # Export Keystone modules for use in other flakes
      nixosModules = {
        # Fleet/bootstrap modules from the KS OS v1 rebuild.
        default = ./modules/default.nix;
        diskoVmToolsCompat = ./modules/disko-vm-tools-compat.nix;

        # Shared domain option (keystone.domain)
        domain = ./modules/domain.nix;

        # Shared host registry (keystone.hosts) — host identity and connection metadata
        hosts = ./modules/hosts.nix;

        # Experimental feature flag (keystone.experimental)
        experimental = terminal.lib.sharedModules.experimental;

        # Update channel selector (keystone.update.channel) — stable | unstable
        update = terminal.lib.sharedModules.update;

        # Managed repo registry + development mode toggle (keystone.repos, keystone.development)
        repos = terminal.lib.sharedModules.repos;

        # Core OS module - storage, secure boot, TPM, remote unlock, users, services
        # Pass flake inputs to installer via dedicated option — NOT _module.args,
        # which would conflict with the desktop module's identical definition.
        # Only installer.nix needs keystoneInputs at the NixOS level; all other
        # consumers are in the desktop tree or inside the installer's nested eval.
        operating-system = {
          imports = [
            disko.nixosModules.disko
            lanzaboote.nixosModules.lanzaboote
            sops-nix.nixosModules.sops
            ./modules/domain.nix
            ./modules/hosts.nix
            terminal.lib.sharedModules.experimental
            terminal.lib.sharedModules.repos
            terminal.lib.sharedModules.update
            terminal.lib.sharedModules.system-flake
            ./modules/os
            ./modules/installer.nix
          ];
          keystone.os.installer._keystoneInputs = keystoneInputs;
          keystone.os.homeManager._productInputs = {
            inherit
              nixpkgs
              home-manager
              terminal
              desktop
              ;
          };
          _module.args.terminalSharedModules = terminal.lib.sharedModules;
          # Auto-populate keystone.repos from flake inputs with discoverable URLs.
          # Only pass inputs that represent managed repos — not all upstream dependencies.
          keystone._repoInputs = {
            keystone = self;
            inherit terminal desktop;
          };
        };

        # Desktop module - re-export of ks.systems/desktop plus keystone glue
        # (which-user default, resolved routing, terminal/experimental wiring).
        # The keystone.desktop.* option paths are preserved verbatim by the
        # desktop flake.
        desktop = {
          imports = [
            desktop.nixosModules.default
            ./modules/desktop/keystone-glue.nix
          ];
        };

        # Server module - host role only (domain and secrets interface).
        # Applications run in Kubernetes.
        server = {
          imports = [
            ./modules/domain.nix
            # Secrets interface — keystone.secrets.provided (its backend
            # defines sops.*, so the sops-nix module must come along).
            sops-nix.nixosModules.sops
            ./modules/secrets.nix
            ./modules/server
          ];
        };

        # ISO installer module
        isoInstaller = ./modules/iso-installer.nix;
        sshInstaller = ./modules/installer-ssh.nix;

        # SSH public key registry — single source of truth for all keys
        keys = ./modules/keys.nix;
        devices = ./modules/devices.nix;
        remoteAdministration = { ... }: {
          imports = [
            ./modules/os/privileged-approval.nix
            ./modules/os/remote-administration.nix
          ];
        };

        # Hardware key module - FIDO2/YubiKey for GPG/SSH agent
        # Imports keys.nix since rootKeys references keystone.keys
        hardwareKey = {
          imports = [
            ./modules/keys.nix
            ./modules/os/hardware-key.nix
          ];
        };

        # Shared digital-twin override contract (used by lib.mkTwin)
        twin = ./modules/os/twin.nix;

        # Standalone libvirt/QEMU hypervisor module (also imported opt-in by modules/os/default.nix)
        hypervisor = ./modules/os/hypervisor.nix;
      };

      # Export home-manager modules (homeModules is the standard flake output name)
      homeModules = {
        # Plain re-export of ks.systems/desktop's HM module. That flake's
        # wrapper is the SOLE importer of walker's HM module — do not import
        # walker here or downstream, or `programs.walker.elephant` is declared
        # twice.
        desktop = desktop.homeModules.default;
      };

      # `nix flake check` is the fast lint tier: it builds only these.
      # ShellCheck runs as its own CI job and in the pre-commit hook.
      checks.x86_64-linux = removeAttrs tests (buildTestNames ++ vmTestNames) // {
        # Also rejects any tracked .nix file that does not parse.
        formatting =
          fleetPkgs.runCommand "formatting" { nativeBuildInputs = [ self.formatter.x86_64-linux ]; }
            ''
              find ${self} -name '*.nix' -exec nixfmt --check {} +
              touch $out
            '';
        flake-lock-hygiene =
          let
            lock = builtins.fromJSON (builtins.readFile ./flake.lock);
            nodes = builtins.attrValues lock.nodes;
            countRepo =
              repo: builtins.length (builtins.filter (n: (n.original.repo or n.locked.repo or "") == repo) nodes);
            nixpkgsCount = countRepo "nixpkgs";
            hmCount = countRepo "home-manager";
            craneCount = countRepo "crane";
          in
          assert nixpkgs.lib.assertMsg (
            nixpkgsCount == 1
          ) "flake.lock must contain exactly 1 nixpkgs node (found ${toString nixpkgsCount})";
          assert nixpkgs.lib.assertMsg (
            hmCount <= 1
          ) "flake.lock must contain at most 1 home-manager node (found ${toString hmCount})";
          assert nixpkgs.lib.assertMsg (
            craneCount <= 1
          ) "flake.lock must contain at most 1 crane node (found ${toString craneCount})";
          fleetPkgs.runCommand "os-flake-lock-hygiene" { } ''
            touch $out
          '';
        pcr-posture-matrix =
          fleetPkgs.runCommand "pcr-posture-matrix-check" { nativeBuildInputs = [ fleetPkgs.nodejs ]; }
            ''
              node ${self}/scripts/generate-pcr-matrix.mjs --check
              touch $out
            '';
      };

      # Tests `nix flake check` never builds; run one by name, for example
      # `nix build .#vmTests.unified-installer`, or a whole tier with `.all`.
      legacyPackages.x86_64-linux =
        let
          tier =
            name: names:
            let
              selected = nixpkgs.lib.getAttrs names tests;
            in
            selected // { all = fleetPkgs.linkFarm name selected; };
        in
        {
          buildTests = tier "build-tests" buildTestNames;
          vmTests = tier "vm-tests" vmTestNames;
        };

      # Packages exported for consumption — sourced from the overlay (single source of truth)
      packages.x86_64-linux =
        let
          pkgs = import nixpkgs {
            system = "x86_64-linux";
            overlays = [ self.overlays.default ];
          };
          # nixos-anywhere copies the system closure over the legacy `ssh://`
          # store, which handshakes once per path. Measured installing
          # ks-test-delltop over a wired gigabit link, that left the wire ~90%
          # idle: 200 paths/min at 9 MiB/s. Switching the closure copy to
          # `ssh-ng://` gave 678 paths/min at 131 MiB/s -- 3.4x the paths, and
          # enough throughput that the network is finally the bottleneck.
          #
          # The scheme is hardcoded upstream and `--ssh-store-setting` cannot
          # change it, hence the patch. `--no-check-sigs` is not optional:
          # ssh-ng goes through the target's nix daemon, which enforces
          # require-sigs, so a closure containing locally-built paths dies with
          # "cannot add path ... lacks a signature by a trusted key". The
          # legacy path writes directly and never checks.
          #
          # Disko leaves the credstore zvol open after mounting the installed
          # system. Upstream suppresses ZFS export failures during reboot, so
          # the next boot sees the pool as active on another host. Close that
          # mapping and require the export to succeed before rebooting.
          #
          # --replace-fail so a nixos-anywhere bump that moves these lines
          # breaks this build loudly, rather than silently reverting to the
          # slow path.
          nixos-anywhere-fast = pkgs.nixos-anywhere.overrideAttrs (old: {
            postPatch = (old.postPatch or "") + ''
                        substituteInPlace src/nixos-anywhere.sh \
                          --replace-fail 'nixCopy --to "ssh://$sshConnection?remote-store=' \
                                         'nixCopy --to "ssh-ng://$sshConnection?remote-store=' \
                          --replace-fail '  NIX_SSHOPTS="''${sshArgs[*]}" nix copy \' \
                                         '  NIX_SSHOPTS="''${sshArgs[*]}" nix copy --no-check-sigs \' \
                          --replace-fail '    zpool export -a || true' \
                                         '    if cryptsetup status credstore >/dev/null 2>&1; then
                cryptsetup close credstore
              fi
              zpool export -a'
            '';
          });
          keystone-installer = pkgs.writeShellApplication {
            name = "keystone-installer";
            runtimeInputs = [
              pkgs.coreutils
              pkgs.git
              pkgs.jq
              pkgs.nix
              pkgs.openssh
              pkgs.sshpass
              nixos-anywhere-fast
            ];
            text = builtins.readFile ./bin/keystone-installer;
          };
          twinCtl = pkgs.runCommand "essential-twin-ctl" { } ''
            install -Dm755 ${./bin/twin-ctl} $out/bin/twin-ctl
            install -Dm644 ${./scripts/run-essential-twin-smoke.mjs} $out/scripts/run-essential-twin-smoke.mjs
            install -Dm644 ${./data/security-posture-matrix.json} $out/data/security-posture-matrix.json
            patchShebangs $out/bin
          '';
          essential-digital-twin-image = pkgs.dockerTools.buildLayeredImage {
            name = "essential-digital-twin";
            tag = releaseVersion;
            contents = [
              pkgs.swtpm
              pkgs.tpm2-tools
              pkgs.nodejs-slim
              pkgs.bash
              pkgs.coreutils
              twinCtl
            ];
            extraCommands = ''
              mkdir -p etc tmp var/tmp run/twin var/lib/twin
              chmod 1777 tmp var/tmp run/twin var/lib/twin
              printf 'twin:x:65532:65532:Keystone Twin:/tmp:/bin/bash\n' > etc/passwd
              printf 'twin:x:65532:\n' > etc/group
            '';
            config = {
              User = "65532:65532";
              Entrypoint = [ "/bin/twin-ctl" ];
              Cmd = [ "serve" ];
              Env = [
                "PATH=/bin"
                "HOME=/tmp"
                "TMPDIR=/tmp"
              ];
              Labels = {
                "org.opencontainers.image.source" = "https://git.ncrmro.com/ks.systems/os";
                "org.opencontainers.image.version" = releaseVersion;
              };
            };
          };
          keystone-installer-image = pkgs.dockerTools.buildLayeredImage {
            name = "ghcr.io/keystone-systems/os-installer";
            tag = releaseVersion;
            contents = [
              pkgs.bashInteractive
              pkgs.cacert
              pkgs.coreutils
              pkgs.git
              pkgs.gnugrep
              pkgs.gnused
              pkgs.jq
              pkgs.nix
              pkgs.openssh
              pkgs.sshpass
              keystone-installer
              nixos-anywhere-fast
            ];
            extraCommands = ''
              mkdir -p etc/nix root state tmp workspace
              chmod 1777 tmp
              cat > etc/passwd <<'EOF'
              root:x:0:0:root:/root:${pkgs.bashInteractive}/bin/bash
              nobody:x:65534:65534:nobody:/var/empty:/run/current-system/sw/bin/nologin
              EOF
              cat > etc/group <<'EOF'
              root:x:0:
              nogroup:x:65534:
              EOF
              cat > etc/nix/nix.conf <<'EOF'
              experimental-features = nix-command flakes
              build-users-group =
              sandbox = false
              extra-substituters = https://ks-systems.cachix.org
              extra-trusted-public-keys = ks-systems.cachix.org-1:Abbd38auzcLIfJUtX7kSD6zdGUU4v831Sb2KfajR5Mo=
              EOF
            '';
            config = {
              Entrypoint = [ "${keystone-installer}/bin/keystone-installer" ];
              WorkingDir = "/workspace";
              Env = [
                "HOME=/root"
                "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
                "NIX_SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
              ];
              Labels = {
                "org.opencontainers.image.source" = "https://github.com/keystone-systems/os";
                "org.opencontainers.image.version" = releaseVersion;
              };
            };
          };
        in
        (
          {
            inherit
              keystone-installer
              keystone-installer-image
              essential-digital-twin-image
              nixos-anywhere-fast
              ;
            iso = self.lib.mkInstallerIso { inherit nixpkgs; };
            inherit (pkgs.keystone)
              ks
              write-polkit-theme
              ;
            hardware-key-audit = pkgs.callPackage ./packages/hardware-key-audit.nix { };
            ks-systest = pkgs.writeShellApplication {
              name = "ks-systest";
              runtimeInputs = [
                pkgs.python3
                pkgs.git
                pkgs.nix
              ];
              text = ''
                exec python3 ${./bin/ks-systest} "$@"
              '';
            };
            ks-fleet = pkgs.writeShellApplication {
              name = "ks-fleet";
              runtimeInputs = [
                pkgs.jq
                pkgs.openssh
                pkgs.nixos-rebuild
                # `install` shells out to nixos-anywhere for metal reinstalls.
                nixos-anywhere-fast
                # `install` clones the fleet's seed checkouts into a staging
                # tree handed to nixos-anywhere as --extra-files.
                pkgs.git
              ];
              text = builtins.readFile ./bin/ks-fleet;
            };
          }
          // exampleFleet.packages.${fleetSystem}
        );

      fleetMeta = exampleFleet.fleetMeta;
      apps.${fleetSystem} = exampleFleet.apps.${fleetSystem};

      # Development shell
      devShells.x86_64-linux =
        let
          pkgs = nixpkgs.legacyPackages.x86_64-linux;
        in
        {
          default = pkgs.mkShell {
            name = "keystone-dev";

            # Rust development
            nativeBuildInputs = with pkgs; [
              cargo
              rustc
              rust-analyzer
              clippy
              rustfmt
              pkg-config
            ];

            buildInputs = with pkgs; [
              openssl
            ];

            packages = with pkgs; [
              # Nix tools
              nixfmt
              nil # Nix LSP
              nix-tree
              nvd # Nix version diff

              # VM and deployment tools
              qemu
              libvirt
              virt-viewer
              swtpm
              tpm2-tools
              nodejs
              nix-serve # local binary cache for e2e VM installs

              # General utilities
              jq
              yq-go
              gettext
              bash
              shellcheck
              gh # GitHub CLI
              python3
            ];

            shellHook = ''
              repo_root="$(git rev-parse --show-toplevel 2>/dev/null || true)"
              if [ -n "$repo_root" ]; then
                hook_file="$(git rev-parse --git-path hooks/pre-commit)"
                expected_hook="$repo_root/bin/pre-commit"
                current_hook="$(readlink "$hook_file" 2>/dev/null || true)"

                if [ "$current_hook" != "$expected_hook" ] && [ -x "$expected_hook" ]; then
                  "$expected_hook" --install >/dev/null
                fi
              fi

              echo "🔑 Keystone development shell"
              echo ""
              echo "Available commands:"
              echo "  ./bin/build-iso        - Build installer ISO"
              echo "  ./bin/build-vm         - Fast VM testing (terminal/desktop)"
              echo "  ./bin/virtual-machine  - Full stack VM with libvirt"
              echo "  ./bin/pre-commit       - Install or run the pre-commit hook"
              echo "  ci                     - Run nix flake check"

              alias ci='nix flake check'
            '';

            # Rust environment variables
            RUST_SRC_PATH = "${pkgs.rust.packages.stable.rustPlatform.rustLibSrc}";
          };
        };

      # Flake templates for users to scaffold new projects
      templates = {
        default = {
          path = ./templates/default;
          description = "Keystone infrastructure starter with OS module and home-manager";
          welcomeText = ''
            # keystone-config

            Your Keystone config repo has been initialized.

            ## Next step

            Open the onboarding walkthrough and follow the numbered steps:

               $EDITOR docs/keystone/onboarding.md

            Each step builds on the last and ends with a quick verification.
            You can stop after Step 2 if you only need a configured flake,
            after Step 5 once a host is up, or carry on through Step 8 for
            secureboot + TPM + sops secrets.

            README.md has the file layout reference.
          '';
        };
      };
    };
}
