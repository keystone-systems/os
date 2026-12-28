# Real systemd VM regression test for out-of-band Home Manager reconciliation:
# 1. Boot with an initially unavailable flake does not block multi-user.target.
# 2. After StartLimitBurst retries are exhausted (unit enters failed state),
#    making the flake available and triggering ks-home-reconcile-retry.service
#    resets the failed unit and converges the user's real Home Manager
#    activation package via real `nix build` + real Home Manager `activate`.
# 3. Replacing a managed symlink with a regular file twice and restarting
#    ks-home-reconcile.service restores the managed symlink cleanly via
#    HOME_MANAGER_BACKUP_OVERWRITE=1.
# 4. Updating the flake output and restarting ks-home-reconcile.service
#    converges the user to the new generation.
{
  pkgs,
  lib ? pkgs.lib,
  self,
  home-manager,
}:
let
  mkRealHomeActivation =
    managedText:
    (home-manager.lib.homeManagerConfiguration {
      inherit pkgs;
      modules = [
        {
          home.username = "alice";
          home.homeDirectory = "/home/alice";
          home.stateVersion = "25.05";
          home.file.".config/managed.conf".text = managedText;
        }
      ];
    }).activationPackage;

  aliceActV1 = mkRealHomeActivation "vm-v1\n";
  aliceActV2 = mkRealHomeActivation "vm-v2\n";

  testPkgs = pkgs.extend self.overlays.default;
in
testPkgs.testers.runNixOSTest {
  name = "out-of-band-home-vm";

  nodes.machine =
    { lib, ... }:
    {
      imports = [ self.nixosModules.operating-system ];

      system.stateVersion = "25.05";
      keystone.os = {
        enable = true;
        storage.enable = false;
        secureBoot.enable = false;
        tpm.enable = false;
        tailscale.enable = false;
        users.alice = {
          fullName = "Alice VM";
          email = "alice@example.com";
          admin = true;
          terminal.enable = true;
          home.flake = "path:/var/lib/ks-test-flake#alice@machine";
          home.offline = true;
        };
      };

      # Ensure both real HM activation packages and flake inputs are present in the VM store.
      system.extraDependencies = [
        aliceActV1
        aliceActV2
        pkgs.path
        home-manager
      ];

      # Verify ks-home-apply@ preserves a user's configured non-"users" primary group.
      users.groups.alice = { };
      users.users.alice.group = lib.mkForce "alice";

      # Speed up retry exhaustion in the VM while keeping the real unit wiring.
      systemd.services."ks-home-apply@".serviceConfig.RestartSec = lib.mkForce "1s";
    };

  nodes.airgap =
    { lib, ... }:
    {
      imports = [ self.nixosModules.operating-system ];

      system.stateVersion = "25.05";
      virtualisation.memorySize = 4096;
      virtualisation.cores = 4;
      virtualisation.diskSize = 8192;

      # Enforce strict offline operation with zero substituters inside the clean VM store.
      nix.settings.substituters = lib.mkForce [ ];
      # Desktop Home Manager activation writes dconf settings (normally enabled by ks/desktop NixOS module).
      programs.dconf.enable = true;

      keystone.os = {
        enable = true;
        storage.enable = false;
        secureBoot.enable = false;
        tpm.enable = false;
        tailscale.enable = false;
        homeManager.airgap = {
          enable = true;
          includeDesktop = true;
        };
      };
    };

  testScript = ''
    machine.start()
    airgap.start()

    # 1. Boot must reach multi-user.target even while the declared flake is unavailable.
    machine.wait_for_unit("multi-user.target")

    # 2. Wait for ks-home-apply@alice.service to exhaust its StartLimitBurst and enter failed state.
    machine.wait_until_succeeds(
      "test \"$(systemctl show -p ActiveState --value ks-home-apply@alice.service)\" = failed",
      timeout=60,
    )

    # 3. Make the flake available (building real HM activationPackage v1) and trigger recovery.
    machine.succeed(
      "mkdir -p /var/lib/ks-test-flake && cat > /var/lib/ks-test-flake/flake.nix <<'EOF'\n"
      "{\n"
      "  inputs.nixpkgs.url = \"path:${pkgs.path}\";\n"
      "  inputs.home-manager = { url = \"path:${home-manager}\"; inputs.nixpkgs.follows = \"nixpkgs\"; };\n"
      "  outputs = { nixpkgs, home-manager, ... }: {\n"
      "    homeConfigurations.\"alice@machine\" = home-manager.lib.homeManagerConfiguration {\n"
      "      pkgs = nixpkgs.legacyPackages.x86_64-linux;\n"
      "      modules = [{ home = { username = \"alice\"; homeDirectory = \"/home/alice\"; stateVersion = \"25.05\"; file.\".config/managed.conf\".text = \"vm-v1\\n\"; }; }];\n"
      "    };\n"
      "  };\n"
      "}\n"
      "EOF\n"
      "chown -R alice:users /var/lib/ks-test-flake\n"
    )
    machine.succeed("systemctl start ks-home-reconcile-retry.service")
    machine.wait_until_succeeds("test -L /home/alice/.config/managed.conf", timeout=60)
    assert machine.succeed("cat /home/alice/.config/managed.conf").strip() == "vm-v1"
    assert machine.succeed("stat -c '%G' /home/alice/.local/state/keystone/home-applied.json").strip() == "alice"

    # 3b. Once alice has succeeded, subsequent retry ticks must skip the healthy user.
    machine.wait_until_succeeds(
      "test \"$(systemctl show -p ActiveState --value ks-home-apply@alice.service)\" = inactive "
      "&& test \"$(systemctl show -p Result --value ks-home-apply@alice.service)\" = success",
      timeout=30,
    )
    prev_ts = machine.succeed("systemctl show -p ExecMainStartTimestampMonotonic --value ks-home-apply@alice.service").strip()
    machine.succeed("systemctl start ks-home-reconcile-retry.service")
    after_ts = machine.succeed("systemctl show -p ExecMainStartTimestampMonotonic --value ks-home-apply@alice.service").strip()
    assert prev_ts == after_ts, f"retry service unexpectedly re-ran healthy user: {prev_ts} != {after_ts}"

    # 4. Simulate repeated regular-file drift and verify reconciliation restores the symlink
    #    while preserving BOTH collision backups under unique suffixes.
    machine.succeed("su - alice -c 'rm -f ~/.config/managed.conf && printf drifted-1\\\\n > ~/.config/managed.conf'")
    machine.succeed("systemctl restart ks-home-reconcile.service")
    machine.wait_until_succeeds("test -L /home/alice/.config/managed.conf", timeout=60)
    assert machine.succeed("cat /home/alice/.config/managed.conf").strip() == "vm-v1"

    machine.succeed("su - alice -c 'rm -f ~/.config/managed.conf && printf drifted-2\\\\n > ~/.config/managed.conf'")
    machine.succeed("systemctl restart ks-home-reconcile.service")
    machine.wait_until_succeeds("test -L /home/alice/.config/managed.conf", timeout=60)
    assert machine.succeed("cat /home/alice/.config/managed.conf").strip() == "vm-v1"
    assert int(machine.succeed("ls -1 /home/alice/.config/managed.conf.hm-backup-* | wc -l").strip()) == 2
    machine.succeed("grep -qx drifted-1 /home/alice/.config/managed.conf.hm-backup-*")
    machine.succeed("grep -qx drifted-2 /home/alice/.config/managed.conf.hm-backup-*")

    # 5. Update the flake output to v2 and restart ks-home-reconcile.service (switch-time trigger).
    machine.succeed(
      "cat > /var/lib/ks-test-flake/flake.nix <<'EOF'\n"
      "{\n"
      "  inputs.nixpkgs.url = \"path:${pkgs.path}\";\n"
      "  inputs.home-manager = { url = \"path:${home-manager}\"; inputs.nixpkgs.follows = \"nixpkgs\"; };\n"
      "  outputs = { nixpkgs, home-manager, ... }: {\n"
      "    homeConfigurations.\"alice@machine\" = home-manager.lib.homeManagerConfiguration {\n"
      "      pkgs = nixpkgs.legacyPackages.x86_64-linux;\n"
      "      modules = [{ home = { username = \"alice\"; homeDirectory = \"/home/alice\"; stateVersion = \"25.05\"; file.\".config/managed.conf\".text = \"vm-v2\\n\"; }; }];\n"
      "    };\n"
      "  };\n"
      "}\n"
      "EOF\n"
    )
    machine.succeed("systemctl restart ks-home-reconcile.service")
    machine.wait_until_succeeds("grep -qx vm-v2 /home/alice/.config/managed.conf", timeout=60)

    # 6. Clean airgap VM (isolated Nix store containing only the installed-system closure,
    #    zero substituters, no network): create brand-new imperative users and build + activate
    #    both ks-terminal and ks-desktop completely offline.
    airgap.wait_for_unit("multi-user.target")
    airgap.succeed("useradd -m freshterm")
    # Invoke ks-home-apply directly as root for freshterm WITH KS_HOME_DIR_OVERRIDE set
    # and verify it still drops privileges via runuser to freshterm's UID/GIDs so no
    # root-owned files are created in /home/freshterm.
    airgap.succeed("KS_HOME_DIR_OVERRIDE=/home/freshterm ks-home-apply --offline --flake ks-terminal freshterm")
    airgap.succeed("test -L /home/freshterm/.local/state/nix/profiles/home-manager")
    assert airgap.succeed("stat -c '%U:%G' /home/freshterm/.local/state/keystone/home-applied.json").strip() == "freshterm:users"
    assert airgap.succeed("find /home/freshterm -user root").strip() == ""

    # 6b. Real eval-product.nix key-change reconciliation inside the clean airgap VM:
    #     verify changing sshPublicKeys in users.json re-evaluates via real eval-product.nix
    #     and updates the user's convergence stamp cleanly offline.
    airgap.succeed(
      "cp -rL /etc/keystone/home /tmp/ks-home-keytest && chmod -R a+rX /tmp/ks-home-keytest && "
      "cat > /tmp/ks-home-keytest/users.json <<'EOF'\n"
      "{\"freshterm\":{\"enable\":true,\"flake\":\"ks-terminal\",\"offline\":true,\"stateVersion\":\"25.05\",\"backupFileExtension\":\"hm-backup\",\"fullName\":\"Fresh Term\",\"email\":\"freshterm@example.com\",\"sshAutoLoad\":false,\"sshPublicKeys\":[\"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestAirgapKey2 freshterm@example.com\"]}}\n"
      "EOF\n"
    )
    airgap.succeed("su - freshterm -c 'KS_HOME_CONFIG_DIR=/tmp/ks-home-keytest ks-home-apply --offline freshterm'")
    airgap.succeed("grep -q AAAAC3NzaC1lZDI1NTE5AAAAITestAirgapKey2 /home/freshterm/.local/state/keystone/home-applied.json")

    airgap.succeed("useradd -m freshdesk")
    # Non-root user must be rejected when targeting another user, even with KS_HOME_DIR_OVERRIDE set.
    airgap.fail("su - freshterm -c 'ks-home-apply --offline --flake ks-desktop freshdesk'")
    airgap.fail("su - freshterm -c 'KS_HOME_DIR_OVERRIDE=/tmp/override ks-home-apply --offline --flake ks-desktop freshdesk'")
    airgap.succeed("su - freshdesk -c 'ks-home-apply --offline --flake ks-desktop freshdesk'")
    airgap.succeed("test -L /home/freshdesk/.local/state/nix/profiles/home-manager")

    # 7. End-to-end terminalEnable=true -> false migration on a previously reconciled
    #    ks-desktop user via real eval-product.nix inside the clean airgap VM.
    airgap.succeed(
      "cp -rL /etc/keystone/home /tmp/ks-home-termopt && chmod -R a+rX /tmp/ks-home-termopt && "
      "cat > /tmp/ks-home-termopt/users.json <<'EOF'\n"
      "{\"freshdesk\":{\"enable\":true,\"flake\":\"ks-desktop\",\"offline\":true,\"stateVersion\":\"25.05\",\"backupFileExtension\":\"hm-backup\",\"fullName\":\"Fresh Desk\",\"email\":\"freshdesk@example.com\",\"terminalEnable\":false,\"sshAutoLoad\":false,\"sshPublicKeys\":[]}}\n"
      "EOF\n"
    )
    import json
    prev_desk_stamp = json.loads(airgap.succeed("cat /home/freshdesk/.local/state/keystone/home-applied.json"))
    airgap.succeed("su - freshdesk -c 'KS_HOME_CONFIG_DIR=/tmp/ks-home-termopt ks-home-apply --offline freshdesk'")
    new_desk_stamp = json.loads(airgap.succeed("cat /home/freshdesk/.local/state/keystone/home-applied.json"))
    assert prev_desk_stamp["activationPackage"] != new_desk_stamp["activationPackage"], (
      f"expected new activationPackage after terminalEnable=false: {prev_desk_stamp}"
    )
    assert new_desk_stamp["terminalEnable"] == "false", f"unexpected terminalEnable: {new_desk_stamp}"
  '';
}
