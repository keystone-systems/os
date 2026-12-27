# Two-bay NAS twin: the `mkServer` fixture whose two bays are one mirrored
# root pool (`tests/fixtures/nas`), composed via `lib.mkFleetTwin`.
#
#   nas  server role  2-disk ZFS mirror root
#
# Build (sandboxed):   nix build -L .#vmTests.nas-2bay
# Run (with metrics):  ./bin/ks-systest run nas-2bay
{
  pkgs,
  lib,
  self,
}:
let
  fixture = import ../fixtures/nas { inherit pkgs lib self; };
  suites = import ./suites;
in
self.lib.mkFleetTwin {
  inherit pkgs;
  name = "nas-2bay";
  nodes.nas = {
    config = fixture.hosts.mirror;
    role = "server";
    nodeNumber = 1;
    memorySize = 2048;
    cores = 2;
    # One VM disk per bay: the root disk and one empty image of the same size.
    diskSize = 4096;
    emptyDiskImages = [ 4096 ];
    useZfsRoot = true;
    twinArgs.arcMax = "512M";
  };
  suites = [
    suites.boot
    suites.zfs-root
    (suites.zfs-bay-failure { })
  ];
}
