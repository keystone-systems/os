# Upstream, personal-config-free Keystone fixture fleet built exclusively via
# the public customer host builders (`mkServer`, `mkWorkstation`, `mkLaptop`).
#
# Used by `tests/twins/standard-fleet.nix` and future scenario compositions so
# upstream tests cover the real builder + Disko + `lib.mkTwin` codepath with
# zero personal config.
{
  pkgs,
  lib,
  self,
}:
let
  headscale = import ../../twins/headscale.nix { inherit pkgs; };

  fleetOrder = [
    "ocean"
    "workstation"
    "laptop"
    "mercury"
  ];
  tailnetAddresses = lib.listToAttrs (
    lib.imap1 (index: name: lib.nameValuePair name "100.64.0.${toString index}") fleetOrder
  );

  clusterToken = pkgs.writeText "standard-fleet-twin-k3s-token" "standard-fleet-twin";

  admin = {
    fullName = "Twin Admin";
    email = "admin@example.com";
    initialPassword = "twin";
    # Terminal profile packages (`yazi`, `codex`) currently have a nixpkgs pin gap.
    terminal.enable = false;
  };

  hostsRegistry = lib.mapAttrs (name: tailscaleIP: {
    inherit tailscaleIP;
    hostname = name;
    role = if name == "ocean" then "server" else "client";
    baremetal = false;
  }) tailnetAddresses;

  commonModule = {
    imports = [ headscale.trust ];
    keystone.hosts = hostsRegistry;
    keystone.os.tailscale = {
      enable = true;
      inherit (headscale) loginServer;
    };
  };
in
{
  inherit
    headscale
    fleetOrder
    tailnetAddresses
    clusterToken
    ;

  hosts = {
    ocean = self.lib.mkServer {
      hostname = "ocean";
      inherit admin;
      storage = {
        type = "zfs";
        mode = "single";
        devices = [ "/dev/disk/by-id/fixture-ocean-rpool" ];
      };
      modules = [
        self.nixosModules.server
        commonModule
        {
          keystone.os.k3s = {
            enable = true;
            role = "server";
            tokenFile = clusterToken;
            containerd = "external";
          };
          services.k3s.extraFlags = [
            "--disable=traefik"
            "--disable=local-storage"
          ];
        }
      ];
    };

    workstation = self.lib.mkWorkstation {
      hostname = "workstation";
      inherit admin;
      desktop = false;
      storage = {
        type = "zfs";
        mode = "stripe";
        devices = [
          "/dev/disk/by-id/fixture-workstation-disk0"
          "/dev/disk/by-id/fixture-workstation-disk1"
        ];
      };
      modules = [
        commonModule
        {
          keystone.os.k3s = {
            enable = true;
            role = "agent";
            serverHost = "ocean";
            tokenFile = clusterToken;
          };
          services.k3s.extraFlags = [
            "--kubelet-arg=fail-swap-on=false"
            "--node-taint=workstation=true:NoSchedule"
          ];
        }
      ];
    };

    laptop = self.lib.mkLaptop {
      hostname = "laptop";
      inherit admin;
      desktop = false;
      storage = {
        type = "lvm";
        mode = "single";
        devices = [ "/dev/disk/by-id/fixture-laptop-root" ];
      };
      modules = [ commonModule ];
    };

    mercury = self.lib.mkServer {
      hostname = "mercury";
      inherit admin;
      storage = {
        type = "lvm";
        mode = "single";
        devices = [ "/dev/disk/by-id/fixture-mercury-root" ];
      };
      modules = [
        self.nixosModules.server
        self.nixosModules.headscale-acl
        headscale.server
        commonModule
      ];
    };
  };
}
