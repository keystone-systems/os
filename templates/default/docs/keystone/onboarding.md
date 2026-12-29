---
title: Keystone onboarding
description: Progressive walkthrough from `nix flake new` to a fully-secured first host
---

# Keystone onboarding

This walkthrough takes a freshly scaffolded `keystone-config` and gets you to a
first running host. It is **progressive**: each step is independently readable,
makes one focused change, and ends with a "you should now see…" check. Stop
whenever it makes sense — you can carry on later from the same point without
re-reading earlier steps.

> Installed with the public ISO and Docker container? Follow the canonical
> [quickstart](https://git.ncrmro.com/ks.systems/os/src/branch/main/docs/quickstart.md)
> through its first-boot health
> check, then resume this walkthrough at
> [Step 6](#step-6--first-boot-housekeeping-per-host-ssh-key--password).
> Steps 0–5 below are the advanced build-from-source installation path.

The walkthrough assumes you have *one* current machine (call it your **driver**;
likely your MacBook or current Linux box) and are bringing up *one* new
**target** host (likely a fresh laptop or server). Steps 1–4 happen on the
driver, step 5 happens during install, steps 6–8 happen on the target after
first boot.

## What you'll have at the end

- The release installer ISO flashed to a USB stick and its matching controller
  image available through Docker or Podman.
- The target host installed, booting from its own disk, reachable over SSH.
- A per-host SSH key generated on the target — your driver's key was only the
  bootstrap.
- A verified per-host LUKS2 recovery key (printable card + QR code), UEFI
  Secure Boot (`lanzaboote`) enforced, and TPM 2.0 auto-unlock bound to PCR
  `1+7` via `keystone-onboard`.
- (Optional) A sops-encrypted GitHub PAT wired in so `ks update` and
  `nix flake update` don't trip the 60 req/hr anonymous rate limit.

## Anatomy of each step

Every numbered step below uses the same anatomy:

- **Goal** — what you'll have when the step is done.
- **Edit** — files to change, with the exact field.
- **Run** — commands.
- **Verify** — what success looks like.
- **If it fails** — one-line pointer.

---

## Step 0 — Decide your hosts

**Goal:** Pick the first host you want to bring up. This walkthrough scaffolds a
`laptop`. If you only need a server, use the `server` host instead — the
flow is the same, just substitute the name. The shipped `macbook` host is a
Home Manager-only target (no NixOS system, no ISO); see
`hosts/macbook/configuration.nix` for that flow.

**Edit:** Nothing yet.

**Run:** Read the host list. Each subdirectory under `hosts/` is one host:

```bash
ls hosts/
# laptop  macbook  server
```

**Verify:** You can name the one host you'll bring up first.

**If it fails:** You're in the wrong directory. `cd` into the repo you just
made with `nix flake new`.

---

## Step 1 — Fill in owner identity

For independent terminal and desktop updates,
[check the Keystone pin](client.md) before building the ISO.

**Goal:** Replace the `Your Name` / `admin@example.com` placeholders in
`flake.nix` with your real identity. This is the user that will be created on
every host.

> `flake.nix` is one call to `keystone.lib.mkSystemFlake`. See
> [`flake.md`](flake.md) for the full argument reference if you want
> context on what else you could pass.

**Edit:** `flake.nix`. Find the `admin` and `defaults` blocks (look for `TODO:`
markers) and set:

- `admin.username` — your login name (lowercase, no spaces). This is the Linux
  user account created on the target.
- `admin.fullName` — your display name.
- `admin.email` — used for Git commits made on the host.
- `defaults.timeZone` — IANA tz name, e.g. `America/Chicago` or `Europe/Berlin`.
  See `timedatectl list-timezones` on a Linux box.
- In `hosts = { ... }`, delete unused example hosts (for example `server` and
  `macbook` if you are starting with a single laptop) so fleet-wide `ks update`
  never tries to deploy unconfigured hosts.

Leave `initialPassword = null` (SSH key authentication only — you can set a local
console password in Step 6 with `passwd`).

**Run:**

```bash
nix flake check
```

**Verify:** `nix flake check` exits 0 with no errors. If the placeholders are
still present, the check should still pass — the placeholders don't break
evaluation, they're just wrong values.

**If it fails:** `nix flake check` errors usually point at the file and line.
Most likely cause at this stage: missing quotes around a string value, or
removed a comma.

---

## Step 2 — Add your driver's SSH key (REQUIRED before install)

**Goal:** Bake your *current machine's* SSH public key into both the installer
ISO and the installed administrator account. Because `initialPassword = null`,
an empty `admin.sshKeys` list will lock you out (the installer refuses to erase
a disk unless `admin.sshKeys` is non-empty).

This step uses your driver's existing key. You'll generate a new per-host key
*on the target* later (Step 6).

**Edit:** Find your driver's public key:

```bash
# On macOS / Linux
cat ~/.ssh/id_ed25519.pub        # preferred
cat ~/.ssh/id_rsa.pub            # fallback if no ed25519 key

# No key yet? Generate one:
ssh-keygen -t ed25519 -C "your@email"
```

Paste the full pubkey line into `flake.nix` under `admin.sshKeys`:

```nix
admin = {
  username = "...";
  fullName = "...";
  email = "...";
  initialPassword = null;
  sshKeys = [
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... your@driver"
  ];
};
```

**Run:**

```bash
grep -A2 sshKeys flake.nix
```

**Verify:** The grep output shows your key string.

**If it fails:** Common mistakes: forgetting the surrounding double quotes,
splitting the key across multiple lines, or pasting the *private* key by
accident. The public key starts with `ssh-` and is a single line.

---

## Step 3 — Build the installer ISO

**Goal:** Produce a bootable ISO at `result/iso/` with your SSH key embedded.

See [`os-installer.md`](os-installer.md) for cross-platform notes (building
an x86_64-linux ISO from an aarch64-darwin MacBook needs a remote builder or
relies on Hydra cache hits).

**Run:**

```bash
nix build .#iso
```

The ISO is a single artifact that bakes in installer targets for every Linux
host declared in `flake.nix` — you don't build a per-host ISO.

**Verify:**

```bash
ls -lh result/iso/
# -r--r--r-- 1 root root 1.4G ... keystone-server-installer-0.0.0.iso
```

A `.iso` file should be present and at least several hundred MB.

**Optional — preview the ISO in a VM before burning:**

```bash
nix develop -c iso-vm-preview   # opens a QEMU window, mirrors serial to your terminal
```

Confirms the ISO boots cleanly to a login prompt (or installer TUI) without
spending a USB write cycle. See [`os-installer.md`](os-installer.md) §
"Validate the ISO in a VM" for what to watch for.

**If it fails:** If the build wants to compile something huge from source
(GHC, Chromium, etc.), your Nix instance is missing the keystone cache. Add
`ks-systems.cachix.org` to `nix.settings.substituters` on your driver, or
build on a host that already has it (e.g. another keystone machine).

---

## Step 4 — Burn the ISO to USB

**Goal:** Write `result/iso/*.iso` to a USB stick.

**Run** (Linux + macOS):

```bash
# If you already built in Step 3:
nix develop -c iso-burn-usb

# To build and burn in one go (skips Step 3's manual `nix build .#iso`):
nix develop -c iso-burn-usb --build
```

(Or just `iso-burn-usb [--build]` from an activated dev shell or
direnv-loaded shell.)

The script lists only USB devices (internal disks are filtered out), shows
the picked device's model and partition layout, and requires you to type
`BURN` (uppercase) before any writes happen. See
[`os-installer.md`](os-installer.md) § "Write the ISO to USB" for what each
prompt means and for the manual `dd` fallback (required on Windows; use
Rufus in DD Image mode).

> **Warning:** Burning a USB stick destroys all data on the target. The
> script's USB-only filter prevents picking your driver disk, but if you
> drop down to raw `dd`, the entire safety is on you to verify the path
> immediately before running.

**Verify:** Plug the USB into the target host. Power on. Select the USB from
the UEFI boot menu. The Keystone installer banner appears on the screen.

**If it fails:** UEFI won't boot the USB → enter UEFI/BIOS firmware settings and
clear Secure Boot keys so firmware is in **Setup Mode** (Step 7 requires Setup
Mode to enroll `lanzaboote` keys). Wrong key bytes → re-burn, maybe the `dd`
was interrupted.

---

## Step 5 — Install the target

**Goal:** Use the release controller's pinned NixOS Anywhere to lay down the OS
on the target's local disk.

**Run:**

The installer auto-DHCPs and accepts your baked-in SSH key for `root`. Read the
IPv4 address on the target console (or run `ip -br address`). Update
`hosts/laptop/hardware.nix` with the target's stable `/dev/disk/by-id/...` path
(replacing `__KEYSTONE_DISK__`) and a unique 8-hex-char `networking.hostId`.

From the root of your `keystone-config` repository on your driver (mounting
your matching SSH private key read-only):

```bash
mkdir -p .keystone-install
docker run --rm -it \
  -v "$PWD:/workspace" \
  -v "$HOME/.ssh/id_ed25519:/keys/id:ro" \
  -v "$PWD/.keystone-install:/state" \
  ghcr.io/keystone-systems/os-installer:v0.13.0-rc.2 \
  install --target <installer-ip> --flake /workspace#laptop --ssh-key /keys/id
```

The controller:

1. Authenticates to `root@<installer-ip>` using your SSH key and prints its SSH
   fingerprint and hardware inventory.
2. Verifies `luksPasswordFile` is a runtime `/run/*` path and `admin.sshKeys`
   is non-empty.
3. Generates a random 256-bit **temporary first-boot disk unlock key** printed
   to your terminal only (never logged).
4. Evaluates the stable disk identifiers in `hosts/laptop/` and requires you
   to type an exact `ERASE ...` phrase.
5. Runs NixOS Anywhere with `--disk-encryption-keys /run/keystone-disk-unlock`
   and reboots.
6. Enter the **temporary first-boot disk unlock key** at the target's console.
7. Reconnects over SSH as `<username>@<installer-ip>` and checks the installed
   revision, root storage health, and failed systemd units.

Use only a trusted local network and do not expose the target to the Internet
during setup.

**Verify:** The target boots into the installed system and you can SSH in as
`<username>@<installer-ip>` with your SSH key.

---

## Step 5.5 — Own your `keystone-config` repository in Git

**Goal:** Put your `keystone-config` under Git so `ks update` and `ks switch`
can deploy Day-2 changes cleanly. Upstream `ks.systems/os` is only a pinned
flake input — your host configs live in **your** repository.

**Run:** On your driver (keep `.keystone-install/` and private keys out of Git):

```bash
git init -b main
git add flake.nix flake.lock hosts/ secrets/ docs/
git commit -m "chore: initial keystone-config"
printf 'Private Git URL: '
read -r repo_url
git remote add origin "$repo_url"
git push -u origin main
```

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
[client update and recovery guide](client.md).

---

## Step 6 — First-boot housekeeping (per-host SSH key + local password)

**Goal:** Two independent housekeeping tasks on the freshly-installed
host:

1. Set a local console/sudo password for your owner user (if you want one in
   addition to SSH key auth).
2. Generate a per-host SSH key that gives this target its own outbound
   identity — useful once the fleet has more than one host (so it can
   SSH to siblings) and required by Step 8 if you wire up sops
   (the host's pubkey becomes a recipient for system-scoped secrets).

The driver's bootstrap key in `admin.sshKeys` is *not* removed — it
continues to authorize inbound SSH from the driver. This step adds the
new target identity alongside it, not as a replacement.

**Edit:** Nothing in the repo yet — these changes happen *on the target*.

**Run:** On the target (SSH in as your owner user):

```bash
# 1. Set a local user password (optional on headless servers).
passwd

# 2. Generate a per-host SSH key (the target's outbound identity).
ssh-keygen -t ed25519 -C "<username>@<hostname>"
cat ~/.ssh/id_ed25519.pub
```

Copy the new pubkey output. **On your driver**, edit your `keystone-config`
repo and add it to `admin.sshKeys` in `flake.nix` *alongside* the existing
driver key — this is what enables fleet-internal SSH (target reaches other
hosts that share the same `admin.sshKeys`). If your fleet is single-host
for now, you can skip this addition; the key still serves as a secrets
recipient in Step 8.

Commit and push the repo change if you have initialized a Git remote.

**Verify:**

```bash
# On the driver
ssh -i ~/.ssh/id_ed25519 <username>@<target-ip>
```

You're back in. The new per-host key on the target can also be used to SSH
*from* the target to other hosts.

**If it fails:** `passwd` complaining about complexity → use a longer
passphrase. SSH refusing the new key → you need to deploy the new `flake.nix`
to the target (`sudo nixos-rebuild switch --flake .#laptop` after copying the
repo over, or wait until `ks update` is wired up).

---

## Step 7 — Guided Secure Boot + TPM 2.0 onboarding (`keystone-onboard`)

**Goal:** Enroll UEFI Secure Boot (`lanzaboote`) and bind TPM 2.0 auto-unlock
to **PCR 1+7** (firmware config + Secure Boot policy), with your confirmed
per-host recovery key preserved as the offline fallback.

> **Important:** TPM 2.0 auto-unlock is **not** active until you complete this
> step. Never assume a fresh install is auto-unlocking before running
> `keystone-onboard`.

**Edit:** Nothing in the repo. Ensure UEFI Secure Boot is in **Setup Mode**
(clear Secure Boot keys in firmware settings if not already in Setup Mode).

**Run:** On the target, as your owner user:

```bash
sudo keystone-onboard --wipe-bootstrap-password
```

This guided command runs three deterministic phases:

1. **Permanent per-host recovery key:** Prompts once for your temporary
   first-boot unlock key, enrolls a permanent 8×8 `systemd-recovery` token
   (displaying a printable recovery card and UTF-8 QR code to `/dev/tty`),
   requires you to confirm `FIRST_BLOCK-LAST_BLOCK`, verifies it unlocks LUKS2,
   and removes the temporary raw password slot. *(If you omit
   `--wipe-bootstrap-password`, you can wipe the temporary raw password slot
   later with `sudo systemd-cryptenroll <device> --wipe-slot=password`.)*
2. **Secure Boot (`lanzaboote`):** Verifies `/boot/EFI/*` bootloaders, stubs,
   and detached kernel/initrd payloads are signed by
   `/var/lib/sbctl/keys/db/db.pem` (signing them first if needed) and enrolls
   them into UEFI firmware (`sbctl enroll-keys --microsoft`). When firmware was
   in Setup Mode, `keystone-onboard` exits with code `75` so you can reboot
   into enforced Secure Boot before TPM binding.
3. **TPM 2.0 auto-unlock (`PCR 1+7`):** Reboot (`sudo systemctl reboot`),
   unlock once with your saved **permanent recovery key**, and re-run
   `sudo keystone-onboard`. It verifies `Secure Boot: enabled`, binds TPM 2.0
   to `PCR 1+7`, preserves your recovery key, and updates
   `keystone-trust-collector`.

**Verify:**

```bash
sudo keystone-onboard --status
sudo systemctl reboot
```

After reboot, the disk unlocks automatically via TPM 2.0 without prompting for
a passphrase.

**Recovery fallback:** If UEFI settings, Secure Boot keys, or hardware change
(PCR 1 or PCR 7 drift) or you move the disk to a new machine, the initrd
cleanly falls back to prompting for your saved per-host recovery key. Once
booted and verified, re-bind TPM 2.0 to the new baseline with:

```bash
sudo keystone-onboard --re-enroll
```

**If it fails:** Run `sudo keystone-onboard --status` to see the exact blocker
(for example, firmware not in Setup Mode or missing `/dev/tpmrm0`). Your
recovery key remains intact throughout.

---

## Step 8 — (Optional) Add a sops-encrypted GitHub PAT

**Goal:** Stop hitting GitHub's 60 req/hr anonymous rate limit (the source of
recurring `403 API rate limit exceeded` errors during `ks update` and
`nix flake update`).

See [`github-token.md`](github-token.md) for the full walkthrough. Summary:

1. Generate a fine-grained PAT at <https://github.com/settings/personal-access-tokens>
2. Encrypt it with `ks secrets edit` into the host's `secrets/<host>.yaml`.
3. Uncomment the `keystone.secrets.provided` block in
   `hosts/<host>/configuration.nix` (see [`github-token.md`](github-token.md)).
4. Rebuild and reboot.

Without this, you'll still install fine — it just makes subsequent updates
more reliable on flaky networks or shared IPs.

---

## What's next

- More hosts: copy `hosts/laptop/` to a new directory, adjust `configuration.nix`
  and `hardware.nix`, add the host name to `flake.nix`.
- Services (monitoring, photos, etc.): run them in Kubernetes. Keystone
  manages only the host and ships no NixOS-native application modules.
- Desktop environment: `hosts/<name>/configuration.nix` can enable
  `keystone.desktop.enable = true;` for Hyprland + Walker.
- Day-to-day updates (from your `keystone-config` repo):
  - `ks --flake "$PWD" switch laptop` — build & activate current local checkout (no `git pull`)
  - `ks --flake "$PWD" update --dry-run laptop` — preview deployment
  - `ks --flake "$PWD" update laptop` — pull and deploy `laptop`
  - `ks --flake "$PWD" update --lock laptop` — pull, relock `flake.lock`, commit, push, and deploy `laptop`
