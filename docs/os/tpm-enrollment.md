---
title: TPM 2.0 & Secure Boot Onboarding
description: Guided per-host recovery key, UEFI Secure Boot (lanzaboote), and TPM 2.0 auto-unlock enrollment for Keystone OS
---

# TPM 2.0 & Secure Boot Onboarding

Keystone OS encrypts every host's root storage (ZFS `rpool/credstore` or LVM
`cryptroot`) with LUKS2 using a runtime passphrase file
(`keystone.os.storage.luksPasswordFile`, default `/run/keystone-disk-unlock`)
supplied at install time — never a static passphrase in the Nix store.

TPM 2.0 automatic unlock is **never** active before explicit onboarding. After
first boot, run `sudo keystone-onboard` on the target host to complete the
guided, deterministic enrollment flow.

> **Trust boundary:** Secure Boot verifies the boot chain, and TPM enrollment permits disk unlock under the configured platform policy. Neither authenticates an administrator nor authorizes a deployment. Retain and test an independent disk recovery method. This guide is for host operators; pre-imaged NAS appliance owners use the browser setup flow documented in [Keystone Services: Product Onboarding](https://git.ncrmro.com/ks/services/src/branch/main/docs/onboarding-and-test-contract.md).

## Quick Start

On a freshly installed host, login prints an onboarding reminder until
`keystone-trust-collector` confirms TPM 2.0 enrollment:

```bash
# Inspect current firmware, Secure Boot, LUKS2, and TPM 2.0 posture (requires sudo)
sudo keystone-onboard --status

# Run guided onboarding on a fresh install (wipes the temporary install password slot
# ONLY after generating, confirming, and verifying the permanent recovery key)
sudo keystone-onboard --wipe-bootstrap-password
```

*(If you omit `--wipe-bootstrap-password`, existing raw password slots are
preserved. To wipe a temporary raw password slot later, run
`sudo systemd-cryptenroll <device> --wipe-slot=password`.)*

### What `keystone-onboard` does

1. **Permanent per-host LUKS2 recovery key (`systemd-recovery`):**
   - Generates a cryptographically secure 8×8 recovery key via
     `systemd-cryptenroll --recovery-key` (if not already enrolled).
   - Displays a **printable recovery card** and **UTF-8 QR code** (`qrencode`)
     directly to `/dev/tty` (never to non-interactive stdout logs).
   - Requires you to confirm `FIRST_BLOCK-LAST_BLOCK` from your offline backup
     and verifies the key unlocks LUKS2 (`cryptsetup open --test-passphrase`)
     before wiping the temporary bootstrap password slot (when
     `--wipe-bootstrap-password` is passed on initial onboarding).
2. **UEFI Secure Boot (`lanzaboote` / `sbctl`):**
   - Ensures host-local signing keys exist under `/var/lib/sbctl`.
   - Verifies `/boot/EFI/BOOT/BOOTX64.EFI`, `/boot/EFI/systemd/systemd-bootx64.efi`,
     `/boot/EFI/Linux/*.efi`, and detached kernel/initrd payloads against
     `/var/lib/sbctl/keys/db/db.pem` (running `switch-to-configuration boot` to
     sign them first if needed; fails closed if verification fails).
   - When firmware is in **Setup Mode**, runs `sbctl enroll-keys --microsoft`
     and exits with code `75` so you can reboot into enforced Secure Boot
     before binding the TPM.
3. **TPM 2.0 auto-unlock (`PCR 1+7` default):**
   - After rebooting into enforced Secure Boot, unlock once with your saved
     permanent recovery key and re-run `sudo keystone-onboard`.
   - Binds TPM 2.0 auto-unlock to the host's declared `keystone.os.tpm.pcrs`
     (default: `1+7`) and `keystone.os.tpm.requirePin` while keeping your
     per-host recovery key intact.
   - Refreshes `keystone-trust-collector.service` to write
     `/var/lib/keystone/tpm-enrollment-complete` and update Prometheus metrics.

## Explicit PCR Binding Posture

See the canonical [TPM 2.0 PCR and security posture matrix](../generated/pcr-posture-matrix.md)
for the full drift table. Summary of host postures:

| Posture | Initrd LUKS PCRs | Stage-2 Credentials | TPM PIN | Behavior |
|---|---|---|---|---|
| **Essential** (default) | `1+7` | `7+15` | Off (`requirePin = false`) | Unattended reboot across OS/kernel/bootloader updates (signed by enrolled Secure Boot key). Stops in initrd on UEFI/hardware config change (PCR 1) or Secure Boot policy change (PCR 7). |
| **Hardened** (opt-in) | `0+1+2+7` | `0+1+2+7+15` | Optional (`--pin` / `requirePin = true`) | Also binds BIOS firmware code (PCR 0) and Option ROMs (PCR 2); stops in initrd on firmware updates or when PIN is enabled. |

## Recovery-Key Fallback & Re-Enrollment

Whenever a bound PCR changes (UEFI settings change → PCR 1 drift, authorized
Secure Boot key rotation → PCR 7 drift) or you move the encrypted disk to new
hardware (new/cleared TPM):

1. `systemd-cryptsetup` attempts TPM 2.0 unlock, fails closed, and cleanly
   falls back to prompting for your **saved per-host recovery key** in initrd.
2. Enter your saved per-host recovery key to boot into the OS.
3. Verify the hardware/firmware change is expected, then re-bind TPM 2.0 to the
   new baseline (preserving your recovery key):

```bash
sudo keystone-onboard --re-enroll
```

4. Reboot (`sudo systemctl reboot`) to confirm unattended TPM 2.0 auto-unlock
   is restored.

## Advanced Flags & Compatibility Commands

`keystone-onboard` also supports:
- `--rotate-recovery` — enroll a fresh `systemd-recovery` key, confirm it, and revoke previous recovery slot(s) while preserving any operator-created password slots.
- `--pin` / `--allow-pin-downgrade` — enforce or explicitly downgrade TPM2 PIN protection.
- `--pcrs <spec>` / `--device <path>` — override declared PCRs or LUKS device.
- `--non-interactive --unlock-key-file <path> --save-recovery-key <path>` — unattended automation (writes recovery key exclusively `0600` without trailing newline and never prints it to stdout).

Lower-level / compatibility commands:
- `keystone-enroll-password --auto` — add a custom 12–64 char LUKS passphrase and delegate TPM 2.0 enrollment to `keystone-onboard`.
- `keystone-enroll-fido2` — enroll a YubiKey/FIDO2 token into LUKS2.
- `keystone-seal-credential` — seal Stage-2 `systemd-creds` secrets to TPM 2.0 (`7+15`).
- `keystone-enroll-recovery` and `keystone-enroll-tpm` — deprecated compatibility shims delegating to `keystone-onboard`.

## Stage-2 TPM Credentials (`systemd-creds`)

Stage-2 service secrets (such as an OpenBao Shamir share) are sealed to TPM 2.0
PCRs via `ks secrets seal-share --apply` or `keystone-seal-credential`. By
default `ks secrets seal-share` seals to PCRs `7+15` (or reads `stage2Pcrs` and
`openbaoUnseal.credentialPath` from `/etc/keystone/tpm-secrets.json` when
present); pass `--pcrs <spec>` to `keystone-seal-credential` to override PCRs
directly.

Both tools embed the same **logical credential name** inside the encrypted file:

- `keystone-seal-credential <name>` takes a bare logical name (for example
  `openbao-share`) and writes `<dir>/<name>.cred` with `--name=<name>`.
- `ks secrets seal-share` derives `<name>` by stripping any trailing `.cred`
  suffix from the target path (`/etc/credstore.encrypted/openbao-share.cred` ->
  `openbao-share`).

Because the `systemd-creds decrypt` CLI otherwise infers the full filename
(`openbao-share.cred`) and refuses on a name mismatch, `systemd-creds decrypt`
callers MUST pass `--name=<stem>` explicitly (`LoadCredentialEncrypted=`
consumers match by credential ID).

To test whether a host's TPM can decrypt its sealed share after a reboot without
printing the secret:

```bash
sudo systemd-creds --name=openbao-share decrypt \
  /etc/credstore.encrypted/openbao-share.cred - >/dev/null \
  && echo "TPM share decrypted successfully"
```

If this check fails after a firmware, Secure Boot, or LUKS credstore change,
re-seal from your offline break-glass/recovery copy with
`sudo ks secrets seal-share --apply` (prompts interactively or reads one line
from stdin).

## Post-Install Digital Twin Verification

Post-install onboarding, Secure Boot signing/enforcement, TPM 2.0 `1+7`
auto-unlock, and simulated PCR 1/hardware-change recovery-key fallback +
re-enrollment are verified across 5 boots under QEMU/KVM + OVMF + `swtpm`:

```bash
nix build -L .#vmTests.onboarding-tpm-recovery
```

*(This twin validates post-install non-interactive onboarding on a pre-built
disk image; it does not exercise the live ISO or Docker installer container.)*
