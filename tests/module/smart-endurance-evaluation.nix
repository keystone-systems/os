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
            networking.hostName = "smart-endurance-test";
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

  # Default: both modules are opt-in and inactive.
  defaultCfg = evalConfig { };

  # Enabled: SMART textfile metrics + NVMe endurance with disk swap and zram disabled.
  enabledCfg = evalConfig {
    swapDevices = [ { device = "/dev/disk/by-label/swap"; } ];
    keystone.os.zram.enable = false;
    keystone.os.observability = {
      enable = true;
      smartMetrics.enable = true;
    };
    keystone.os.nvmeEndurance = {
      enable = true;
      tmpfsTmp.size = "4G";
    };
  };

  # Host override of boot.tmp.useTmpfs without mkForce works because module uses mkDefault.
  overrideTmpCfg = evalConfig {
    swapDevices = [ { device = "/dev/disk/by-label/swap"; } ];
    keystone.os.zram.enable = false;
    keystone.os.nvmeEndurance.enable = true;
    boot.tmp.useTmpfs = false;
  };

  # Conflict: zswap + zram triggers an assertion failure.
  conflictCfg = evalConfig {
    keystone.os.zram.enable = true;
    keystone.os.nvmeEndurance.enable = true;
  };

  svc = enabledCfg.systemd.services.keystone-smartmon-metrics;
  timer = enabledCfg.systemd.timers.keystone-smartmon-metrics;

  assertEq =
    name: actual: expected:
    if actual == expected then
      true
    else
      throw "smart-endurance-evaluation: ${name} expected ${builtins.toJSON expected}, got ${builtins.toJSON actual}";

  evalChecks = [
    (assertEq "smartMetrics disabled by default" (
      !(defaultCfg.systemd.services ? keystone-smartmon-metrics)
    ) true)
    (assertEq "smartd not enabled as side effect" enabledCfg.services.smartd.enable false)
    (assertEq "service type" svc.serviceConfig.Type "oneshot")
    (assertEq "service timeout" svc.serviceConfig.TimeoutStartSec "120s")
    (assertEq "service StateDirectory" svc.serviceConfig.StateDirectory "smartmon-metrics")
    (assertEq "timer interval" timer.timerConfig.OnUnitActiveSec "5m")
    (assertEq "zswap kernel params present"
      (builtins.elem "zswap.enabled=1" enabledCfg.boot.kernelParams)
      true
    )
    (assertEq "zswap shrinker present"
      (builtins.elem "zswap.shrinker_enabled=1" enabledCfg.boot.kernelParams)
      true
    )
    (assertEq "tmpfs enabled" enabledCfg.boot.tmp.useTmpfs true)
    (assertEq "tmpfs size" enabledCfg.boot.tmp.tmpfsSize "4G")
    (assertEq "host can override useTmpfs without mkForce" overrideTmpCfg.boot.tmp.useTmpfs false)
    (assertEq "zswap + zram assertion triggers" (builtins.any (
      a: !a.assertion && lib.hasInfix "zram" a.message
    ) conflictCfg.assertions) true)
  ];
in
assert lib.all (x: x) evalChecks;
pkgs.runCommand "smart-endurance-evaluation"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    python3 ${./test-smartmon-metrics.py} ${../../modules/os/scripts/smartmon-metrics.py}
    touch "$out"
  ''
