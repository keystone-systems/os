# Standard fleet twin: composed from the upstream fixture fleet
# (`tests/fixtures/fleet`) via `lib.mkFleetTwin` and role-based suites.
#
#   ocean        server role       K3s server (host containerd + ZFS snapshotter)
#   workstation  workstation role  K3s agent (tainted, ZFS snapshotter)
#   laptop       client role       non-cluster client reaching API & workload over tailnet
#   mercury      coordinator role  Headscale + nginx TLS
#
# Build (sandboxed):   nix build -L .#vmTests.standard-fleet
# Run (with metrics):  ./bin/ks-systest run standard-fleet
{
  pkgs,
  lib,
  self,
}:
let
  fixture = import ../fixtures/fleet { inherit pkgs lib self; };
  suites = import ./suites;
in
self.lib.mkFleetTwin {
  inherit pkgs;
  name = "standard-fleet";
  nodes = {
    ocean = {
      config = fixture.hosts.ocean;
      role = "server";
      nodeNumber = 1;
      memorySize = 4096;
      cores = 2;
      diskSize = 8192;
      useZfsRoot = true;
      twinArgs.arcMax = "512M";
    };
    workstation = {
      config = fixture.hosts.workstation;
      role = "workstation";
      nodeNumber = 2;
      memorySize = 3072;
      cores = 2;
      diskSize = 8192;
      useZfsRoot = true;
      twinArgs.arcMax = "512M";
    };
    laptop = {
      config = fixture.hosts.laptop;
      role = "client";
      nodeNumber = 3;
      memorySize = 2048;
      cores = 2;
      diskSize = 8192;
    };
    mercury = {
      config = fixture.hosts.mercury;
      role = "coordinator";
      nodeNumber = 4;
      memorySize = 1024;
      cores = 2;
      diskSize = 8192;
    };
  };
  suites = [
    suites.boot
    (suites.tailnet {
      headscaleUser = fixture.headscale.user;
      joinOrder = fixture.fleetOrder;
    })
    suites.zfs-root
    (suites.k3s-cluster { })
  ];
}
