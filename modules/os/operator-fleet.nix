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
      inherit (cfg) fleet mode serviceHandler;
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
  signers = pkgs.writeText "operator-fleet-signers" (
    lib.concatMapStringsSep "\n" (
      key:
      ''operator namespaces="keystone-operator-os-v1,keystone-operator-check-v1,keystone-operator-update-v2" ${key}''
    ) cfg.publicKeys
  );
  script = "${./scripts}/operator-fleet.mjs";
  state = "/var/lib/ks-operator-fleet";
  client = pkgs.writeShellScriptBin "ks-operator-fleet" ''
    set -eu
    export PATH=${
      lib.makeBinPath [
        pkgs.openssh
        config.nix.package
      ]
    }
    case "$1" in
      sign) exec ${pkgs.nodejs}/bin/node ${script} sign ${policy} "$2";;
      digest|request) exec ${pkgs.nodejs}/bin/node ${script} "$@";;
      *) exit 2;;
    esac
  '';
in
{
  options.keystone.security.operatorFleet = {
    enable = lib.mkEnableOption "hardware-signed operator OS updates";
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
      description = "Installed executable validating and applying operator-signed service bundles on switch hosts. Changing it requires separate enrollment.";
    };
    publicKeys = lib.mkOption {
      type = lib.types.nonEmptyListOf (
        lib.types.strMatching "sk-ssh-ed25519@openssh[.]com [A-Za-z0-9+/]+=*"
      );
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
    ];
    environment.systemPackages = [ client ];
    environment.etc."keystone/operator-fleet.json".source = policy;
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
        timeout 30 head -c ${if cfg.serviceHandler == null then "65537" else "8388609"} > "$tmp"
        ${pkgs.util-linux}/bin/flock -n ${state}/lock ${pkgs.nodejs}/bin/node ${script} serve ${policy} ${state} ${signers} < "$tmp"
      '';
    };
  };
}
