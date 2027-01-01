---
title: Keystone Documentation
description: Getting started with Keystone OS, the Keystone terminal module, and keystone-config
---

# Keystone Documentation

Keystone supports three adoption paths on one shared platform:

- **Pre-imaged Keystone NAS Appliance (zero-CLI pilot):** Plug in your appliance and open the setup address supplied with the device in Chrome or Safari. You do **not** need Git, Nix, SSH, a hardware security key, or manual TPM commands.
- **Keystone OS Fleet / Operator (declarative Git + NixOS):** Full-machine ownership of servers, workstations, and laptops declared in your own `keystone-config` Git repository.
- **Keystone terminal module:** Portable developer environment on an existing macOS, Linux, or NixOS system.

## Choose your path

### Pre-imaged Keystone NAS Appliance (Zero-CLI)

If you received a pre-imaged Keystone NAS appliance, **stop here — do not follow the CLI/ISO instructions below.** Connect power and Ethernet, open the setup address supplied with the appliance from your laptop or phone browser, and follow the guided browser pairing and passkey enrollment flow (no terminal or hardware security key required). See the [Keystone Services appliance onboarding contract](https://git.ncrmro.com/ks/services/src/branch/main/docs/onboarding-and-test-contract.md) for pilot requirements, or read [Thinking About Data and Storage](os/data-and-storage.md#part-1-how-to-think-about-your-data) if you want to know how your photos, mirrors, snapshots, and encrypted backups work under the hood.

### Keystone OS (Fleet / Operator)

Choose Keystone OS when you want Keystone to manage the machine itself.

Use this path for:

- Servers
- Workstations
- Laptops
- Fresh NixOS installs
- Existing NixOS systems you want to reconfigure around Keystone modules

What you get:

- Disk layout and installation flow
- Secure Boot and TPM support
- ZFS-based storage defaults
- User management
- Optional desktop environment
- The Keystone terminal environment included for users who enable it

Start here:

- [Quickstart: install from the ISO and Docker container](quickstart.md)

Reference and advanced installation guides:

- [ISO Generation](os/iso-generation.md)
- [Installer cache warming](os/installer-cache.md)
- [Keystone OS install](os/installation.md)
- [Thinking About Data and Storage](os/data-and-storage.md) — pools, datasets, zvols, snapshots, modern filesystems, and zero-key off-site replication (see also [NAS disk layout](os/network_attached_storage.md))
- [Power management diagnostics](os/power-management.md)
- Host authentication and trust boundaries: [TPM 2.0 & Secure Boot](os/tpm-enrollment.md), [Hardware keys](os/hardware-keys.md), and [Hardware-backed remote administration](os/remote-administration.md) (for cluster OIDC, passkeys, and secret brokering, see [Keystone Services: Identity, Access, and Secret Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/identity-and-access.md))

### Keystone terminal module

Choose the Keystone terminal module when you want the Keystone developer experience without replacing your operating system.

Use this path for:

- macOS
- Existing Linux distributions
- Existing NixOS machines
- Remote development boxes
- Thin clients

What you get:

- Zsh, Helix, Zellij, Git, and core CLI tooling
- Reproducible development environments
- A consistent terminal workflow across machines

Start here:

- [Install the terminal environment](https://github.com/keystone-systems/terminal/blob/main/docs/terminal/tui-install.md)
- [Terminal module overview](https://github.com/keystone-systems/terminal/blob/main/docs/terminal/terminal.md)
- [Navigation guide](navigation.md)

## Core concept: `keystone-config` (your code vs. upstream)

`keystone-config` is **your** private Git repository — it holds your fleet inventory, host configs, SSH keys, and encrypted secrets. Upstream `ks.systems/os` is consumed read-only as a pinned `keystone` flake input; you never edit upstream `ks.systems/os` to configure your machines.

Create your config repository at the default path for your login:

```bash
mkdir -p "$HOME/repos/$USER"
nix flake new -t github:keystone-systems/os "$HOME/repos/$USER/ks-config"
cd "$HOME/repos/$USER/ks-config"
git init -b main && git add . && git commit -m "chore: scaffold keystone-config"
```

This template gives you:

- `flake.nix` — fleet inventory (`admin`, `defaults`, `shared`, and `hosts`) wired to `keystone.lib.mkSystemFlake`
- `hosts/<name>/configuration.nix` — per-host roles, desktop/server flags, and overrides
- `hosts/<name>/hardware.nix` — machine-specific hardware modules, stable disk path, and ZFS `hostId`
- `secrets/` — sops-encrypted host/service secrets (never commit plaintext keys)
- `docs/keystone/` — local copy of the onboarding and `mkSystemFlake` guides

Day-2 workflow once installed: edit files in your `keystone-config`, commit, push to your private Git remote, and deploy with `ks --flake "$PWD" switch laptop` (local checkout) or `ks --flake "$PWD" update --lock laptop` (pull, relock inputs, commit, push, and deploy).

For user-only changes, [update your terminal or desktop](keystone/client.md).

## Recommended decisions

### If you are new to Keystone

Start with **one machine** and **one admin user** in `keystone-config`.

Recommended first decision:

- Use **Keystone OS** if you are provisioning a new server, workstation, or laptop
- Use the **terminal module** if you want Keystone’s CLI environment on a machine you already manage another way

### If you want the fastest safe first deployment

Follow the [ISO and Docker quickstart](quickstart.md). After installation, use
the [Terminal module overview](https://github.com/keystone-systems/terminal/blob/main/docs/terminal/terminal.md) and [navigation guide](navigation.md).

### If you are iterating or contributing

Keep development workflows separate from initial setup:

- [Developer workflow](https://github.com/keystone-systems/terminal/blob/main/docs/terminal/tui-developer-workflow.md)
- [Thin client workflow](https://github.com/keystone-systems/terminal/blob/main/docs/terminal/tui-developer-workflow-thin-client.md)
- [Testing procedures](os/testing-procedure.md)
- [VM testing](os/testing-vm.md)
- [ISO and OS VM testing](testing/iso-os-virtual-machine.md)
- [Newer-kernel/OpenZFS validation](os/zfs-kernel-compatibility.md#primary-validation-workflow)

## Quick Links

- **[Milestones](milestones/)** — current product deliverables, mirrored from GitHub milestones
- **[Specs](specs/)** — normative requirement specs (`REQ-NNN-slug.md`)
- **[Release notes](releasing.md)** - Release process and stable-release reference
- **[Past releases](releases/)** — release artifacts, summaries, and changelogs per tag
- **[Project posts](posts.md)** - Working-backwards and narrative project material
- **[Experimental features](experimental.md)** - Stability tiers and the `keystone.experimental` flag
- **[GitHub Repository](https://github.com/keystone-systems/os)** - Source code and issue tracking
- **[Create `keystone-config`](#core-concept-keystone-config)** - Scaffold a new Keystone configuration repo

## Contributing

We welcome contributions! Areas where help is particularly needed:

- Documentation improvements
- Testing and bug reports
- Security auditing
- Module development
- Platform support

Please see our [GitHub repository](https://github.com/keystone-systems/os) for details on how to get involved.

## Community & Support

- **Issues** - [GitHub Issues](https://github.com/keystone-systems/os/issues)
- **Discussions** - [GitHub Discussions](https://github.com/keystone-systems/os/discussions)
- **Security** - Report security issues privately via GitHub Security Advisories

## License

Keystone is open source software licensed under the [MIT License](https://github.com/keystone-systems/os/blob/main/LICENSE).

---

_This documentation is continuously updated. For the latest information, please check the [GitHub repository](https://github.com/keystone-systems/os)._
