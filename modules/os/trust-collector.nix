# Keystone OS Trust Posture Collector Module
#
# Runs the sandboxed host-agnostic trust posture collector on boot, NixOS
# activation, periodic 6h timer, and post-enrollment/post-unlock hooks.
# Inspects TPM2, Secure Boot, LUKS2 credstore volumes contributed by other
# modules, and tailscaled --encrypt-state; writes Prometheus textfile metrics,
# /var/lib/keystone/{tpm-enrollment-complete,disk-unlock-status.json}, and
# change-only + weekly snapshot JSON audit events to journald.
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
  cfg = osCfg.trustCollector;

  enabled = osCfg.enable && (osCfg.tpm.enable || cfg.volumes != [ ] || osCfg.observability.enable);
  textfileDir = toString osCfg.observability.nodeExporter.textfileDirectory;
  observabilityCreatesTextfileDir =
    osCfg.observability.enable && osCfg.observability.nodeExporter.enable;

  collectorVolumes = map (v: {
    inherit (v)
      name
      device
      primary
      optional
      ;
  }) cfg.volumes;

  collectorVolumesFile = pkgs.writeText "keystone-trust-volumes.json" (
    builtins.toJSON collectorVolumes
  );

  afterServices = filter (s: s != null) (map (v: v.afterService) cfg.volumes);
  trustCollectorScript = ./scripts/keystone-trust-collector.py;
in
{
  options.keystone.os.trustCollector = {
    volumes = mkOption {
      type = types.listOf (
        types.submodule {
          options = {
            name = mkOption {
              type = types.str;
              description = "Human-readable LUKS2 credstore volume name (e.g. rpool/credstore).";
            };
            device = mkOption {
              type = types.str;
              description = "Block device path inspected with cryptsetup luksDump.";
            };
            primary = mkOption {
              type = types.bool;
              default = false;
              description = "Whether this volume drives enrollment marker and disk-unlock-status.json.";
            };
            optional = mkOption {
              type = types.bool;
              default = false;
              description = "Whether absence of this volume is non-fatal.";
            };
            afterService = mkOption {
              type = types.nullOr types.str;
              default = null;
              description = "Optional systemd service unit name to order keystone-trust-collector.service after.";
            };
          };
        }
      );
      default = [ ];
      internal = true;
      description = "LUKS2 credstore volumes inspected by keystone-trust-collector.";
    };
  };

  config = mkIf enabled {
    # Create state and cryptsetup metadata lock directories (and textfile dir
    # when observability.nodeExporter is not already creating it).
    systemd.tmpfiles.rules = [
      "d /var/lib/keystone 0755 root root -"
      "d /run/cryptsetup 0700 root root -"
    ]
    ++ optional (!observabilityCreatesTextfileDir) "d ${textfileDir} 0755 root root -";

    # Re-run the sandboxed trust collector on NixOS activation (restartTriggers
    # on a non-RemainAfterExit oneshot is a no-op during switch-to-configuration).
    system.activationScripts.keystone-trust-collector = {
      deps = [ "specialfs" ];
      text = ''
        if [ -d /run/systemd/system ]; then
          ${pkgs.systemd}/bin/systemctl start --no-block keystone-trust-collector.service 2>/dev/null || true
        fi
      '';
    };

    # Sandboxed host-agnostic trust posture collector: inspects TPM2, Secure Boot,
    # LUKS2 credstore headers, and tailscaled --encrypt-state; writes 0644
    # Prometheus textfile metrics atomically and emits change-only + weekly
    # snapshot JSON audit events to journald (SyslogIdentifier=keystone-trust-audit).
    systemd.services.keystone-trust-collector = {
      description = "Collect host TPM2, Secure Boot, LUKS2, and Tailscale trust posture metrics";
      wantedBy = [ "multi-user.target" ];
      after = [
        "local-fs.target"
        "tailscaled.service"
      ]
      ++ afterServices;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.python3}/bin/python3 ${trustCollectorScript} --volumes-file ${collectorVolumesFile} --output-prom ${escapeShellArg "${textfileDir}/keystone_trust.prom"} --state-dir /var/lib/keystone --cryptsetup-bin ${pkgs.cryptsetup}/bin/cryptsetup --systemctl-bin ${pkgs.systemd}/bin/systemctl --systemd-cat-bin ${pkgs.systemd}/bin/systemd-cat";
        TimeoutStartSec = "60s";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateNetwork = true;
        NoNewPrivileges = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
        SystemCallArchitectures = "native";
        ReadWritePaths = [
          "/var/lib/keystone"
          textfileDir
          "/run/cryptsetup"
        ];
      };
    };

    systemd.timers.keystone-trust-collector = {
      description = "Periodic host trust posture collection (every 6h, persistent)";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "00/6:00:00";
        Persistent = true;
        RandomizedDelaySec = "5m";
      };
    };
  };
}
