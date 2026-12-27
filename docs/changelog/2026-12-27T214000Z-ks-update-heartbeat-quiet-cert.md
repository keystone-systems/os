# Regional fleet heartbeat delta, quiet default `ks update` output, and SSH cert/GC hardening

## Summary
- Added optional `region` attribute to `keystone.hosts` (`modules/hosts.nix`) and wired it into `ks_cli.update._host_inventory()` so `ks update` can group fleet telemetry by physical or logical region (e.g., `home`, `office`, `fleet`).
- Added stdlib-only `packages/ks/ks_cli/heartbeat.py` capturing read-only pre- and post-update host snapshots (CPU/board hwmon & thermal zones, SMART/NVMe disk temps with staleness checks, explicit `N/A` on sensorless VPS hosts, systemd active/failed counts and unit deltas, and OS revision/generation transitions) and rendering a regional before -> after delta table at the end of `ks update`.
- Made `ks update` quiet by default across Nix evaluation, builds, closure copies, signed plan prompts (`KS_QUIET=1` concise approval summary in `operator-fleet.mjs`), and local/remote activation while preserving full output under `--verbose` / `-v` and full diagnostic dumps on failure.
- Hardened single-YubiKey SSH cert fleet updates:
  - Allowed OpenSSH certificates (`ssh-ed25519-cert-v01@openssh.com`, `ecdsa-sha2-nistp256-cert-v01@openssh.com`) in `signed_plan` `PubkeyAcceptedAlgorithms` while keeping raw `sk-*` keys excluded from `BatchMode=yes` transport.
  - Added candidate closure GC-root pinning on both client copies (`_pin_remote_gcroot`) and host verifiers (`pinCandidateClosure` / `unpinCandidateClosure` in `operator-fleet.mjs`) so concurrent `nh-clean` / Nix GC cannot delete candidate closures between `copy`, `verify`, and `apply`.
  - Logged concise sanitized rejection details in root-only `operator-fleet.mjs` journal entries and raised the service-handler socket cap from 8 MiB to 16 MiB for growing consumer service bundles.

## Validation
- Verified with `node --test tests/operator-fleet.test.mjs`, `PYTHONPATH=packages/ks python3 -m unittest tests/unit/test_ks_cli.py`, and flake checks (`ks/os#232`).
