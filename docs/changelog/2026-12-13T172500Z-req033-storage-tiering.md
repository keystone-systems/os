# Amend REQ-033.4 for NVMe retention, ZFS properties, and kube-pv-nosnap tiers

Added the 2026-12-13 amendment to `REQ-033.4` in
`docs/specs/REQ-033-zfs-dataset-registry-and-zrepl.md`:

- Allows durable NVMe pools replicated hourly to a `REQ-033.12` receiver to
  shorten local NVMe retention to `24x1h | 7x1d`.
- Sets `atime=off` and `zstd` vs. `lz4` compression guidance by dataset class.
- Requires OpenEBS ZFS-LocalPV parent-dataset separation (`kube-pv` vs.
  `kube-pv-nosnap`, thin provisioning) and `/var/lib/kubelet` isolation as a
  `cache` dataset.
