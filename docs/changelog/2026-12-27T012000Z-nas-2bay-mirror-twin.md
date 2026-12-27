# Add a two-bay NAS mirror twin with a bay-failure test

## Summary
- Added `tests/fixtures/nas`, two `mkServer` fixtures for a two-bay appliance: `mirror` (both bays as one mirrored root pool) and `bootDrive` (an internal root drive and the bays as a mirrored `dataPool`).
- `tests/twins/zfs-root.nix` now creates the test VM's root pool with the host's vdev mode when the VM has an empty disk for every device the host declares. A host that declares more devices than the VM has still gets a one-disk pool, so `standard-fleet` is unchanged.
- Added the `zfs-bay-failure` suite and `vmTests.nas-2bay`: one mirror member fails and is erased, the host reboots on the other, and a blank replacement resilvers, with file checksums compared at each step.
- Added six assertions to `tests/module/fleet-twin.nix` for both fixtures and the twin's pool layout.
