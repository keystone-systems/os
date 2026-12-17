---
type: feat
scope: observability
title: Add sandboxed keystone-trust-collector textfile metrics and journal audit
issue: https://git.ncrmro.com/ks.systems/os/issues/138
---

- Added `keystone-trust-collector.service` (and 6h persistent `keystone-trust-collector.timer`) in `modules/os/tpm.nix` backed by `modules/os/scripts/keystone-trust-collector.py`.
- Atomically writes `0644` `/var/lib/prometheus-node-exporter/keystone_trust.prom` with observed TPM2 presence, PCR 15 extended state, Secure Boot / Setup Mode efivars, per-volume LUKS2 slot counts (`tpm2`, `fido2`, `recovery`, `passphrase`, `other`), observed TPM2 PCR bitmask and PIN requirement across primary and secondary `encryptedPools` credstores, and `tailscaled --encrypt-state` effective state.
- Emits change-only JSON audit lines + weekly snapshot to journald (`SyslogIdentifier=keystone-trust-audit`) without serials, UUIDs, fingerprints, or PCR hashes.
- Triggered on boot, NixOS activation (`restartTriggers`), enrollment wrapper hooks, and 6h persistent timer while preserving `keystone-tpm-check.service` compatibility.
