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
  compat = cfg.systemd.services.keystone-tpm-check;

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
    (assertEq "compat wants collector" (builtins.elem "keystone-trust-collector.service" compat.wants)
      true
    )
    (assertEq "after required encrypted pool" (builtins.elem "ocean-crypt-load-key.service" svc.after)
      true
    )
    (assertEq "not after optional encrypted pool" (
      !(builtins.elem "lake-crypt-load-key.service" svc.after)
    ) true)
    (assertEq "tmpfiles creates cryptsetup dir" (builtins.any (
      r: lib.hasInfix "/run/cryptsetup" r
    ) cfg.systemd.tmpfiles.rules) true)
  ];

  testScript = pkgs.writeText "test-trust-collector.py" ''
    import importlib.util
    import json
    import stat
    import subprocess
    import tempfile
    import unittest
    from pathlib import Path
    from unittest import mock

    spec = importlib.util.spec_from_file_location(
        "keystone_trust_collector",
        "${../../modules/os/scripts/keystone-trust-collector.py}",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)


    class TrustCollectorTest(unittest.TestCase):
        def test_parse_luks2_metadata_multi_token_hardening(self):
            # Mixed PIN (one True, one False) must report 0.
            # Split PCRs ([1] and [7]) must bitwise-AND to 0 (not OR to 130).
            # Orphan token referencing missing slot 99 and reencrypt slot must be ignored.
            meta = {
                "keyslots": {
                    "0": {"type": "luks2"},
                    "1": {"type": "luks2"},
                    "2": {"type": "luks2"},
                    "3": {"type": "luks2"},
                    "4": {"type": "reencrypt"},
                },
                "tokens": {
                    "0": {"type": "systemd-fido2", "keyslots": ["1"], "fido2-credential": "SECRET_HANDLE"},
                    "1": {"type": "systemd-tpm2", "keyslots": ["2"], "tpm2-pcrs": [1], "tpm2-pin": True},
                    "2": {"type": "systemd-tpm2", "keyslots": ["3"], "tpm2-pcrs": [7], "tpm2-pin": False},
                    "3": {"type": "systemd-tpm2", "keyslots": ["99"], "tpm2-pcrs": [0, 1, 2, 7], "tpm2-pin": True},
                },
            }
            parsed = mod.parse_luks2_metadata(meta)
            self.assertEqual(parsed["slots"], {
                "tpm2": 2,
                "fido2": 1,
                "recovery": 0,
                "passphrase": 1,
                "other": 0,
            })
            self.assertEqual(parsed["fido2_token_ids"], [0])
            self.assertEqual(parsed["tpm_pcr_mask"], 0)
            self.assertEqual(parsed["tpm_pin_required"], 0)

        def test_end_to_end_audit_and_failure_isolation(self):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sys_tpm = root / "sys_tpm"
                (sys_tpm / "tpm0" / "pcr-sha256").mkdir(parents=True)
                (sys_tpm / "tpm0" / "tpm_version_major").write_text("2\n")
                pcr15_hash = "ab" * 32
                (sys_tpm / "tpm0" / "pcr-sha256" / "15").write_text(pcr15_hash + "\n")

                efivars = root / "efivars"
                efivars.mkdir()
                (efivars / f"SecureBoot-{mod.EFI_GLOBAL_GUID}").write_bytes(b"\x06\x00\x00\x00\x01")
                (efivars / f"SetupMode-{mod.EFI_GLOBAL_GUID}").write_bytes(b"\x06\x00\x00\x00\x00")

                proc = root / "proc"
                (proc / "4242").mkdir(parents=True)
                (proc / "4242" / "cmdline").write_bytes(b"tailscaled\0--encrypt-state\0--port=41641\0")

                dev_rpool = root / "rpool-credstore"
                dev_rpool.write_text("fake")

                fake_cryptsetup = root / "cryptsetup"
                fake_cryptsetup.write_text(
                    "#!/bin/sh\n"
                    'cat <<"JSON"\n'
                    '{"uuid":"11111111-2222-3333-4444-555555555555","keyslots":{"0":{"type":"luks2"},"1":{"type":"luks2"},"2":{"type":"luks2"}},"tokens":{"0":{"type":"systemd-tpm2","keyslots":["1"],"tpm2-pcrs":[1,7],"tpm2-pin":false},"1":{"type":"systemd-fido2","keyslots":["2"],"fido2-credential":"SENSITIVE_FIDO_ID"}}}\n'
                    "JSON\n"
                )
                fake_cryptsetup.chmod(0o755)

                fake_systemctl = root / "systemctl"
                fake_systemctl.write_text("#!/bin/sh\necho 4242\n")
                fake_systemctl.chmod(0o755)

                out_prom = root / "prom" / "keystone_trust.prom"
                state_dir = root / "state"
                volumes = [
                    {"name": "rpool/credstore", "device": str(dev_rpool), "primary": True, "optional": False},
                    {"name": "lake/credstore", "device": str(root / "missing-lake"), "primary": False, "optional": True},
                ]

                emitted = []

                def run(now, cryptsetup_bin=str(fake_cryptsetup)):
                    return mod.run_collector(
                        volumes=volumes,
                        output_prom=out_prom,
                        state_dir=state_dir,
                        cryptsetup_bin=cryptsetup_bin,
                        systemctl_bin=str(fake_systemctl),
                        systemd_cat_bin=None,
                        sys_tpm_dir=sys_tpm,
                        dev_tpmrm=root / "no-dev",
                        efivars_dir=efivars,
                        proc_dir=proc,
                        now=now,
                        emit_fn=emitted.append,
                    )

                self.assertEqual(run(1700000000), 0)
                self.assertEqual(stat.S_IMODE(out_prom.stat().st_mode), 0o644)
                prom_txt = out_prom.read_text()
                self.assertIn("keystone_trust_collector_success 1", prom_txt)
                self.assertIn('keystone_trust_luks_probe_ok{volume="rpool/credstore"} 1', prom_txt)
                self.assertIn('keystone_trust_luks_tpm_pcr_mask{volume="rpool/credstore"} 130', prom_txt)
                # Absent optional volume must NOT emit slot/PCR metrics.
                self.assertIn('keystone_trust_luks_volume_present{volume="lake/credstore"} 0', prom_txt)
                self.assertNotIn('keystone_trust_luks_slots{volume="lake/credstore"', prom_txt)
                self.assertTrue((state_dir / "tpm-enrollment-complete").exists())

                # Initial audit emitted; no secrets/UUIDs/PCR hashes leaked, but non-secret fido2_token_ids present.
                self.assertEqual(len(emitted), 1)
                self.assertNotIn(pcr15_hash, emitted[0])
                self.assertNotIn("11111111-2222-3333-4444-555555555555", emitted[0])
                self.assertNotIn("SENSITIVE_FIDO_ID", emitted[0])
                audit_obj = json.loads(emitted[0])
                self.assertEqual(audit_obj["event"], "initial")
                self.assertEqual(audit_obj["posture"]["volumes"]["rpool/credstore"]["fido2_token_ids"], [1])
                self.assertEqual(audit_obj["posture"]["volumes"]["lake/credstore"]["fido2_token_ids"], [])
                state_path = state_dir / "trust-audit-state.json"
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o644)
                self.assertEqual(json.loads(state_path.read_text())["posture"]["volumes"]["rpool/credstore"]["fido2_token_ids"], [1])

                # Identical posture 1h later emits nothing.
                self.assertEqual(run(1700003600), 0)
                self.assertEqual(len(emitted), 1)

                # Weekly snapshot emits snapshot.
                self.assertEqual(run(1700000000 + mod.WEEKLY_SNAPSHOT_SECONDS), 0)
                self.assertEqual(len(emitted), 2)
                self.assertEqual(json.loads(emitted[1])["event"], "snapshot")

                # Transient cryptsetup timeout must NOT delete marker, emit bogus zero slots, or emit audit.
                with mock.patch.object(
                    mod.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(cmd="cryptsetup", timeout=15),
                ):
                    self.assertEqual(run(1700000000 + mod.WEEKLY_SNAPSHOT_SECONDS + 30), 1)
                fail_prom = out_prom.read_text()
                self.assertIn("keystone_trust_collector_success 0", fail_prom)
                self.assertIn('keystone_trust_luks_probe_ok{volume="rpool/credstore"} 0', fail_prom)
                self.assertNotIn('keystone_trust_luks_slots{volume="rpool/credstore"', fail_prom)
                self.assertTrue((state_dir / "tpm-enrollment-complete").exists())
                self.assertEqual(len(emitted), 2)

                # Posture change emits change event with changed_fields.
                (efivars / f"SecureBoot-{mod.EFI_GLOBAL_GUID}").write_bytes(b"\x06\x00\x00\x00\x00")
                self.assertEqual(run(1700000000 + mod.WEEKLY_SNAPSHOT_SECONDS + 60), 0)
                self.assertEqual(len(emitted), 3)
                rec = json.loads(emitted[2])
                self.assertEqual(rec["event"], "change")
                self.assertIn("secure_boot_enabled", rec["changed_fields"])


    if __name__ == "__main__":
        unittest.main()
  '';
in
assert lib.all (x: x) evalChecks;
pkgs.runCommand "trust-collector-evaluation"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    python3 ${testScript}
    touch $out
  ''
