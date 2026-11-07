# Native installer boot readiness

The restricted SSH installer now returns a `bootSecurity` observation in
`installer-identity`, including before claiming the machine. This is safe to read
after the client has pinned the host key and authenticated the restricted
bootstrap account. It does not change firmware or enroll an owner.

The observation carries protocol version, host ID, observation timestamp, UEFI and
TPM 2.0 presence, SetupMode/SecureBoot EFI values, enrollment readiness, supported
unattended installation and explicit blockers. Missing/malformed firmware values
are unknown, never enabled. EFI-variable observations alone do not prove that the
current OS was authenticated at boot, that disk unlock used TPM, or that a cold
boot was successful. Owner verification is the persisted claim state, not hardware
attestation of the reported credential provider.

## Secure installation policy

New clients request `bootPolicy: "secure-boot-tpm"` when planning an installation.
The root dispatcher requires observed readiness and verified support, includes
the policy and firmware observation in its immutable plan, and requires the same
policy on installation approval. Firmware changes between review and approval
invalidate the plan; the observation timestamp itself does not. The existing
disk identity, profile, expiration, boot ID and recovery acknowledgment checks
remain in force.

`unattendedSupported` is limited to the calibrated EDK2/QEMU firmware profile,
matched by DMI firmware identity and actual SHA-256 PCR 0. Its strict PCR 7 event
log must reproduce the TPM measurement and match the known Setup Mode sequence.
The fresh profile requires empty PK/KEK/db databases and preserves dbx. Unknown
hardware, existing trust databases, extra firmware measurements or unavailable
tools remain unsupported; capability alone never establishes readiness.

The worker repeats profile/firmware checks before disk erasure. It installs
Lanzaboote with host-local signing keys stored only on the encrypted root, verifies
every firmware entry point and Lanzaboote stub against that signer (including
the uppercase fallback image), checks detached kernel/initrd bytes against the
signed stub's exact SHA-256 sections, rejects orphan payloads, and enrolls Keystone and Microsoft
certificates without force overrides, and seals the disk token to an explicit
prospective final PCR 7 digest. It never creates an unbound transitional token or
seals the secure path to the ISO's current Setup Mode PCR 7. The old explicitly
experimental VM convenience path remains separate.

The installed-host status gate also requires observed enforcement, no Setup
Mode, verified owner, TPM unlock and installed unattended-boot evidence before completing a
secure-policy job. A healthy K3s service alone cannot complete that job.

Recovery authorization is separate from boot health. A claimed live ISO may
replace a lost owner before any installation job exists; it cannot do so during
a live installation job. An installed system requires the authenticated recovery
credential and a matching installed job marker, even if firmware, TPM or K3s
health is degraded. Replacement does not mark the boot healthy, bypass firmware
verification, or grant an arbitrary shell.

## Completing the implementation

Reuse `bin/virtual-machine`, `docs/examples/vm-secureboot-testing.md` and
`bin/test-deployment` rather than inventing another VM framework. Reconcile the
older deployment test's activation-enrollment assumption: the current
`secure-boot.nix` activation hook creates missing signing keys and does not enroll
them. Preserve existing production and development disks, NVRAM and TPM state.

The pure `ovmf-pcr7.py` helper validates the measured baseline and predicts the
specific profile's next policy and one deduplicated X.509 signing-authority
measurement. Systemd's explicit future PCR digest enrollment makes a secret
handoff unnecessary. Installed verification reproduces final PCR 7, checks the
approved ESP, encrypted root ancestry and enrolled-token digest, and performs a
token-only unseal test. Private keys/secrets do not enter ESP files, Nix store
input, command arguments or logs.

An alternative bounded initrd-SSH unlock stage must first resolve restricted
authorization, pinned preboot identity, private initrd-host-key exposure and
client disconnection/recovery. The existing `remote-unlock.nix` module is not
automatically a safe substitute: it provides an interactive password agent and
expects a separately provisioned initrd host key. General remote unlock remains
a separate feature.

The isolated calibration VM `keystone-secure-boot-validation` cold-booted a signed
live-installer UKI with Secure Boot enabled, measured UKI/OS active, a prospective
PCR 7 matching the actual TPM value exactly, and successful token-only unseal of
its disposable LUKS volume. This is calibration evidence, not yet the complete
native OS installation acceptance. Full installation, unsigned-image rejection,
recovery and update/rollback remain separate validation stages. Physical firmware
preparation and physical iPhone/Mac credential tests remain separate evidence.

User completion uses the verified installed reboot and token-only unlock; it does
not infer a cold power cycle from a changed boot ID. External stopped-VM
poweroff/start acceptance supplies cold-boot evidence separately.

## Discovery

Installer and installed systems advertise `_keystone._tcp` with SSH transport,
mode and claimed TXT hints. The bootstrap-close oneshot removes the unclaimed
service symlink after owner verification, without modifying its Nix store target.
Clients still check authoritative pinned SSH identity and claim state. A discovery
hint never grants trust or permission to enroll.

## Ownership handoff and release scope

Closing bootstrap locks its password and terminates its processes, plus explicitly
configured legacy root bootstrap sessions. The dispatcher rejects every bootstrap
operation after a verified claim, including an idle connection authenticated
before the claim. No SSH server configuration changes during this transition, so
the default restricted close service does not restart sshd or terminate the new owner's authenticated
transport. The owner connection can continue sequential installer reads without
another hardware-key authentication. Each destructive approval remains explicit.
The opt-in legacy unrestricted root-password mode also revokes only root SSH
monitor processes, including idle transports without a loginctl session, and
restarts sshd; that compatibility mode can
interrupt the owner connection and does not promise this seamless handoff.

The development ISO is a candidate, not a published production release. Existing
release/download manifests may still resolve an older ISO with the same SSH
protocol version but without secure-install readiness or final boot verification.
Protocol compatibility alone does not establish this capability. The native
secure flow must reject missing readiness before owner enrollment or disk changes;
it must never silently fall back to the experimental TPM-only path.

A future published ISO and download manifest need explicit secure-install
capability metadata tied to the tested artifact. Complete the isolated full
installation, reboot, persisted ownership, recovery and negative boot tests before
publishing or claiming release readiness. Physical firmware and Apple hardware
acceptance remain distinct from VM evidence. No Ocean or Maia deployment is part
of these checks.

## November 7 acceptance evidence

Independent review covered OS PR #104 at `4271173`; the final legacy-root
revocation regression rejects an actual idle password-authenticated root
transport with every fresh authentication method disabled. The default
restricted owner connection and sshd PID survive bootstrap closure. The policy
suite has 21 passing tests; firmware, predictor, signed-payload, observer-runtime
and VM harness checks also pass.

An isolated full native installation passed enforced signed boot, final-policy
TPM unlock, unchanged SSH identity, persisted ownership, disconnected-client
progress, administrative recovery, old-key rejection and a separate cold boot
with real K3s active. Actual firmware rejected tampered signed entrypoints before
kernel startup. A replacement TPM stopped at recovery; the original TPM was
never cleared. The exported disk credential opened a checkpoint read-only and
recovered the exact installed marker, owner state and credential ledger. Full
original-state restoration returned unattended access.

The final candidate ISO (`08ca4a3278ba55a675a93590896cf1d62accfe64c66abda97d89992f5b8486c1`)
then passed on a separate secure Ocean behavioral twin: the same install/reboot
flow, administrative recovery, exact scoped synthetic service actions, rejected
undeclared action, durable-job reconnect, independent second test credential
and both credentials after ordered TPM-before-QEMU cold start. The original
blank VM and original twin remain preserved. The new fixture has synthetic K3s,
not Ocean workloads or a real Kubernetes API.

These use explicitly labeled software development credentials and the single
validated OVMF profile. Physical Secure Enclave behavior and additional firmware
profiles require separate acceptance. The candidate includes only explicitly
supplied development operator public keys; private operator keys were not moved
between machines. No public release or production deployment was performed.
