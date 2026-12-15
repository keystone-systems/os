# Make zrepl snapshots and replication opt-out below `<pool>/crypt`

Switched `modules/os/zfs-backup.nix` data stream filesystem selection from a
hardcoded durable allowlist to opt-out subtree matching below `<pool>/crypt`,
and updated `REQ-033.9` and `tests/module/zrepl-backup-evaluation.nix`:

- Selects `<pool>/crypt< = true` with `<pool>/crypt = false` and exact `false`
  exclusions for unregistered intermediate parent datasets (preserving existing
  receiver placeholders such as `rpool/crypt/home`).
- Excludes `cache`, `ephemeral`, and `log` subtrees recursively (`<dataset>< = false`).
- Dynamically provisioned encrypted child datasets (such as CSI PVCs under
  `kube-pv`) inherit snapshot and replication coverage without per-PVC UUID
  lists while `kube-pv-nosnap` children remain excluded.
