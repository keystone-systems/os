# Emit Non-Secret LUKS2 FIDO2 Token IDs in Trust Audit

- Extended `modules/os/scripts/keystone-trust-collector.py` to include sorted active `systemd-fido2` integer token IDs (`fido2_token_ids`) per LUKS2 volume in `keystone-trust-audit` journald/Loki JSON events, `/var/lib/keystone/trust-audit-state.json` (mode `0644`), and `/var/lib/keystone/disk-unlock-status.json`.
- Preserves existing privacy boundaries: no LUKS UUIDs, `fido2-credential` handles, or PCR hashes are emitted.
