# Keystone OS Installer Module
#
# Auto-collects SSH keys from configured wheel users via keystone.keys
# and hardware root keys to produce a bootable installer ISO with SSH
# access pre-configured.
#
# Keys are collected from:
# - keystone.keys.<username> for all wheel users (all host + hardware keys)
# - keystone.hardwareKey.rootKeys (hardware keys for root access)
#
# This module lives outside modules/os/ to avoid recursion: the nested ISO
# eval imports modules/os/ (for keystone.os), so if this file were inside
# modules/os/ it would re-import itself and try to build another ISO.
#
# Usage:
#   build-iso              # builds the ISO to ./installer-iso/
#   build-iso --flake /path/to/fleet --verbose
#   KS_FLAKE=/path/to/fleet build-iso
#
{
  lib,
  config,
  pkgs,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  hwKeyCfg = config.keystone.hardwareKey;
  keysCfg = config.keystone.keys;
  installerCfg = osCfg.installer;
  keystoneInputs = installerCfg._keystoneInputs;
  hwKeyRef = import ../lib/hardware-key-ref.nix { inherit lib; };

  # Collect keys from wheel users via keystone.keys
  wheelUserKeys = concatLists (
    mapAttrsToList (
      username: u:
      optionals (elem "wheel" u.extraGroups) (
        if keysCfg ? ${username} then keysCfg.${username}.allKeys else [ ]
      )
    ) osCfg.users
  );

  # Collect SSH public keys from hardware root keys
  rootHwKeys = optionals (hwKeyCfg.enable && hwKeyCfg.rootKeys != [ ]) (
    map (hwKeyRef.resolvePublicKey keysCfg) hwKeyCfg.rootKeys
  );

  # All auto-collected keys, deduplicated
  autoCollectedKeys = unique (wheelUserKeys ++ rootHwKeys);
in
{
  options.keystone.os.installer = {
    _keystoneInputs = mkOption {
      type = types.raw;
      default = { };
      internal = true;
      description = "Keystone flake inputs for the installer's nested ISO eval. Set by the operating-system nixosModule in flake.nix.";
    };

    sshKeys = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = ''
        SSH public keys for root access on the installer ISO.
        Auto-collected from wheel users and hardware root keys when not
        explicitly set.
      '';
    };

    configurationName = mkOption {
      type = types.str;
      default = config.networking.hostName;
      defaultText = literalExpression "config.networking.hostName";
      description = ''
        Attribute name under `nixosConfigurations` in the system flake used by
        the installed `build-iso` command. Override when the flake key differs
        from `networking.hostName`.
      '';
    };

    isoImage = mkOption {
      type = types.package;
      readOnly = true;
      description = "The installer ISO image derivation with SSH keys baked in.";
    };
  };

  config = mkIf osCfg.enable {
    # Auto-collect from wheel users + hardware root keys unless overridden
    keystone.os.installer.sshKeys = mkDefault autoCollectedKeys;

    keystone.os.installer.isoImage =
      let
        isoSystem = import "${pkgs.path}/nixos/lib/eval-config.nix" {
          system = pkgs.stdenv.hostPlatform.system;
          modules = [
            "${pkgs.path}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
            keystoneInputs.disko.nixosModules.disko
            keystoneInputs.lanzaboote.nixosModules.lanzaboote
            keystoneInputs.home-manager.nixosModules.default
            # sops-nix provides the `sops` option namespace — modules/secrets.nix
            # defines sops.secrets even behind mkIf, and NixOS checks option paths exist
            keystoneInputs.sops-nix.nixosModules.sops
            ./domain.nix
            ./hosts.nix
            ./os
            ./iso-installer.nix
            {
              nixpkgs.overlays = [ keystoneInputs.keystoneOverlay ];
              _module.args.keystoneInputs = keystoneInputs;
              _module.args.terminalSharedModules = keystoneInputs.terminal.lib.sharedModules;

              keystone.installer.sshKeys = installerCfg.sshKeys;

              keystone.os = {
                enable = true;
                storage.enable = false;
                secureBoot.enable = false;
                tpm.enable = false;
                services.avahi.enable = false;
              };

              # Terminal environment for root user (helix, zsh, starship, shell tools)
              home-manager.useGlobalPkgs = true;
              home-manager.useUserPackages = true;
              home-manager.backupFileExtension = "backup";
              home-manager.users.root = {
                imports = [ keystoneInputs.terminal.homeModules.default ];
                home.stateVersion = "24.11";
                keystone.terminal = {
                  enable = true;
                  ai.enable = false;
                  git = {
                    userName = "Keystone Installer";
                    userEmail = "installer@keystone.local";
                  };
                };
              };

              # Force kernel 6.12 — must override minimal CD default
              boot.kernelPackages = mkForce pkgs.linuxPackages_6_12;
            }
          ];
        };
      in
      isoSystem.config.system.build.isoImage;

    # Resolve the ISO from the installed system flake only when invoked,
    # keeping host evaluation lazy while working from any working directory.
    environment.systemPackages =
      let
        configuredFlake = config.keystone.systemFlake.path or "";
        defaultHost = installerCfg.configurationName;
      in
      [
        (pkgs.writeShellScriptBin "build-iso" ''
          flake="''${KS_FLAKE:-}"
          host=${escapeShellArg defaultHost}
          build_args=()
          while [ "$#" -gt 0 ]; do
            case "$1" in
              --flake)
                if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                  echo "build-iso: --flake requires a flake reference" >&2
                  exit 2
                fi
                flake="$2"
                shift 2
                ;;
              --host)
                if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                  echo "build-iso: --host requires a nixosConfigurations attribute name" >&2
                  exit 2
                fi
                host="$2"
                shift 2
                ;;
              --)
                build_args+=("$@")
                break
                ;;
              *)
                build_args+=("$1")
                shift
                ;;
            esac
          done

          if [ -z "$flake" ] && [ -r /run/current-system/keystone-system-flake ]; then
            flake="$(tr -d '\r\n' < /run/current-system/keystone-system-flake)"
          fi
          if [ -z "$flake" ]; then
            flake=${escapeShellArg configuredFlake}
          fi
          if [ -z "$flake" ] && [ -f ./flake.nix ]; then
            flake="."
          fi
          if [ -z "$flake" ]; then
            echo "build-iso: no system flake found; pass --flake <ref> or set KS_FLAKE" >&2
            exit 2
          fi
          if [ -z "$host" ]; then
            echo "build-iso: no configuration name set; pass --host <name> or set keystone.os.installer.configurationName" >&2
            exit 2
          fi

          iso_attr="nixosConfigurations.$host.config.keystone.os.installer.isoImage"
          nix build "$flake#$iso_attr" -o installer-iso "''${build_args[@]}" || exit "$?"
          iso=$(find installer-iso/iso -name '*.iso' 2>/dev/null | head -1)
          if [ -n "$iso" ]; then
            echo "ISO: $iso ($(du -h "$iso" | cut -f1))"
          fi
        '')
      ];
  };
}
