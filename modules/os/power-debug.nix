{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.os.power.debug;
  recorder = pkgs.writeShellApplication {
    name = "keystone-power-event-debug";
    runtimeInputs =
      (with pkgs; [
        coreutils
        findutils
        gnugrep
        systemd
      ])
      ++ lib.optional pkgs.stdenv.hostPlatform.isx86_64 pkgs.framework-tool;
    text = builtins.readFile ./scripts/power-event-debug.sh;
  };
in
{
  options.keystone.os.power.debug.enable = lib.mkEnableOption ''
    persistent suspend and resume diagnostics
  '';

  config = lib.mkIf (config.keystone.os.enable && cfg.enable) {
    # Preserve the host journal policy; require durable storage for diagnostics.
    services.journald.storage = lib.mkDefault "persistent";

    systemd.tmpfiles.rules = [
      "d /var/lib/keystone/power-events 0700 root root - -"
    ];

    environment.etc."systemd/system-sleep/keystone-power-event-debug" = {
      source = "${recorder}/bin/keystone-power-event-debug";
      mode = "0755";
    };

    systemd.services.keystone-power-debug-messages = {
      description = "Enable kernel power-management debug messages";
      wantedBy = [ "multi-user.target" ];
      before = [ "sleep.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        for setting in pm_debug_messages pm_print_times; do
          if [ -w "/sys/power/$setting" ]; then
            printf '1\n' > "/sys/power/$setting" || true
          fi
        done
      '';
    };

    systemd.services.keystone-power-debug-previous-boot = {
      description = "Collect diagnostics for unfinished sleep from a previous boot";
      wantedBy = [ "multi-user.target" ];
      after = [
        "systemd-journald.service"
        "local-fs.target"
        "systemd-pstore.service"
      ];
      serviceConfig = {
        Type = "oneshot";
        TimeoutStartSec = "30s";
        Nice = 10;
        IOSchedulingClass = "idle";
        UMask = "0077";
        ExecStart = "${recorder}/bin/keystone-power-event-debug boot";
      };
    };
  };
}
