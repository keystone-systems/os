# Unified native/CLI installer

There is one OS-owned ISO builder: `nixosConfigurations.keystoneIso`,
`lib.mkInstallerIso`, and package `iso`. `modules/iso-installer.nix` imports
`installer-ssh.nix` for discovery, restricted headless bootstrap and the existing
keystone-admin-v1 forced-command interface. Installation runs on demand through
scoped sudo and the predefined keystone-install.service; no HTTP daemon is added.

The existing OS release job builds this ISO once and publishes an immutable
`installer-<OS revision>` release containing the ISO, SHA256SUMS, and manifest.
`latest-iso` is the same image for CLI users. `latest-onboarding` supplies the native
client's discovery manifest, pointing to that versioned image. Manifest schema 1
requires onboardingProtocol=2 and transport=ssh; the former native-only HTTPS image
and its pinned native-source publishing job have been removed. No source-read token
or dependency on native-apple is needed to build or release OS.

Temporary access is `ks-bootstrap`, forced to identity/claim operations only. Its
password comes from keystone.installer.bootstrapPassword. The user explicitly approved the existing `changeme` default for trusted setup
networks after automatic approval review requested clarification. The app prefills
that value, supports operator overrides, and never persists it. Tests use a distinct
disposable VM password. Operator root public keys remain
independent. `keystone.installer.remote.rootBootstrap` explicitly opts into legacy
unrestricted root/password compatibility on a trusted setup network; root password
access is absent from the installed system. A shared public bootstrap credential
trusts reachable setup-network peers and cannot establish out-of-band host identity.

After pending enrollment, a fresh owner-key SSH connection verifies possession.
The systemd close-bootstrap job locks passwords, terminates bootstrap account
processes and optional remote root SSH login sessions, then restarts sshd. It runs
outside SSH sessions so it cannot be killed with them. The app waits for the stored
closure marker before planning installation. OpenSSH authenticated fingerprints,
not reported provider descriptions, authorize installer requests. No custom signature
challenge or shell command field exists. Recovery enrolls an independent PKCS#8
P-256 credential, rotates the owner key and terminates old-account sessions.

The installer worker builds the standalone target before disko, repeats stable disk
checks immediately before erasure, and persists SSH host identity, the credential
registry, owner state and job marker as root-private runtime files. It never copies
password credentials to the target. Private keys and disk unlock material do not
enter Nix expressions/store or audit logs. The installed module disables disk planning
and installation, and completion requires a matching marker and healthy K3s.

Validation: vmTests.unified-installer (`nix build .#vmTests.unified-installer`) is an isolated ephemeral QEMU test,
not a deployment to an existing host. checks.x86_64-linux.installer-script covers
plan, recovery, key replacement, software-debug gating, and expiry/boot-ID guards.
The ordinary remote-administration tests remain. Full destructive installation/reboot
and physical Apple/USB acceptance must be recorded separately before promoting a
release. Ocean, Maia, deployed SSH policy and disk encryption are unchanged here.

## Experimental VM unattended reboot

The dedicated VM ISO may explicitly set:

```nix
keystone.installer.remote.experimental = true;
keystone.installer.remote.automaticBoot = true;
```

This setting defaults off on the canonical/public ISO. The worker preflights UEFI
and TPM 2.0 and requires a detected QEMU/KVM guest before erasing the approved disk.
After installation it retains the offline recovery passphrase, enrolls a PCR-7
TPM token with systemd-cryptenroll, verifies both recovery and token-only unlock,
and uses efibootmgr to select the installed ESP in BootNext and BootOrder. Other
firmware entries are preserved. The installed initrd contains TPM support. Only
after owner/host identity handoff and secret cleanup does systemd request reboot.
No new command API or persistent administration daemon is added.

This is explicitly insecure VM convenience unlock: Secure Boot is not enforced in
the test guest, so PCR 7 is not an authenticated OS policy. The target opts into
`keystone.os.tpm.experimentalVM` under `keystone.experimental`. Normal TPM config
and enrollment scripts still require Secure Boot. Do not enable this exception for
production; real hardware needs separately validated trusted boot and update policy.

The Apple client retries bounded, read-only status requests across transport
interruptions, never install approval, authentication denial or changed host identity.
Reconnecting may require hardware authentication again. Keep disk, firmware/NVRAM
and virtual TPM together in stopped-VM checkpoints, and retain the offline recovery kit.
