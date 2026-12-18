# Catalog of composable, role-based system test suites for `lib.mkFleetTwin`.
{
  boot = import ./boot.nix;
  tailnet = import ./tailnet.nix;
  zfs-root = import ./zfs-root.nix;
  k3s-cluster = import ./k3s-cluster.nix;
}
