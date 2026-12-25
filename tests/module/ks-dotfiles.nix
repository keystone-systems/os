{ pkgs, ... }:
pkgs.runCommand "test-ks-dotfiles"
  {
    nativeBuildInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
      pkgs.jq
      pkgs.python3
    ];
  }
  ''
    mkdir -p packages/ks modules/os tests
    cp ${../../packages/ks/ks.py} packages/ks/ks.py
    cp -r ${../../packages/ks/ks_cli} packages/ks/ks_cli
    cp ${../../modules/os/dotfiles-test-guard.sh} modules/os/dotfiles-test-guard.sh
    cp ${../dotfiles-test-guard.sh} tests/dotfiles-test-guard.sh
    cp ${../ks-dotfiles-preflight.sh} tests/ks-dotfiles-preflight.sh
    cp ${../../modules/os/dotfiles-preflight.sh} modules/os/dotfiles-preflight.sh
    cp ${../dotfiles-preflight.sh} tests/dotfiles-preflight.sh
    chmod +x modules/os/dotfiles-test-guard.sh
    patchShebangs modules tests
    export HOSTNAME=fixture
    bash tests/dotfiles-preflight.sh
    bash tests/ks-dotfiles-preflight.sh
    bash tests/dotfiles-test-guard.sh
    touch "$out"
  ''
