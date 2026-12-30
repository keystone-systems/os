# Out-of-band Home Manager reconciliation & airgap multi-user prebake.
#
# Treats Home Manager as a declared, out-of-band systemd layer (mirroring the
# K3s/Flux boundary) rather than embedding home-manager.nixosModules inside
# NixOS rebuilds:
# - Default user flake points to upstream `ks-desktop` (desktop hosts) or
#   `ks-terminal` (headless hosts), never a personal dotfiles repo.
# - Personal flakes (e.g. `github:ncrmro/dotfiles#<profile>`) are per-user
#   overrides via `keystone.os.users.<name>.home.flake`.
# - When `keystone.os.homeManager.airgap.enable = true`, pins and pre-seeds
#   the `ks/desktop` and `ks/terminal` flake sources, inputs, and username-
#   independent shared package closures into `/nix/store` + `/etc/nix/registry.json`
#   so brand-new users can evaluate and activate completely offline.
{
  config,
  lib,
  pkgs,
  options,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  hmCfg = osCfg.homeManager;
  signedCacheCfg = hmCfg.signedCache;
  usersCfg = osCfg.users;
  keysCfg = config.keystone.keys or { };
  system = pkgs.stdenv.hostPlatform.system;
  binaryCache = import ../../lib/binary-caches.nix { inherit lib; };

  enabledExtraBinaryCaches = attrValues (
    filterAttrs (_: binaryCache.usable) osCfg.binaryCaches.extra
  );
  derivedSubstituter =
    if enabledExtraBinaryCaches != [ ] then
      (head enabledExtraBinaryCaches).url
    else if binaryCache.usable osCfg.binaryCaches.ksSystems then
      osCfg.binaryCaches.ksSystems.url
    else
      null;
  effectiveSubstituter =
    if signedCacheCfg.substituter != null then signedCacheCfg.substituter else derivedSubstituter;
  hasRootCaFile = signedCacheCfg.rootCaFile != null;
  hasRootCaPem = signedCacheCfg.rootCaPem != null && signedCacheCfg.rootCaPem != "";
  hasRootCa = hasRootCaFile || hasRootCaPem;
  hasPublicKeys = signedCacheCfg.publicKeys != [ ];

  isImmutablePath = v: isPath v || isDerivation v;
  channelUrlValid =
    signedCacheCfg.channelUrl != null
    && binaryCache.credentialFreeHttpsUrl signedCacheCfg.channelUrl
    && !(hasInfix "?" signedCacheCfg.channelUrl)
    && !(hasInfix "#" signedCacheCfg.channelUrl);

  rootCaStoreFile =
    if !signedCacheCfg.enable then
      null
    else if hasRootCaFile && isImmutablePath signedCacheCfg.rootCaFile then
      signedCacheCfg.rootCaFile
    else if !hasRootCaFile && hasRootCaPem then
      pkgs.writeText "ks-home-root-ca.pem" signedCacheCfg.rootCaPem
    else
      null;

  pubkeyStoreFiles = optionals signedCacheCfg.enable (
    imap0 (
      idx: key:
      if isImmutablePath key then key else pkgs.writeText "ks-home-pubkey-${toString idx}.pem" key
    ) signedCacheCfg.publicKeys
  );

  hasDesktop = (options.keystone ? desktop) && (config.keystone.desktop.enable or false);
  desktopEnvironment =
    if options.keystone ? desktop then
      config.keystone.desktop.environment or "hyprland"
    else
      "hyprland";
  updateChannel =
    if options.keystone ? update then config.keystone.update.channel or "stable" else "stable";

  productInputs = hmCfg._productInputs;
  hasProductInputs =
    productInputs ? nixpkgs
    && productInputs ? home-manager
    && productInputs ? terminal
    && productInputs ? desktop;

  defaultProductFlake = if hasDesktop then "ks-desktop" else "ks-terminal";

  resolvedFlakeFor =
    userCfg:
    if userCfg.home.flake != null then
      userCfg.home.flake
    else if userCfg.desktop.enable then
      "ks-desktop"
    else if userCfg.terminal.enable then
      "ks-terminal"
    else
      null;

  resolvedOfflineFor =
    userCfg: if userCfg.home.offline != null then userCfg.home.offline else hmCfg.airgap.enable;

  # Pure store-path product evaluator: evaluates `ks-terminal` or `ks-desktop`
  # for any arbitrary username/homeDirectory with zero flake-lock network access.
  evalProductNix =
    if !hasProductInputs then
      null
    else
      let
        nixpkgsSrc = productInputs.nixpkgs.outPath;
        hmSrc = productInputs.home-manager.outPath;
        terminalSrc = productInputs.terminal.outPath;
        desktopSrc = productInputs.desktop.outPath;
        craneSrc = productInputs.terminal.inputs.crane.outPath;
        calendulaSrc = productInputs.terminal.inputs.calendula.outPath;
        cardamumSrc = productInputs.terminal.inputs.cardamum.outPath;
        hyprRdpSrc = productInputs.desktop.inputs.hypr-rdp.outPath;
        omarchySrc = productInputs.desktop.inputs.omarchy.outPath;
      in
      pkgs.writeText "ks-home-eval-product.nix" ''
        {
          product ? "ks-terminal",
          username,
          homeDirectory ? "/home/''${username}",
          stateVersion ? "${config.system.stateVersion}",
          system ? builtins.currentSystem,
          fullName ? "",
          email ? "",
          desktopEnvironment ? "${desktopEnvironment}",
          updateChannel ? "${updateChannel}",
          terminalEnable ? true,
          sshAutoLoad ? false,
          sshPublicKeysJson ? "[]",
        }:
        let
          sshPublicKeys = builtins.fromJSON sshPublicKeysJson;
          nixpkgs = ${nixpkgsSrc};
          homeManager = ${hmSrc};
          terminal = ${terminalSrc};
          desktop = ${desktopSrc};

          lib = import "''${nixpkgs}/lib";

          terminalOverlay = import "''${terminal}/overlays/default.nix" {
            crane = {
              mkLib = p: import "${craneSrc}/default.nix" { pkgs = p; };
            };
            calendula = {
              packages.''${system}.default = throw "calendula is not prebaked in offline eval-product.nix";
            };
            cardamum = {
              packages.''${system}.default = throw "cardamum is not prebaked in offline eval-product.nix";
            };
          };

          desktopOverlay = import "''${desktop}/pkgs" {
            hypr-rdp = {
              packages.''${system}.default = throw "hypr-rdp is not prebaked in offline eval-product.nix";
            };
          };

          isDesktop = product == "ks-desktop";

          overlays = [ terminalOverlay ] ++ lib.optionals isDesktop [ desktopOverlay ];

          pkgs = import nixpkgs {
            inherit system overlays;
          };

          themeDirectory = builtins.readDir "''${terminal}/templates/themes/.config/themes";
          themeNames = builtins.attrNames (
            lib.filterAttrs (_: type: type == "directory") themeDirectory
          );

          desktopInputs = {
            hypr-rdp = ${hyprRdpSrc};
            omarchy = ${omarchySrc};
            terminalThemeCatalog = "''${terminal}/templates/themes/.config/themes";
            terminalThemeNames = themeNames;
            desktopSelf = {
              outPath = desktop;
              lib.templatesPath = "''${desktop}/templates";
            };
          };

          hmLib = import "''${homeManager}/modules" {
            inherit pkgs;
            configuration = {
              imports = [
                "''${terminal}/modules/default.nix"
              ]
              ++ lib.optionals isDesktop [
                "''${desktop}/modules/home/default.nix"
              ];

              _module.args = lib.optionalAttrs isDesktop {
                inherit desktopInputs;
              };

              nixpkgs.overlays = overlays;

              home.username = lib.mkDefault username;
              home.homeDirectory = lib.mkDefault homeDirectory;
              home.stateVersion = lib.mkDefault stateVersion;
              programs.home-manager.enable = lib.mkDefault true;

              keystone = {
                update.channel = lib.mkDefault updateChannel;

                terminal = {
                  enable = lib.mkOverride 900 terminalEnable;
                  ai.enable = lib.mkDefault false;
                  git = {
                    enable = lib.mkDefault (terminalEnable && email != "");
                    userName = lib.mkDefault fullName;
                    userEmail = lib.mkDefault email;
                    sshPublicKeys = lib.mkDefault sshPublicKeys;
                  };
                  sshAutoLoad.enable = lib.mkDefault sshAutoLoad;
                };
              }
              // lib.optionalAttrs isDesktop {
                desktop = {
                  enable = lib.mkDefault true;
                  environment = lib.mkDefault desktopEnvironment;
                };
              };
            };
          };
        in
        hmLib
      '';

  usersManifest = mapAttrs (username: userCfg: {
    enable = userCfg.home.enable;
    flake = resolvedFlakeFor userCfg;
    offline = resolvedOfflineFor userCfg;
    stateVersion = userCfg.home.stateVersion;
    backupFileExtension = userCfg.home.backupFileExtension;
    fullName = userCfg.fullName;
    email = userCfg.email;
    terminalEnable = userCfg.terminal.enable;
    sshAutoLoad = userCfg.sshAutoLoad.enable;
    sshPublicKeys = if keysCfg ? ${username} then keysCfg.${username}.allKeys else [ ];
  }) usersCfg;

  defaultsManifest = {
    defaultFlake = defaultProductFlake;
    offline = hmCfg.airgap.enable;
    stateVersion = config.system.stateVersion;
    backupFileExtension = "hm-backup";
    inherit system desktopEnvironment updateChannel;
    evalProduct =
      if evalProductNix != null then
        builtins.unsafeDiscardStringContext (toString evalProductNix)
      else
        "";
    signedCache = {
      enable = signedCacheCfg.enable;
      channelUrl =
        if signedCacheCfg.enable && signedCacheCfg.channelUrl != null then
          removeSuffix "/" signedCacheCfg.channelUrl
        else
          null;
      substituter = if signedCacheCfg.enable then effectiveSubstituter else null;
      hasRootCa = signedCacheCfg.enable && hasRootCa;
      publicKeyCount = if signedCacheCfg.enable then length signedCacheCfg.publicKeys else 0;
      allowedLeafSubjects = signedCacheCfg.allowedLeafSubjects;
      allowedLeafSanUris = signedCacheCfg.allowedLeafSanUris;
      maxAgeSeconds = signedCacheCfg.maxAgeSeconds;
    };
  };

  usersJsonFile = pkgs.writeText "ks-home-users.json" (builtins.toJSON usersManifest);
  defaultsJsonFile = pkgs.writeText "ks-home-defaults.json" (builtins.toJSON defaultsManifest);

  signedCacheEtc =
    optionalAttrs (rootCaStoreFile != null) {
      "keystone/home/trust/root-ca.pem".source = rootCaStoreFile;
    }
    // listToAttrs (
      imap0 (
        idx: storeFile:
        nameValuePair "keystone/home/trust/pubkeys/key-${toString idx}.pem" { source = storeFile; }
      ) pubkeyStoreFiles
    );

  signedCacheTriggerFiles = optional (rootCaStoreFile != null) rootCaStoreFile ++ pubkeyStoreFiles;

  ksHomeVerifyManifest = pkgs.writeShellApplication {
    name = "ks-home-verify-manifest";
    runtimeInputs = [
      pkgs.openssl
      pkgs.python3
    ];
    text = ''
      exec python3 ${./scripts/ks-home-verify-manifest.py} "$@"
    '';
  };

  ksHomeApply = pkgs.writeShellApplication {
    name = "ks-home-apply";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.glibc
      pkgs.gitMinimal
      pkgs.openssh
      pkgs.jq
      pkgs.nettools
      pkgs.util-linux
      ksHomeVerifyManifest
      config.nix.package
    ];
    text = builtins.readFile ./scripts/ks-home-apply.sh;
  };

  reconciledUsers = filterAttrs (
    _: userCfg: userCfg.home.enable && (resolvedFlakeFor userCfg) != null
  ) usersCfg;

  airgapTerminalPkgs =
    (import productInputs.nixpkgs {
      inherit system;
      overlays = [ productInputs.terminal.overlays.default ];
    }).keystone-terminal;

  airgapTemplateTerminal =
    (import evalProductNix {
      product = "ks-terminal";
      username = "__keystone_airgap_template__";
      homeDirectory = "/home/__keystone_airgap_template__";
      inherit system;
    }).activationPackage;

  airgapTemplateDesktop =
    (import evalProductNix {
      product = "ks-desktop";
      username = "__keystone_airgap_template__";
      homeDirectory = "/home/__keystone_airgap_template__";
      inherit system;
    }).activationPackage;

  airgapDependencies = optionals (hmCfg.airgap.enable && hasProductInputs) (
    [
      productInputs.nixpkgs
      productInputs.home-manager
      productInputs.terminal
      productInputs.desktop
      productInputs.terminal.inputs.crane
      productInputs.terminal.inputs.calendula
      productInputs.terminal.inputs.cardamum
      # Crane IFD source trees evaluated during offline ks-terminal / ks-desktop
      # Home Manager evaluation.
      airgapTerminalPkgs.zesh.src
      airgapTerminalPkgs.cfait.src
      airgapTerminalPkgs.forgejo-cli-ex.src
      # Username-agnostic template activationPackage seed: ensures every runtime
      # package, activation helper (sd-switch, glibc-locales, etc.), and dotfile
      # asset referenced by ks-terminal is present in the offline /nix/store
      # without creating or hardcoding any real user account.
      airgapTemplateTerminal
      # Build-time assembly tools needed by Home Manager to materialize a brand-new
      # user's activationPackage (home-files, writeShellApplication wrappers, etc.)
      # completely offline with zero substituters.
      pkgs.stdenvNoCC
      pkgs.bash
      pkgs.coreutils
      pkgs.diffutils
      pkgs.findutils
      pkgs.gawk
      pkgs.gettext
      pkgs.gnugrep
      pkgs.gnused
      pkgs.lndir
      pkgs.ncurses
      pkgs.shellcheck-minimal
      pkgs.desktop-file-utils
      pkgs.jq
      pkgs.perl
    ]
    ++ optional (
      productInputs.terminal ? legacyPackages
      && productInputs.terminal.legacyPackages ? ${system}
      && productInputs.terminal.legacyPackages.${system} ? shared-home-closure
    ) productInputs.terminal.legacyPackages.${system}.shared-home-closure
    ++ optionals hmCfg.airgap.includeDesktop (
      [
        productInputs.desktop.inputs.hypr-rdp
        productInputs.desktop.inputs.omarchy
        airgapTemplateDesktop
      ]
      ++ optional (
        productInputs.desktop ? legacyPackages
        && productInputs.desktop.legacyPackages ? ${system}
        && productInputs.desktop.legacyPackages.${system} ? shared-home-closure
      ) productInputs.desktop.legacyPackages.${system}.shared-home-closure
    )
  );
in
{
  options.keystone.os.homeManager = {
    enable = mkOption {
      type = types.bool;
      default = true;
      description = "Enable Keystone OS Home Manager integration.";
    };

    mode = mkOption {
      type = types.enum [
        "out-of-band"
        "embedded"
      ];
      default = "out-of-band";
      description = ''
        How Keystone OS manages user Home Manager environments:
        - `"out-of-band"` (default): OS rebuilds never evaluate user Home Manager
          configurations. Each user's declared `home.flake` (defaulting to
          upstream `ks-desktop` or `ks-terminal`) is reconciled out-of-band by
          `ks-home-apply@<user>.service` on first boot and on demand.
        - `"embedded"`: Legacy mode where `home-manager.nixosModules` evaluates
          users during `nixos-rebuild` (requires the consumer to import
          `home-manager.nixosModules.home-manager`).
      '';
    };

    airgap = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Pre-seed the pinned `ks/desktop` and `ks/terminal` flake sources,
          their inputs (`nixpkgs`, `home-manager`), and username-independent
          shared package closures into `/nix/store` and `/etc/nix/registry.json`,
          and run `ks-home-apply@<user>.service` with `--offline` so brand-new
          users can be added and activated without network access.
        '';
      };

      includeDesktop = mkOption {
        type = types.bool;
        default = hasDesktop;
        defaultText = literalExpression "config.keystone.desktop.enable or false";
        description = ''
          Include the `ks/desktop` shared package closure in the airgap store
          prebake. Defaults to true on desktop hosts and false on headless hosts.
        '';
      };
    };

    signedCache = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Enable cache-first, zero-eval Home Manager resolution for non-builtin
          flake profiles by fetching signed channel manifests and verifying them
          offline against pinned fleet trust anchors (OpenBao Root CA or
          OpenBao Transit Cosign public keys). Disabled by default to preserve
          offline/airgap appliance behavior.
        '';
      };

      channelUrl = mkOption {
        type = types.nullOr types.str;
        default = null;
        example = "https://cache.example.com/home-channels";
        description = ''
          Credential-free HTTPS base URL for signed Home Manager channel
          manifests (`<channelUrl>/<system>/<attr>/<rev>/manifest.json`).
        '';
      };

      substituter = mkOption {
        type = types.nullOr types.str;
        default = null;
        example = "https://cache.example.com/nix-cache";
        description = ''
          Credential-free HTTPS Nix binary cache URL used for
          `nix copy --option require-sigs true --from <substituter>`.
          Defaults to the host's first usable configured binary cache when null.
        '';
      };

      rootCaFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        description = ''
          Path to a pinned PEM-encoded Root CA certificate (e.g. a dual-YubiKey
          OpenBao Root CA) for offline X.509 certificate chain verification.
          Mutually exclusive with `rootCaPem`.
        '';
      };

      rootCaPem = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Inline PEM-encoded Root CA certificate for offline X.509 certificate
          chain verification. Mutually exclusive with `rootCaFile`.
        '';
      };

      allowedLeafSubjects = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "CN=home-channel-signer.example.com" ];
        description = ''
          Optional list of allowed X.509 leaf certificate subject patterns
          (exact RFC2253 subject, `CN=<value>`, or bare CN). When non-empty,
          leaf certificates outside this list are rejected.
        '';
      };

      allowedLeafSanUris = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "https://git.example.com/org/dotfiles" ];
        description = ''
          Optional list of allowed X.509 leaf certificate SAN URIs. When
          non-empty, leaf certificates without a matching URI SAN are rejected.
        '';
      };

      publicKeys = mkOption {
        type = types.listOf (types.either types.path types.str);
        default = [ ];
        description = ''
          Pinned PEM-encoded ECDSA P-256 (or Ed25519) public keys (file paths
          or inline PEM strings), e.g. exported from OpenBao Transit KMS, for
          offline verification of `cosign sign-blob --tlog-upload=false`
          manifest signatures.
        '';
      };

      maxAgeSeconds = mkOption {
        type = types.ints.unsigned;
        default = 0;
        description = ''
          Maximum allowed manifest age in seconds based on its RFC 3339
          `timestamp`. Set to `0` (default) to disable staleness enforcement.
        '';
      };
    };

    _productInputs = mkOption {
      type = types.attrsOf types.raw;
      default = { };
      internal = true;
      description = "Internal flake inputs passed from ks/os flake.nix for local registry and offline product evaluation.";
    };
  };

  config = mkMerge [
    (mkIf (osCfg.enable && signedCacheCfg.enable) {
      assertions = [
        {
          assertion = hmCfg.enable && hmCfg.mode == "out-of-band";
          message = "keystone.os.homeManager.signedCache requires keystone.os.homeManager.enable = true and mode = \"out-of-band\"";
        }
        {
          assertion = channelUrlValid;
          message = "keystone.os.homeManager.signedCache.channelUrl must be a valid credential-free HTTPS URL without query strings or fragments when signedCache is enabled";
        }
        {
          assertion = !(hasRootCaFile && hasRootCaPem);
          message = "keystone.os.homeManager.signedCache.rootCaFile and rootCaPem are mutually exclusive; set only one";
        }
        {
          assertion = !hasRootCaFile || isImmutablePath signedCacheCfg.rootCaFile;
          message = "keystone.os.homeManager.signedCache.rootCaFile must be a Nix path or store derivation, not a mutable string path";
        }
        {
          assertion = !hasRootCaPem || hasInfix "-----BEGIN CERTIFICATE-----" signedCacheCfg.rootCaPem;
          message = "keystone.os.homeManager.signedCache.rootCaPem must contain a PEM-encoded certificate (-----BEGIN CERTIFICATE-----)";
        }
        {
          assertion = hasRootCa || hasPublicKeys;
          message = "keystone.os.homeManager.signedCache requires at least one trust anchor (rootCaFile, rootCaPem, or non-empty publicKeys) when enabled";
        }
        {
          assertion =
            (signedCacheCfg.allowedLeafSubjects == [ ] && signedCacheCfg.allowedLeafSanUris == [ ])
            || hasRootCa;
          message = "keystone.os.homeManager.signedCache.allowedLeafSubjects and allowedLeafSanUris require rootCaFile or rootCaPem";
        }
        {
          assertion = effectiveSubstituter != null && binaryCache.credentialFreeHttpsUrl effectiveSubstituter;
          message = "keystone.os.homeManager.signedCache requires a valid credential-free HTTPS substituter (either signedCache.substituter or a usable host binary cache)";
        }
        {
          assertion = all (
            key: isImmutablePath key || (isString key && hasInfix "-----BEGIN PUBLIC KEY-----" key)
          ) signedCacheCfg.publicKeys;
          message = "keystone.os.homeManager.signedCache.publicKeys entries must be Nix paths, store derivations, or PEM public key strings (-----BEGIN PUBLIC KEY-----)";
        }
      ];
    })
    (mkIf (osCfg.enable && hmCfg.enable && hmCfg.mode == "out-of-band") {
      environment.systemPackages = [ ksHomeApply ];

      environment.etc = {
        "keystone/home/users.json".text = builtins.toJSON usersManifest;
        "keystone/home/defaults.json".text = builtins.toJSON defaultsManifest;
      }
      // optionalAttrs (evalProductNix != null) {
        "keystone/home/eval-product.nix".source = evalProductNix;
      }
      // signedCacheEtc;

      # Pin upstream product flakes and core inputs in the host's local Nix
      # flake registry so offline `ks-desktop` / `ks-terminal` evaluation and
      # ad-hoc CLI invocations resolve without network access.
      nix.registry = mkIf hasProductInputs {
        ks-terminal = {
          exact = true;
          to = {
            type = "path";
            path = productInputs.terminal.outPath;
          };
        };
        ks-desktop = {
          exact = true;
          to = {
            type = "path";
            path = productInputs.desktop.outPath;
          };
        };
        home-manager = mkDefault {
          exact = true;
          to = {
            type = "path";
            path = productInputs.home-manager.outPath;
          };
        };
        nixpkgs = mkDefault {
          exact = true;
          to = {
            type = "path";
            path = productInputs.nixpkgs.outPath;
          };
        };
      };

      # Template unit for reconciling any declared or imperative user out-of-band.
      # RemainAfterExit is intentionally false so repeated on-demand starts and
      # switch-time triggers always re-run ks-home-apply. Bounded restart handles
      # transient early-boot failures without blocking boot or polling indefinitely.
      systemd.services."ks-home-apply@" = {
        description = "Reconcile out-of-band Home Manager environment for %i";
        after = [
          "create-user-homes.service"
          "nix-daemon.socket"
        ];
        wants = [
          "nix-daemon.socket"
        ];
        unitConfig = {
          StartLimitBurst = 5;
          StartLimitIntervalSec = 300;
        };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = false;
          Restart = "on-failure";
          RestartSec = "15s";
          User = "%i";
          ExecStart = "${ksHomeApply}/bin/ks-home-apply %i";
        };
      };

      # Non-blocking dispatcher for declared users on boot and on `nixos-rebuild switch`.
      # Uses `systemctl restart --no-block` so `multi-user.target` never waits on a
      # slow or unreachable online flake build, and `restartTriggers` so changes to
      # users.json, defaults.json, or eval-product.nix automatically reconcile
      # existing users on system switch.
      systemd.services.ks-home-reconcile = mkIf (reconciledUsers != { }) {
        description = "Trigger non-blocking out-of-band Home Manager reconciliation";
        wantedBy = [ "multi-user.target" ];
        after = [
          "create-user-homes.service"
          "nix-daemon.socket"
        ];
        wants = [ "nix-daemon.socket" ];
        restartTriggers = [
          usersJsonFile
          defaultsJsonFile
        ]
        ++ optional (evalProductNix != null) evalProductNix
        ++ signedCacheTriggerFiles;
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = concatMapStringsSep "\n" (
          username: "${pkgs.systemd}/bin/systemctl restart --no-block ks-home-apply@${username}.service"
        ) (attrNames reconciledUsers);
      };

      # Event-driven + bounded periodic recovery without blocking boot/login:
      # - Only retries users whose `ks-home-apply@<user>.service` failed or has not
      #   yet succeeded (healthy users with Result=success and in-flight runs are
      #   skipped). Resets any start-limit/failed state before starting with
      #   `--no-block` so homes that failed while offline reconcile cleanly once
      #   connectivity returns.
      # - On NetworkManager hosts, a dispatcher hook fires immediately on `up` /
      #   `connectivity-change` events.
      # - A low-frequency timer (`ks-home-reconcile-retry.timer`) covers non-NM
      #   hosts (systemd-networkd / scripted networking) and exhausted retry windows.
      systemd.services.ks-home-reconcile-retry = mkIf (!hmCfg.airgap.enable && reconciledUsers != { }) {
        description = "Retry out-of-band Home Manager reconciliation for failed/pending users";
        after = [
          "create-user-homes.service"
          "nix-daemon.socket"
        ];
        wants = [ "nix-daemon.socket" ];
        serviceConfig = {
          Type = "oneshot";
        };
        script = concatMapStringsSep "\n" (username: ''
          state="$(${pkgs.systemd}/bin/systemctl show -p ActiveState --value ks-home-apply@${username}.service)"
          result="$(${pkgs.systemd}/bin/systemctl show -p Result --value ks-home-apply@${username}.service)"
          if [ "$state" = "failed" ] || { [ "$state" = "inactive" ] && [ "$result" != "success" ]; }; then
            ${pkgs.systemd}/bin/systemctl reset-failed ks-home-apply@${username}.service 2>/dev/null || true
            ${pkgs.systemd}/bin/systemctl start --no-block ks-home-apply@${username}.service
          fi
        '') (attrNames reconciledUsers);
      };

      systemd.timers.ks-home-reconcile-retry = mkIf (!hmCfg.airgap.enable && reconciledUsers != { }) {
        description = "Periodic recovery for out-of-band Home Manager reconciliation";
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnBootSec = "5min";
          OnUnitInactiveSec = "15min";
          RandomizedDelaySec = "2min";
        };
      };

      networking.networkmanager.dispatcherScripts =
        mkIf (!hmCfg.airgap.enable && reconciledUsers != { } && config.networking.networkmanager.enable)
          [
            {
              source = pkgs.writeShellScript "ks-home-reconcile-nm-dispatcher" ''
                case "''${2:-}" in
                  up|connectivity-change)
                    ${pkgs.systemd}/bin/systemctl start --no-block ks-home-reconcile-retry.service || true
                    ;;
                esac
              '';
              type = "basic";
            }
          ];

      system.extraDependencies = airgapDependencies;
    })
  ];
}
