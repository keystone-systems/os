# Server module evaluation test
#
# Verifies that the thin server module evaluates and that the Headscale
# integration it carries still produces DNS records and the ACL policy file.
# The server module no longer runs applications; those live in Kubernetes.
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

  record = {
    name = "photos.example.com";
    type = "A";
    value = "100.64.0.6";
  };
  manualRecord = {
    name = "custom.example.com";
    type = "A";
    value = "100.64.0.99";
  };
  rule = {
    action = "accept";
    src = [ "tag:svc-immich" ];
    dst = [ "tag:svc-immich-ml:3003" ];
  };

  # The headscale-dns and headscale-acl exports are imported next to the
  # server module, as a consumer does on its Headscale host.
  headscale = evaluate [
    self.nixosModules.headscale-dns
    self.nixosModules.headscale-acl
    {
      keystone.headscale = {
        enable = true;
        dnsRecords = [ (builtins.removeAttrs record [ "type" ]) ];
        extraRecords = [ manualRecord ];
        aclRules = [ rule ];
        generatedTagOwners."tag:svc-immich" = [ "alice@" ];
        tagOwners."tag:server" = [ "alice@" ];
      };
    }
  ];

  policy = builtins.fromJSON headscale.config.environment.etc."headscale/acl.hujson".text;
in
assert !(bare.options.keystone ? server);
assert bare.config.keystone.domain == "example.com";
assert !bare.config.services.nginx.enable;
assert !bare.config.keystone.headscale.enable;
assert
  headscale.config.services.headscale.settings.dns.extra_records == [
    record
    manualRecord
  ];
assert policy.acls == [ rule ];
assert
  policy.tagOwners == {
    "tag:server" = [ "alice@" ];
    "tag:svc-immich" = [ "alice@" ];
  };
pkgs.runCommand "test-server-evaluation" { } ''
  echo "Server module evaluation tests"
  echo "  - the server module declares no options under the removed server namespace"
  echo "  - keystone.headscale merges DNS records and writes the ACL policy"
  touch $out
''
