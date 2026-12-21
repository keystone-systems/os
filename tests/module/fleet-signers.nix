# Evaluate the module's actual assertions without building a VM.
{ pkgs }:
let
  global = "global-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
  fleet = "fleet-1:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBA=";
  accepts =
    key:
    let
      module = import ../../modules/os/fleet-activation.nix {
        inherit pkgs;
        inherit (pkgs) lib;
        config = {
          services.openssh.enable = true;
          security.sudo.enable = true;
          networking.hostName = "machine";
          keystone.os.ssh.trustedUserCaKeys = [ ];
          nix.settings.trusted-public-keys = [ global ];
          nix.settings.extra-trusted-public-keys = [ "extra-1:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCA=" ];
          keystone.security.fleetActivation = {
            enable = true;
            trustedPublicKeys = [ key ];
            verifierPublicKey = "fixture";
          };
        };
      };
    in
    builtins.all (item: item.assertion) module.config.content.assertions;
in
assert accepts fleet;
assert !(accepts global);
assert !(accepts "alias:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=");
assert !(accepts "global-1:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBA=");
assert !(accepts "alias:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCA=");
pkgs.runCommand "fleet-signer-isolation" { } "touch $out"
