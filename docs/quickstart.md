---
title: Install Keystone OS (Fleet / Operator Quickstart)
description: Scaffold your keystone-config repository, install a host with a per-host LUKS key, and complete guided Secure Boot + TPM 2.0 onboarding
---

# Keystone OS quickstart (Fleet / Operator)

> **Have a pre-imaged Keystone NAS appliance?** You do **not** need Nix, Git,
> Docker, or SSH. Plug in your appliance and open `https://keystone.local` in
> your browser (currently in pilot). This guide is for **Fleet / Operator**
> machines managed declaratively from your own `keystone-config` repository.

> **Use spare hardware or a virtual machine.** Installation erases the disk you
> select. There is no hardcoded default password: the installer requires an SSH
> key you control, generates a random temporary first-boot disk unlock key, and
> `keystone-onboard` then generates and confirms your permanent per-host
> recovery key (with QR code), enrolls UEFI Secure Boot (`lanzaboote`), and
> binds TPM 2.0 (`PCR 1+7`).

## What you need

- An x86-64 UEFI target with TPM 2.0 and a disk you can erase
- A second computer (your **driver**) with Nix (to build your key-authorized
  ISO) and Docker/Podman (or Nix) to run the installer
- A USB drive large enough for the installer ISO (~1.4 GB)
- A trusted local network connecting both computers

## 1. Create and own your `keystone-config` repository

Your machines are declared in **your own** Git repository (`keystone-config`).
Upstream `ks.systems/os` is only a pinned flake input — you never edit upstream
to configure your hosts.

```bash
mkdir -p "$HOME/repos/$USER"
nix flake new -t github:keystone-systems/os "$HOME/repos/$USER/ks-config"
cd "$HOME/repos/$USER/ks-config"
git init -b main
```

Edit `flake.nix`. For independent terminal and desktop updates,
[check the Keystone pin](keystone/client.md) before building the ISO.

1. Set `admin.username`, `admin.fullName`, `admin.email`, and `defaults.timeZone`.
2. **Required before install:** Add your driver's SSH public key (e.g.
   `~/.ssh/id_ed25519.pub`) to `admin.sshKeys`. Keep `initialPassword = null`
   (SSH keys only; you can set a local password after first boot with `passwd`).
3. Remove unused example hosts from `hosts = { ... }` (for a single laptop,
   remove `server` and `macbook` so fleet-wide `ks update` only targets real hosts).

Commit your initial config and push it to your own private Git remote (Forgejo,
GitHub, etc.):

```bash
git add .
git commit -m "chore: initial keystone-config"
printf 'Private Git URL: '
read -r repo_url
git remote add origin "$repo_url"
git push -u origin main
```

Keep SSH private keys, recovery keys, and `.keystone-install/` outside Git.

## 2. Build and boot your key-authorized installer ISO

Build the installer ISO from your `keystone-config` repo — this automatically
bakes your `admin.sshKeys` into the live ISO's `root` account:

```bash
nix build .#iso
```

*(The published generic `keystoneIso` release artifact has no baked-in root SSH
keys and uses a per-boot one-time `ks-bootstrap` password for the native-app
onboarding protocol; for CLI/`nixos-anywhere` installs, build `.#iso` from your
`keystone-config`.)*

Write `result/iso/*.iso` to a USB drive (`nix develop -c iso-burn-usb`, or
GNOME Disks / KDE ISO Image Writer / balenaEtcher — never copy as a regular
file).

In the target's UEFI/BIOS firmware settings, clear Secure Boot keys so firmware
is in **Setup Mode** (`keystone-onboard` requires Setup Mode to enroll
`lanzaboote` keys).

Boot the target from the USB drive. On the target console, note its LAN IPv4
address and inspect its disks:

```bash
ip -brief address
lsblk -d -o NAME,PATH,SIZE,MODEL,SERIAL,TRAN
ls -l /dev/disk/by-id/
```

Update `hosts/laptop/hardware.nix` in your `keystone-config`:

1. Replace `__KEYSTONE_DISK__` with the target's stable `/dev/disk/by-id/...` path.
2. Merge hardware modules from `nixos-generate-config --show-hardware-config`
   while keeping Keystone's storage and `networking.hostId` settings.
3. Set a unique eight-character hexadecimal `networking.hostId` for ZFS.

Commit your `hardware.nix` update before installing.

## 3. Run the installer container

Download and load the matching installer container archive (or run
`ks-fleet install` directly if Nix is installed on your driver):

```bash
curl -LO https://github.com/keystone-systems/os/releases/download/v0.13.0-rc.2/keystone-installer-v0.13.0-rc.2-x86_64-linux.oci.tar.gz
gzip -dc keystone-installer-v0.13.0-rc.2-x86_64-linux.oci.tar.gz | docker load
```

Run the installer from your `keystone-config` directory, mounting your SSH
private key read-only and passing `--ssh-key /keys/id`:

```bash
mkdir -p "$HOME/.local/state/keystone-installer"

docker run --rm -it \
  -v "$PWD:/workspace" \
  -v "$HOME/.ssh/id_ed25519:/keys/id:ro" \
  -v "$HOME/.local/state/keystone-installer:/state" \
  ghcr.io/keystone-systems/os-installer:v0.13.0-rc.2 \
  install --target 192.168.1.100 --flake /workspace#laptop --ssh-key /keys/id
```

The installer container:

1. Authenticates to `root@<target>` with your SSH key and prints its SSH
   fingerprint and disk inventory.
2. Verifies the flake declares a runtime `/run/*` LUKS key path and at least
   one SSH key for your admin user.
3. Generates a random 256-bit **temporary first-boot disk unlock key** and
   prints it to your terminal only (never written to logs or the Nix store).
4. Lists the exact disk(s) to be erased and requires you to type the exact
   `ERASE ...` confirmation line.
5. Runs `nixos-anywhere --disk-encryption-keys /run/keystone-disk-unlock` and
   reboots the target.

At the target console's first-boot disk prompt, enter the **temporary
first-boot disk unlock key** shown above. The installer waits for
`<username>@<target>` over SSH and verifies the installed revision, root
storage, and systemd units.

## 4. Complete guided Secure Boot + TPM 2.0 onboarding

TPM 2.0 auto-unlock is **not** active until you run `keystone-onboard` on the
installed host. SSH into the target as your admin user:

```bash
ssh <username>@192.168.1.100
```

First, set your local user password (if `sudo` requires a password on your
host) or check status:

```bash
sudo keystone-onboard --status
sudo keystone-onboard --wipe-bootstrap-password
```

`keystone-onboard --wipe-bootstrap-password` runs three deterministic phases:

1. **Permanent per-host LUKS2 recovery key:** Prompts once for your temporary
   first-boot unlock key, generates a permanent 8×8 `systemd-recovery` key,
   displays a **printable recovery card and UTF-8 QR code** directly to your
   terminal, requires you to confirm `FIRST_BLOCK-LAST_BLOCK`, verifies the key
   unlocks LUKS2, and removes the temporary first-boot password slot.
   *(Warning: `--wipe-bootstrap-password` removes all raw password slots during
   initial enrollment; omit it if you intentionally keep an additional raw
   passphrase. If you omitted it and want to wipe the temporary slot later, run
   `sudo systemd-cryptenroll <device> --wipe-slot=password`.)*
2. **UEFI Secure Boot (`lanzaboote`):** Verifies `/boot/EFI/*` bootloaders,
   stubs, and detached kernel/initrd payloads are signed by
   `/var/lib/sbctl/keys/db/db.pem` (signing them via `switch-to-configuration
   boot` if needed), enrolls firmware keys (`sbctl enroll-keys --microsoft`),
   and exits with code `75`.
3. **TPM 2.0 auto-unlock (`PCR 1+7`):** Reboot (`sudo systemctl reboot`),
   unlock once with your **permanent recovery key**, and re-run:
   ```bash
   sudo keystone-onboard
   ```
   This verifies `Secure Boot: enabled`, binds TPM 2.0 auto-unlock to **PCR 1
   (firmware config) + PCR 7 (Secure Boot policy)**, preserves your recovery
   key, and updates `keystone-trust-collector`.

Reboot once more (`sudo systemctl reboot`) to confirm unattended TPM 2.0
unlock. If firmware settings, Secure Boot keys, or hardware ever change (or you
move the disk to a new machine), the initrd falls back cleanly to your saved
recovery key; once booted, run `sudo keystone-onboard --re-enroll`.

## 5. Day-2: Manage your `keystone-config` codebase

On the installed host, sign in as the admin. Once that account has read
access to your private remote, clone into the path recorded by the OS
(default `/home/<admin>/repos/<admin>/ks-config`). Skip cloning if it already exists.

```bash
config_dir=$(cat /run/current-system/keystone-system-flake)
printf 'Private Git URL: '
read -r repo_url
git clone "$repo_url" "$config_dir"
cd "$config_dir"
```

To check your login environment independently of the OS, follow the
[client update and recovery guide](keystone/client.md).

Day-2 workflow — edit `flake.nix` or `hosts/<host>/configuration.nix`, commit,
and deploy:

| Command | What it does |
|---|---|
| `ks --flake "$PWD" switch laptop` | Build and activate your current local checkout on `laptop` (no `git pull`) |
| `ks --flake "$PWD" update --dry-run laptop` | Preview what `ks update` would deploy to `laptop` |
| `ks --flake "$PWD" update laptop` | Pull latest Git commits and deploy `laptop` |
| `ks --flake "$PWD" update --lock laptop` | Pull, relock `flake.lock` (updating pinned `keystone` / `nixpkgs`), commit, push, and deploy `laptop` |

*(Always pass an explicit host name like `laptop` unless you want `ks update`
to target every host declared in `nixosConfigurations`.)*

## Next steps & references

- [Full progressive onboarding walkthrough](keystone/onboarding.md)
- [Understand `keystone-config` and `mkSystemFlake`](keystone/keystone-config.md)
- [TPM 2.0 & Secure Boot onboarding reference](os/tpm-enrollment.md)
- [TPM 2.0 PCR and security posture matrix](generated/pcr-posture-matrix.md)
- [Build the installer ISO from source](os/iso-generation.md)
