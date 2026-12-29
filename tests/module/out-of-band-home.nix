# Out-of-band Home Manager + airgap multi-user prebake contract tests.
{
  pkgs,
  lib ? pkgs.lib,
  self,
  nixpkgs,
  home-manager,
}:
let
  system = pkgs.stdenv.hostPlatform.system;

  mkRealHomeActivation =
    {
      username,
      homeDirectory,
      managedText,
    }:
    (home-manager.lib.homeManagerConfiguration {
      inherit pkgs;
      modules = [
        {
          home.username = username;
          home.homeDirectory = homeDirectory;
          home.stateVersion = "25.05";
          home.file.".config/managed.conf".text = managedText;
        }
      ];
    }).activationPackage;

  evalHost =
    extraModules:
    nixpkgs.lib.nixosSystem {
      inherit system;
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          fileSystems."/" = {
            device = "/dev/null";
            fsType = "ext4";
          };
          keystone.os = {
            enable = true;
            storage.enable = false;
            secureBoot.enable = false;
            tpm.enable = false;
          };
        }
      ]
      ++ extraModules;
    };

  headlessEval = evalHost [
    {
      keystone.keys.alice.hosts.test-host.publicKey =
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestAliceKey alice@example.com";
      keystone.os.users = {
        alice = {
          fullName = "Alice Example";
          email = "alice@example.com";
          admin = true;
          terminal.enable = true;
        };
        ncrmro = {
          fullName = "Nicholas Romero";
          email = "ncrmro@example.com";
          terminal.enable = true;
          home.flake = "github:ncrmro/dotfiles#ncrmro@linux-terminal";
        };
      };
    }
  ];

  desktopAirgapEval = evalHost [
    self.nixosModules.desktop
    {
      keystone.os.homeManager.airgap.enable = true;
      keystone.os.users = {
        alice = {
          fullName = "Alice Desktop";
          email = "alice@example.com";
          admin = true;
          terminal.enable = true;
          desktop.enable = true;
        };
        bob = {
          fullName = "Bob Desktop Only";
          email = "bob@example.com";
          terminal.enable = false;
          desktop.enable = true;
        };
      };
    }
  ];

  headlessUsers =
    builtins.fromJSON
      headlessEval.config.environment.etc."keystone/home/users.json".text;
  headlessDefaults =
    builtins.fromJSON
      headlessEval.config.environment.etc."keystone/home/defaults.json".text;

  desktopUsers =
    builtins.fromJSON
      desktopAirgapEval.config.environment.etc."keystone/home/users.json".text;
  desktopDefaults =
    builtins.fromJSON
      desktopAirgapEval.config.environment.etc."keystone/home/defaults.json".text;

  # Evaluate the generated offline product evaluator for a brand-new arbitrary
  # user ("charlie") who was never declared in keystone.os.users.
  evalProductPath = desktopAirgapEval.config.environment.etc."keystone/home/eval-product.nix".source;
  charlieTerminal = import evalProductPath {
    product = "ks-terminal";
    username = "charlie";
    homeDirectory = "/home/charlie";
    sshPublicKeysJson = builtins.toJSON [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestCharlieKey1 charlie@example.com"
    ];
    inherit system;
  };
  charlieTerminalKey2 = import evalProductPath {
    product = "ks-terminal";
    username = "charlie";
    homeDirectory = "/home/charlie";
    sshPublicKeysJson = builtins.toJSON [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestCharlieKey2 charlie@example.com"
    ];
    inherit system;
  };
  charlieDesktop = import evalProductPath {
    product = "ks-desktop";
    username = "charlie";
    homeDirectory = "/home/charlie";
    inherit system;
  };
  charlieDesktopNoTerm = import evalProductPath {
    product = "ks-desktop";
    username = "charlie";
    homeDirectory = "/home/charlie";
    terminalEnable = false;
    inherit system;
  };

  aliceHomeDir = "/tmp/ks-home-test-alice";
  ncrmroHomeDir = "/tmp/ks-home-test-ncrmro";

  aliceActV1 = mkRealHomeActivation {
    username = "alice";
    homeDirectory = aliceHomeDir;
    managedText = "alice-v1\n";
  };
  aliceActV2 = mkRealHomeActivation {
    username = "alice";
    homeDirectory = aliceHomeDir;
    managedText = "alice-v2\n";
  };
  ncrmroActV1 = mkRealHomeActivation {
    username = "ncrmro";
    homeDirectory = ncrmroHomeDir;
    managedText = "ncrmro-v1\n";
  };
  ncrmroActV2 = mkRealHomeActivation {
    username = "ncrmro";
    homeDirectory = ncrmroHomeDir;
    managedText = "ncrmro-v2\n";
  };
in
assert lib.assertMsg (
  !(headlessEval.options ? home-manager)
) "operating-system must not embed home-manager.nixosModules";
assert lib.assertMsg (
  !(desktopAirgapEval.options ? home-manager)
) "desktop + operating-system must evaluate cleanly without embedded home-manager";
assert lib.assertMsg
  (
    headlessUsers.alice.flake == "ks-terminal"
    && builtins.elem "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestAliceKey alice@example.com" headlessUsers.alice.sshPublicKeys
  )
  "headless declared user must default to upstream ks-terminal and bridge keystone.keys.<user>.allKeys";
assert lib.assertMsg (
  headlessDefaults.defaultFlake == "ks-terminal"
) "headless imperative user default must be upstream ks-terminal";
assert lib.assertMsg (
  headlessUsers.ncrmro.flake == "github:ncrmro/dotfiles#ncrmro@linux-terminal"
) "personal dotfiles flake must work as a per-user override without changing defaults";
assert lib.assertMsg
  (
    desktopUsers.alice.flake == "ks-desktop"
    && desktopUsers.alice.terminalEnable
    && desktopUsers.bob.flake == "ks-desktop"
    && !desktopUsers.bob.terminalEnable
    && desktopDefaults.defaultFlake == "ks-desktop"
  )
  "desktop host must default declared and imperative users to upstream ks-desktop while preserving terminal.enable opt-out";
assert lib.assertMsg (
  desktopDefaults.offline && desktopUsers.alice.offline
) "airgap mode must propagate offline=true to defaults and users";
assert lib.assertMsg
  (
    !(builtins.elem "ks-home-apply@alice.service" headlessEval.config.systemd.targets.multi-user.wants)
    && builtins.elem "multi-user.target" headlessEval.config.systemd.services.ks-home-reconcile.wantedBy
    && lib.hasInfix "systemctl restart --no-block ks-home-apply@alice.service" headlessEval.config.systemd.services.ks-home-reconcile.script
    && lib.hasInfix "systemctl restart --no-block ks-home-apply@ncrmro.service" headlessEval.config.systemd.services.ks-home-reconcile.script
    && headlessEval.config.systemd.services.ks-home-reconcile.restartTriggers != [ ]
    && !headlessEval.config.systemd.services."ks-home-apply@".serviceConfig.RemainAfterExit
    && !(headlessEval.config.systemd.services."ks-home-apply@".serviceConfig ? Group)
    && headlessEval.config.systemd.services."ks-home-apply@".serviceConfig.Restart == "on-failure"
    && builtins.elem "timers.target" headlessEval.config.systemd.timers.ks-home-reconcile-retry.wantedBy
    && lib.hasInfix "systemctl reset-failed ks-home-apply@alice.service" headlessEval.config.systemd.services.ks-home-reconcile-retry.script
    && lib.hasInfix "ActiveState" headlessEval.config.systemd.services.ks-home-reconcile-retry.script
    && !(desktopAirgapEval.config.systemd.services ? ks-home-reconcile-retry)
  )
  "declared users must be reconciled via non-blocking ks-home-reconcile with restartTriggers and bounded recovery";
assert lib.assertMsg
  (builtins.elem "ks-home-apply@alice.service" headlessEval.config.systemd.services.create-user-homes.before)
  "create-user-homes must run before ks-home-apply@<user>.service";
assert lib.assertMsg (
  desktopAirgapEval.config.nix.registry.ks-desktop.to.type == "path"
  && desktopAirgapEval.config.nix.registry.ks-terminal.to.type == "path"
  && desktopAirgapEval.config.nix.registry.home-manager.to.type == "path"
) "local nix.registry must pin ks-desktop, ks-terminal, and home-manager to store paths";
assert lib.assertMsg (
  !(builtins.elem "network-online.target" headlessEval.config.systemd.services."ks-home-apply@".after)
  && !(builtins.elem "network-online.target"
    headlessEval.config.systemd.services."ks-home-apply@".wants
  )
) "ks-home-apply@.service must not block boot on network-online.target";
assert lib.assertMsg
  (
    charlieTerminal.config.home.username == "charlie"
    && charlieTerminal.config.home.homeDirectory == "/home/charlie"
    && charlieTerminal.config.keystone.terminal.enable
    && builtins.elem "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestCharlieKey1 charlie@example.com" charlieTerminal.config.keystone.terminal.git.sshPublicKeys
    && builtins.elem "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestCharlieKey2 charlie@example.com" charlieTerminalKey2.config.keystone.terminal.git.sshPublicKeys
    && builtins.isString charlieTerminal.activationPackage.drvPath
  )
  "offline eval-product.nix must evaluate ks-terminal activationPackage and bridge updated sshPublicKeys for an arbitrary new user";
assert lib.assertMsg
  (
    charlieDesktop.config.home.username == "charlie"
    && charlieDesktop.config.home.homeDirectory == "/home/charlie"
    && charlieDesktop.config.keystone.desktop.enable
    && charlieDesktop.config.keystone.terminal.enable
    && charlieDesktopNoTerm.config.keystone.desktop.enable
    && !charlieDesktopNoTerm.config.keystone.terminal.enable
    && builtins.isString charlieDesktop.activationPackage.drvPath
  )
  "offline eval-product.nix must evaluate ks-desktop activationPackage and honor terminalEnable=false";
pkgs.runCommand "out-of-band-home-contract"
  {
    nativeBuildInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.jq
      pkgs.util-linux
    ];
  }
  ''
    set -euo pipefail
    WORK="$TMPDIR/ks-home-test"
    BIN="$WORK/bin"
    CFG="$WORK/etc"
    HOME_ALICE="${aliceHomeDir}"
    HOME_NCRMRO="${ncrmroHomeDir}"
    mkdir -p "$BIN" "$CFG" "$HOME_ALICE/.local/state/nix/profiles" "$HOME_NCRMRO/.local/state/nix/profiles"

    # Provide minimal nix-env / nix-build / nix-store shims so the REAL Home
    # Manager activationPackage runs its actual checkFilesChanged,
    # checkLinkTargets (collision + backup handling), and linkGeneration inside
    # the Nix build sandbox (where no nix-daemon is running).
    for shim in nix-env nix-build nix-store; do
      cat > "$BIN/$shim" <<EOF
    #!${pkgs.bash}/bin/bash
    exit 0
    EOF
      chmod +x "$BIN/$shim"
    done

    # Stub nix build that records invocations and dispatches on the actual
    # sshPublicKeysJson argument for built-in product evaluations (so the test
    # fails if ks-home-apply.sh fails to forward updated keys).
    printf '%s\n' "${aliceActV1}" > "$WORK/next-pkg"
    cat > "$BIN/nix" <<EOF
    #!${pkgs.bash}/bin/bash
    if [[ "\$*" == *"#homeConfigurations."* && " \$* " != *" --no-write-lock-file "* ]]; then
      echo "a personal flake build may rewrite flake.lock" >&2
      exit 1
    fi
    echo "nix-build" >> "$WORK/builds.log"
    case "\$*" in
      *"--argstr sshPublicKeysJson [\"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestAliceKey2 alice@example.com\"]"*)
        printf '%s\n' "${aliceActV2}"
        ;;
      *)
        cat "$WORK/next-pkg"
        ;;
    esac
    EOF
    chmod +x "$BIN/nix"

    touch "$CFG/eval-product.nix"
    cat > "$CFG/defaults.json" <<'EOF'
    {"defaultFlake":"ks-terminal","offline":true,"stateVersion":"25.05","backupFileExtension":"hm-backup","desktopEnvironment":"hyprland","updateChannel":"stable","evalProduct":"/nix/store/fake-eval.nix"}
    EOF
    cat > "$CFG/users.json" <<'EOF'
    {
      "alice": {"enable":true,"flake":"ks-terminal","offline":true,"stateVersion":"25.05","backupFileExtension":"hm-backup","fullName":"Alice One","email":"alice@example.com","sshAutoLoad":false},
      "ncrmro": {"enable":true,"flake":"github:ncrmro/dotfiles#ncrmro@linux-terminal","offline":false,"stateVersion":"25.05","backupFileExtension":"hm-backup","fullName":"Nicholas","email":"ncrmro@example.com","sshAutoLoad":false}
    }
    EOF

    # Test-only `id` shim so the sandboxed contract test can exercise distinct
    # non-root callers (`alice`, `ncrmro`) without bypassing ks-home-apply's
    # target-identity check.
    cat > "$BIN/id" <<EOF
    #!${pkgs.bash}/bin/bash
    case "\''${1:-}" in
      -un) printf '%s\n' "\''${KS_TEST_CALLER:-alice}" ;;
      -u)  printf '%s\n' "\''${KS_TEST_UID:-1000}" ;;
      *)   exec ${pkgs.coreutils}/bin/id "\$@" ;;
    esac
    EOF
    chmod +x "$BIN/id"

    export PATH="$BIN:$PATH"
    export KS_HOME_CONFIG_DIR="$CFG"

    # 0. Identity boundary cannot be bypassed via KS_HOME_DIR_OVERRIDE.
    if KS_TEST_CALLER="ncrmro" KS_TEST_UID="1001" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice 2>/dev/null; then
      echo "expected cross-user invocation with KS_HOME_DIR_OVERRIDE to fail" >&2
      exit 1
    fi

    # A build-only probe must leave the home and the reconciliation stamp untouched.
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} --build alice
    test ! -e "$HOME_ALICE/.config/managed.conf"
    test ! -e "$HOME_ALICE/.local/state/keystone/home-applied.json"
    test "$(wc -l < "$WORK/builds.log")" -eq 1
    : > "$WORK/builds.log"

    # 1. Initial apply for alice runs real HM activation and creates the managed symlink.
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 1
    test -L "$HOME_ALICE/.config/managed.conf"
    test "$(cat "$HOME_ALICE/.config/managed.conf")" = "alice-v1"

    # 2. Deleting the managed symlink: reconciliation reuses the cached built-in
    #    activationPackage without re-running nix build and restores the symlink.
    rm -f "$HOME_ALICE/.config/managed.conf"
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 1
    test -L "$HOME_ALICE/.config/managed.conf"
    test "$(cat "$HOME_ALICE/.config/managed.conf")" = "alice-v1"

    # 3. Replacing the managed symlink with a regular file TWICE: real Home Manager
    #    saves each colliding file under a unique timestamp+pid backup suffix so BOTH
    #    prior user files remain recoverable without clobbering earlier backups.
    rm -f "$HOME_ALICE/.config/managed.conf"
    printf 'drifted-1\n' > "$HOME_ALICE/.config/managed.conf"
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 1
    test -L "$HOME_ALICE/.config/managed.conf"
    test "$(cat "$HOME_ALICE/.config/managed.conf")" = "alice-v1"

    rm -f "$HOME_ALICE/.config/managed.conf"
    printf 'drifted-2\n' > "$HOME_ALICE/.config/managed.conf"
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 1
    test -L "$HOME_ALICE/.config/managed.conf"
    test "$(cat "$HOME_ALICE/.config/managed.conf")" = "alice-v1"
    # Verify BOTH collision backups exist and preserve their original contents.
    test "$(find "$HOME_ALICE/.config" -maxdepth 1 -name 'managed.conf.hm-backup-*' | wc -l)" -eq 2
    grep -q '^drifted-1$' "$HOME_ALICE/.config"/managed.conf.hm-backup-*
    grep -q '^drifted-2$' "$HOME_ALICE/.config"/managed.conf.hm-backup-*

    # 4. Updating alice's email or sshAutoLoad invalidates the cached build and re-runs nix build.
    jq '.alice.email = "alice2@example.com" | .alice.sshAutoLoad = true' "$CFG/users.json" > "$CFG/users.json.tmp"
    mv "$CFG/users.json.tmp" "$CFG/users.json"
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 2

    # 4b. Updating alice's sshPublicKeys invalidates the cached build, forwards the new
    #     sshPublicKeysJson to eval-product.nix (dispatching aliceActV2 without touching
    #     $WORK/next-pkg), and updates the stamp + generation.
    jq '.alice.sshPublicKeys = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestAliceKey2 alice@example.com"]' "$CFG/users.json" > "$CFG/users.json.tmp"
    mv "$CFG/users.json.tmp" "$CFG/users.json"
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test "$(wc -l < "$WORK/builds.log")" -eq 3
    test "$(cat "$HOME_ALICE/.config/managed.conf")" = "alice-v2"
    grep -q 'AAAAC3NzaC1lZDI1NTE5AAAAITestAliceKey2' "$HOME_ALICE/.local/state/keystone/home-applied.json"

    # 5. Moving personal flake ref restores repeated drift and picks up updated store paths.
    printf '%s\n' "${ncrmroActV1}" > "$WORK/next-pkg"
    KS_TEST_CALLER="ncrmro" KS_HOME_DIR_OVERRIDE="$HOME_NCRMRO" bash ${../../modules/os/scripts/ks-home-apply.sh} ncrmro
    test "$(wc -l < "$WORK/builds.log")" -eq 4
    test -L "$HOME_NCRMRO/.config/managed.conf"
    test "$(cat "$HOME_NCRMRO/.config/managed.conf")" = "ncrmro-v1"

    rm -f "$HOME_NCRMRO/.config/managed.conf"
    printf 'ncrmro-drift\n' > "$HOME_NCRMRO/.config/managed.conf"
    KS_TEST_CALLER="ncrmro" KS_HOME_DIR_OVERRIDE="$HOME_NCRMRO" bash ${../../modules/os/scripts/ks-home-apply.sh} ncrmro
    test "$(wc -l < "$WORK/builds.log")" -eq 5
    test -L "$HOME_NCRMRO/.config/managed.conf"
    test "$(cat "$HOME_NCRMRO/.config/managed.conf")" = "ncrmro-v1"

    printf '%s\n' "${ncrmroActV2}" > "$WORK/next-pkg"
    KS_TEST_CALLER="ncrmro" KS_HOME_DIR_OVERRIDE="$HOME_NCRMRO" bash ${../../modules/os/scripts/ks-home-apply.sh} ncrmro
    test "$(wc -l < "$WORK/builds.log")" -eq 6
    test -L "$HOME_NCRMRO/.config/managed.conf"
    test "$(cat "$HOME_NCRMRO/.config/managed.conf")" = "ncrmro-v2"

    # 6. Concurrent reconciliation serialization: holding the per-user lock blocks a
    #    second ks-home-apply invocation until the lock holder finishes, AND the
    #    waiting invocation reads users.json AFTER acquiring the lock so it observes
    #    changes written while it waited instead of clobbering them with stale config.
    LOCK_PATH="$HOME_ALICE/.local/state/keystone/home-apply.lock"
    (
      exec 8>"$LOCK_PATH"
      flock 8
      touch "$WORK/lock-held"
      sleep 1
      jq '.alice.email = "alice-after-lock@example.com"' "$CFG/users.json" > "$CFG/users.json.tmp"
      mv "$CFG/users.json.tmp" "$CFG/users.json"
      touch "$WORK/lock-released"
    ) &
    HOLDER_PID=$!
    while [ ! -f "$WORK/lock-held" ]; do sleep 0.05; done
    KS_TEST_CALLER="alice" KS_HOME_DIR_OVERRIDE="$HOME_ALICE" bash ${../../modules/os/scripts/ks-home-apply.sh} alice
    test -f "$WORK/lock-released"
    wait "$HOLDER_PID"
    grep -q 'alice-after-lock@example.com' "$HOME_ALICE/.local/state/keystone/home-applied.json"

    touch "$out"
  ''
