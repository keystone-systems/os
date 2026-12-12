# K3s module evaluation test
#
# Verifies the node options and the ZFS snapshotter policy for both container
# runtimes. The standard fleet twin runs the result.
#
# Build: nix build .#checks.x86_64-linux.k3s-evaluation
{
  pkgs,
  lib,
  self,
}:
let
  token = pkgs.writeText "k3s-evaluation-token" "token";

  evaluate =
    rootType: modules:
    (import "${pkgs.path}/nixos/lib/eval-config.nix") {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          networking.hostName = "workstation";
          networking.hostId = "12345678";
          fileSystems."/" = {
            device = if rootType == "zfs" then "rpool/crypt/system" else "/dev/vda1";
            fsType = rootType;
          };
          keystone.hosts =
            lib.mapAttrs
              (hostname: tailscaleIP: {
                inherit hostname tailscaleIP;
                role = "client";
              })
              {
                ocean = "100.64.0.6";
                workstation = "100.64.0.7";
              };
          keystone.os = {
            enable = true;
            storage = {
              enable = false;
              type = if rootType == "zfs" then "zfs" else "lvm";
            };
          };
        }
      ]
      ++ modules;
    };

  node = settings: {
    keystone.os.k3s = {
      enable = true;
      tokenFile = token;
    }
    // settings;
  };
  agent = node {
    role = "agent";
    serverHost = "ocean";
  };
  server = node {
    role = "server";
    containerd = "external";
  };

  # Only this module's assertions: the fixture is not a complete host.
  failed =
    system:
    map (a: a.message) (
      lib.filter (a: !a.assertion && lib.hasInfix "K3s" a.message) system.config.assertions
    );
  flags = system: system.config.services.k3s.extraFlags;
  datasets = system: system.config.keystone.os.storage.zfs.datasets;
  k3sUnit = system: system.config.systemd.services.k3s;
  clusterPorts = system: system.config.networking.firewall.interfaces.tailscale0.allowedTCPPorts;

  embedded = evaluate "zfs" [ agent ];
  external = evaluate "zfs" [ server ];
  plain = evaluate "ext4" [ agent ];
  # A host that enables K3s without the Keystone options still gets the policy.
  bare = evaluate "zfs" [
    {
      services.k3s.enable = true;
      keystone.os.storage.zfs.datasets."rpool/crypt/k3s-snapshots" = {
        class = "cache";
        mountpoint = "/var/lib/rancher/k3s/agent/containerd/io.containerd.snapshotter.v1.zfs";
      };
    }
  ];
  nativeSnapshotter = evaluate "zfs" [
    agent
    { services.k3s.extraFlags = [ "--snapshotter=native" ]; }
  ];
  agentWithoutServer = evaluate "ext4" [ (node { role = "agent"; }) ];

  externalSettings = external.config.virtualisation.containerd.settings;
in
assert failed embedded == [ ];
assert embedded.config.services.k3s.role == "agent";
assert embedded.config.services.k3s.serverAddr == "https://100.64.0.6:6443";
assert lib.elem "--node-ip=100.64.0.7" (flags embedded);
assert lib.elem "--flannel-iface=tailscale0" (flags embedded);
assert lib.elem "--snapshotter=zfs" (flags embedded);
assert !embedded.config.virtualisation.containerd.enable;
assert
  (datasets embedded)."rpool/crypt/k3s-snapshots".mountpoint
  == "/var/lib/rancher/k3s/agent/containerd/io.containerd.snapshotter.v1.zfs";
assert lib.elem "keystone-zfs-datasets.service" (k3sUnit embedded).requires;
assert lib.elem 10250 (clusterPorts embedded);
assert !lib.elem 6443 (clusterPorts embedded);

assert failed external == [ ];
assert lib.elem "--container-runtime-endpoint=/run/containerd/containerd.sock" (flags external);
assert lib.elem "--tls-san=100.64.0.7" (flags external);
assert !lib.any (lib.hasPrefix "--snapshotter=") (flags external);
assert externalSettings.plugins."io.containerd.cri.v1.images".snapshotter == "zfs";
assert
  (datasets external)."rpool/crypt/containerd".mountpoint
  == "/var/lib/containerd/io.containerd.snapshotter.v1.zfs";
assert !(datasets external ? "rpool/crypt/k3s-snapshots");
assert lib.elem "containerd.service" (k3sUnit external).requires;
assert lib.elem "keystone-zfs-datasets.service"
  external.config.systemd.services.containerd.requires;
assert lib.elem 6443 (clusterPorts external);
assert external.config.networking.firewall.interfaces.cni0.allowedTCPPorts == [ 6443 ];

assert failed plain == [ ];
assert !lib.any (lib.hasPrefix "--snapshotter=") (flags plain);
assert !(datasets plain ? "rpool/crypt/k3s-snapshots");
assert !lib.elem "keystone-zfs-datasets.service" ((k3sUnit plain).requires or [ ]);

assert failed bare == [ ];
assert flags bare == [ "--snapshotter=zfs" ];

assert failed nativeSnapshotter == [ "K3s nodes with ZFS roots must use the ZFS snapshotter." ];
assert failed agentWithoutServer != [ ];

assert externalSettings.version == 4;
assert
  map (
    target: target.snapshotter
  ) externalSettings.plugins."io.containerd.transfer.v1.local".unpack_config == [ "zfs" ];
assert
  externalSettings.plugins."io.containerd.cri.v1.runtime".cni.conf_dir
  == "/var/lib/rancher/k3s/agent/etc/cni/net.d/";

pkgs.runCommand "test-k3s-evaluation" { } "touch $out"
