{
  config,
  pkgs,
  lib,
  ...
}:
with lib;
let
  cfg = config.keystone.os.services.airplay;
in
{
  options.keystone.os.services.airplay = {
    enable = mkEnableOption "AirPlay receiver service (Shairport Sync)";

    name = mkOption {
      type = types.str;
      default = config.networking.hostName;
      description = "The name displayed to AirPlay clients.";
      example = "Living Room Speakers";
    };

    openFirewall = mkOption {
      type = types.bool;
      default = true;
      description = "Whether to automatically open required TCP/UDP ports in the firewall on allowedInterfaces.";
    };

    allowedInterfaces = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "eth0" ];
      description = ''
        LAN network interfaces on which to open AirPlay firewall ports.
        Required when openFirewall is true so ephemeral ports 32768-60999 are
        never opened globally across all interfaces.
      '';
    };

    audioOutput = mkOption {
      type = types.enum [
        "alsa"
        "pa"
        "pw"
      ];
      default = if config.keystone.os.hostKind == "server" then "alsa" else "pa";
      defaultText = literalExpression ''if config.keystone.os.hostKind == "server" then "alsa" else "pa"'';
      description = "Shairport Sync audio output backend (-o flag).";
    };
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = !cfg.openFirewall || cfg.allowedInterfaces != [ ];
        message = "keystone.os.services.airplay.allowedInterfaces must be set when openFirewall is true so AirPlay ephemeral ports (32768-60999) are scoped to LAN interfaces.";
      }
    ];

    # System packages
    environment.systemPackages = with pkgs; [
      nqptp
      shairport-sync-airplay2
    ];

    # User and group
    users.users.shairport-sync = {
      description = "Shairport user";
      isSystemUser = true;
      createHome = true;
      home = "/var/lib/shairport-sync";
      group = "shairport-sync";
      extraGroups =
        optional (cfg.audioOutput == "alsa") "audio" ++ optional (cfg.audioOutput == "pa") "pulse-access";
    };
    users.groups.shairport-sync = { };

    # Firewall configuration (scoped strictly to LAN interfaces)
    networking.firewall.interfaces = mkIf cfg.openFirewall (
      genAttrs cfg.allowedInterfaces (_: {
        allowedTCPPorts = [
          3689
          5353
          5000
        ];
        allowedUDPPorts = [ 5353 ];
        allowedTCPPortRanges = [
          {
            from = 7000;
            to = 7001;
          }
          {
            from = 32768;
            to = 60999;
          }
        ];
        allowedUDPPortRanges = [
          {
            from = 319;
            to = 320;
          }
          {
            from = 6000;
            to = 6009;
          }
          {
            from = 32768;
            to = 60999;
          }
        ];
      })
    );

    # Systemd services
    systemd.services = {
      nqptp = {
        description = "Network Precision Time Protocol for Shairport Sync";
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig = {
          ExecStart = "${pkgs.nqptp}/bin/nqptp";
          Restart = "always";
          RestartSec = "5s";
        };
      };

      shairport-sync = {
        description = "Shairport Sync AirPlay Receiver";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network.target"
          "avahi-daemon.service"
          "nqptp.service"
        ];
        requires = [ "nqptp.service" ];
        serviceConfig = {
          ExecStart = "${pkgs.shairport-sync-airplay2}/bin/shairport-sync -o ${cfg.audioOutput} --name ${escapeShellArg cfg.name}";
          Restart = "on-failure";
          RuntimeDirectory = "shairport-sync";
          User = "shairport-sync";
          Group = "shairport-sync";
        };
      };
    };

    # Ensure Avahi is enabled (Keystone OS module also manages this, but we enforce it here just in case)
    services.avahi = {
      enable = true;
      publish = {
        enable = true;
        userServices = true;
      };
    };
  };
}
