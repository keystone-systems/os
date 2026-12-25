{ pkgs }:
pkgs.testers.runNixOSTest {
  # Forgejo runners can run these checks through QEMU software emulation.
  requiredFeatures.kvm = false;
  # Render root-owned store paths inside guests on rootless CI runners.
  defaults.virtualisation.useNixStoreImage = true;
  name = "keystone-remote-administration";
  nodes.machine = { pkgs, ... }: {
    imports = [
      ../modules/os/privileged-approval.nix
      ../modules/os/remote-administration.nix
    ];
    keystone.security.remoteAdministration = {
      enable = true;
      credentials.test = {
        publicKey = null;
        canEnroll = true;
      };
      credentials.mac = {
        publicKey = null;
        canEnroll = true;
        enrollmentTarget = true;
      };
      actions = [ "proof" ];
    };
    keystone.security.privilegedApproval.commands = [
      {
        name = "proof";
        displayName = "Root proof";
        reason = "Test";
        argv = [
          "${pkgs.coreutils}/bin/id"
          "-u"
        ];
      }
    ];
  };
  testScript = ''
    import json
    machine.start()
    machine.wait_for_unit("sshd.service")
    machine.succeed("ssh-keygen -t ed25519 -N \"\" -f /root/device")
    machine.succeed("awk '{print \"localhost \"$1\" \"$2}' /etc/ssh/ssh_host_ed25519_key.pub > /root/known_hosts")
    ssh = "ssh -T -i /root/device -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/root/known_hosts ks-admin-test@localhost"
    machine.fail("echo '{}' | " + ssh + " keystone-admin-v1")
    machine.succeed("cat /root/device.pub | keystone-admin --enroll test")
    def request(payload):
        import shlex
        return json.loads(machine.succeed("printf '%s' " + shlex.quote(json.dumps(payload)) + " | " + ssh + " keystone-admin-v1"))
    assert request({"version":1,"operation":"capabilities"})["result"]["actions"][0]["id"] == "proof"
    result=request({"version":1,"operation":"execute","actionID":"proof","reason":"Test"})
    assert result["result"]["stdout"].strip() == "0"
    machine.fail("echo '{}' | " + ssh + " id")
    machine.succeed("ssh-keygen -t ecdsa -b 256 -N \"\" -f /root/mac")
    info=request({"version":1,"operation":"device-info"})["result"]
    assert info["canEnroll"] and info["availableSlots"] == ["mac"]
    public_key=" ".join(machine.succeed("cat /root/mac.pub").split()[:2])
    payload=dict(id="a"*32, expires=int(machine.succeed("date +%s"))+600,
      hostPublicKey=info["hostPublicKey"], slot="mac", publicKey=public_key, label="My Mac", scope="host-administration", credentialKind="test-fixture")
    import shlex
    bad=json.dumps({"version":1,"operation":"device-enroll","payload":dict(payload,scope="shell")})
    machine.fail("printf '%s' " + shlex.quote(bad) + " | " + ssh + " keystone-admin-v1")
    result=request({"version":1,"operation":"device-enroll","payload":payload})["result"]
    assert result["username"] == "ks-admin-mac"
    mac_ssh="ssh -T -i /root/mac -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/root/known_hosts ks-admin-mac@localhost"
    machine.succeed("echo '{\"version\":1,\"operation\":\"host-info\"}' | " + mac_ssh + " keystone-admin-v1")
    duplicate=json.dumps({"version":1,"operation":"device-enroll","payload":payload})
    machine.fail("printf '%s' " + shlex.quote(duplicate) + " | " + ssh + " keystone-admin-v1")
    machine.succeed("/run/current-system/activate")
    assert request({"version":1,"operation":"host-info"})["ok"]
    machine.succeed("echo '{\"version\":1,\"operation\":\"device-info\"}' | " + mac_ssh + " keystone-admin-v1")
    machine.succeed("keystone-admin --revoke mac")
    machine.fail("echo '{\"version\":1,\"operation\":\"host-info\"}' | " + mac_ssh + " keystone-admin-v1")
    assert request({"version":1,"operation":"host-info"})["ok"]
    machine.succeed("journalctl -t keystone-admin --no-pager | grep device-enrolled")
    machine.succeed("keystone-admin --revoke test")
    machine.fail("echo '{}' | " + ssh + " keystone-admin-v1")
    machine.succeed("journalctl -t keystone-admin --no-pager | grep action-finish")
  '';
}
