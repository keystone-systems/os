# Server Module — Editing Guide (`modules/server/`)

Nix manages only the host. Applications run in Kubernetes. This directory
MUST NOT gain NixOS-native application modules, a reverse proxy, or
certificate management.

## What remains

| File | Export | Purpose |
|------|--------|---------|
| `default.nix` | `nixosModules.server` | Thin server host role. Imports `headscale/dns-import.nix`. |
| `headscale/dns-import.nix` | `nixosModules.headscale-dns` | `keystone.headscale.{enable,dnsRecords,extraRecords}` |
| `headscale/acl-import.nix` | `nixosModules.headscale-acl` | `keystone.headscale.{tagOwners,staticACLs,generatedTagOwners,aclRules}` |

`nixosModules.server` also brings `keystone.domain`, the `keystone.services`
registry, and the `keystone.secrets.provided` interface (see `flake.nix`).
`mkSystemFlake` imports it for every `kind = "server"` host.

## Headscale integration

```nix
keystone.headscale = {
  enable = true;
  dnsRecords = [ { name = "photos.example.com"; value = "100.64.0.6"; } ];
  aclRules = oceanConfig.keystone.services.generatedACLRules;
  generatedTagOwners = oceanConfig.keystone.services.generatedTagOwners;
};
```

The consumer flake supplies the DNS records. Nothing generates them. The
module writes `services.headscale.settings.dns.extra_records` and
`/etc/headscale/acl.hujson`; it does not enable Headscale itself.

Keep both Headscale files as plain path exports. A consumer imports them next
to `nixosModules.server`, and only same-path imports are deduplicated.
