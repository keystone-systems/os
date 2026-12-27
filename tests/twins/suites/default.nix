# Catalog of composable, role-based system test suites for `lib.mkFleetTwin`.
{
  boot = import ./boot.nix;
  tailnet = import ./tailnet.nix;
  zfs-root = import ./zfs-root.nix;
  zfs-bay-failure = import ./zfs-bay-failure.nix;
}
