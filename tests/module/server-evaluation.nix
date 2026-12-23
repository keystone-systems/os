# Server module evaluation test
#
# Verifies that the thin server module evaluates cleanly without legacy
# application, service-registry, or Headscale modules.
#
# Build: nix build .#checks.x86_64-linux.server-evaluation
#
{
  pkgs,
  self,
  nixpkgs ? null,
}:
let
  nixosSystem =
    if nixpkgs != null then
      nixpkgs.lib.nixosSystem
    else
      import "${pkgs.path}/nixos/lib/eval-config.nix";

  evaluate =
    modules:
    nixosSystem {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.repos
        self.nixosModules.server
        {
          # Minimal required config for evaluation
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          fileSystems."/" = {
            device = "/dev/vda1";
            fsType = "ext4";
          };
        }
      ]
      ++ modules;
    };

  bare = evaluate [ { keystone.domain = "example.com"; } ];
in
assert !(bare.options.keystone ? server);
assert !(bare.options.keystone ? headscale);
assert !(bare.options.keystone ? services);
assert bare.config.keystone.domain == "example.com";
assert !bare.config.services.nginx.enable;
pkgs.runCommand "test-server-evaluation" { } ''
  echo "Server module evaluation tests"
  echo "  - the server module declares no options under the removed server, headscale, or services namespaces"
  touch $out
''
