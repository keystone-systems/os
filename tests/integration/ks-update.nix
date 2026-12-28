{
  pkgs ? import <nixpkgs> { },
}:
let
  # Deterministic unsigned empty-commit SHA matching the git fixture created on `admin`.
  fixtureRevision = "7e0d81d65379ed2aadefd9a33799647f40c0d2f7";
  clientPolicy = pkgs.writeText "operator-fleet-client-policy.json" (
    builtins.toJSON {
      fleet = "test/fleet";
      name = "admin";
      mode = "boot";
    }
  );
  operatorClient = pkgs.writeShellScript "ks-operator-fleet" ''
    set -eu
    case "$1" in
      sign) exec ${pkgs.nodejs}/bin/node ${../../modules/os/scripts}/operator-fleet.mjs sign ${clientPolicy} "$2" ;;
      digest|request) exec ${pkgs.nodejs}/bin/node ${../../modules/os/scripts}/operator-fleet.mjs "$@" ;;
      *) exit 2 ;;
    esac
  '';
  driverScript = pkgs.writeText "run-ks-update.py" ''
    import os
    import sys

    sys.path.insert(0, "${../../packages/ks}")
    from ks_cli import update

    CANDIDATE = os.environ["TEST_CANDIDATE"]
    INITIAL_CURRENT = os.environ["TEST_INITIAL_CURRENT"]
    TARGET_HOST_KEY = os.environ["TEST_TARGET_HOST_KEY"]
    SIGNER_KEY = "/home/operator/.ssh/operator_signer"
    ROGUE_KEY = "/home/operator/.ssh/rogue_signer"
    OPERATOR_CLIENT = "${operatorClient}"


    def make_runner(
        host_key: str = TARGET_HOST_KEY,
        signer_key: str = SIGNER_KEY,
        eval_path: str = CANDIDATE,
        build_path: str = CANDIDATE,
    ):
        cfg = update.parse_args(
            ["--flake", "/tmp/fleet-repo", "--signed-plan", "--local-build", "--verbose", "target"]
        )
        runner = update.UpdateRunner(
            cfg,
            local_host="admin",
        )
        runner.operator_client = OPERATOR_CLIENT
        runner._host_inventory = lambda: {
            "target": {
                "sshTarget": "target",
                "hostPublicKey": host_key,
                "region": "home",
                "deploy": True,
            }
        }
        runner._load_fleet_trust = lambda: {
            "fleet": "test/fleet",
            "operatorApproval": True,
            "modes": {"target": "boot"},
        }
        # Exercise real deferred approve-before-build (attestor + realized closure check)
        # by reporting local signer deferred capability in the test harness.
        orig_op_update = update.operator_plan.operator_update

        def _deferred_op_update(op_ctx):
            op_ctx.local_signer_supports_deferred = lambda: True
            return orig_op_update(op_ctx)

        update.operator_plan.operator_update = _deferred_op_update
        key_calls: list[str] = []

        def select_key(announce: bool = False) -> str:
            key_calls.append(signer_key)
            return signer_key

        runner.select_operator_key = select_key
        runner._evaluate_changed_fleet = lambda hosts: {h: eval_path for h in hosts}
        runner._build_changed_fleet = lambda hosts=None: {h: build_path for h in (hosts or [])}
        runner._build_host = lambda h: build_path
        return runner, key_calls


    mode = sys.argv[1]
    if mode == "apply":
        runner, key_calls = make_runner()
        rc = runner.run()
        assert rc == 0, f"expected rc=0, got {rc}"
        assert len(key_calls) == 1, f"expected 1 signer prompt, got {key_calls}"
    elif mode == "noop":
        runner, key_calls = make_runner()
        rc = runner.run()
        assert rc == 0, f"expected rc=0 on noop, got {rc}"
        assert len(key_calls) == 0, f"second converged run must not select signer key: {key_calls}"
    elif mode == "bad-host-key":
        runner, _ = make_runner(
            host_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBadKey000000000000000000000000000000000000"
        )
        try:
            rc = runner.run()
        except (SystemExit, RuntimeError):
            rc = 1
        assert rc != 0, "wrong pinned host key must fail"
    elif mode == "rogue-signer":
        runner, key_calls = make_runner(signer_key=ROGUE_KEY)
        try:
            rc = runner.run()
        except (SystemExit, RuntimeError):
            rc = 1
        assert rc != 0, "unknown signer must be rejected"
        assert len(key_calls) == 1, f"rogue-signer test must reach signing step, got {key_calls}"
    elif mode == "substituted-closure":
        runner, key_calls = make_runner(eval_path=CANDIDATE, build_path=INITIAL_CURRENT)
        try:
            rc = runner.run()
        except (SystemExit, RuntimeError):
            rc = 1
        assert rc != 0, "substituted closure after deferred approval must be rejected"
        assert len(key_calls) == 1, f"substituted-closure test must reach signing step, got {key_calls}"
    else:
        raise SystemExit(f"unknown mode: {mode}")
  '';
in
pkgs.testers.runNixOSTest {
  requiredFeatures.kvm = false;
  defaults.virtualisation.useNixStoreImage = true;
  name = "ks-update";

  nodes = {
    admin =
      { nodes, ... }:
      {
        users.users.operator.isNormalUser = true;
        system.extraDependencies = [ nodes.target.system.build.toplevel ];
        environment.systemPackages = [
          pkgs.git
          pkgs.jq
          pkgs.nodejs
          pkgs.openssh
          pkgs.python3
        ];
        nix.settings.experimental-features = [ "nix-command" ];
        virtualisation.writableStore = true;
        virtualisation.memorySize = 1536;
      };

    target =
      { ... }:
      {
        imports = [ ../../modules/os/operator-fleet.nix ];
        users.users.operator.isNormalUser = true;
        services.openssh = {
          enable = true;
          settings = {
            PasswordAuthentication = false;
            KbdInteractiveAuthentication = false;
            PermitRootLogin = "no";
          };
          extraConfig = ''
            TrustedUserCAKeys /etc/ssh/user_ca.pub
          '';
        };
        keystone.security.operatorFleet = {
          enable = true;
          user = "operator";
          fleet = "test/fleet";
          mode = "boot";
          allowDeferredBuild = true;
          # Invalid placeholder; test binds a disposable Ed25519 signer on target.
          publicKeys = [ "sk-ssh-ed25519@openssh.com AAAA" ];
        };
        system.nixos.label = pkgs.lib.mkOverride 40 "1-test";
        system.configurationRevision = fixtureRevision;
        specialisation.candidate.configuration.environment.etc."ks-update-candidate".text = "staged-ok\n";
        system.switch.enable = pkgs.lib.mkForce true;
        virtualisation.writableStore = true;
        nix.settings = {
          experimental-features = [ "nix-command" ];
          trusted-users = [
            "root"
            "operator"
          ];
        };
        environment.systemPackages = [
          pkgs.jq
          pkgs.nodejs
          pkgs.openssh
        ];
        virtualisation.memorySize = 2048;
      };
  };

  testScript = ''
    import shlex

    start_all()
    admin.wait_for_unit("multi-user.target")
    target.wait_for_unit("sshd.service")
    target.wait_for_unit("ks-operator-fleet.socket")
    target.succeed("test -e /run/booted-system || ln -s /run/current-system /run/booted-system")
    target.succeed("mkdir -p /nix/var/nix/profiles && ln -sfn \"$(readlink -f /run/current-system)\" /nix/var/nix/profiles/system")

    # 1. Mint a short-lived CA-signed SSH user certificate for `operator` (zero raw authorizedKeys on target).
    admin.succeed("""
      su - operator -c '
        set -euo pipefail
        mkdir -p ~/.ssh && chmod 700 ~/.ssh
        ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/user_ca
        ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_ed25519
        ssh-keygen -q -s ~/.ssh/user_ca -I operator-vm-cert -n operator -V +15m ~/.ssh/id_ed25519.pub
        ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/operator_signer
        ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/rogue_signer
      '
    """)
    user_ca_pub = admin.succeed("cat /home/operator/.ssh/user_ca.pub").strip()
    signer_pub = admin.succeed("cat /home/operator/.ssh/operator_signer.pub").strip()
    target_host_pub = target.succeed("awk '{print $1\" \"$2}' /etc/ssh/ssh_host_ed25519_key.pub").strip()
    candidate = target.succeed("readlink -f /run/current-system/specialisation/candidate").strip()
    initial_current = target.succeed("readlink -f /run/current-system").strip()

    # Install User CA on target (and zero authorized_keys -> proves SSH cert auth exclusively).
    target.succeed(f"printf '%s\n' {shlex.quote(user_ca_pub)} > /etc/ssh/user_ca.pub && chmod 644 /etc/ssh/user_ca.pub")
    target.succeed("systemctl reload sshd.service")

    # Bind the disposable operator signer into target's ks-operator-fleet@.service.
    target.succeed(f"""
      set -euo pipefail
      mkdir -p /run/ks-test-signers
      cat >/run/ks-test-signers/signers <<'EOF'
    sudo namespaces="keystone-operator-os-v1,keystone-operator-update-v2,keystone-operator-probe-v1" {signer_pub}
    EOF
      script=$(systemctl show -p ExecStart --value ks-operator-fleet@test.service | sed -n 's/.*path=\\([^ ;]*\\).*/\\1/p')
      signers=$(grep -oE '/nix/store/[a-z0-9]+-operator-fleet-signers' "$script")
      test -f "$signers"
      mkdir -p /run/systemd/system/ks-operator-fleet@.service.d
      printf '[Service]\\nBindReadOnlyPaths=/run/ks-test-signers/signers:%s\\n' "$signers" >/run/systemd/system/ks-operator-fleet@.service.d/test.conf
      systemctl daemon-reload
    """)

    # Create deterministic clean Git repo on `admin` matching target's configurationRevision.
    admin.succeed("""
      su - operator -c '
        set -euo pipefail
        mkdir -p /tmp/fleet-repo
        cd /tmp/fleet-repo
        git init -q -b main
        GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME="Keystone VM" GIT_AUTHOR_EMAIL="vm@ks.systems" \
        GIT_COMMITTER_NAME="Keystone VM" GIT_COMMITTER_EMAIL="vm@ks.systems" \
        GIT_AUTHOR_DATE="2026-01-01T00:00:00Z" GIT_COMMITTER_DATE="2026-01-01T00:00:00Z" \
          git commit --no-gpg-sign --allow-empty -q -m "ks-update-vm-fixture"
        git remote add origin /tmp/fleet-repo
        git update-ref refs/remotes/origin/main HEAD
        test "$(git rev-parse HEAD)" = "${fixtureRevision}"
      '
    """)

    def run_driver(mode: str) -> str:
        inner = (
            f"TEST_CANDIDATE={shlex.quote(candidate)} "
            f"TEST_INITIAL_CURRENT={shlex.quote(initial_current)} "
            f"TEST_TARGET_HOST_KEY={shlex.quote(target_host_pub)} "
            f"python3 ${driverScript} {mode}"
        )
        return admin.succeed(
            f"su - operator -c {shlex.quote(f'script -qec {shlex.quote(inner)} /dev/null')}"
        )

    # Verify negative security boundaries BEFORE applying candidate:
    run_driver("bad-host-key")
    assert target.succeed("readlink -e /nix/var/nix/profiles/system").strip() == initial_current

    run_driver("rogue-signer")
    assert target.succeed("readlink -e /nix/var/nix/profiles/system").strip() == initial_current

    run_driver("substituted-closure")
    assert target.succeed("readlink -e /nix/var/nix/profiles/system").strip() == initial_current

    # Real CA-signed SSH cert + deferred-build signed update succeeds and stages candidate.
    apply_out = run_driver("apply")
    assert "home" in apply_out.lower() or "target" in apply_out, apply_out
    target.wait_until_succeeds(
        "journalctl -b -u ks-fleet-activate.service --no-pager | grep 'Deactivated successfully'",
        timeout=90,
    )
    staged_after = target.succeed("readlink -e /nix/var/nix/profiles/system").strip()
    current_after = target.succeed("readlink -f /run/current-system").strip()
    assert staged_after == candidate, f"staged {staged_after} != {candidate}"
    assert current_after == initial_current, "boot mode must not switch running system"
    target.fail("test -e /etc/ks-update-candidate")
    target.succeed("test -e /nix/var/nix/profiles/system/etc/ks-update-candidate")

    # Second run detects convergence: selects no key and performs no apply.
    run_driver("noop")
  '';
}
