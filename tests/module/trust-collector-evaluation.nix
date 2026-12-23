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
            nixpkgs.overlays = [ self.overlays.default ];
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

  # Custom declared trust posture: stringent PCRs, PIN required, custom credentialPcrs,
  # Tailscale encryptState disabled, YubiKey SOPS recipients, and LUKS FIDO2 slots.
  declaredCustom = evalConfig {
    keystone.os.tpm = {
      pcrs = [
        0
        1
        2
        7
      ];
      requirePin = true;
      credentialPcrs = "0+1+2+7+15";
    };
    keystone.os.tailscale.encryptState = false;
    keystone.hardwareKeyRegistrations = {
      yubi-a = {
        owner = "alice";
        ageRecipients = [
          "age1yubikey1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
          "age1nonhardware1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
        ];
      };
      yubi-b = {
        owner = "alice";
        ageRecipients = [
          "age1yubikey1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
          "age1yubikey1rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr"
        ];
      };
    };
    keystone.hardwareKeyState.luks.credstore.enrollments = {
      yubi-a = {
        token = 1;
      };
      yubi-b = {
        token = 2;
      };
    };
  };

  hasPkg =
    pkgName: systemPackages: builtins.any (p: (p.pname or p.name or "") == pkgName) systemPackages;

  sealPkg = lib.findFirst (
    p: (p.pname or p.name or "") == "keystone-seal-credential"
  ) null cfg.environment.systemPackages;
  sealPkgCustom = lib.findFirst (
    p: (p.pname or p.name or "") == "keystone-seal-credential"
  ) null declaredCustom.environment.systemPackages;

  defaultDeclaredScript = cfg.system.activationScripts.keystone-trust-declared-metrics.text;
  customDeclaredScript = declaredCustom.system.activationScripts.keystone-trust-declared-metrics.text;

  # Collector remains enabled when tpm.enable = false if encryptedPools or trustCollector is enabled.
  noTpmWithPools = evalConfig {
    keystone.os.tpm.enable = lib.mkForce false;
  };
  noTpmWithCollector = evalConfig {
    keystone.os.tpm.enable = lib.mkForce false;
    keystone.os.storage.encryptedPools.ocean.enable = lib.mkForce false;
    keystone.os.storage.encryptedPools.lake.enable = lib.mkForce false;
    keystone.os.trustCollector.enable = true;
  };
  collectorTextfileRules = builtins.filter (
    r: lib.hasInfix "/var/lib/prometheus-node-exporter" r
  ) noTpmWithCollector.systemd.tmpfiles.rules;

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
    (assertEq "declared metrics activation script defined" (
      cfg.system.activationScripts ? keystone-trust-declared-metrics
    ) true)
    (assertEq "declared metrics writes keystone_trust_declared.prom"
      (lib.hasInfix "keystone_trust_declared.prom" defaultDeclaredScript)
      true
    )
    (assertEq "tpm.requirePin defaults to false" cfg.keystone.os.tpm.requirePin false)
    (assertEq "tpm.credentialPcrs defaults to 7+15" cfg.keystone.os.tpm.credentialPcrs "7+15")
    (assertEq "tpm.requirePin custom true" declaredCustom.keystone.os.tpm.requirePin true)
    (assertEq "tpm.credentialPcrs custom" declaredCustom.keystone.os.tpm.credentialPcrs "0+1+2+7+15")
    (assertEq "keystone-seal-credential installed when tpm enabled"
      (hasPkg "keystone-seal-credential" cfg.environment.systemPackages)
      true
    )
    (assertEq "keystone-seal-credential omitted when tpm disabled" (
      !(hasPkg "keystone-seal-credential" noTpmWithCollector.environment.systemPackages)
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
    (assertEq "collector enabled with tpm=false and trustCollector=true" (
      noTpmWithCollector.systemd.services ? keystone-trust-collector
    ) true)
    (assertEq "single textfile tmpfiles rule when trustCollector enabled"
      (builtins.length collectorTextfileRules)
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

    default_prom="$(grep -oE '/nix/store/[^[:space:]]+-keystone_trust_declared\.prom' <<'EOF' | head -n1
    ${defaultDeclaredScript}
    EOF
    )"
    test -n "$default_prom"
    grep -Fxq 'keystone_trust_declared_luks_pcr_mask 130' "$default_prom"
    grep -Fxq 'keystone_trust_declared_tailscale_encrypt_state 1' "$default_prom"
    grep -Fxq 'keystone_trust_declared_tpm_pin_required 0' "$default_prom"
    grep -Fxq 'keystone_trust_declared_sops_yubikey_recipients 0' "$default_prom"
    ! grep -q 'keystone_trust_declared_luks_fido2_slots' "$default_prom"

    custom_prom="$(grep -oE '/nix/store/[^[:space:]]+-keystone_trust_declared\.prom' <<'EOF' | head -n1
    ${customDeclaredScript}
    EOF
    )"
    test -n "$custom_prom"
    grep -Fxq 'keystone_trust_declared_luks_pcr_mask 135' "$custom_prom"
    grep -Fxq 'keystone_trust_declared_tailscale_encrypt_state 0' "$custom_prom"
    grep -Fxq 'keystone_trust_declared_tpm_pin_required 1' "$custom_prom"
    grep -Fxq 'keystone_trust_declared_sops_yubikey_recipients 2' "$custom_prom"
    grep -Fxq 'keystone_trust_declared_luks_fido2_slots{volume="rpool/credstore"} 2' "$custom_prom"

    # Verify keystone-seal-credential dry-run and name validation
    ${sealPkg}/bin/keystone-seal-credential example-secret | grep -q 'TPM2 PCRs:       7+15'
    ${sealPkgCustom}/bin/keystone-seal-credential example-secret | grep -q 'TPM2 PCRs:       0+1+2+7+15'
    ! ${sealPkg}/bin/keystone-seal-credential '../bad-name' 2>/dev/null

    touch $out
  ''
