{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.weeklyUpdate;
  settings = pkgs.writeText "keystone-update.json" (
    builtins.toJSON {
      inherit (cfg)
        manifestURL
        publicKeyFile
        healthUnits
        deferForSessions
        allowReboot
        weekday
        startHour
        endHour
        ;
      host = config.networking.hostName;
    }
  );
  python = pkgs.python3.withPackages (p: [ p.cryptography ]);
  update = pkgs.writeShellApplication {
    name = "ks-weekly-update";
    runtimeInputs = [
      python
      pkgs.nix
      pkgs.systemd
      pkgs.k3s
    ];
    text = ''exec python3 ${./update.py} --config ${settings} "$@"'';
  };
in
{
  options.keystone.weeklyUpdate = {
    enable = lib.mkEnableOption "weekly signed host updates";
    manifestURL = lib.mkOption { type = lib.types.str; };
    publicKeyFile = lib.mkOption { type = lib.types.str; };
    healthUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "sshd.service"
        "k3s.service"
      ];
    };
    deferForSessions = lib.mkOption {
      type = lib.types.bool;
      default = true;
    };
    allowReboot = lib.mkOption {
      type = lib.types.bool;
      default = true;
    };
    weekday = lib.mkOption {
      type = lib.types.ints.between 0 6;
      default = 6;
    };
    startHour = lib.mkOption {
      type = lib.types.ints.between 0 23;
      default = 3;
    };
    endHour = lib.mkOption {
      type = lib.types.ints.between 1 24;
      default = 5;
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.startHour < cfg.endHour;
        message = "The update window must end after it starts";
      }
    ];
    environment.systemPackages = [ update ];
    systemd.services.keystone-update-stage = {
      serviceConfig = {
        Type = "oneshot";
        StateDirectory = "keystone-update";
        ExecStart = "${update}/bin/ks-weekly-update stage";
      };
    };
    systemd.services.keystone-update-verify = {
      wantedBy = [ "multi-user.target" ];
      after = cfg.healthUnits;
      wants = cfg.healthUnits;
      serviceConfig = {
        Type = "oneshot";
        StateDirectory = "keystone-update";
        ExecStart = "${update}/bin/ks-weekly-update verify-boot";
      };
    };
    systemd.services.keystone-update-activate = {
      restartIfChanged = false;
      stopIfChanged = false;
      serviceConfig = {
        Type = "oneshot";
        StateDirectory = "keystone-update";
        ExecStart = "${update}/bin/ks-weekly-update activate";
      };
    };
    systemd.timers.keystone-update-stage = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "daily";
        RandomizedDelaySec = "1h";
        Persistent = true;
      };
    };
    systemd.timers.keystone-update-activate = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "hourly";
        Persistent = true;
      };
    };
  };
}
