{ pkgs }:
pkgs.testers.runNixOSTest {
  name = "keystone-unified-ssh-installer";
  nodes.machine = { pkgs, ... }: {
    imports = [ ../modules/installer-ssh.nix ];
    config = {
      keystone.installer.bootstrapPassword = "disposable-vm-fixture-only";
      keystone.installer.remote = {
        enable = true;
        live = true;
        experimental = true;
      };
      environment.systemPackages = [
        pkgs.openssh
        pkgs.sshpass
        pkgs.jq
        pkgs.openssl
      ];
      virtualisation.memorySize = 2048;
    };
  };
  testScript = ''
    import json, shlex
    machine.start()
    machine.wait_for_unit("sshd.service")
    machine.succeed("ssh-keygen -t ed25519 -N \"\" -f /root/owner")
    machine.succeed("ssh-keygen -t ed25519 -N \"\" -f /root/other")
    machine.succeed("awk '{print \"localhost \"$1\" \"$2}' /var/lib/keystone-onboard/ssh_host_ed25519_key.pub > /root/known_hosts")
    options = " -T -o ConnectTimeout=3 -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/root/known_hosts "
    bootstrap = "sshpass -p disposable-vm-fixture-only ssh" + options + "-o PreferredAuthentications=password ks-bootstrap@localhost"
    owner = "ssh -i /root/owner -o BatchMode=yes" + options + "ks-admin-owner@localhost"
    def command(client, operation, payload={}):
        request=json.dumps(dict(version=1, operation="installer-"+operation,payload=payload))
        return "printf '%s' " + shlex.quote(request) + " | " + client + " keystone-admin-v1"
    def request(client, operation, payload={}):
        return json.loads(machine.succeed(command(client,operation,payload)))
    identity=request(bootstrap,'identity')['result']
    assert not identity['claimed']
    machine.fail("echo '{}' | " + bootstrap + " id")
    machine.fail(command(bootstrap,'disks'))
    key=machine.succeed("cat /root/owner.pub").strip()
    other=machine.succeed("cat /root/other.pub").strip()
    assert not request(bootstrap,'claim',dict(publicKey=key,kind='ssh'))['result']['claimed']
    assert not request(bootstrap,'claim',dict(publicKey=key,kind='ssh'))['result']['claimed']
    machine.fail(command(bootstrap,'claim',dict(publicKey=other,kind='ssh')))
    machine.fail(command(owner,'disks'))
    request(owner,'verify-owner')
    machine.wait_until_succeeds(command(owner,'verify-owner') + " | jq -e '.result.bootstrapClosed == true'")
    machine.fail(command(bootstrap,'identity'))
    machine.fail("echo '{}' | " + owner + " id")
    assert request(owner,'identity')['result']['hostID']==identity['hostID']
    kit=request(owner,'recovery-kit')['result']
    assert kit['format']==2 and len(kit['diskUnlock'])==64
    assert kit['adminPrivateKey']
    machine.fail(command(owner,'install',dict(planID='made-up',confirmation='ERASE',recoveryAcknowledged=True)))
    # The exported recovery key really authenticates through OpenSSH.
    machine.succeed("jq -r .recoveryPrivate /var/lib/keystone-onboard/state.json | base64 -d > /root/recovery.der")
    machine.succeed("openssl pkcs8 -inform DER -in /root/recovery.der -nocrypt -out /root/recovery.pem && chmod 600 /root/recovery.pem")
    recovery="ssh -i /root/recovery.pem -o BatchMode=yes" + options + "ks-admin-recovery@localhost"
    assert request(recovery,'identity')['result']['hostID']==identity['hostID']
    request(recovery,'recover',dict(publicKey=other,kind='ssh'))
    machine.fail(command(owner,'verify-owner'))
    replacement="ssh -i /root/other -o BatchMode=yes" + options + "ks-admin-owner@localhost"
    assert request(replacement,'verify-owner')['result']['claimed']
    machine.succeed("journalctl -t keystone-admin -t keystone-installer --no-pager | grep installer-")
    machine.fail("journalctl -t keystone-admin -t keystone-installer --no-pager | grep -F \"$(jq -r .diskUnlock /var/lib/keystone-onboard/state.json)\"")
  '';
}
