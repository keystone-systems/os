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
          { lib, ... }:
          {
            networking.hostName = "trust-test";
            system.stateVersion = "25.05";
            fileSystems."/" = {
              device = "/dev/null";
              fsType = "ext4";
            };
            keystone.os = {
              enable = true;
              storage.enable = false;
              tpm = {
                enable = true;
                credstoreDevice = "/dev/zvol/rpool/credstore";
              };
            };
            keystone.os.storage.encryptedPools.ocean = {
              enable = true;
              encryptedDataset = "ocean/crypt";
              credstoreDataset = "ocean/credstore";
            };
            keystone.os.storage.encryptedPools.lake = {
              enable = true;
              encryptedDataset = "lake/crypt";
              credstoreDataset = "lake/credstore";
              optional = true;
            };
          }
        )
        extraModule
      ];
    }).config;

  cfg = evalConfig { };
  svc = cfg.systemd.services.keystone-trust-collector;
  timer = cfg.systemd.timers.keystone-trust-collector;

  # Collector remains enabled when tpm.enable = false if encryptedPools or observability is enabled.
  noTpmWithPools = evalConfig {
    keystone.os.tpm.enable = lib.mkForce false;
  };
  noTpmWithObs = evalConfig {
    keystone.os.tpm.enable = lib.mkForce false;
    keystone.os.storage.encryptedPools.ocean.enable = lib.mkForce false;
    keystone.os.storage.encryptedPools.lake.enable = lib.mkForce false;
    keystone.os.observability.enable = true;
  };
  obsTextfileRules = builtins.filter (
    r: lib.hasInfix "/var/lib/prometheus-node-exporter" r
  ) noTpmWithObs.systemd.tmpfiles.rules;

  assertEq =
    name: actual: expected:
    if actual == expected then
      true
    else
      throw "trust-collector-evaluation: ${name} expected ${builtins.toJSON expected}, got ${builtins.toJSON actual}";

  evalChecks = [
    (assertEq "service type" svc.serviceConfig.Type "oneshot")
    (assertEq "sandbox ProtectSystem" svc.serviceConfig.ProtectSystem "strict")
    (assertEq "sandbox ProtectHome" svc.serviceConfig.ProtectHome true)
    (assertEq "sandbox PrivateNetwork" svc.serviceConfig.PrivateNetwork true)
    (assertEq "sandbox NoNewPrivileges" svc.serviceConfig.NoNewPrivileges true)
    (assertEq "cryptsetup lock dir writable"
      (builtins.elem "/run/cryptsetup" svc.serviceConfig.ReadWritePaths)
      true
    )
    (assertEq "timer OnCalendar" timer.timerConfig.OnCalendar "00/6:00:00")
    (assertEq "timer Persistent" timer.timerConfig.Persistent true)
    (assertEq "activation script defined" (
      cfg.system.activationScripts ? keystone-trust-collector
    ) true)
    (assertEq "legacy keystone-tpm-check retired" (!(cfg.systemd.services ? keystone-tpm-check)) true)
    (assertEq "after required encrypted pool" (builtins.elem "ocean-crypt-load-key.service" svc.after)
      true
    )
    (assertEq "not after optional encrypted pool" (
      !(builtins.elem "lake-crypt-load-key.service" svc.after)
    ) true)
    (assertEq "tmpfiles creates cryptsetup dir" (builtins.any (
      r: lib.hasInfix "/run/cryptsetup" r
    ) cfg.systemd.tmpfiles.rules) true)
    (assertEq "collector enabled with tpm=false and encryptedPools" (
      noTpmWithPools.systemd.services ? keystone-trust-collector
    ) true)
    (assertEq "collector enabled with tpm=false and observability=true" (
      noTpmWithObs.systemd.services ? keystone-trust-collector
    ) true)
    (assertEq "single textfile tmpfiles rule when observability enabled"
      (builtins.length obsTextfileRules)
      1
    )
  ];
in
assert lib.all (x: x) evalChecks;
pkgs.runCommand "trust-collector-evaluation"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    python3 ${./test-trust-collector.py} ${../../modules/os/scripts/keystone-trust-collector.py}
    touch $out
  ''
