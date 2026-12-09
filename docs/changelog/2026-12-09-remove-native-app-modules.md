# Remove the NixOS-native application modules

Nix now manages only the host. Every application runs in Kubernetes, so the
server role's application machinery and the native Immich module are removed.
This is a breaking change for any consumer that still sets a
`keystone.server.*` option.

## Removed

- `modules/server/{acme,nginx,dns,lib,vpn,monitoring,headscale}.nix`,
  `modules/server/observability/` and `modules/server/services/` (Immich,
  Vaultwarden, Grafana and its four dashboards, Prometheus, Loki, Headscale,
  Miniflux, AdGuard, SeaweedFS, journal-remote proxy).
- The options `keystone.server.{enable,acme,tailscaleIP,generatedDNSRecords,services,_enabledServices,vpn,monitoring,headscale}`.
  The whole `keystone.server` namespace is gone.
- `modules/os/immich.nix` and its options `keystone.os.services.immich.*`.
- `docs/os/server.md`, and the server-service cases in
  `tests/module/server-evaluation.nix`.

**Behaviour that went with the modules.** A host that enabled the server role
got nginx with TCP 80 and 443 open, the `acme` and `nginx` accounts, a wildcard
certificate, and generated DNS records. A host named in
`keystone.services.immich.host` or `immich.workers` got the Immich service, the
`immich` account, the `tag:svc-immich` or `tag:svc-immich-ml` Tailscale tag and
(workers) TCP 3003 on `tailscale0`. A host named in
`keystone.services.vaultwarden.host` no longer has Vaultwarden enabled for it.
A consumer that needs any of these must declare it itself.

## Kept

- `keystone.nixosModules.server`, `lib.mkServer` and `kind = "server"`. The
  server module is now thin: it brings `keystone.domain`, the
  `keystone.services` registry, the `keystone.secrets.provided` interface and
  the Headscale DNS options.
- `keystone.headscale.*` (`modules/server/headscale/`, exported as
  `headscale-dns` and `headscale-acl`). The files did not move. Nothing
  generates `dnsRecords` any more; the consumer supplies the list.
- The `keystone.services` registry, including `immich.{host,workers}`,
  `vaultwarden.{host,domain}`, `generatedACLRules` and `generatedTagOwners`.
  The host entries are metadata. The Immich entries still produce the
  generated Headscale ACL rules and tag owners, and the Vaultwarden entries
  still default the terminal `rbw` client on.
- Host-level modules: `keystone.os.services.{avahi,eternalTerminal,firewall,resolved,airplay,ollama}`,
  `keystone.os.observability` (node exporter), `keystone.os.alloy` (telemetry
  agent),
  `keystone.os.containers` (Podman), `keystone.os.storage.deviceBackups` (Samba backup
  target) and `modules/os/nas-experimental/` (K3s host profile for the weekly
  release tests). They configure the host, not an application.

## Journal upload removed

`keystone.os.journalRemote` (`modules/os/journal-remote.nix`), the
`journalRemote` host registry field, REQ-020, the `tool.journal-remote`
convention and the three `os-evaluation` cases are deleted. The fleet reads
logs through Loki; the nginx endpoint that fronted the journal receiver went
with the server role, and no consumer enabled the module.

## Validation

- `bin/check-native.sh` and the `weekly-release-policy` job commands pass.
  `nixfmt` leaves the tracked Nix files unchanged.
- `nix flake check --no-build` fails, exactly as it does on `main`
  (`bff6ae02`): the same 15 outputs fail on both with the same errors. The
  causes are the removed Linux 7.1 kernel package, the `ks-demo-luks`
  example's `boot.initrd.systemd.enable`, and a failing assertion in
  `cached-user-share-evaluation`. None comes from this change. Ten checks,
  `os-evaluation` among them, do not evaluate on either side, so they give no
  evidence about this change. `server-evaluation`, `template-evaluation` and
  `template-update-channel` build.
- `server-evaluation` now asserts that the server module declares no
  `keystone.server` options and that `keystone.headscale` produces
  `extra_records` and the ACL policy file.
- The `ks-config` flake (branch `refactor/ocean-nix-host-only`) evaluates all
  eleven hosts and both Home Manager configurations against this branch. For
  Ocean and Mercury the firewall ports, user names, systemd unit names and
  Mercury's Headscale records and ACL policy are identical to `main`.
- No VM tests were run.

## Outstanding

- This change MUST merge only after the `ks-config` host-only change lands.
- `packages/keystone-ha` is still a flake package output
  (`keystone-ha-tui-client`). No removed module referenced it. It is left in
  place.
- Not touched: `conventions/` (several files still describe
  `keystone.server.services.*`, the Grafana dashboards and the nginx journal
  proxy), `docs/milestones/`, `docs/releases/`, `CHANGELOG.md` history,
  `docs/specs/REQ-017` and `REQ-024` (they still name the removed modules),
  and `tests/flake.nix`, which still references the `agent-isolation` test
  removed earlier. In `examples/` only the two `keystone.server.enable` lines
  were dropped; the examples were already stale.
- The failing `nix flake check --no-build` on `main` needs its own fix.
  Until then `os-evaluation` does not evaluate.

## Review cleanup

- The Grafana dashboard convention and REQ-017 no longer describe Nix
  provisioning of Grafana.
- Left as is: `nixosModules.server` now only adds the Headscale DNS import,
  and `keystone.services.mail.host` has no reader in this repository. Both
  stay because consumer flakes still reference them.
