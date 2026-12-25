{
  pkgs,
  lib,
  self,
}:
let
  evalConfig =
    extraModule:
    (self.inputs.nixpkgs.lib.nixosSystem {
      system = pkgs.stdenv.hostPlatform.system;
      modules = [
        self.nixosModules.operating-system
        (
          { ... }:
          {
            nixpkgs.overlays = [ self.overlays.default ];
            networking.hostName = "airplay-test";
            system.stateVersion = "25.05";
            fileSystems."/" = {
              device = "/dev/null";
              fsType = "ext4";
            };
            keystone.os = {
              enable = true;
              storage.enable = false;
            };
          }
        )
        extraModule
      ];
    }).config;

  # Default: disabled
  defaultCfg = evalConfig { };

  # System (headless/NAS) mode
  systemCfg = evalConfig {
    keystone.os.services.airplay = {
      enable = true;
      allowedInterfaces = [ "eth0" ];
    };
  };

  # User (desktop PipeWire) mode
  userCfg = evalConfig {
    keystone.os.services.airplay = {
      enable = true;
      mode = "user";
      user = "alice";
      name = "Workstation Speakers";
      allowedInterfaces = [ "enp0s31f6" ];
      restrictAvahiInterfaces = true;
      udpPortBase = 6100;
      udpPortRange = 8;
    };
  };

  # Invalid: user mode without user triggers assertion
  invalidUserMissingCfg = evalConfig {
    keystone.os.services.airplay = {
      enable = true;
      mode = "user";
      allowedInterfaces = [ "eth0" ];
    };
  };

  # Invalid: system mode + pipewire triggers assertion
  invalidPipewireSystemCfg = evalConfig {
    keystone.os.services.airplay = {
      enable = true;
      mode = "system";
      audioOutput = "pipewire";
      allowedInterfaces = [ "eth0" ];
    };
  };

  # Invalid: openFirewall = true with empty allowedInterfaces triggers assertion
  invalidFirewallCfg = evalConfig {
    keystone.os.services.airplay = {
      enable = true;
      openFirewall = true;
    };
  };

  assertEq =
    name: actual: expected:
    if actual == expected then
      true
    else
      throw "airplay-evaluation: ${name} expected ${builtins.toJSON expected}, got ${builtins.toJSON actual}";

  sysFw = systemCfg.networking.firewall.interfaces.eth0;
  userFw = userCfg.networking.firewall.interfaces.enp0s31f6;

  evalChecks = [
    (assertEq "disabled by default (no nqptp)" (!(defaultCfg.systemd.services ? nqptp)) true)

    # System mode
    (assertEq "system mode defaults to alsa" systemCfg.keystone.os.services.airplay.audioOutput "alsa")
    (assertEq "system mode enables nqptp" (systemCfg.systemd.services ? nqptp) true)
    (assertEq "system mode enables system shairport-sync" (
      systemCfg.systemd.services ? shairport-sync
    ) true)
    (assertEq "system mode does not enable user shairport-sync" (
      !(systemCfg.systemd.user.services ? shairport-sync)
    ) true)
    (assertEq "system mode creates shairport-sync user" (systemCfg.users.users ? shairport-sync) true)
    (assertEq "system mode does not restrict avahi globally by default"
      (systemCfg.services.avahi.settings.server.allow-interfaces or null)
      null
    )
    (assertEq "avahi openFirewall defaults false" systemCfg.services.avahi.openFirewall false)
    (assertEq "firewall drops TCP 5353" (builtins.elem 5353 sysFw.allowedTCPPorts) false)
    (assertEq "firewall keeps UDP 5353" (builtins.elem 5353 sysFw.allowedUDPPorts) true)
    (assertEq "firewall keeps AirPlay 2 TCP ranges" sysFw.allowedTCPPortRanges [
      {
        from = 7000;
        to = 7001;
      }
      {
        from = 32768;
        to = 60999;
      }
    ])
    (assertEq "firewall keeps AirPlay 2 UDP ranges" sysFw.allowedUDPPortRanges [
      {
        from = 319;
        to = 320;
      }
      {
        from = 6001;
        to = 6010;
      }
      {
        from = 32768;
        to = 60999;
      }
    ])

    # User (desktop) mode
    (assertEq "user mode defaults to pipewire" userCfg.keystone.os.services.airplay.audioOutput
      "pipewire"
    )
    (assertEq "user mode enables system nqptp" (userCfg.systemd.services ? nqptp) true)
    (assertEq "user mode does not enable system shairport-sync" (
      !(userCfg.systemd.services ? shairport-sync)
    ) true)
    (assertEq "user mode enables user shairport-sync" (
      userCfg.systemd.user.services ? shairport-sync
    ) true)
    (assertEq "user mode pins ConditionUser"
      userCfg.systemd.user.services.shairport-sync.unitConfig.ConditionUser
      "alice"
    )
    (assertEq "user mode binds graphical-session.target"
      userCfg.systemd.user.services.shairport-sync.wantedBy
      [ "graphical-session.target" ]
    )
    (assertEq "user mode does not create shairport-sync system user" (
      !(userCfg.users.users ? shairport-sync)
    ) true)
    (assertEq "user mode scopes avahi when restrictAvahiInterfaces is true"
      userCfg.services.avahi.settings.server.allow-interfaces
      [ "enp0s31f6" ]
    )
    (assertEq "user mode custom UDP port range" userFw.allowedUDPPortRanges [
      {
        from = 319;
        to = 320;
      }
      {
        from = 6100;
        to = 6107;
      }
      {
        from = 32768;
        to = 60999;
      }
    ])

    # Assertions
    (assertEq "system mode + pipewire assertion triggers" (builtins.any (
      a: !a.assertion && lib.hasInfix "pipewire" a.message
    ) invalidPipewireSystemCfg.assertions) true)
    (assertEq "empty allowedInterfaces assertion triggers" (builtins.any (
      a: !a.assertion && lib.hasInfix "allowedInterfaces" a.message
    ) invalidFirewallCfg.assertions) true)
    (assertEq "user mode missing user assertion triggers" (builtins.any (
      a: !a.assertion && lib.hasInfix "user" a.message
    ) invalidUserMissingCfg.assertions) true)
  ];
in
assert lib.all (x: x) evalChecks;
pkgs.runCommand "airplay-evaluation" { } ''
  touch $out
''
