{
  keys,
  mode ? "boot",
  pkgs ? import <nixpkgs> { },
}:
let
  inherit (pkgs) lib;
  read = name: lib.trim (builtins.readFile (keys + "/${name}"));
in
pkgs.testers.runNixOSTest {
  name = "fleet-activation-${mode}";
  nodes.machine = { ... }: {
    imports = [ ../../modules/os/fleet-activation.nix ];
    options.keystone.os.ssh.trustedUserCaKeys = lib.mkOption { default = [ ]; };
    config = {
      services.openssh.enable = true;
      system.switch.enable = lib.mkForce true;
      specialisation.candidate.configuration.environment.etc."fleet-vm-marker".text = "candidate";
      # A local TLS cache advertises the already installed, test-signed closure.
      security.pki.certificateFiles = [ (keys + "/tls.crt") ];
      services.nix-serve = {
        package = pkgs.nix-serve-ng;
        enable = true;
        bindAddress = "127.0.0.1";
        port = 5000;
        secretKeyFile = "${keys}/cache";
      };
      services.nginx = {
        enable = true;
        virtualHosts.localhost = {
          onlySSL = true;
          sslCertificate = "${keys}/tls.crt";
          sslCertificateKey = "${keys}/tls.key";
          locations."/".proxyPass = "http://127.0.0.1:5000";
        };
      };
      virtualisation = {
        memorySize = 3072;
        writableStore = true;
      };
      environment.systemPackages = [
        pkgs.openbao
        pkgs.openssl
        pkgs.jq
      ];
      nix.settings = {
        experimental-features = [
          "nix-command"
          "flakes"
        ];
        secret-key-files = [ "${keys}/cache" ];
        trusted-public-keys = [ (read "cache.pub") ];
      };
      keystone.security.fleetActivation = {
        enable = true;
        inherit mode;
        cache = "https://localhost";
        trustedPublicKeys = [ (read "fleet.pub") ];
        ca = read "ca.pub";
        verifierPublicKey = read "ticket.pub";
      };
    };
  };
  testScript = ''
    machine.wait_for_unit("sshd.service")
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("nginx.service")
    machine.wait_for_open_port(5000)
    machine.succeed("cp -r ${keys} /tmp/keys; chmod -R u+rwX,go-rwx /tmp/keys")
    machine.succeed("ssh-keygen -q -t ed25519 -N \"\" -f /tmp/client")
    ssh = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes -i /tmp/client ks-deploy@localhost"
    sign = "ssh-keygen -q -s /tmp/keys/ca -I disposable -V -1m:+10m -n "
    machine.succeed(sign + "ks-deploy-other /tmp/client.pub")
    code, _ = machine.execute(ssh + " true </dev/null")
    assert code == 255, code
    machine.succeed("systemd-run --unit=fixture-bao ${pkgs.openbao}/bin/bao server -dev -dev-listen-address=127.0.0.1:18200 -dev-no-store-token -dev-root-token-id=fixture")
    machine.wait_for_open_port(18200)
    machine.wait_until_succeeds("curl -fsS http://127.0.0.1:18200/v1/sys/health")
    machine.succeed("bash ${./fleet-certificate.sh}")
    machine.fail(ssh + " 'touch /tmp/escape' </dev/null")
    machine.fail("test -e /tmp/escape")
    machine.succeed("nix store sign --recursive --key-file /tmp/keys/cache /run/current-system")
    import json
    before = json.loads(machine.succeed("printf '%s\n' '{\"op\":\"status\"}' | " + ssh + " status"))
    system = machine.succeed("readlink -f /run/current-system").strip()
    assert before["name"] == "machine" and before["mode"] == "${mode}", before
    assert before["current"] == system and before["staged"] == system, before
    make_ticket = r"""
      set -eu
      cd /tmp
      system=$(readlink -f /run/current-system)
      if [ -e /nix/var/nix/profiles/system ]; then
        staged=$(readlink -f /nix/var/nix/profiles/system)
      else
        staged="$system"
      fi
      candidate=$(readlink -f /run/current-system/specialisation/candidate)
      test -x "$candidate/bin/switch-to-configuration"
      test "$candidate" != "$system"
      jq -nc --arg system "$system" --arg staged "$staged" --arg candidate "$candidate" '{name:"machine",mode:"${mode}",sha:("a"*40),closure:$candidate,previous:$system,staged:$staged,expires:(now|floor)+120}' > payload
      openssl pkeyutl -sign -rawin -inkey keys/ticket -in payload -out signature
      jq -nc --arg payload "$(base64 -w0 payload)" --arg signature "$(base64 -w0 signature)" '{payload:$payload,signature:$signature}' > request
    """
    machine.succeed(make_ticket)
    # Only the globally trusted host key has signed the candidate so far.
    machine.succeed("nix store verify --no-contents --sigs-needed 1 /run/current-system/specialisation/candidate")
    rejected = machine.fail(ssh + " activate </tmp/request 2>&1", timeout=180)
    assert "untrusted" in rejected or "not signed" in rejected, rejected[-1500:]
    assert json.loads(machine.succeed("echo '{\"op\":\"status\"}' | " + ssh + " status")) == before
    machine.succeed("nix store sign --recursive --key-file /tmp/keys/fleet /run/current-system")
    machine.succeed(make_ticket)
    result = machine.succeed(ssh + " activate </tmp/request", timeout=180)
    expected = "staged" if "${mode}" == "boot" else "active"
    assert result.startswith(expected + " /nix/store/"), result
    candidate = result.strip().split(" ", 1)[1]
    after = json.loads(machine.succeed("printf '%s\n' '{\"op\":\"status\"}' | " + ssh + " status"))
    assert after["staged"] == candidate, after
    assert (after["current"] == candidate) == ("${mode}" == "switch"), after
    machine.succeed("test -e /nix/var/nix/profiles/system/etc/fleet-vm-marker")
    if "${mode}" == "boot":
        machine.fail("test -e /etc/fleet-vm-marker")
    else:
        machine.succeed("grep -Fx candidate /etc/fleet-vm-marker")
    machine.fail(ssh + " activate </tmp/request")
  '';
}
