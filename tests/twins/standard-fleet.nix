# Standard fleet twin: the fleet as `ks-config` runs it.
#
#   ocean        server kind       K3s server, the only control plane
#   workstation  workstation kind  K3s agent, joins ocean
#   laptop       laptop kind       no cluster role; a client of the cluster
#   mercury      server kind       Headscale, the tailnet's coordination server
#
# Every node is the `operating-system` module plus the host module `mkHost`
# builds. The hosts join a Headscale tailnet and every cluster connection runs
# over it. The cluster nodes join through `keystone.os.k3s` and boot from a
# Keystone ZFS root (`zfs-root.nix`). Secure Boot and TPM enrollment are off
# because a test VM cannot provide them; the terminal profile is off because it
# does not build here yet. Nix manages the host layer; the workload below is
# scheduled by Kubernetes.
#
# Build: nix build -L .#vmTests.standard-fleet
{
  pkgs,
  lib,
  self,
}:
let
  headscale = import ./headscale.nix { inherit pkgs; };

  # The fleet in the order it joins the tailnet. Headscale hands addresses out
  # in that order, which is what lets the registry state them up front.
  fleet = [
    "ocean"
    "workstation"
    "laptop"
    "mercury"
  ];
  tailnetAddresses = lib.listToAttrs (
    lib.imap1 (index: name: lib.nameValuePair name "100.64.0.${toString index}") fleet
  );

  workloadPort = 8080;
  workloadNodePort = 30080;
  workloadBody = "standard-fleet-twin";
  sandboxImage = "twin.local/pause:local";

  # A real fleet keeps the join token in a sops secret.
  clusterToken = pkgs.writeText "standard-fleet-twin-k3s-token" "standard-fleet-twin";

  admin = {
    fullName = "Twin Admin";
    email = "admin@example.com";
    initialPassword = "twin";
    # A gap, not a VM limit: the terminal profile's yazi and codex packages
    # do not build against the nixpkgs this repository pins.
    terminal.enable = false;
  };

  # Host kinds keep their own storage type, as `mkServer`, `mkWorkstation` and
  # `mkLaptop` choose it; the disk layout itself is not applied to a test VM.
  kindStorage = {
    server = "zfs";
    workstation = "zfs";
    laptop = "lvm";
  };

  mkTwinHost =
    {
      hostname,
      hostKind,
      memorySize,
      storage ? kindStorage.${hostKind},
    }:
    {
      imports = [
        headscale.trust
        self.nixosModules.operating-system
        (self.lib.mkHostModule {
          inherit hostname hostKind admin;
          users = { };
          # The disk layout is the installer's work. Cluster nodes get
          # their pool from `zfs-root.nix` instead.
          storage = {
            type = storage;
            enable = false;
          };
          secureBoot.enable = false;
          tpm.enable = false;
        })
      ]
      ++ lib.optional (hostKind == "server") self.nixosModules.server
      ++ lib.optional (storage == "zfs") ./zfs-root.nix;

      # The registry a real fleet reads: each node's tailnet address.
      keystone.hosts = lib.mapAttrs (name: tailscaleIP: {
        inherit tailscaleIP;
        hostname = name;
        role = if name == "ocean" then "server" else "client";
        baremetal = false;
      }) tailnetAddresses;

      keystone.os.tailscale = {
        enable = true;
        inherit (headscale) loginServer;
      };

      virtualisation = {
        inherit memorySize;
        cores = 2;
        # Preloaded container images do not fit the default test disk.
        diskSize = 8192;
      };
    };

  workloadImage = pkgs.dockerTools.buildImage {
    name = "twin.local/hello";
    tag = "local";
    copyToRoot = pkgs.buildEnv {
      name = "standard-fleet-twin-workload";
      paths = [
        pkgs.busybox
        (pkgs.writeTextDir "www/index.html" "${workloadBody}\n")
      ];
    };
    config.Cmd = [
      "/bin/httpd"
      "-f"
      "-p"
      (toString workloadPort)
      "-h"
      "/www"
    ];
  };

  workload = pkgs.writeText "standard-fleet-twin-workload.yaml" ''
    apiVersion: v1
    kind: Pod
    metadata:
      name: hello
      labels:
        app: hello
    spec:
      nodeSelector:
        kubernetes.io/hostname: workstation
      tolerations:
        - key: workstation
          operator: Equal
          value: "true"
          effect: NoSchedule
      containers:
        - name: hello
          image: twin.local/hello:local
          imagePullPolicy: Never
          ports:
            - containerPort: ${toString workloadPort}
          readinessProbe:
            httpGet:
              path: /
              port: ${toString workloadPort}
    ---
    apiVersion: v1
    kind: Service
    metadata:
      name: hello
    spec:
      type: NodePort
      selector:
        app: hello
      ports:
        - port: ${toString workloadPort}
          targetPort: ${toString workloadPort}
          nodePort: ${toString workloadNodePort}
  '';
in
pkgs.testers.runNixOSTest {
  name = "standard-fleet-twin";

  # The host module applies the Keystone overlay, as it does on a real host.
  node.pkgsReadOnly = false;

  nodes = {
    ocean =
      { config, pkgs, ... }:
      {
        imports = [
          (mkTwinHost {
            hostname = "ocean";
            hostKind = "server";
            memorySize = 4096;
          })
        ];

        keystone.os.k3s = {
          enable = true;
          role = "server";
          tokenFile = clusterToken;
          # Ocean keeps its container runtime outside K3s.
          containerd = "external";
        };
        services.k3s.extraFlags = [
          "--disable=traefik"
          "--disable=local-storage"
        ];

        # The sandbox has no registry to pull from, and K3s preloads images
        # only into its own containerd.
        systemd.services.twin-preload-images = {
          description = "Load the K3s system images into the host containerd";
          requiredBy = [ "k3s.service" ];
          before = [ "k3s.service" ];
          after = [ "containerd.service" ];
          requires = [ "containerd.service" ];
          path = [ pkgs.containerd ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          script = ''
            ctr() { command ctr --namespace k8s.io "$@"; }
            ctr images import --snapshotter zfs ${config.services.k3s.package.airgap-images}
            ctr images tag --force "$(ctr images ls -q | grep -m1 /mirrored-pause:)" ${sandboxImage}
          '';
        };
        # The host containerd would pull its default sandbox image.
        virtualisation.containerd.settings.plugins."io.containerd.cri.v1.images".pinned_images.sandbox =
          sandboxImage;

        environment.systemPackages = [ pkgs.kubectl ];
        systemd.tmpfiles.rules = [
          "d /root/.kube 0700 root root -"
          "L+ /root/.kube/config - - - - /etc/rancher/k3s/k3s.yaml"
        ];
      };

    workstation =
      { config, ... }:
      {
        imports = [
          (mkTwinHost {
            hostname = "workstation";
            hostKind = "workstation";
            memorySize = 3072;
          })
        ];

        keystone.os.k3s = {
          enable = true;
          role = "agent";
          serverHost = "ocean";
          tokenFile = clusterToken;
        };
        services.k3s = {
          images = [
            config.services.k3s.package.airgap-images
            workloadImage
          ];
          extraFlags = [
            "--kubelet-arg=fail-swap-on=false"
            # Only workloads that ask for the workstation land on it.
            "--node-taint=workstation=true:NoSchedule"
          ];
        };
      };

    laptop =
      { pkgs, ... }:
      {
        imports = [
          (mkTwinHost {
            hostname = "laptop";
            hostKind = "laptop";
            memorySize = 2048;
          })
        ];

        environment.systemPackages = [
          pkgs.kubectl
          pkgs.curl
        ];
      };

    # The coordination server. It is a member of its own tailnet, as Mercury is.
    mercury = {
      imports = [
        (mkTwinHost {
          hostname = "mercury";
          hostKind = "server";
          memorySize = 1024;
          storage = "lvm";
        })
        self.nixosModules.headscale-acl
        headscale.server
      ];
    };
  };

  testScript =
    { nodes, ... }:
    let
      upFlags = name: lib.escapeShellArgs nodes.${name}.services.tailscale.extraUpFlags;
    in
    ''
      import base64

      addresses = ${builtins.toJSON tailnetAddresses}
      up_flags = ${builtins.toJSON (lib.genAttrs fleet upFlags)}
      hosts = {"ocean": ocean, "workstation": workstation, "laptop": laptop, "mercury": mercury}

      start_all()

      with subtest("every host boots"):
          for name, host in hosts.items():
              host.wait_for_unit("multi-user.target")
              assert host.succeed("hostname").strip() == name

      with subtest("every host joins the tailnet"):
          mercury.wait_for_unit("headscale.service")
          mercury.wait_for_open_port(443)
          mercury.succeed("headscale users create ${headscale.user}")
          # A host asks to join and its owner approves it on the coordination
          # server, as on a real fleet. One at a time: the registry states the
          # addresses in join order.
          for name, host in hosts.items():
              host.wait_for_unit("tailscaled.service")
              host.succeed(f"tailscale up {up_flags[name]} >/tmp/tailscale-up.log 2>&1 &")
              url = host.wait_until_succeeds(
                  "tailscale status --json | grep -o '\"AuthURL\": *\"[^\"]\\+\"' | cut -d'\"' -f4",
                  timeout=60,
              ).strip()
              mercury.succeed(
                  f"headscale auth register --auth-id {url.rsplit('/', 1)[1]} --user ${headscale.user}"
              )
              host.wait_until_succeeds(f"tailscale ip -4 | grep -Fx {addresses[name]}", timeout=60)
          # The Tailscale module advertises the tag of a server-role host.
          ocean.succeed("tailscale status --json | grep -F '\"tag:server\"'")
          laptop.fail("tailscale status --self --peers=false --json | grep -F '\"tag:server\"'")
          for name, host in hosts.items():
              for peer in addresses:
                  if peer != name:
                      host.wait_until_succeeds(f"tailscale ping --c 1 {addresses[peer]}", timeout=60)

      with subtest("ocean and workstation form the cluster"):
          ocean.wait_for_unit("k3s.service")
          workstation.wait_for_unit("k3s.service")
          ocean.wait_until_succeeds("kubectl get node workstation", timeout=300)
          ocean.succeed(
              "kubectl wait --timeout=300s --for=condition=Ready node/ocean node/workstation"
          )
          roles = ocean.succeed(
              "kubectl get nodes -l node-role.kubernetes.io/control-plane -o name"
          ).split()
          assert roles == ["node/ocean"], roles
          assert len(ocean.succeed("kubectl get nodes -o name").split()) == 2
          ocean.wait_until_succeeds("kubectl get serviceaccount default", timeout=120)

      with subtest("ocean runs pods on the host containerd"):
          ocean.succeed(
              "kubectl -n kube-system wait --timeout=300s --for=condition=Ready pod -l k8s-app=kube-dns"
          )
          node = ocean.succeed(
              "kubectl -n kube-system get pod -l k8s-app=kube-dns -o jsonpath='{.items[*].spec.nodeName}'"
          )
          assert node == "ocean", node
          ocean.succeed("k3s crictl ps --name coredns | grep -w coredns")
          ocean.fail("test -e /run/k3s/containerd/containerd.sock")

      with subtest("cluster nodes boot from a Keystone ZFS root"):
          for node in (ocean, workstation):
              for mountpoint, dataset in (("/", "rpool/crypt/system"), ("/var", "rpool/crypt/system/var")):
                  source = node.succeed(f"findmnt -n -o SOURCE,FSTYPE {mountpoint}").split()
                  assert source == [dataset, "zfs"], source
              node.succeed("zpool status -x rpool | grep -Fx \"pool 'rpool' is healthy\"")
          assert laptop.succeed("findmnt -n -o FSTYPE /").strip() != "zfs"

      with subtest("a workload scheduled by Kubernetes runs on the workstation"):
          ocean.succeed("kubectl apply -f ${workload}")
          ocean.succeed("kubectl wait --timeout=300s --for=condition=Ready pod/hello")
          node = ocean.succeed("kubectl get pod hello -o jsonpath='{.spec.nodeName}'")
          assert node == "workstation", node
          workstation.succeed("k3s crictl ps --name hello | grep -w hello")

      with subtest("container images are ZFS snapshots"):
          # Ocean runs the host's containerd, the workstation K3s's own.
          ocean.succeed("systemctl is-active containerd.service")
          workstation.fail("systemctl cat containerd.service")
          snapshotters = {
              ocean: ("rpool/crypt/containerd", "/var/lib/containerd"),
              workstation: ("rpool/crypt/k3s-snapshots", "/var/lib/rancher/k3s/agent/containerd"),
          }
          for node, (dataset, root) in snapshotters.items():
              mounted = node.succeed(f"findmnt -n -o SOURCE {root}/io.containerd.snapshotter.v1.zfs")
              assert mounted.strip() == dataset, mounted
              node.wait_until_succeeds(f"zfs list -H -o name -r -d 1 {dataset} | grep -F {dataset}/")
              # No image layer may fall back to the native overlay snapshotter.
              node.fail(f"find {root}/io.containerd.snapshotter.v1.overlayfs/snapshots -mindepth 1 | grep .")

      with subtest("the laptop is not a cluster node"):
          laptop.fail("systemctl cat k3s.service")
          laptop.fail("systemctl list-unit-files 'k3s*' --no-legend | grep .")
          laptop.fail("pgrep -x k3s")
          ocean.fail("kubectl get node laptop")

      with subtest("the cluster is reachable only over the tailnet"):
          lan = "${nodes.ocean.networking.primaryIPAddress}"
          laptop.succeed(f"ping -c 1 -W 2 {lan}")
          laptop.fail(f"curl --insecure --silent --max-time 3 https://{lan}:6443/readyz")
          for node in (ocean, workstation):
              node.succeed("ip -d link show flannel.1 | grep -w 'dev tailscale0'")

      with subtest("the laptop reaches the cluster API"):
          kubeconfig = ocean.succeed("cat /etc/rancher/k3s/k3s.yaml").replace(
              "127.0.0.1", addresses["ocean"]
          )
          encoded = base64.b64encode(kubeconfig.encode()).decode()
          laptop.succeed(
              "install -d -m 0700 /root/.kube && "
              f"echo {encoded} | base64 -d > /root/.kube/config && "
              "chmod 0600 /root/.kube/config"
          )
          listed = laptop.succeed("kubectl get nodes --no-headers")
          for name in ("ocean", "workstation"):
              status = [line.split()[1] for line in listed.splitlines() if line.split()[0] == name]
              assert status == ["Ready"], listed
          assert laptop.succeed("kubectl get --raw /readyz").strip() == "ok"

      with subtest("the laptop reaches the workload through either node"):
          for name in ("workstation", "ocean"):
              body = laptop.wait_until_succeeds(
                  f"curl --fail --silent --max-time 5 http://{addresses[name]}:${toString workloadNodePort}/",
                  timeout=120,
              )
              assert body.strip() == "${workloadBody}", body
    '';
}
