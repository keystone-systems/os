{
  pkgs,
  ...
}:
pkgs.runCommand "test-ks-age-identity"
  {
    nativeBuildInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.python3
    ];
  }
  ''
    mkdir -p ks_pkg
    cp -r ${../../packages/ks/ks_cli} ks_pkg/ks_cli
    bash ${../ks-age-identity.sh} ks_pkg
    touch "$out"
  ''
