---
title: Hardware Keys (YubiKey/FIDO2)
description: Using hardware security keys for SSH authentication, GPG signing, and secrets management
---

# Hardware Keys (YubiKey/FIDO2)

This guide covers using hardware security keys (YubiKey, SoloKey, etc.) with Keystone for SSH authentication, GPG signing, and secrets management.

> **Credential boundaries:** A hardware key can hold independent credentials for SSH, signed deployment plans, disk recovery, and browser WebAuthn sign-in. Enroll and recover each credential separately, and keep a tested recovery method before depending on a single device. Pre-imaged NAS appliance owners can complete browser onboarding with a platform passkey without a hardware security key; see [Keystone Services: Identity, Access, and Secret Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/identity-and-access.md) for browser and service authentication.

For independent hardware CA roots, see [dual-root enrollment and fully offline preparation](root-ca.md).

## Check attempts before using a key

Run `ks secrets` (or `ks secrets tui`) from a local Linux terminal.
Press **e** for [guided root enrollment](root-ca.md). The status view reads the connected USB
YubiKeys every three seconds. Press **r** to refresh, **↑/↓** to scroll,
or **q** to quit before using another smart-card tool. Use
`ks secrets tui --once` for a single snapshot. Existing `ks secrets status`
output is unchanged.

PIN and PUK counts show remaining attempts out of the configured total.
They belong to PIV, independently of FIDO2, login or sudo. Disconnected and
busy devices have unknown counts. The dashboard never submits a PIN or PUK.
The dashboard groups credentials by purpose. Press **d** for slot 9C and
82 metadata and certificate fingerprints, or **?** for help. Press the same
key again to return. Use `ks secrets tui --once --summary` for a plain
capability report. An occupied
slot alone does not establish a trusted CA. A PIV reset destroys existing
PIV credentials.

### Compare fleet access

Use `ks secrets tui --fleet` and press **f** to bring the fleet table to the
top. Add `--once` for plain text. The installed fleet path supplies the
configuration by default. To select another checkout, use
`ks --flake PATH secrets tui --fleet`. The table reads the local flake once
at startup without updating its lock, building systems or connecting to
remote hosts. Restart to refresh the fleet snapshot.

Columns follow the displayed key order. Root SSH checks the OpenSSH enable
flag, public-key and root policy, and matches registered security-key public
keys to the root account by algorithm and key blob. An authorization entry
cannot establish reachability, effective Match rules or possession. The
local section checks the installed root key file and SSH client handle paths
and their public companions without opening private keys.

LUKS numbers are recorded FIDO2 token IDs, including zero. A dash means
no per-key record. The boot column checks `fido2-device=auto` separately.
An exclamation mark flags disagreement. No managed target means no volume
is covered by this policy. It says nothing about other disks or encryption.

Use `ks secrets tui --fleet --check-luks` from a local terminal to read
the local header with sudo. It checks the recorded UUID path, token type
and keyslot reference. This cannot prove which physical device unlocks a
token. No unlock, enrollment or SSH authentication is attempted.

## Prerequisites

Enable each hardware key by its stable name and numeric serial:

```nix
keystone.hardwareKeys = {
  yubi-black = "12345678";
  yubi-green = "87654321";
};
```

This enables:

- `pcscd` for smart-card communication.
- FIDO2 device access.
- YubiKey management tools such as `ykman` and `age-plugin-yubikey`.

## Using multiple YubiKeys

Give each device a distinct label you can recognize during enrollment. Colors
such as Green and Black are examples. Yubico sells stickers for marking keys,
and you can use any visible mark and a matching name in your configuration.
The label identifies the physical device.

| Example label | Physical marker | Where you might keep it |
| ------------- | --------------- | ---------------------- |
| `yubi-black` | Unmarked black key | On your keychain |
| `yubi-green` | Green sticker | At your workstation |

Keeping one key on your keychain and another at your workstation makes both
easy to use. Pick locations that fit how you work. Someone with physical access
to your desk may also have access to the workstation key. For access after both
keys are lost, keep a separate method such as a disk recovery passphrase or a
third key stored elsewhere.

If two keys are physically identical (for example, two YubiKey 5C NFC keys of
the same firmware and form factor), the connector cannot tell them apart: rely
on the physical marker and on the serial in tooling. Note that USB often
does not expose the serial in its descriptors, so `/sys/bus/usb/devices/*/serial`
may be empty and a `hidraw` path cannot be mapped back to a serial — enroll one
key at a time.

Enroll each key for the access it needs. If both are enrolled for SSH and age
encryption, either can provide that access while you replace a lost key.

### Naming Convention

Use a consistent device label across configuration and tooling. For example:

- NixOS module: `keystone.hardwareKeys.yubi-black`, `keystone.hardwareKeys.yubi-green`
- SSH application: `-O application=ssh:operator-yubi-black`, `-O application=ssh:operator-yubi-green`
- SSH comment: `-C "operator-yubi-black"`, `-C "operator-yubi-green"`
- Age identity labels in config comments: `# Serial: XXXXX, yubi-black`

## New YubiKey Setup

Complete these steps on each new YubiKey before adding it to your NixOS configuration. All steps require the YubiKey to be physically plugged in.

### Step 1: Verify the YubiKey

```bash
ykman info
```

Note the **serial number** and **firmware version**. Firmware 5.2.3+ is required for ed25519-sk resident keys.

### Step 2: Set FIDO2 PIN

The FIDO2 PIN is required for SSH key generation and authentication.

```bash
ykman fido access change-pin
```

Choose a memorable PIN (minimum 4 characters). This PIN is entered when using FIDO2 SSH keys.

### Step 3: Set PIV PIN and PUK

The PIV PIN and PUK are used by `age-plugin-yubikey` for age encryption. The defaults are `123456` (PIN) and `12345678` (PUK) — change them immediately.

```bash
# Change PIV PIN (default: 123456)
ykman piv access change-pin

# Change PIV PUK (default: 12345678)
ykman piv access change-puk
```

The **PIN** is entered during age encrypt/decrypt operations. The **PUK** is used to reset the PIN if it gets locked out.

### Step 4: Set PIV Management Key

The PIV management key must use TDES and be protected (stored on the YubiKey itself, unlocked by PIN). This is required for `age-plugin-yubikey` to work.

```bash
ykman piv access change-management-key -a TDES --protect
```

If the key is factory-fresh, the default management key is:
`010203040506070801020304050607080102030405060708`

The `--protect` flag stores the management key on the YubiKey and gates it behind the PIV PIN, so you don't need to remember or store the management key separately.

### Step 5: Generate Resident SSH Key

Run these commands from the consumer configuration repository:

```bash
mkdir -p hardware-keys
ssh-keygen -t ed25519-sk -O resident \
  -O application=ssh:operator-yubi-green \
  -C "operator-yubi-green" \
  -f hardware-keys/yubi-green
```

- `-O resident` stores the credential on the YubiKey.
- `-O application=ssh:<name>` gives the credential a unique name.
- `-C "<name>"` sets the public-key description.
- `-f <path>` writes the local security-key handle and public key.

Touch the YubiKey and enter the FIDO2 PIN when prompted. You can omit the file
passphrase. The handle cannot sign without the physical YubiKey.

Export the public key:

```bash
cat hardware-keys/yubi-green.pub
```

Save this — it goes in your NixOS configuration.

### Step 6: Generate Age Identity

```bash
age-plugin-yubikey
```

When prompted:

- **Slot**: Choose `1`
- **PIN policy**: `once` (enter PIN once per session)
- **Touch policy**: `always` (touch YubiKey for each encrypt/decrypt)

It outputs two values:

- **Identity** (private): `AGE-PLUGIN-YUBIKEY-1...` — goes in home-manager config
- **Recipient** (public): `age1yubikey1q...` — goes in `secrets.nix`

Save both.

### Step 7: Record in Hardware Inventory

Update your hardware key inventory with:

```bash
# Serial number
ykman info

# SSH fingerprint
ssh-keygen -lf hardware-keys/yubi-green.pub

# Age public key
age-plugin-yubikey --list
```

### Verification

Confirm everything is set up:

```bash
# FIDO2 credentials
ykman fido credentials list

# PIV certificates (age identity)
ykman piv info

# SSH public key
cat hardware-keys/yubi-green.pub
```

For Keystone-side validation of the registered inventory and runtime wiring, run:

```bash
ks hardware-key doctor
ks hardware-key doctor operator/yubi-green --json
```

## Adding a YubiKey to NixOS Configuration

After completing the YubiKey setup above, add the public keys to your NixOS configuration.

### 1. NixOS Module (hardware key declaration)

The serial enables the key. The public registration authorizes root access.
The key registry supplies the local OpenSSH handle.

```nix
keystone.hardwareKeys.yubi-green = "87654321";

keystone.hardwareKeyRegistrations.yubi-green = {
  owner = "operator";
  sshPublicKeys = [
    "sk-ssh-ed25519@openssh.com AAAAGnNr... operator-yubi-green"
  ];
};

# In modules/keys.nix:
keystone.keys.operator.hardwareKeys.yubi-green = {
  description = "Deskside YubiKey 5C NFC, serial 87654321";
  publicKey = "sk-ssh-ed25519@openssh.com AAAAGnNr... operator-yubi-green";
  handleSource = ../hardware-keys/yubi-green;
};
```

You MAY keep `hardware-keys/yubi-green.pub` as inventory evidence. Keystone
generates the installed `.pub` file from `publicKey`. You MUST NOT configure a
second public-key source for the handle.

### 2. Admin recipients (age encryption)

Admin recipients live in the consumer repo's `secrets/recipients.nix` (see
`conventions/secrets.md`); `ks secrets sync` folds them into the generated
`.sops.yaml`:

```nix
admins = {
  yubi-black = "age1yubikey1q...";  # Serial: 12345678
  yubi-green = "age1yubikey1q...";  # Serial: 87654321
  operator-laptop = "ssh-ed25519 AAAA...";
  operator-workstation = "ssh-ed25519 AAAA...";
};
```

### 3. Home Manager (age identity file)

```nix
keystone.terminal.ageYubikey = {
  enable = true;
  identities = [
    "AGE-PLUGIN-YUBIKEY-17DDRYQ..."  # Serial: 12345678, Slot: 1 (yubi-black)
    "AGE-PLUGIN-YUBIKEY-1A2B3C4..."  # Serial: 87654321, Slot: 1 (yubi-green)
  ];
};
```

### 4. Re-key All Secrets

Use `ks secrets rekey` from the consumer repo to regenerate `.sops.yaml` and
re-encrypt every sops file to the current recipient set (touch prompt per
file, no SSH password):

```bash
ks secrets rekey
git add .sops.yaml secrets/
git commit -m "chore: rekey secrets"
```

The YubiKey identity file is provided by `keystone.terminal.ageYubikey` — see the [Terminal Module](https://git.ncrmro.com/ks.systems/terminal/src/branch/main/docs/terminal/terminal.md) docs for configuration.

### 5. Commit and Rebuild

```bash
# In the consumer repo
git add modules/keys.nix modules/hardware-keys.nix \
  hardware-keys/yubi-green hardware-keys/yubi-green.pub
git commit -m "enroll new YubiKey: <serial>"

# Deploy from the primary consumer clone
cd ~/repos/<your-user>/keystone-config
ks-dev HOST
```

### Disk-unlock enrollment state

FIDO2 enrollment changes the LUKS header, but Keystone enables
`fido2-device=auto` only after the consumer configuration records the observed
token mapping in `keystone.hardwareKeyState.luks`. This gate is intentional:
systemd does not reliably fall back to a passphrase when FIDO2 is configured
but no matching token is enrolled.

Until the setup workflow automates this transition, operators MUST enroll one
physical key at a time, prove that key can unlock the target independently,
and record its observed token number with the target LUKS UUID. The password
recovery slot MUST remain present. TPM enrollment MUST happen only after the
FIDO2 records have been deployed and independently verified.

Future setup automation MUST:

1. Identify the inserted key by its declared serial before enrollment.
2. Enroll exactly that key and preserve every existing recovery slot.
3. Read back the new FIDO2 token and keyslot from the LUKS2 metadata.
4. Prove the key unlocks the target without another authenticator present.
5. Write the UUID and key-to-token mapping into the consumer repository as
   resumable workflow state.
6. Rebuild the initrd only after the committed state matches the live header.

`keystone-enroll-fido2` currently performs only the LUKS mutation and a coarse
token-presence check; it does not yet satisfy this complete workflow.

## SSH Key Details

### Firmware Requirements

| Feature                   | Firmware Required |
| ------------------------- | ----------------- |
| ECDSA-SK (non-resident)   | 5.0+              |
| Ed25519-SK (non-resident) | 5.2.3+            |
| Resident keys             | 5.2.3+            |

Check your firmware: `ykman info`

**Note:** YubiKey firmware cannot be updated. If you have firmware < 5.2.3, use `ecdsa-sk` instead of `ed25519-sk`.

### Resident Keys (Firmware 5.2.3+)

The signing key stays on the YubiKey. `ssh-keygen` also writes a small handle
file. The handle identifies the resident credential. The handle does not
contain the signing key.

Generate one handle at a time with the command in
[Step 5](#step-5-generate-resident-ssh-key). Remove the first YubiKey before
you generate a credential on the second YubiKey.

#### Select the Connected Key for Root SSH

Store each handle in the consumer configuration:

```nix
keystone.hardwareKeys.yubi-black = "12345";

keystone.hardwareKeyRegistrations.yubi-black = {
  owner = "alice";
  sshPublicKeys = [ "sk-ssh-ed25519@openssh.com AAAA..." ];
};

# In modules/keys.nix:
keystone.keys.alice.hardwareKeys.yubi-black = {
  publicKey = "sk-ssh-ed25519@openssh.com AAAA...";
  handleSource = ../hardware-keys/yubi-black;
};
```

Keystone installs the handle at
`~/.ssh/id_ed25519_sk_yubi-black`. Keystone also generates an OpenSSH
`Match exec` rule. The rule uses `ykman list --serials` to add the handle only
when that YubiKey is connected.

This selection applies to every destination when the remote user is `root`.
It includes raw IP addresses. It does not change non-root SSH. Root SSH ignores
the SSH agent and software identity files. The connection fails when no
registered YubiKey is present.

Do not add these handles to `ssh-agent` at session start. The generated
OpenSSH rules replace that loading step.

### Non-Resident Keys (Firmware 5.0+)

For older YubiKeys (firmware < 5.2.3) or backup keys. The "private key" file is just a handle — the actual secret never leaves the YubiKey. Safe to store in dotfiles/home-manager.

```bash
# Firmware 5.2.3+ (preferred)
ssh-keygen -t ed25519-sk -O application=ssh:operator-yubi-black -C "operator-yubi-black" -f hardware-keys/yubi-black

# Firmware 5.0+ (use if ed25519-sk fails)
ssh-keygen -t ecdsa-sk -O application=ssh:operator-yubi-black -C "operator-yubi-black" -f hardware-keys/yubi-black
```

Use the same `handleSource` option for a non-resident key. The signing secret
stays on the YubiKey.

### List Keys on YubiKey

```bash
# List resident credentials
ykman fido credentials list

# List the serials that OpenSSH selection uses
ykman list --serials
```

## GPG with YubiKey

To use GPG keys stored on a YubiKey:

```bash
# Check YubiKey GPG status
gpg --card-status

# Import public key (if not already in keyring)
gpg --import publickey.asc

# Trust the key
gpg --edit-key <KEY_ID>
> trust
> 5
> quit
```

### SSH via GPG Agent

If you have SSH keys on your YubiKey's GPG applet:

```bash
# Get SSH public key from GPG
gpg --export-ssh-key <KEY_ID>

# Add to ~/.ssh/authorized_keys on remote hosts
```

## Troubleshooting

### YubiKey not detected

```bash
# Check if pcscd is running
systemctl status pcscd

# Check USB devices
lsusb | grep -i yubi

# Restart pcscd
sudo systemctl restart pcscd
```

### Root SSH selects the wrong key

```bash
# List the connected YubiKey serials
ykman list --serials

# Show the effective root SSH identities
ssh -G root@192.0.2.1 | grep -E '^(identityfile|identityagent|identitiesonly) '

# Show key-selection details without changing the remote host
ssh -vvv root@192.0.2.1
```

The effective configuration MUST contain `identityfile none` and
`identityagent none`. It MUST list only the handles for connected registered
YubiKeys. Do not load these handles with `ssh-add`.

### GPG card not found

```bash
# Restart GPG agent
gpgconf --kill gpg-agent
gpg --card-status
```

### age-plugin-yubikey: "Custom unprotected non-TDES management keys are not supported"

The PIV management key needs to be TDES and protected. Fix with:

```bash
ykman piv access change-management-key -a TDES --protect
```

If the key is factory-fresh, the default management key is:
`010203040506070801020304050607080102030405060708`

Then retry `age-plugin-yubikey`.

## References

- [YubiKey SSH Guide](https://developers.yubico.com/SSH/)
- [FIDO2 Resident Keys](https://developers.yubico.com/WebAuthn/WebAuthn_Developer_Guide/Resident_Keys.html)
- [age-plugin-yubikey](https://github.com/str4d/age-plugin-yubikey)
