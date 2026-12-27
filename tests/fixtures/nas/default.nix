# Upstream, personal-config-free 2-bay NAS fixtures built with the public
# `mkServer` builder. Both candidate layouts for a two-bay appliance are here
# so tests cover whichever one a product ships:
#
#   mirror     the two bays are the root pool, as one ZFS mirror
#   bootDrive  an internal drive holds the root pool and the two bays are a
#              mirrored data pool (`mkServer`'s `dataPool`)
#
# Used by `tests/twins/nas-2bay.nix` and `tests/module/fleet-twin.nix`.
{ self, ... }:
let
  admin = {
    fullName = "Twin Admin";
    email = "admin@example.com";
    initialPassword = "twin";
    # Terminal profile packages (`yazi`, `codex`) currently have a nixpkgs pin gap.
    terminal.enable = false;
  };

  bays = [
    "/dev/disk/by-id/fixture-nas-bay0"
    "/dev/disk/by-id/fixture-nas-bay1"
  ];
in
{
  inherit bays;

  hosts = {
    mirror = self.lib.mkServer {
      hostname = "nas";
      inherit admin;
      storage = {
        type = "zfs";
        mode = "mirror";
        devices = bays;
      };
      modules = [ self.nixosModules.server ];
    };

    bootDrive = self.lib.mkServer {
      hostname = "nas";
      inherit admin;
      storage = {
        type = "zfs";
        mode = "single";
        devices = [ "/dev/disk/by-id/fixture-nas-boot" ];
      };
      dataPool = {
        name = "tank";
        mode = "mirror";
        devices = bays;
      };
      modules = [ self.nixosModules.server ];
    };
  };
}
