{
  config,
  pkgs,
  lib,
  ...
}:
with lib;
let
  cfg = config.keystone.os.services.airplay;

  shairportConfigFile = pkgs.writeText "shairport-sync.conf" ''
    general = {
      udp_port_base = ${toString cfg.udpPortBase};
      udp_port_range = ${toString cfg.udpPortRange};
    };
  '';

  shairportExecStart = "${pkgs.shairport-sync-airplay2}/bin/shairport-sync -c ${shairportConfigFile} -o ${cfg.audioOutput} --name ${escapeShellArg cfg.name}";
in
{
  options.keystone.os.services.airplay = {
    enable = mkEnableOption "AirPlay receiver service (Shairport Sync)";

    mode = mkOption {
      type = types.enum [
        "system"
        "user"
      ];
      default = "system";
      description = ''
        Service execution mode for Shairport Sync:
        - "system": runs as a system service (`shairport-sync.service`) under a
          dedicated system user, suitable for headless servers and NAS hosts
          using ALSA or a system-wide audio sink.
        - "user": runs as a systemd user service (`shairport-sync.service` in
          the user manager) so desktop sessions can reach PipeWire or
          PulseAudio, while `nqptp` remains a system service for privileged UDP
          ports 319-320.
      '';
    };

    user = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "ncrmro";
      description = ''
        Target desktop username when mode = "user". Enforced via systemd
        ConditionUser so lingering or SSH sessions for other accounts cannot
        claim TCP port 7000.
      '';
    };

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
        LAN network interfaces on which to open AirPlay firewall ports (and
        optionally scope Avahi when restrictAvahiInterfaces is true). Required
        when openFirewall is true.
      '';
    };

    restrictAvahiInterfaces = mkOption {
      type = types.bool;
      default = false;
      description = ''
        When true, sets services.avahi.settings.server.allow-interfaces to
        allowedInterfaces. Disabled by default because it restricts Avahi
        host-wide (affecting printers and other mDNS services on other NICs).
      '';
    };

    audioOutput = mkOption {
      type = types.enum [
        "alsa"
        "pulseaudio"
        "pipewire"
      ];
      default = if cfg.mode == "user" then "pipewire" else "alsa";
      defaultText = literalExpression ''if config.keystone.os.services.airplay.mode == "user" then "pipewire" else "alsa"'';
      description = "Shairport Sync audio output backend (-o flag).";
    };

    udpPortBase = mkOption {
      type = types.port;
      default = 6001;
      description = "Base UDP port pinned in shairport-sync.conf (udp_port_base) for AirPlay 1 audio/control/timing streams.";
    };

    udpPortRange = mkOption {
      type = types.ints.between 3 65535;
      default = 10;
      description = "Number of contiguous UDP ports pinned in shairport-sync.conf (udp_port_range, minimum 3) starting at udpPortBase.";
    };
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = !cfg.openFirewall || cfg.allowedInterfaces != [ ];
        message = "keystone.os.services.airplay.allowedInterfaces must be set when openFirewall is true so AirPlay firewall rules are scoped to LAN interfaces.";
      }
      {
        assertion = !(cfg.mode == "system" && cfg.audioOutput == "pipewire");
        message = "keystone.os.services.airplay: audioOutput = \"pipewire\" requires mode = \"user\" so Shairport Sync can reach the desktop user's PipeWire session.";
      }
      {
        assertion = cfg.mode != "user" || (cfg.user != null && cfg.user != "");
        message = "keystone.os.services.airplay.user must be set when mode = \"user\" to prevent other user sessions from claiming TCP port 7000.";
      }
      {
        assertion = cfg.udpPortBase + cfg.udpPortRange - 1 <= 65535;
        message = "keystone.os.services.airplay: udpPortBase + udpPortRange - 1 must not exceed 65535.";
      }
    ];

    # System packages
    environment.systemPackages = with pkgs; [
      nqptp
      shairport-sync-airplay2
    ];

    # Dedicated system user/group only needed in system (headless/NAS) mode
    users.users.shairport-sync = mkIf (cfg.mode == "system") {
      description = "Shairport user";
      isSystemUser = true;
      createHome = true;
      home = "/var/lib/shairport-sync";
      group = "shairport-sync";
      extraGroups =
        optional (cfg.audioOutput == "alsa") "audio"
        ++ optional (cfg.audioOutput == "pulseaudio") "pulse-access";
    };
    users.groups.shairport-sync = mkIf (cfg.mode == "system") { };

    # Firewall configuration (scoped strictly to LAN interfaces)
    networking.firewall.interfaces = mkIf cfg.openFirewall (
      genAttrs cfg.allowedInterfaces (_: {
        allowedTCPPorts = [
          3689
          5000
        ];
        allowedUDPPorts = [ 5353 ];
        allowedTCPPortRanges = [
          {
            from = 7000;
            to = 7001;
          }
          # Shairport Sync 5.6.2 AirPlay 2 SETUP binds port 0 (ephemeral) for
          # event, buffered audio, and remote-control TCP sockets.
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
            from = cfg.udpPortBase;
            to = cfg.udpPortBase + cfg.udpPortRange - 1;
          }
          # Shairport Sync 5.6.2 AirPlay 2 SETUP bypasses udp_port_base/range
          # and binds port 0 for UDP control and realtime audio sockets.
          {
            from = 32768;
            to = 60999;
          }
        ];
      })
    );

    # Systemd system services
    systemd.services = {
      # Always run nqptp as a system service (requires privileged UDP 319-320)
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

      shairport-sync = mkIf (cfg.mode == "system") {
        description = "Shairport Sync AirPlay Receiver";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network.target"
          "avahi-daemon.service"
          "nqptp.service"
        ];
        requires = [ "nqptp.service" ];
        serviceConfig = {
          ExecStart = shairportExecStart;
          Restart = "on-failure";
          RuntimeDirectory = "shairport-sync";
          User = "shairport-sync";
          Group = "shairport-sync";
        };
      };
    };

    # Systemd user service for desktop sessions (PipeWire / PulseAudio)
    systemd.user.services.shairport-sync = mkIf (cfg.mode == "user") {
      description = "Shairport Sync AirPlay Receiver";
      wantedBy = [ "graphical-session.target" ];
      partOf = [ "graphical-session.target" ];
      after = [
        "graphical-session.target"
        "pipewire.service"
        "pipewire-pulse.service"
        "sound.target"
      ];
      wants = [ "pipewire.service" ];
      unitConfig = {
        ConditionUser = cfg.user;
      };
      serviceConfig = {
        ExecStart = shairportExecStart;
        Restart = "on-failure";
        RestartSec = "5s";
      };
    };

    # Ensure Avahi is enabled without opening UDP 5353 globally when AirPlay
    # manages interface-scoped firewall rules (priority 900 beats desktop's
    # mkDefault true while still letting a host explicitly override it).
    services.avahi = {
      enable = true;
      openFirewall = mkIf cfg.openFirewall (mkOverride 900 false);
      settings.server.allow-interfaces = mkIf (
        cfg.restrictAvahiInterfaces && cfg.allowedInterfaces != [ ]
      ) (mkDefault cfg.allowedInterfaces);
      settings.publish = {
        disable-publishing = mkDefault false;
        disable-user-service-publishing = mkDefault false;
        publish-addresses = mkDefault true;
      };
    };
  };
}
