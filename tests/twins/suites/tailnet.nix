# Role-based Headscale + Tailscale enrollment and mesh verification suite.
{
  headscaleUser ? "twin",
  joinOrder ? null,
}:
{
  name = "tailnet";
  requires = [ "coordinator" ];
  testScript =
    {
      fleetContext,
      nodes,
      lib,
      ...
    }:
    let
      order =
        if joinOrder != null then
          joinOrder
        else
          lib.concatMap (r: fleetContext.nodesByRole.${r} or [ ]) [
            "server"
            "offsite"
            "workstation"
            "client"
            "coordinator"
          ];
      upFlags = lib.genAttrs order (
        n: lib.escapeShellArgs (nodes.${n}.services.tailscale.extraUpFlags or [ ])
      );
      expectedIPs = lib.genAttrs order (
        n:
        let
          hostCfg = nodes.${n};
          hostName = hostCfg.networking.hostName;
        in
        hostCfg.keystone.hosts.${hostName}.tailscaleIP or null
      );
    in
    ''
      coordinator_name = KS_ROLE_HOSTS["coordinator"][0]
      coordinator = KS_HOSTS[coordinator_name]
      headscale_user = ${builtins.toJSON headscaleUser}
      q_user = shlex.quote(headscale_user)
      join_order: list[str] = json.loads(${builtins.toJSON (builtins.toJSON order)})
      up_flags: dict[str, str] = json.loads(${builtins.toJSON (builtins.toJSON upFlags)})
      expected_ips: dict[str, str | None] = json.loads(${builtins.toJSON (builtins.toJSON expectedIPs)})
      assigned_ips: dict[str, str] = {}

      with ks_phase("headscale_ready", role="coordinator"):
          coordinator.wait_for_unit("headscale.service")
          coordinator.wait_for_open_port(443)
          coordinator.succeed(f"headscale users create {q_user}")

      with ks_phase("tailnet_join"):
          for node_name in join_order:
              host = KS_HOSTS[node_name]
              role = KS_FLEET["nodes"][node_name]["role"]
              with ks_phase("tailnet_enroll", role=role, node=node_name):
                  host.wait_for_unit("tailscaled.service")
                  flags = up_flags[node_name]
                  host.succeed(f"tailscale up --reset {flags} >/tmp/tailscale-up.log 2>&1 &")
                  url = host.wait_until_succeeds(
                      "tailscale status --json | grep -o '\"AuthURL\": *\"[^\"]\\+\"' | cut -d'\"' -f4",
                      timeout=60,
                  ).strip()
                  auth_id = shlex.quote(url.rsplit("/", 1)[1])
                  coordinator.succeed(
                      f"headscale auth register --auth-id {auth_id} --user {q_user}"
                  )
                  expected = expected_ips.get(node_name)
                  if expected:
                      host.wait_until_succeeds(f"tailscale ip -4 | grep -Fx {shlex.quote(expected)}", timeout=60)
                      assigned_ips[node_name] = expected
                  else:
                      ip = host.wait_until_succeeds("tailscale ip -4 | grep -E '^100\\.'", timeout=60).strip()
                      assigned_ips[node_name] = ip

      for server_name in KS_ROLE_HOSTS.get("server", []):
          KS_HOSTS[server_name].succeed(
              "tailscale status --self --peers=false --json | grep -F '\"tag:server\"'"
          )
      for client_name in KS_ROLE_HOSTS.get("client", []):
          KS_HOSTS[client_name].fail(
              "tailscale status --self --peers=false --json | grep -F '\"tag:server\"'"
          )

      with ks_phase("tailnet_mesh"):
          for node_name in join_order:
              host = KS_HOSTS[node_name]
              for peer_name, peer_ip in assigned_ips.items():
                  if peer_name != node_name:
                      host.wait_until_succeeds(f"tailscale ping --c 1 {shlex.quote(peer_ip)}", timeout=60)

      KS_TAILNET_IPS.update(assigned_ips)
    '';
}
