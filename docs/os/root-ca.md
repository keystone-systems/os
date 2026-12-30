# Enroll two independent YubiKey roots

Use a local NixOS console with the installed Keystone CLI, PC/SC, systemd,
sudo and two separately registered PIV devices. Read the
[fully offline procedure](#fully-offline-ceremony) before choosing a machine.
This command interrupts LAN, internet, remote sessions and forwarded traffic.
Never run it over SSH or on a shared router.

Give each device a distinct label such as Green, Black or another visible
marker. See [using multiple YubiKeys](hardware-keys.md#using-multiple-yubikeys)
for labeling and storage examples. Each device creates an independent root
with the same CA capabilities. Which roots a verifier accepts is a separate
trust decision.

## Prepare

1. Record the intended publisher, both device labels, where each key is
   kept and who can authorize changes to trust. Check the machine clock.
   Make sure both devices have a PIN-protected management key, available
   attestation and an empty PIV signature slot (9C). Keep all other
   credentials in place.
2. Use a generation with both names in `keystone.hardwareKeys`. The host
   materializes SHA-256 hashes of the configured decimal serials under
   `/etc/keystone/root-ca-devices.json`. They prevent accidental swaps and
   should not be treated as secret or as proof of hardware authenticity.
3. Open `ks secrets` in a local Linux terminal and press **e**. Select the
   publisher and the two devices with the arrows and Space. The publisher
   defaults to the fleet administrator username (`keystone.os.adminUsername`).
   Override it with Space or `--name`. Without fleet metadata the wizard uses
   the login name and the line-oriented interface requires `--name`. Either device can
   go first. The CLI flags below select the order. Press Enter to review.
   Esc stops the wizard.
   Dashboard polling pauses during enrollment. For the line-oriented
   interface, supply the labels directly.

   ```sh
   ks secrets init-root-ca --primary yubi-green --recovery yubi-black --name "Example"
   ```

4. Read the warning and answer yes to start a privileged transient firewall
   service. The line-oriented interface uses `ISOLATE`. Only the firewall
   helper needs sudo. The command handles PIV as the signed-in user. Keep passwords and PINs in local prompts.
5. Insert the device named on screen first. Check the label, subject and time
   before answering yes for each device. Enter without an answer, no, or Esc
   cancels. The line-oriented interface uses `GENERATE` and `CANCEL`. Enter
   the PIV PIN twice locally and touch when prompted. Record its SHA-256 fingerprint independently. Remove it and
   repeat with the other device. Unplug the last token before finishing.

Each device generates its own P-384 key with PIN and touch set to Always.
The self-signed certificates last 20 years, allow one intermediate and
authorize certificate and CRL signing. Each private key stays on its device.
The helper checks key metadata, attested public key, signature and certificate
readback. It saves evidence for independent attestation chain verification.

Each new root uses the device label in its subject. Under
`~/.local/state/keystone/root-ca/<label>/`, only the approved public
`root-ca.pem` is intended for publication. Keep the device certificate,
attestation and ceremony records private. No global trust, OpenBao issuer,
cache publication or client enrollment changes here. Review the fingerprints
on a second trusted system before [delegating issuance](https://git.ncrmro.com/ks/services/src/branch/main/docs/runbook/signed-cache.md).
Authorize recovery and rotation separately. See [artifact signing and build
provenance](artifact-provenance.md) for publication and verifier boundaries.

The smart-card PIN is the PIV credential used by age on the same device.
FIDO2 and sudo authenticate separately. Blank PIN input cancels. A mismatch
between entries uses no device attempts. A device rejection stops enrollment
immediately. Check the recorded PIN before retrying. A PIV reset destroys
other PIV keys, including any existing age identity.

## What temporary isolation covers

A dedicated nftables table drops host IPv4 and IPv6 input, output and
forwarding except loopback. The helper checks the table before prompting for
the PIN, after PIN entry, and before key generation, signing and storage.
If the guard is lost, stop and remove the token. The checks happen at these
steps and cannot guarantee continuous isolation. Other network namespaces, independent radios, a privileged
attacker or a compromised host are outside this guarantee.

On completion, cancellation or terminal loss, the control pipe closes and
systemd removes only the temporary table. The CLI has a 12-minute deadline
and the service has an independent 15-minute limit. If cleanup fails, use
the exact emergency command printed before isolation at a local console.
Never flush the ruleset. Existing sessions may need to reconnect.

If interrupted, inspect the slot and saved records before retrying. The
same invocation can keep a matching completed root after confirmation.
Partial records or unexpected occupied slots require manual review. Do not
reset a key, delete evidence or regenerate a key to clear an error.

## Explicit slot 9C replacement

Use `--replace-root DEVICE=SHA256` on `ks secrets init-root-ca` only when you
have authorized destruction of the existing private key. Supply the recorded
SHA-256 fingerprint of the current certificate, once per device being
replaced. Add `--guided` to use the TUI. Ordinary enrollment will never
overwrite an existing key.

The helper checks the saved certificate against the connected device and
requires typing `REPLACE <device>` before PIN entry. It saves the old local
records in a fingerprinted archive and generates a new private key in slot
9C. Keep archived rehearsal records private. If a two-key ceremony stops
after replacing one key successfully, retry with the replacement flag only
for the remaining old certificate. An interrupted per-device write requires
manual inspection before retrying.

## Fully offline ceremony

1. Prepare a dedicated trusted machine with verified boot media and a
   reviewed, preinstalled closure including the CLI, inventory and PC/SC
   dependencies. Carry this guide locally. Arrange a second person or
   separate trusted display to check the intended certificate identity.
2. Disconnect Ethernet, disable or remove Wi-Fi, cellular and Bluetooth
   hardware, and disconnect remote management and networked peripherals
   before boot. Keep the machine physically isolated throughout. Check time
   from an independent source. Avoid remote consoles and session recording.
3. Follow the same local enrollment prompts. Keep hardware disconnected
   from networks even when the temporary firewall expires. Verify each
   fingerprint and attestation independently and record where each key
   is kept.
4. Transfer only reviewed public certificates on controlled media. Preserve
   private records offline. Remove both tokens and shut down before returning
   to a connected environment. Use the same isolation for later root signing.
