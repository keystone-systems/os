# Host data and storage architecture guide

- Add `docs/os/data-and-storage.md`, a progressive-disclosure guide covering how Keystone OS thinks about data, failure domains, disk redundancy, copy-on-write snapshots over time, datasets vs. zvols, OpenZFS vs. other modern Linux filesystems (Btrfs, bcachefs, ext4/XFS), transport-agnostic keyless raw encrypted incremental replication (sneakernet seeding, fleet-to-fleet Tailscale deltas, or both via `zfs send -w` / `zrepl` `REQ-033`), avoiding redundant compression, and independent recovery-key escrow.
- Link the new guide from `README.md`, `docs/index.md`, `docs/os/network_attached_storage.md` (replacing the obsolete `com.sun:auto-snapshot` example option with a `REQ-033` dataset-registry note), `docs/personas.md`, and `docs/design-partners.md`.
- Add a supersession/accuracy notice to `docs/research/REQ-006-ceph-rook.md` clarifying that modern Ceph BlueStore consumes raw block devices rather than ZFS directories or `sync=disabled` datasets.

## Observability

N/A (documentation only).

## Product metrics

N/A (documentation only).
