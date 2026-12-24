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
            networking.hostName = "heartbeat-test";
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

  # Default: opt-in module is inactive and does not enable Grafana Alloy.
  defaultCfg = evalConfig { };

  # Enabled with defaults.
  enabledCfg = evalConfig {
    keystone.os.observability.heartbeat.enable = true;
  };

  # Enabled with custom remoteWriteUrl, rev, textfileDir, listenAddress, and interval.
  remoteWriteCfg = evalConfig {
    keystone.os.observability.heartbeat = {
      enable = true;
      rev = "abc1234";
      textfileDir = "/run/custom-heartbeat/metrics";
      remoteWriteUrl = "http://127.0.0.1:9090/api/v1/write";
      listenAddress = "127.0.0.1:12399";
      interval = "10s";
    };
  };

  stageSvc = enabledCfg.systemd.services.keystone-heartbeat-stage;
  stageTimer = enabledCfg.systemd.timers.keystone-heartbeat-stage;
  alloySvc = enabledCfg.systemd.services.alloy;
  alloyConfigText = enabledCfg.environment.etc."alloy/heartbeat.alloy".text;
  remoteWriteAlloyConfigText = remoteWriteCfg.environment.etc."alloy/heartbeat.alloy".text;

  assertEq =
    name: actual: expected:
    if actual == expected then
      true
    else
      throw "heartbeat-alloy-evaluation: ${name} expected ${builtins.toJSON expected}, got ${builtins.toJSON actual}";

  evalChecks = [
    # Disabled by default
    (assertEq "heartbeat option disabled by default"
      defaultCfg.keystone.os.observability.heartbeat.enable
      false
    )
    (assertEq "alloy disabled by default" defaultCfg.services.alloy.enable false)
    (assertEq "stage service absent by default" (
      !(defaultCfg.systemd.services ? keystone-heartbeat-stage)
    ) true)
    (assertEq "alloy heartbeat config absent by default" (
      !(defaultCfg.environment.etc ? "alloy/heartbeat.alloy")
    ) true)

    # Enabled defaults
    (assertEq "services.alloy enabled" enabledCfg.services.alloy.enable true)
    (assertEq "stage service type is oneshot" stageSvc.serviceConfig.Type "oneshot")
    (assertEq "stage service ordered after network-online.target"
      (builtins.elem "network-online.target" stageSvc.after)
      true
    )
    (assertEq "stage service wants network-online.target"
      (builtins.elem "network-online.target" stageSvc.wants)
      true
    )
    (assertEq "stage service ordered before k3s.service" (builtins.elem "k3s.service" stageSvc.before)
      true
    )
    (assertEq "stage timer interval" stageTimer.timerConfig.OnUnitActiveSec "5s")
    (assertEq "alloy ordered after network-online.target"
      (builtins.elem "network-online.target" alloySvc.after)
      true
    )
    (assertEq "alloy ordered after keystone-heartbeat-stage.service"
      (builtins.elem "keystone-heartbeat-stage.service" alloySvc.after)
      true
    )
    (assertEq "alloy wants network-online.target" (builtins.elem "network-online.target" alloySvc.wants)
      true
    )
    (assertEq "alloy wants keystone-heartbeat-stage.service"
      (builtins.elem "keystone-heartbeat-stage.service" alloySvc.wants)
      true
    )
    (assertEq "alloy listen address flag"
      (builtins.elem "--server.http.listen-addr=127.0.0.1:12345" enabledCfg.services.alloy.extraFlags)
      true
    )

    # Generated Alloy config contents
    (assertEq "alloy config mentions ks_host_heartbeat"
      (lib.hasInfix "ks_host_heartbeat" alloyConfigText)
      true
    )
    (assertEq "alloy config includes default textfileDir"
      (lib.hasInfix "/run/keystone-heartbeat/metrics" alloyConfigText)
      true
    )
    (assertEq "alloy config includes loki.source.journal"
      (lib.hasInfix "loki.source.journal" alloyConfigText)
      true
    )
    (assertEq "alloy config omits remote_write when remoteWriteUrl is null" (
      !(lib.hasInfix "prometheus.remote_write" alloyConfigText)
    ) true)

    # Remote write & custom options
    (assertEq "alloy config includes remote_write when remoteWriteUrl is set"
      (lib.hasInfix "prometheus.remote_write" remoteWriteAlloyConfigText)
      true
    )
    (assertEq "alloy config includes remoteWriteUrl"
      (lib.hasInfix "http://127.0.0.1:9090/api/v1/write" remoteWriteAlloyConfigText)
      true
    )
    (assertEq "alloy config includes custom textfileDir"
      (lib.hasInfix "/run/custom-heartbeat/metrics" remoteWriteAlloyConfigText)
      true
    )
    (assertEq "custom listenAddress flag"
      (builtins.elem "--server.http.listen-addr=127.0.0.1:12399" remoteWriteCfg.services.alloy.extraFlags)
      true
    )
  ];
in
assert lib.all (x: x) evalChecks;
pkgs.runCommand "heartbeat-alloy-evaluation" { } ''
  touch "$out"
''
