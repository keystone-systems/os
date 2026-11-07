{
  nixpkgs,
  pkgs,
  module,
}:
let
  observer =
    (nixpkgs.lib.nixosSystem {
      system = pkgs.stdenv.hostPlatform.system;
      modules = [
        module
        { keystone.installer.remote.enable = true; }
      ];
    }).config.systemd.services.keystone-boot-security-observe;
  runtimePath = builtins.unsafeDiscardStringContext (observer.environment.PATH or "");
  required = with pkgs; [
    tpm2-tools
    util-linux
    cryptsetup
    systemd
  ];
in
assert nixpkgs.lib.all (
  tool:
  nixpkgs.lib.hasInfix (builtins.unsafeDiscardStringContext "${nixpkgs.lib.getBin tool}/bin") runtimePath
) required;
pkgs.runCommand "keystone-boot-observer-runtime" { } ''
  touch "$out"
''
