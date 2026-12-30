---
title: Update your terminal or desktop
description: Build, activate and recover a local Home Manager profile on Keystone Linux
---

# Update your terminal or desktop

On an installed Keystone Linux host, sign in as the user whose home you want to
change. Run `ks --help` and look for `update --client`. If it is missing, the
installed CLI lacks client support. The template pin `v0.13.0-rc.2` predates
this feature. For a new install, choose a Keystone revision with client support
before building the ISO. One known revision for `inputs.keystone.url` is
`github:keystone-systems/os/6f8bfa047dd250ea5fecd0a8664779ba56c75a0d`.
For an existing fleet, check your current revision first to avoid downgrading.
After changing the pin, run `nix flake lock`, review and commit the lock file
and deploy the intended host before continuing.

## Check before applying

```bash
ks update --client --build
```

A successful build prints an activation package under `/nix/store`. It leaves
your active profile and last successful activation record alone, and runs
without blocking on an active reconciliation lock. If the command
says management is disabled, check the user settings below before continuing.

To apply that user's declared profile, run `ks update --client` without sudo.
Look for `ks-home-apply: reconciled`, then open a fresh terminal and check a tool
you expect to have. Restart applications that inherited an old PATH. A client
update runs Home Manager only. It does not pull Git changes, rebuild NixOS or
deploy other hosts. **Bare `ks update` targets the fleet.**

When the host enables `keystone.os.homeManager.signedCache`, clean flake
revisions with a verified signed channel manifest are substituted directly from
the binary cache (`require-sigs = true`) and activated with zero local Nix
evaluation. Pass `--local-build` (or `--dev`) to bypass the signed cache
channel and evaluate/build locally.

## Choose the source

The running OS supplies the user settings. For a declared user, Keystone
selects the first matching option under `keystone.os.users.<name>`:

1. `home.flake` selects your own Home Manager flake.
2. `desktop.enable = true` selects the bundled desktop.
3. `terminal.enable = true` selects the bundled terminal.

With none selected, reconciliation skips that user. Desktop and terminal
are profiles for the same home. Activating one replaces the previous profile.

To try a local flake that exports `homeConfigurations.linux-desktop`, run
this **from that flake's directory**:

```bash
ks update --client --home-flake "$PWD#linux-desktop" --build
```

Omit `--build` to apply it once. Without a profile suffix Keystone looks for
`user@hostname` using your login name and the short hostname. To keep the
choice, set the source in the host's NixOS configuration and deploy that host
once. For example, for user `ada` with a checkout at `/home/ada/dotfiles`:

```nix
keystone.os.users.ada.home.flake = "/home/ada/dotfiles#linux-desktop";
```

Add packages in that flake's Home Manager modules. Subsequent edits to the
local checkout can be applied with `ks update --client` alone. If you want
changes merged elsewhere, first fast-forward the clean checkout with
`git pull --ff-only`. Changing only the contents of a local profile at the
same path may leave the OS service's restart triggers unchanged. Run the
client command on the affected machine to apply those edits.

## Recover from a broken personal flake

Keep a working shell open. First test the terminal pinned by the running OS:

```bash
ks update --client --debug terminal --build
```

Use `desktop` to test the OS desktop product. It follows the configured
desktop environment. On GNOME it does not restore personal extensions or
Hyprland settings. Add `--offline` if the required
inputs and packages are cached. If the build works and you need a fallback,
run `ks update --client --debug terminal` to replace the active profile.
This can remove personal tools and GUI apps. It leaves the declaration intact.
After fixing your flake, run `ks update --client --build` and then
`ks update --client` to restore it. Automatic reconciliation also uses the
declaration.

## Diagnose and roll back

For manual updates, read the error in the invoking terminal. For automatic
updates, inspect the system unit and this boot's log:

```bash
systemctl status "ks-home-apply@$(id -un).service"
journalctl -b -u "ks-home-apply@$(id -un).service"
```

The service allows five starts in five minutes. Outside airgap mode a timer
retries failed or pending profiles roughly every 15 minutes. NetworkManager
can also trigger a retry on reconnect. A successful retry can replace a
temporary debug profile with your declared one.

A failed build leaves the active profile in place. If activation changed your
home, revert the offending edit in the source repository, rebuild and apply
the corrected profile. For a local Git flake you can also test a known-good
revision in a separate checkout with `--home-flake` before restoring it.
Inspect conflicting files before restoring any backups. By default, files
backed up during activation get a suffix like `.hm-backup-20261229T120000Z-1234`.
