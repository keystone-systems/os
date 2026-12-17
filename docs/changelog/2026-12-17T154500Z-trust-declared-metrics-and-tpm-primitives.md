# Declared Trust Metrics & TPM2 Enrollment/Sealing Primitives

- Added `keystone.os.tpm.requirePin` (default `false`) and `keystone.os.tpm.credentialPcrs` (default `"7+15"`) options in `modules/os/default.nix`.
- Added an atomic `system.activationScripts.keystone-trust-declared-metrics` script in `modules/os/trust-collector.nix` writing `0644` Prometheus textfile metrics (`keystone_trust_declared.prom`) for LUKS PCR mask, Tailscale `--encrypt-state`, TPM PIN requirement, unique YubiKey SOPS age recipients, and declared LUKS FIDO2 enrollment counts per canonical volume.
- Extended `modules/os/scripts/enroll-tpm.sh` (`keystone-enroll-tpm`) with backwards-compatible `--pin`, `--allow-pin-downgrade` (refusing silent removal of an active `tpm2-pin: true` token), `--re-enroll` / `--wipe-slot=tpm2`, `--pcrs <spec>`, and `--device <path>` flags.
- Added the generic `keystone-seal-credential` (`systemd-creds encrypt --with-key=tpm2`) CLI to `modules/os/tpm.nix` when `keystone.os.tpm.enable` is true.
