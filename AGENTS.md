# Keystone

@CONTRIBUTOR.md — development workflow, verification commands, and deployment flow
@docs/personas.md — primary user personas (User 1 Fleet Operator vs. User 2 NAS Appliance)
@docs/design-partners.md — active design partners and acceptance-weighting rules

Always read `docs/personas.md` and `docs/design-partners.md` first and weigh
every architectural, UX, security, and test decision against both.

Keystone is a NixOS-based self-sovereign infrastructure platform for deploying secure,
encrypted infrastructure on any hardware. It provides declarative modules for the
host operating system. Applications run in Kubernetes, not as NixOS services.
`ks.systems/terminal` owns terminal tooling.
`ks.systems/desktop` owns desktop environments and depends on the terminal
product.

## Fleet model

A keystone system is a **fleet of hosts configured as a whole** in a single
git-committed consumer flake (e.g., `nixos-config` or `keystone-config`).
Nix manages only the host layer. The `keystone.services` registry records
which host fronts each service; it enables client configuration, not servers.
A typical deployment:

- **Workstation** — primary desktop, GPU, full development environment
- **Laptop** — thin client, remotes into workstation via SSH or Eternal Terminal
- **Server/NAS** — headless host, storage, and the Kubernetes node that runs applications
- **Offsite/VPS** — backup target, public-facing reverse proxy, or Headscale coordinator

Bare `ks update` and `ks update --lock` target the fleet. Name the intended
host explicitly, or use `ks update --client` for the current user's home.

## Modules

- `modules/os/` — Core OS: storage, Secure Boot, TPM, users, SSH, containers, K3s node, Tailscale
- `ks.systems/terminal` input — Home Manager terminal product for headless, desktop, Linux, and macOS users
- `modules/desktop/` — keystone glue only (`keystone-glue.nix`); the desktop implementation lives in the ks.systems/desktop flake (the `desktop` input)
- `modules/server/` — Server host role: thin module plus the Headscale DNS and ACL imports
- `modules/notes/` — Zettelkasten notebook management via zk

## Docs

- `docs/index.md` — entry point for users
- `docs/milestones/` — product deliverables, one dir per GitHub milestone (`M<N>-<slug>/`)
- `docs/specs/` — normative requirement specs (`REQ-NNN-<slug>.md`, flat files)
- `docs/releases/` — release artifacts and per-tag release notes
- `docs/{os,desktop,cluster,research,posts}/` — topical guides and supporting material
- `conventions/` — project-level conventions (process, code style, archetypes)

## Packages

- `packages/ks/` — Keystone CLI (stdlib Python `ks_cli` / `ks.py`): build, deploy, approve, secrets, hardware-key
- `ks.systems/terminal` input — Terminal packages and editable starter templates
- `packages/keystone-ha/` — Home-assistant integration

## Flake Exports

### NixOS Modules (`keystone.nixosModules.*`)

| Module | Description |
|---|---|
| `operating-system` | Core OS — storage, Secure Boot, TPM, users (includes disko + lanzaboote) |
| `server` | Server host role (domain, service registry, secrets interface, Headscale DNS options) |
| `desktop` | Desktop environments — re-export of ks.systems/desktop plus keystone glue |
| `hardwareKey` | YubiKey/FIDO2 support |
| `isoInstaller` | Bootable installer |
| `experimental` | Experimental feature flag (`keystone.experimental`) |
| `domain`, `hosts`, `repos`, `services`, `keys` | Shared options modules |
| `headscale-dns`, `headscale-acl` | Feed DNS records and ACL rules to the headscale host (`keystone.headscale`) |

### Home Manager modules

This repository exports `desktop` and `notes`. Consumers MUST import
`terminal.homeModules.default` directly from the `ks.systems/terminal` input.
The OS wrapper imports it for managed NixOS users.

### Overlay (`pkgs.keystone.*`)

Terminal packages use `pkgs.keystone-terminal.*`. OS packages use
`pkgs.keystone.*`. Desktop packages use `pkgs.keystone-desktop.*`.

## Important Notes

- ZFS pool is **always** named `rpool`
- The `operating-system` module includes disko and lanzaboote — no separate import needed
- The terminal product is a Home Manager product. It MUST support headless hosts.
- The desktop product MUST depend on the terminal product.
- `keystone.repos` auto-populates from flake inputs; `keystone.development` enables local checkout paths
- `keystone.experimental` (default `false`) gates experimental features. Its shared declaration is obtained from the already-required `ks.systems/terminal` input.

## Keystone Config Repo

The **keystone config repo** is `ks-config` — the consumer flake that imports keystone
modules and declares per-host/per-user configuration. Keystone-managed repos live
under `~/repos/OWNER/REPO/`; `~/.keystone/repos/OWNER/REPO/` is legacy fallback only.

## Pull request workflow

PR mechanics — Forgejo pull request → required checks → review →
squash-merge → mirror `main` to GitHub, plus issue and milestone linkage —
live in
[`CONTRIBUTOR.md` § Pull request workflow](CONTRIBUTOR.md#pull-request-workflow).
Follow that section for every PR.

## Tailscale service ordering

Tailnet listeners MUST bind only their configured Tailscale address. Prefer
native nonblocking support for binding before the interface is ready when the
service supports it. Otherwise use normal systemd ordering: `After=` plus
`Wants=tailscaled.service` starts after the daemon and stops before it.
User units cannot order against system units; express any cross-manager edge
in the NixOS system-manager configuration.

Do not add readiness polling, sleeps, retry/restart loops, or startup/shutdown
wait guards to hide ordering races. Network readiness MUST NOT block boot,
login, or shutdown. Daemon startup ordering is not proof that an address is
assigned; verify the service's binding behavior without a wildcard fallback.
