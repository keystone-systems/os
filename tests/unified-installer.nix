{ pkgs }:
pkgs.testers.runNixOSTest {
  # Forgejo runners can run these checks through QEMU software emulation.
  requiredFeatures.kvm = false;
  # Render root-owned store paths inside guests on rootless CI runners.
  defaults.virtualisation.useNixStoreImage = true;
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
  nodes.legacy = { pkgs, ... }: {
    imports = [ ../modules/installer-ssh.nix ];
    keystone.installer.bootstrapPassword = "disposable-vm-fixture-only";
    keystone.installer.remote = {
      enable = true;
      live = true;
      experimental = true;
      rootBootstrap = true;
    };
    users.users.root.initialPassword = "legacy-root-fixture-only";
    services.openssh.extraConfig = ''
      Match User root
        AuthenticationMethods password
        PasswordAuthentication yes
        PermitRootLogin yes
      Match all
    '';
    environment.systemPackages = [
      pkgs.openssh
      pkgs.sshpass
      pkgs.jq
    ];
    virtualisation.memorySize = 1024;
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
    # Retain a preauthenticated bootstrap transport to test the server gate,
    # independently of the locked password's effect on fresh authentication.
    machine.succeed("sshpass -p disposable-vm-fixture-only ssh" + options + "-NT -M -S /root/bootstrap-control -o PreferredAuthentications=password ks-bootstrap@localhost </dev/null >/tmp/bootstrap-master.log 2>&1 &")
    machine.wait_until_succeeds("ssh -S /root/bootstrap-control -O check ks-bootstrap@localhost",timeout=10)
    stale_bootstrap = "ssh -S /root/bootstrap-control -o ControlMaster=no -o BatchMode=yes" + options + "ks-bootstrap@localhost"
    key=machine.succeed("cat /root/owner.pub").strip()
    other=machine.succeed("cat /root/other.pub").strip()
    assert not request(bootstrap,'claim',dict(publicKey=key,kind='ssh'))['result']['claimed']
    assert not request(bootstrap,'claim',dict(publicKey=key,kind='ssh'))['result']['claimed']
    machine.fail(command(bootstrap,'claim',dict(publicKey=other,kind='ssh')))
    machine.fail(command(owner,'disks'))
    # One authenticated owner connection must survive bootstrap closure.
    machine.succeed("ssh -i /root/owner -o BatchMode=yes" + options + "-fNT -M -S /root/owner-control ks-admin-owner@localhost")
    owner = "ssh -S /root/owner-control -o ControlMaster=no -i /root/owner -o BatchMode=yes" + options + "ks-admin-owner@localhost"
    sshd_pid = machine.succeed("systemctl show sshd.service -p MainPID --value").strip()
    request(owner,'verify-owner')
    machine.wait_until_succeeds(command(owner,'verify-owner') + " | jq -e '.result.bootstrapClosed == true'")
    machine.succeed("ssh -S /root/owner-control -O check ks-admin-owner@localhost")
    assert machine.succeed("systemctl show sshd.service -p MainPID --value").strip()==sshd_pid
    machine.fail("ssh -S /root/bootstrap-control -O check ks-bootstrap@localhost")
    machine.fail(command(stale_bootstrap,'identity'))
    machine.fail(command(stale_bootstrap,'claim',dict(publicKey=other,kind='ssh')))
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
    # Legacy root password mode must also revoke an authenticated idle -N
    # transport, even though it has not opened a PAM/loginctl shell session.
    legacy.start()
    legacy.wait_for_unit("sshd.service")
    legacy.succeed("echo root:legacy-root-fixture-only | chpasswd")
    legacy.succeed("ssh-keygen -t ed25519 -N \"\" -f /root/owner")
    legacy.succeed("awk '{print \"localhost \"$1\" \"$2}' /var/lib/keystone-onboard/ssh_host_ed25519_key.pub > /root/known_hosts")
    legacy.succeed("sshpass -p legacy-root-fixture-only ssh" + options + "-NT -M -S /root/legacy-root-control -o PreferredAuthentications=password root@localhost </dev/null >/tmp/legacy-root-master.log 2>&1 &")
    legacy.wait_until_succeeds("ssh -S /root/legacy-root-control -O check root@localhost",timeout=10)
    legacy_owner = "ssh -i /root/owner -o BatchMode=yes" + options + "ks-admin-owner@localhost"
    legacy_key = legacy.succeed("cat /root/owner.pub").strip()
    legacy.succeed(command(bootstrap,'claim',dict(publicKey=legacy_key,kind='ssh')))
    # Legacy closure intentionally interrupts even the owner transport.
    legacy.execute(command(legacy_owner,'verify-owner'))
    legacy.wait_until_succeeds(command(legacy_owner,'verify-owner') + " | jq -e '.result.bootstrapClosed == true'")
    legacy.fail("printf true | ssh -S /root/legacy-root-control -o BatchMode=yes -o PubkeyAuthentication=no -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o PreferredAuthentications=none" + options + "root@localhost sh")
    legacy.fail("sshpass -p legacy-root-fixture-only ssh" + options + "-o PreferredAuthentications=password root@localhost true")
  '';
}
