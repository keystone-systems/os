# 2026-12-28: Include dataPool disko disks in keystone-installer erase confirmation

## Summary

- Updated `bin/keystone-installer` so the disk-erasure confirmation evaluates all declared `disko.devices.disk.*.device` paths (boot devices from `keystone.os.storage.devices` first, followed by any additional `dataPool` disks), rather than omitting data-pool bays.

## Validation

- Verified `bash -n bin/keystone-installer` and `nix eval` against a 1-NVMe + 2-disk `dataPool` `mkServer` configuration returning all three devices.
