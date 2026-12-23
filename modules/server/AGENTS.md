# Server Module — Editing Guide (`modules/server/`)

Nix manages only the host. Applications run in Kubernetes. This directory
MUST NOT gain NixOS-native application modules, a reverse proxy, or
certificate management.

## What remains

| File | Export | Purpose |
|------|--------|---------|
| `default.nix` | `nixosModules.server` | Thin server host role. |

`nixosModules.server` also brings `keystone.domain` and the
`keystone.secrets.provided` interface (see `flake.nix`).
`mkSystemFlake` imports it for every `kind = "server"` host.
