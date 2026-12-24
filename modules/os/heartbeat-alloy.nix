# Keystone OS Inception-Heartbeat & Grafana Alloy Module
#
# Emits a host boot-progression heartbeat metric (`ks_host_heartbeat`) as soon as
# `network-online.target` is reached (before K3s/Flux/Helm), and configures
# Grafana Alloy to expose/scrape the heartbeat textfile and collect journald logs.
#
# Opt-in (`keystone.os.observability.heartbeat.enable = false` by default) so
# existing hosts are unaffected until explicitly enabled.
{
  lib,
  config,
  pkgs,
  ...
}:
let
  osCfg = config.keystone.os;
  cfg = osCfg.observability.heartbeat;
  hostName = config.networking.hostName;
  stageDir = builtins.dirOf cfg.stageFile;
  promFile = "${cfg.textfileDir}/heartbeat.prom";

  stageRankScript = ''
    stage_rank() {
      case "$1" in
        boot) echo 0 ;;
        os) echo 1 ;;
        k3s) echo 2 ;;
        flux) echo 3 ;;
        ready) echo 4 ;;
        *) echo -1 ;;
      esac
    }

    escape_label() {
      printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\n/\\n/g'
    }
  '';

  heartbeatStageScript = pkgs.writeShellApplication {
    name = "keystone-heartbeat-stage";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnused
      pkgs.systemd
    ];
    text = ''
      set -euo pipefail

      HOST=${lib.escapeShellArg hostName}
      REV=${lib.escapeShellArg cfg.rev}
      STAGE_FILE=${lib.escapeShellArg cfg.stageFile}
      STAGE_DIR=${lib.escapeShellArg stageDir}
      TEXTFILE_DIR=${lib.escapeShellArg cfg.textfileDir}
      PROM_FILE=${lib.escapeShellArg promFile}

      ${stageRankScript}

      mkdir -p "$STAGE_DIR" "$TEXTFILE_DIR"

      # Detect stage progression: boot -> os -> k3s -> flux -> ready.
      # Once network-online.target is reached (or activating while this unit runs
      # after network-online.target), immediately advance to "os".
      stage="boot"
      net_state="$(systemctl is-active network-online.target 2>/dev/null || true)"
      if [ "$net_state" = "active" ] || [ "$net_state" = "activating" ]; then
        stage="os"
      fi

      if systemctl is-active --quiet k3s.service 2>/dev/null || [ -e "$STAGE_DIR/k3s-ready" ]; then
        stage="k3s"
      fi

      if [ -e "$STAGE_DIR/flux-ready" ] || systemctl is-active --quiet flux-ready.target 2>/dev/null; then
        stage="flux"
      fi

      if [ -e "$STAGE_DIR/ready" ] || systemctl is-active --quiet keystone-ready.target 2>/dev/null; then
        stage="ready"
      fi

      # Preserve a higher stage if an external component already advanced stageFile.
      if [ -r "$STAGE_FILE" ]; then
        prev_stage="$(tr -d '[:space:]' < "$STAGE_FILE" || true)"
        if [ "$(stage_rank "$prev_stage")" -gt "$(stage_rank "$stage")" ]; then
          stage="$prev_stage"
        fi
      fi

      esc_host="$(escape_label "$HOST")"
      esc_rev="$(escape_label "$REV")"
      esc_stage="$(escape_label "$stage")"

      tmp_stage="$(mktemp "$STAGE_DIR/.stage.XXXXXX")"
      printf '%s\n' "$stage" > "$tmp_stage"
      chmod 0644 "$tmp_stage"
      mv -f "$tmp_stage" "$STAGE_FILE"

      tmp_prom="$(mktemp "$TEXTFILE_DIR/.heartbeat.prom.XXXXXX")"
      cat > "$tmp_prom" <<EOF
      # HELP ks_host_heartbeat Keystone OS host inception heartbeat stage (1 = current stage)
      # TYPE ks_host_heartbeat gauge
      ks_host_heartbeat{host="$esc_host",rev="$esc_rev",stage="$esc_stage"} 1
      EOF
      chmod 0644 "$tmp_prom"
      mv -f "$tmp_prom" "$PROM_FILE"
    '';
  };

  alloyForwardTo =
    if cfg.remoteWriteUrl != null then
      "[prometheus.remote_write.keystone_heartbeat.receiver]"
    else
      "[]";

  alloyConfig = ''
    // Keystone OS Inception-Heartbeat Grafana Alloy configuration.
    // Scrapes ks_host_heartbeat from ${cfg.textfileDir} and collects systemd journald logs.

    prometheus.exporter.unix "keystone_heartbeat" {
      set_collectors = ["textfile"]

      textfile {
        directory = ${builtins.toJSON cfg.textfileDir}
      }
    }

    prometheus.scrape "keystone_heartbeat" {
      targets         = prometheus.exporter.unix.keystone_heartbeat.targets
      scrape_interval = ${builtins.toJSON cfg.interval}
      forward_to      = ${alloyForwardTo}
    }
  ''
  + lib.optionalString (cfg.remoteWriteUrl != null) ''

    prometheus.remote_write "keystone_heartbeat" {
      endpoint {
        url = ${builtins.toJSON cfg.remoteWriteUrl}
      }
    }
  ''
  + ''

    loki.source.journal "keystone_journal" {
      forward_to = []
      labels = {
        host = ${builtins.toJSON hostName},
        job  = "systemd-journal",
      }
    }
  '';
in
{
  options.keystone.os.observability.heartbeat = {
    enable = lib.mkEnableOption ''
      OS-level Inception-Heartbeat stage emitter and Grafana Alloy collector
      (emits ks_host_heartbeat at network-online.target before K3s/Flux/Helm)
    '';

    rev = lib.mkOption {
      type = lib.types.str;
      default =
        let
          sysRev = config.system.nixos.revision or null;
          sysLabel = config.system.nixos.label or null;
        in
        if sysRev != null && sysRev != "" then
          sysRev
        else if sysLabel != null && sysLabel != "" then
          sysLabel
        else
          "unknown";
      defaultText = lib.literalExpression ''config.system.nixos.revision or config.system.nixos.label or "unknown"'';
      description = "OS revision label emitted on the ks_host_heartbeat metric.";
    };

    stageFile = lib.mkOption {
      type = lib.types.str;
      default = "/run/keystone-heartbeat/stage";
      description = "Runtime file recording the current host boot stage (boot -> os -> k3s -> flux -> ready).";
    };

    textfileDir = lib.mkOption {
      type = lib.types.str;
      default = "/run/keystone-heartbeat/metrics";
      description = "Directory where heartbeat.prom is written for Grafana Alloy / Prometheus textfile scraping.";
    };

    remoteWriteUrl = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "http://127.0.0.1:9090/api/v1/write";
      description = "Optional Prometheus remote_write URL for pushing heartbeat metrics from Grafana Alloy.";
    };

    listenAddress = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1:12345";
      description = "HTTP listen address for Grafana Alloy (--server.http.listen-addr).";
    };

    interval = lib.mkOption {
      type = lib.types.str;
      default = "5s";
      description = "Interval for refreshing the heartbeat stage metric and scraping it in Grafana Alloy.";
    };
  };

  config = lib.mkIf (osCfg.enable && cfg.enable) {
    systemd.tmpfiles.rules = map (dir: "d ${dir} 0755 root root -") (
      lib.unique [
        stageDir
        cfg.textfileDir
      ]
    );

    systemd.services.keystone-heartbeat-stage = {
      description = "Emit Keystone OS inception-heartbeat stage metric";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      before = [
        "alloy.service"
        "k3s.service"
      ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe heartbeatStageScript;
      };
    };

    systemd.timers.keystone-heartbeat-stage = {
      description = "Refresh Keystone OS inception-heartbeat stage metric";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = cfg.interval;
        OnUnitActiveSec = cfg.interval;
        AccuracySec = "1s";
      };
    };

    services.alloy = {
      enable = lib.mkDefault true;
      extraFlags = [
        "--server.http.listen-addr=${cfg.listenAddress}"
        "--disable-reporting"
      ];
    };

    systemd.services.alloy = {
      after = [
        "network-online.target"
        "keystone-heartbeat-stage.service"
      ];
      wants = [
        "network-online.target"
        "keystone-heartbeat-stage.service"
      ];
    };

    environment.etc."alloy/heartbeat.alloy".text = alloyConfig;
  };
}
