# Role-agnostic boot & systemd-analyze telemetry suite.
{
  name = "boot";
  requires = [ ];
  testScript =
    { ... }:
    ''
      with ks_phase("vm_start"):
          start_all()

      with ks_phase("userspace"):
          for node_name, host in KS_HOSTS.items():
              role = KS_FLEET["nodes"][node_name]["role"]
              with ks_phase("boot_node", role=role, node=node_name):
                  host.wait_for_unit("multi-user.target")
                  expected_hostname = KS_FLEET["nodes"][node_name]["hostname"]
                  actual_hostname = host.succeed("hostname").strip()
                  assert actual_hostname == expected_hostname, (
                      f"expected hostname {expected_hostname!r}, got {actual_hostname!r}"
                  )
              ks_collect_guest_boot(node_name, host)
    '';
}
