# Keystone OS K3s Module
#
# The host layer of a Kubernetes node. Nix joins the host to the cluster and
# gives the container runtime its storage; everything scheduled on the cluster
# is Kubernetes' business.
#
# Two parts:
#
# - `keystone.os.k3s` declares the node: its role, its fleet addresses from
#   the `keystone.hosts` registry, and whether containerd is K3s's own or the
#   host's.
# - The ZFS policy applies to every K3s node with a ZFS root, however K3s was
#   enabled: images are unpacked as copy-on-write snapshots, never as full
#   copies on the native snapshotter.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib)
    mkEnableOption
    mkIf
    mkMerge
    mkOption
    types
    ;

  cfg = config.keystone.os.k3s;
  k3s = config.services.k3s;
  hosts = config.keystone.hosts;
  # A registry key may differ from the host's name.
  addressOf =
    hostname:
    (lib.findFirst (
      host: host.hostname == hostname
    ) (throw "keystone.os.k3s: no host named '${hostname}' in keystone.hosts") (lib.attrValues hosts))
    .tailscaleIP;
  zfs = config.boot.zfs.package;
  # The registry feeds `fileSystems`, so the node options cannot read the root
  # mount back without recursing. They follow the declared storage type.
  zfsStorage = config.keystone.os.storage.type == "zfs";

  external = config.virtualisation.containerd.enable;
  zfsRoot = (config.fileSystems."/" or { }).fsType or null == "zfs";
  snapshotterFlags = lib.filter (lib.hasPrefix "--snapshotter=") (
    lib.splitString " " (lib.concatStringsSep " " (lib.toList k3s.extraFlags))
  );

  snapshots =
    if cfg.containerd == "external" then
      {
        dataset = "rpool/crypt/containerd";
        root = "/var/lib/containerd";
      }
    else
      {
        dataset = "rpool/crypt/k3s-snapshots";
        root = "/var/lib/rancher/k3s/agent/containerd";
      };

  cniPlugins = pkgs.buildEnv {
    name = "keystone-k3s-cni";
    paths = [
      pkgs.cni-plugins
      pkgs.cni-plugin-flannel
    ];
  };
in
{
  options.keystone.os.k3s = {
    enable = mkEnableOption "this host as a K3s cluster node";

    role = mkOption {
      type = types.enum [
        "server"
        "agent"
      ];
      description = "Whether the node runs the control plane or only joins one.";
    };

    tokenFile = mkOption {
      type = types.path;
      description = "File holding the cluster join token.";
    };

    nodeAddress = mkOption {
      type = types.str;
      default = addressOf config.networking.hostName;
      defaultText = lib.literalMD "the `tailscaleIP` of this host in `keystone.hosts`";
      description = "Fleet address the node advertises to the cluster.";
    };

    serverHost = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "ocean";
      description = "Hostname, as recorded in `keystone.hosts`, of the server an agent joins.";
    };

    interface = mkOption {
      type = types.str;
      default = "tailscale0";
      description = ''
        Interface carrying cluster traffic. The cluster ports are opened on
        this interface only.
      '';
    };

    containerd = mkOption {
      type = types.enum [
        "embedded"
        "external"
      ];
      default = "embedded";
      description = ''
        `embedded` uses the containerd K3s ships. `external` runs the host's
        containerd and points K3s at it, so the runtime outlives a K3s
        restart.
      '';
    };
  };

  config = mkMerge [
    (mkIf (config.keystone.os.enable && cfg.enable) (mkMerge [
      {
        assertions = [
          {
            assertion = cfg.role == "server" || cfg.serverHost != null;
            message = "keystone.os.k3s.serverHost MUST name the server a K3s agent joins.";
          }
        ];

        services.k3s = {
          enable = true;
          inherit (cfg) role tokenFile;
          extraFlags = [
            "--node-ip=${cfg.nodeAddress}"
            "--flannel-iface=${cfg.interface}"
          ];
        };

        networking.firewall.interfaces.${cfg.interface} = {
          allowedTCPPorts = [ 10250 ]; # kubelet API
          allowedUDPPorts = [ 8472 ]; # flannel VXLAN
        };
      }

      (mkIf config.services.tailscale.enable {
        systemd.services.k3s = {
          after = [ "tailscaled.service" ];
          wants = [ "tailscaled.service" ];
        };
      })

      (mkIf (cfg.role == "server") {
        services.k3s.extraFlags = [
          # The admin kubeconfig is a client certificate Kubernetes cannot
          # revoke before it expires, so it stays readable by root alone.
          "--write-kubeconfig-mode=0600"
          "--tls-san=${cfg.nodeAddress}"
        ];
        # Pods reach the API server through the node address, over the bridge.
        networking.firewall.interfaces = lib.genAttrs [ cfg.interface "cni0" ] (_: {
          allowedTCPPorts = [ 6443 ];
        });
      })

      (mkIf (cfg.role == "agent" && cfg.serverHost != null) {
        services.k3s.serverAddr = "https://${addressOf cfg.serverHost}:6443";
      })

      (mkIf (cfg.containerd == "external") {
        virtualisation.containerd = {
          enable = true;
          settings = {
            # containerd 2.4 loses the CRI snapshotter when it migrates a
            # version 2 config. Write the current schema and drop the legacy
            # CRI defaults nixpkgs sets.
            version = lib.mkForce 4;
            plugins."io.containerd.grpc.v1.cri" = lib.mkForce { };
            plugins."io.containerd.cri.v1.runtime".cni = {
              bin_dirs = [ "${cniPlugins}/bin" ];
              conf_dir = "/var/lib/rancher/k3s/agent/etc/cni/net.d/";
            };
          };
        };

        services.k3s.extraFlags = [ "--container-runtime-endpoint=/run/containerd/containerd.sock" ];

        # systemd stops units in reverse order, so containerd stays up until
        # K3s and the kubelet have stopped. `requires` also restarts K3s when
        # containerd restarts.
        systemd.services.k3s = {
          after = [ "containerd.service" ];
          requires = [ "containerd.service" ];
        };
      })

      (mkIf zfsStorage {
        # containerd's ZFS snapshotter needs a dataset of its own, mounted on
        # its state directory.
        keystone.os.storage.zfs.datasets.${snapshots.dataset} = {
          class = "cache";
          role = "service";
          mountpoint = "${snapshots.root}/io.containerd.snapshotter.v1.zfs";
          properties.compression = "lz4";
        };
      })

      (mkIf (zfsStorage && cfg.containerd == "external") {
        # The CRI snapshotter setting does not reach the transfer service that
        # pulls images. Without a matching unpack target, pulls fail on ZFS.
        virtualisation.containerd.settings.plugins."io.containerd.transfer.v1.local".unpack_config = [
          {
            platform = "linux/${pkgs.stdenv.hostPlatform.go.GOARCH}";
            snapshotter = "zfs";
            differ = "walking";
          }
        ];
        systemd.services.containerd = {
          path = [ zfs ];
          after = [ "keystone-zfs-datasets.service" ];
          requires = [ "keystone-zfs-datasets.service" ];
        };
      })
    ]))

    # ZFS policy for any K3s node with a ZFS root.
    (mkIf (k3s.enable && zfsRoot) (mkMerge [
      {
        systemd.services.k3s.path = [ zfs ];
        assertions = [
          {
            assertion = lib.all (flag: flag == "--snapshotter=zfs") snapshotterFlags;
            message = "K3s nodes with ZFS roots must use the ZFS snapshotter.";
          }
        ];
      }
      (mkIf external {
        virtualisation.containerd.settings.plugins."io.containerd.cri.v1.images".snapshotter = "zfs";
      })
      (mkIf (!external) {
        services.k3s.extraFlags = [ "--snapshotter=zfs" ];
        systemd.services.k3s = {
          after = [ "keystone-zfs-datasets.service" ];
          requires = [ "keystone-zfs-datasets.service" ];
        };
      })
    ]))
  ];
}
