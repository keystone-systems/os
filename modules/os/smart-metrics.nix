# Keystone OS SMART Textfile Metrics Module [EXPERIMENTAL]
#
# Exports numeric SMART health and NVMe endurance metrics atomically to
# `keystone.os.observability.smartMetrics.textfileDirectory` (`/var/lib/prometheus-node-exporter/smartmon.prom`)
# so both standalone NixOS node-exporter and Kubernetes DaemonSet node-exporter
# scrape them with zero extra firewall ports (including roaming laptops).
#
# Opt-in because virtualized/ephemeral hosts have no physical SMART disks and
# fleets with external node-exporter scrapers manage host rollout explicitly.
#
# Refs ks/os#163, ncrmro/product#12 (PRD-0012 SR-7), ncrmro/research#143.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  osCfg = config.keystone.os;
  cfg = osCfg.observability.smartMetrics;
  textfileDirectory = toString cfg.textfileDirectory;
  outputPath = "${textfileDirectory}/smartmon.prom";
in
{
  options.keystone.os.observability.smartMetrics = {
    enable = lib.mkEnableOption ''
      numeric SMART health and NVMe endurance Prometheus textfile collector
      (opt-in for physical hosts with SMART-capable NVMe/SATA/SAS storage)
    '';

    externalCollector = lib.mkEnableOption ''
      scraping of the SMART textfile by a collector managed outside NixOS
      (for example, a Kubernetes node-exporter DaemonSet)
    '';

    textfileDirectory = lib.mkOption {
      type = lib.types.path;
      default = osCfg.metrics.textfileDirectory;
      defaultText = lib.literalExpression "config.keystone.os.metrics.textfileDirectory";
      description = "Directory for Prometheus textfile collector metrics.";
    };

    interval = lib.mkOption {
      type = lib.types.str;
      default = "5m";
      description = "Systemd timer interval (OnUnitActiveSec) between SMART textfile collections.";
    };

    missingTtlDays = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 30;
      description = ''
        Number of days to retain an absent/replaced physical disk serial as
        `smartctl_device_missing=1` before pruning it from `known-devices.json`.
        Set to 0 to never expire absent serials automatically.
      '';
    };
  };

  config = lib.mkIf (osCfg.enable && cfg.enable) {
    warnings =
      lib.optional
        (
          !cfg.externalCollector
          && !config.services.prometheus.exporters.node.enable
          && !config.services.alloy.enable
        )
        ''
          keystone.os.observability.smartMetrics is enabled while node-exporter and Grafana Alloy
          are disabled. If an external collector reads smartmon.prom from ${textfileDirectory},
          set keystone.os.observability.smartMetrics.externalCollector = true.
        '';

    environment.systemPackages = [ pkgs.smartmontools ];

    systemd.tmpfiles.rules = lib.optional (cfg.textfileDirectory != osCfg.metrics.textfileDirectory) (
      "d ${textfileDirectory} 0755 root root -"
    );

    systemd.services.keystone-smartmon-metrics = {
      description = "Export numeric SMART health and NVMe endurance metrics";
      path = [ pkgs.smartmontools ];
      serviceConfig = {
        Type = "oneshot";
        StateDirectory = "smartmon-metrics";
        ExecStart = lib.concatStringsSep " " [
          "${pkgs.python3}/bin/python3"
          (lib.escapeShellArg "${./scripts/smartmon-metrics.py}")
          "--output"
          (lib.escapeShellArg outputPath)
          "--state-file"
          "/var/lib/smartmon-metrics/known-devices.json"
          "--missing-ttl-days"
          (toString cfg.missingTtlDays)
        ];
        TimeoutStartSec = "120s";
        PrivateTmp = true;
        ProtectHome = true;
        ProtectSystem = "strict";
        ReadWritePaths = [ textfileDirectory ];
      };
    };

    systemd.timers.keystone-smartmon-metrics = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "30s";
        OnUnitActiveSec = cfg.interval;
        RandomizedDelaySec = "15s";
        AccuracySec = "10s";
      };
    };
  };
}
