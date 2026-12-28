{
  mode ? "boot",
  pkgs ? import <nixpkgs> { },
}:
pkgs.testers.runNixOSTest {
  # Forgejo runners can run these checks through QEMU software emulation.
  requiredFeatures.kvm = false;
  # Render root-owned store paths inside guests on rootless CI runners.
  defaults.virtualisation.useNixStoreImage = true;
  name = "operator-fleet-${mode}";
  nodes.machine = { ... }: {
    imports = [ ../../modules/os/operator-fleet.nix ];
    users.users.operator.isNormalUser = true;
    users.users.other.isNormalUser = true;
    keystone.security.operatorFleet = {
      enable = true;
      user = "operator";
      fleet = "test/fleet";
      inherit mode;
      serviceHandler = pkgs.lib.mkIf (mode == "switch") (
        pkgs.writeShellScript "test-services" ''
          set -eu
          ${pkgs.jq}/bin/jq -e '.components==["example"] and .bundle==["payload"]' >/dev/null
          if [[ "$1" == apply ]]; then
            if [[ -e /etc/operator-candidate ]]; then
              echo applied >/run/approved-service
            else
              echo applied >/run/service-only
            fi
          fi
        ''
      );
      # Invalid placeholder. The VM must reject every signature.
      publicKeys = [ "sk-ssh-ed25519@openssh.com AAAA" ];
    };
    system.nixos.label = pkgs.lib.mkOverride 40 "1-test";
    system.configurationRevision = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    specialisation.candidate.configuration.environment.etc."operator-candidate".text = "yes";
    specialisation.candidate.configuration.systemd = pkgs.lib.mkIf (mode == "switch") {
      sockets.ks-operator-fleet.enable = pkgs.lib.mkForce false;
      services."ks-operator-fleet@".enable = pkgs.lib.mkForce false;
    };
    system.switch.enable = pkgs.lib.mkForce true;
    virtualisation.writableStore = true;
    nix.settings.experimental-features = [ "nix-command" ];
    environment.systemPackages = [
      pkgs.jq
      pkgs.openssh
      pkgs.nodejs
      pkgs.python3
    ];
    virtualisation.memorySize = 2048;
  };
  testScript = ''
    import json

    def probe_heartbeat():
        raw = machine.succeed(
            "PYTHONPATH=${../../packages/ks} python3 -c "
            "'import json; from ks_cli.heartbeat import probe_local; "
            "print(json.dumps(probe_local(host=\"machine\", region=\"home\", mode=\"${mode}\").to_dict()))'"
        )
        return json.loads(raw)

    machine.wait_for_unit("ks-operator-fleet.socket")
    machine.succeed("test -e /run/booted-system || ln -s /run/current-system /run/booted-system")

    before = probe_heartbeat()
    assert before["reachable"] is True, before
    assert before["services_active"] and before["services_active"] > 0, before
    assert before["current_system"], before
    assert before["current_revision"] == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", before
    assert before["cpu_temp_c"] is None, before

    machine.fail("""echo '{"op":"status"}' | su - other -c 'ks-operator-fleet request'""")
    machine.succeed("""echo '{"op":"status"}' | su - operator -c 'ks-operator-fleet request' | jq -e '.name=="machine" and .mode=="${mode}"'""")
    machine.succeed("""echo '{"op":"prepare"}' | su - operator -c 'ks-operator-fleet request' | jq -e '.nonce | length==64'""")
    machine.fail("""echo '{"op":"apply","message":"{}","signature":"bad"}' | su - operator -c 'ks-operator-fleet request'""")
    machine.succeed("test -s /var/lib/ks-operator-fleet/pending")
    machine.fail("su - operator -c 'cat /var/lib/ks-operator-fleet/pending'")
    machine.succeed("bash ${./operator-fixture.sh} ${../../modules/os/scripts}/operator-fleet.mjs")
    if "${mode}" == "switch":
        machine.wait_until_succeeds("test -e /run/approved-service", timeout=60)
    machine.wait_until_succeeds("journalctl -b -u ks-fleet-activate.service --no-pager | grep 'Deactivated successfully'", timeout=90)
    machine.succeed("test -e /nix/var/nix/profiles/system/etc/operator-candidate")

    after = probe_heartbeat()
    assert after["staged_system"] != before["staged_system"], (before, after)
    if "${mode}" == "boot":
        machine.fail("test -e /etc/operator-candidate")
        assert after["current_system"] == before["current_system"], (before, after)
    else:
        machine.succeed("test -e /etc/operator-candidate")
        machine.fail("systemctl is-active ks-operator-fleet.socket")
        assert after["current_system"] == after["staged_system"], (before, after)
  '';
}
