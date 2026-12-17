# Trust Collector Extraction & OS Module Cleanups

- Extracted `modules/os/trust-collector.nix` out of `modules/os/tpm.nix` with an internal `keystone.os.trustCollector.volumes` sink contributed by `tpm.nix` and `zfs-encrypted-pools.nix`, decoupled from `keystone.os.tpm.enable`.
- Made `keystone-trust-collector` the single writer for `/var/lib/keystone/tpm-enrollment-complete` and `/var/lib/keystone/disk-unlock-status.json` by removing duplicate status writes from enrollment scripts and invoking the collector synchronously in `mkEnroll`.
- Retired unused `keystone-tpm-check.service` and `keystone-refresh-disk-unlock-status`, moved Prometheus textfile directory tmpfiles ownership to `modules/os/observability.nix`, simplified `keystone-trust-collector.py` and `zfs-encrypted-pools.nix`, decoupled `keystone.os.ssh.trustedUserCaKeys` from `keystone.os.ssh.enable`, and moved the trust collector unit tests to `tests/module/test-trust-collector.py`.
