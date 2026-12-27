{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.security.operatorFleet;
  policy = pkgs.writeText "operator-fleet.json" (
    builtins.toJSON {
      inherit (cfg)
        fleet
        mode
        serviceHandler
        allowDeferredBuild
        ;
      # Enrollment is a separate privileged operation, including machine trust.
      enrollment = builtins.hashString "sha256" (
        builtins.toJSON (
          {
            inherit (cfg) user;
            keys = lib.sort builtins.lessThan cfg.publicKeys;
            machine =
              if config.keystone.security.fleetActivation.enable or false then
                config.keystone.security.fleetActivation
              else
                null;
          }
          // lib.optionalAttrs (cfg.deviceCertAuthorityPublicKeys != [ ]) {
            deviceCertAuthorities = lib.sort builtins.lessThan cfg.deviceCertAuthorityPublicKeys;
          }
          // lib.optionalAttrs (cfg.sudoCertAuthorityPublicKeys != [ ]) {
            sudoCertAuthorities = lib.sort builtins.lessThan cfg.sudoCertAuthorityPublicKeys;
          }
          // lib.optionalAttrs (cfg.sudoSignerPublicKeys != [ ]) {
            sudoKeys = lib.sort builtins.lessThan cfg.sudoSignerPublicKeys;
          }
          // lib.optionalAttrs cfg.allowDeferredBuild { allowDeferredBuild = true; }
          // lib.optionalAttrs (cfg.serviceHandler != null) { inherit (cfg) serviceHandler; }
        )
      );
      name = config.networking.hostName;
      revision = config.system.configurationRevision;
      datasets = lib.mapAttrs (_: d: {
        inherit (d) class managed;
        mountpoint = if d.mountpoint != null then d.mountpoint else d.properties.mountpoint or null;
      }) (config.keystone.os.storage.zfs.datasets or { });
    }
  );
  namespaces = "keystone-operator-os-v1,keystone-operator-check-v1,keystone-operator-update-v2";
  signers = pkgs.writeText "operator-fleet-signers" (
    lib.concatStringsSep "\n" (
      (map (key: ''owner namespaces="${namespaces}" ${key}'') cfg.publicKeys)
      ++ (map (
        key: ''device cert-authority,namespaces="${namespaces}" ${key}''
      ) cfg.deviceCertAuthorityPublicKeys)
      ++ (map (
        key: ''sudo cert-authority,namespaces="${namespaces}" ${key}''
      ) cfg.sudoCertAuthorityPublicKeys)
      ++ (map (key: ''sudo namespaces="${namespaces}" ${key}'') cfg.sudoSignerPublicKeys)
    )
  );
  script = "${./scripts}/operator-fleet.mjs";
  state = "/var/lib/ks-operator-fleet";
  client = pkgs.writeShellScriptBin "ks-operator-fleet" ''
    set -eu
    export PATH=${
      lib.makeBinPath [
        pkgs.openssh
        pkgs.systemd
        config.nix.package
      ]
    }
    case "$1" in
      sign) exec ${pkgs.nodejs}/bin/node ${script} sign ${policy} "$2";;
      sign-sudo)
        ${
          if cfg.sudoSignerKeyPath != null then
            "exec ${pkgs.nodejs}/bin/node ${script} sign-sudo ${policy} ${lib.escapeShellArg cfg.sudoSignerKeyPath}"
          else
            ''echo "ks-operator-fleet: sudo signing is not enabled on this host" >&2; exit 2''
        }
        ;;
      digest|request) exec ${pkgs.nodejs}/bin/node ${script} "$@";;
      *) exit 2;;
    esac
  '';
in
{
  options.keystone.security.operatorFleet = {
    enable = lib.mkEnableOption "signed operator fleet OS and service updates";
    user = lib.mkOption { type = lib.types.strMatching "[a-z_][a-z0-9_-]*"; };
    fleet = lib.mkOption { type = lib.types.strMatching "[a-zA-Z0-9._/-]+"; };
    mode = lib.mkOption {
      type = lib.types.enum [
        "boot"
        "switch"
      ];
    };
    serviceHandler = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Installed executable validating and applying operator-signed service bundles on switch hosts. Changing it requires owner approval.";
    };
    publicKeys = lib.mkOption {
      type = lib.types.nonEmptyListOf (
        lib.types.strMatching "(sk-ssh-ed25519@openssh[.]com|sk-ecdsa-sha2-nistp256@openssh[.]com|ecdsa-sha2-nistp256) [A-Za-z0-9+/]+=*"
      );
      description = "Pinned owner keys (FIDO2 hardware security keys or Apple Secure Enclave P-256 keys).";
    };
    deviceCertAuthorityPublicKeys = lib.mkOption {
      type = lib.types.listOf (
        lib.types.strMatching "(sk-ssh-ed25519@openssh[.]com|sk-ecdsa-sha2-nistp256@openssh[.]com|ecdsa-sha2-nistp256|ssh-ed25519|ssh-rsa) [A-Za-z0-9+/]+=*"
      );
      default = [ ];
      description = "Keys trusted as OpenSSH certificate authorities exclusively for the device role.";
    };
    sudoCertAuthorityPublicKeys = lib.mkOption {
      type = lib.types.listOf (
        lib.types.strMatching "(sk-ssh-ed25519@openssh[.]com|sk-ecdsa-sha2-nistp256@openssh[.]com|ecdsa-sha2-nistp256|ssh-ed25519|ssh-rsa) [A-Za-z0-9+/]+=*"
      );
      default = [ ];
      description = "Keys trusted as OpenSSH certificate authorities exclusively for the sudo role.";
    };
    sudoSignerPublicKeys = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "ssh-ed25519 [A-Za-z0-9+/]+=*");
      default = [ ];
      description = "Direct host-bound sudo signer public keys enrolled for the sudo role.";
    };
    sudoSignerKeyPath = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Root-only private key path used by `sudo -k ks-operator-fleet sign-sudo` on enrolled hub hosts.";
    };
    sudoSignerRequireTpm = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Require TPM2 sealing for the auto-generated sudo signing key instead of falling back to plaintext storage.";
    };
    allowDeferredBuild = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Opt in to approve-before-build deferred OS plans (up to 7200s TTL).
        When enabled, the operator signs the evaluated closure store path and
        an ephemeral initiating-host attestor public key before building, and
        the host verifies the attestor signature over the realized recursive
        NAR digest at apply time. This explicitly trusts the initiating
        operator machine to realize the approved store path honestly; enabling
        it changes the host enrollment hash and requires privileged enrollment.
      '';
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.serviceHandler == null || cfg.mode == "switch";
        message = "Operator services require switch mode";
      }
      {
        assertion = config.users.users.${cfg.user}.isNormalUser;
        message = "Operator must be a normal user";
      }
      {
        assertion = cfg.sudoSignerKeyPath == null || config.security.sudo.wheelNeedsPassword;
        message = "Operator sudo signing requires security.sudo.wheelNeedsPassword = true";
      }
    ];
    environment.systemPackages = [ client ];
    environment.etc."keystone/operator-fleet.json".source = policy;
    systemd.services.ks-operator-signer-init = lib.mkIf (cfg.sudoSignerKeyPath != null) {
      description = "Initialize root-only Keystone operator sudo signing key";
      wantedBy = [ "multi-user.target" ];
      unitConfig = {
        ConditionPathExists = [
          "!${cfg.sudoSignerKeyPath}"
          "!${cfg.sudoSignerKeyPath}.cred"
        ];
      };
      serviceConfig = {
        Type = "oneshot";
        User = "root";
        Group = "root";
        StateDirectory = "ks-operator-signer";
        StateDirectoryMode = "0755";
        UMask = "0077";
      };
      script = ''
        set -eu
        key=${lib.escapeShellArg cfg.sudoSignerKeyPath}
        cred="$key.cred"
        dir=$(dirname "$key")
        if [ ! -d "$dir" ]; then
          mkdir -p -m 0755 "$dir"
        fi
        if [ -e "$key" ] || [ -e "$cred" ]; then
          exit 0
        fi
        tmp=$(mktemp -d "''${KS_SIGNER_TMPDIR:-/run}/ks-operator-signer-init.XXXXXX")
        trap 'rm -rf "$tmp"' EXIT
        chmod 0700 "$tmp"
        ${pkgs.openssh}/bin/ssh-keygen -q -t ed25519 -N "" -C "ks-operator-sudo@${config.networking.hostName}" -f "$tmp/id_ed25519"
        if [ -c /dev/tpmrm0 ] && ${pkgs.systemd}/bin/systemd-creds has-tpm2 --quiet 2>/dev/null; then
          ${pkgs.systemd}/bin/systemd-creds encrypt --with-key=tpm2 --tpm2-pcrs=7+15 --name=ks-operator-sudo-key "$tmp/id_ed25519" "$cred.tmp"
          chmod 0600 "$cred.tmp"
          mv -f "$cred.tmp" "$cred"
        elif ${lib.boolToString (!cfg.sudoSignerRequireTpm)}; then
          install -m 0600 "$tmp/id_ed25519" "$key"
        else
          echo "ks-operator-signer-init: TPM2 required (sudoSignerRequireTpm=true) but unavailable" >&2
          exit 1
        fi
        install -m 0644 "$tmp/id_ed25519.pub" "$key.pub"
      '';
    };
    systemd.sockets.ks-operator-fleet = {
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = "/run/ks-operator-fleet.sock";
        SocketUser = cfg.user;
        SocketMode = "0600";
        Accept = true;
        MaxConnections = 4;
      };
    };
    systemd.services."ks-operator-fleet@" = {
      restartIfChanged = false;
      unitConfig.CollectMode = "inactive-or-failed";
      serviceConfig = {
        StandardInput = "socket";
        StandardOutput = "socket";
        StandardError = "journal";
        StateDirectory = "ks-operator-fleet";
        StateDirectoryMode = "0700";
        RuntimeMaxSec = 600;
        UMask = "0077";
      };
      script = ''
        set -eu
        export PATH=${
          lib.makeBinPath [
            pkgs.openssh
            config.nix.package
            pkgs.systemd
            pkgs.coreutils
          ]
        }:/run/current-system/sw/bin
        tmp=$(mktemp ${state}/input.XXXXXXXX)
        trap 'rm -f "$tmp"' EXIT
        timeout 30 head -c ${if cfg.serviceHandler == null then "65537" else "16777217"} > "$tmp"
        ${pkgs.util-linux}/bin/flock -n ${state}/lock ${pkgs.nodejs}/bin/node ${script} serve ${policy} ${state} ${signers} < "$tmp"
      '';
    };
  };
}
