# Role-based K3s cluster, ZFS containerd snapshotter, tailnet-only API, and
# cross-node workload scheduling suite.
{
  workloadPort ? 8080,
  workloadNodePort ? 30080,
  workloadBody ? "standard-fleet-twin",
  sandboxImage ? "twin.local/pause:local",
}:
{
  name = "k3s-cluster";
  requires = [
    "server"
    "workstation"
  ];
  requiresSuites = [ "tailnet" ];
  nodeModules =
    {
      spec,
      pkgs,
      ...
    }:
    let
      workloadImage = pkgs.dockerTools.buildImage {
        name = "twin.local/hello";
        tag = "local";
        copyToRoot = pkgs.buildEnv {
          name = "fleet-twin-workload";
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
    in
    if spec.role == "server" then
      [
        (
          { config, ... }:
          {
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
            virtualisation.containerd.settings.plugins."io.containerd.cri.v1.images".pinned_images.sandbox =
              sandboxImage;
            environment.systemPackages = [ pkgs.kubectl ];
            systemd.tmpfiles.rules = [
              "d /root/.kube 0700 root root -"
              "L+ /root/.kube/config - - - - /etc/rancher/k3s/k3s.yaml"
            ];
          }
        )
      ]
    else if spec.role == "workstation" then
      [
        (
          { config, ... }:
          {
            services.k3s.images = [
              config.services.k3s.package.airgap-images
              workloadImage
            ];
          }
        )
      ]
    else if spec.role == "client" then
      [
        {
          environment.systemPackages = [
            pkgs.kubectl
            pkgs.curl
          ];
        }
      ]
    else
      [ ];

  testScript =
    {
      fleetContext,
      pkgs,
      ...
    }:
    let
      serverName = builtins.head fleetContext.nodesByRole.server;
      workstationName = builtins.head fleetContext.nodesByRole.workstation;
      workstationHost = fleetContext.nodes.${workstationName}.hostname;
      workloadManifest = pkgs.writeText "fleet-twin-workload.yaml" ''
        apiVersion: v1
        kind: Pod
        metadata:
          name: hello
          labels:
            app: hello
        spec:
          nodeSelector:
            kubernetes.io/hostname: ${workstationHost}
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
    ''
      import base64

      server_name = ${builtins.toJSON serverName}
      workstation_name = ${builtins.toJSON workstationName}
      server = KS_HOSTS[server_name]
      agent = KS_HOSTS[workstation_name]
      server_hostname = KS_FLEET["nodes"][server_name]["hostname"]
      agent_hostname = KS_FLEET["nodes"][workstation_name]["hostname"]

      with ks_phase("k3s_ready"):
          server.wait_for_unit("k3s.service")
          agent.wait_for_unit("k3s.service")
          server.wait_until_succeeds(f"kubectl get node {agent_hostname}", timeout=300)
          server.succeed(
              f"kubectl wait --timeout=300s --for=condition=Ready node/{server_hostname} node/{agent_hostname}"
          )
          roles = server.succeed(
              "kubectl get nodes -l node-role.kubernetes.io/control-plane -o name"
          ).split()
          assert roles == [f"node/{server_hostname}"], roles
          assert len(server.succeed("kubectl get nodes -o name").split()) == 2
          server.wait_until_succeeds("kubectl get serviceaccount default", timeout=120)

      with ks_phase("k3s_host_containerd", role="server"):
          server.succeed(
              "kubectl -n kube-system wait --timeout=300s --for=condition=Ready pod -l k8s-app=kube-dns"
          )
          dns_node = server.succeed(
              "kubectl -n kube-system get pod -l k8s-app=kube-dns -o jsonpath='{.items[*].spec.nodeName}'"
          )
          assert dns_node == server_hostname, dns_node
          server.succeed("k3s crictl ps --name coredns | grep -w coredns")
          server.fail("test -e /run/k3s/containerd/containerd.sock")

      with ks_phase("k3s_workload"):
          server.succeed("kubectl apply -f ${workloadManifest}")
          server.succeed("kubectl wait --timeout=300s --for=condition=Ready pod/hello")
          pod_node = server.succeed("kubectl get pod hello -o jsonpath='{.spec.nodeName}'")
          assert pod_node == agent_hostname, pod_node
          agent.succeed("k3s crictl ps --name hello | grep -w hello")

      with ks_phase("k3s_zfs_snapshotter"):
          server.succeed("systemctl is-active containerd.service")
          agent.fail("systemctl cat containerd.service")
          snapshotters = {
              server: ("rpool/crypt/containerd", "/var/lib/containerd"),
              agent: ("rpool/crypt/k3s-snapshots", "/var/lib/rancher/k3s/agent/containerd"),
          }
          for node, (dataset, root) in snapshotters.items():
              mounted = node.succeed(f"findmnt -n -o SOURCE {root}/io.containerd.snapshotter.v1.zfs")
              assert mounted.strip() == dataset, mounted
              node.wait_until_succeeds(f"zfs list -H -o name -r -d 1 {dataset} | grep -F {dataset}/")
              node.fail(f"find {root}/io.containerd.snapshotter.v1.overlayfs/snapshots -mindepth 1 | grep .")

      clients = KS_ROLE_HOSTS.get("client", [])
      if clients:
          client_name = clients[0]
          client = KS_HOSTS[client_name]
          client_hostname = KS_FLEET["nodes"][client_name]["hostname"]

          client.fail("systemctl cat k3s.service")
          client.fail("systemctl list-unit-files 'k3s*' --no-legend | grep .")
          client.fail("pgrep -x k3s")
          server.fail(f"kubectl get node {client_hostname}")

          server_lan = KS_FLEET["nodes"][server_name]["ip"]
          client.succeed(f"ping -c 1 -W 2 {server_lan}")
          client.fail(f"curl --insecure --silent --max-time 3 https://{server_lan}:6443/readyz")
          for node in (server, agent):
              node.succeed("ip -d link show flannel.1 | grep -w 'dev tailscale0'")

          server_ts_ip = KS_TAILNET_IPS[server_name]
          agent_ts_ip = KS_TAILNET_IPS[workstation_name]
          kubeconfig = server.succeed("cat /etc/rancher/k3s/k3s.yaml").replace(
              "127.0.0.1", server_ts_ip
          )
          encoded = base64.b64encode(kubeconfig.encode()).decode()
          client.succeed(
              "install -d -m 0700 /root/.kube && "
              f"echo {encoded} | base64 -d > /root/.kube/config && "
              "chmod 0600 /root/.kube/config"
          )
          listed = client.succeed("kubectl get nodes --no-headers")
          for expected_host in (server_hostname, agent_hostname):
              status = [line.split()[1] for line in listed.splitlines() if line.split()[0] == expected_host]
              assert status == ["Ready"], listed
          assert client.succeed("kubectl get --raw /readyz").strip() == "ok"

          for target_ip in (agent_ts_ip, server_ts_ip):
              body = client.wait_until_succeeds(
                  f"curl --fail --silent --max-time 5 http://{target_ip}:${toString workloadNodePort}/",
                  timeout=120,
              )
              assert body.strip() == ${builtins.toJSON workloadBody}, body
    '';
}
