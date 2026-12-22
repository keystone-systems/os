<!-- AUTO-GENERATED from data/security-posture-matrix.json. Do not edit. Run node scripts/generate-pcr-matrix.mjs -->

# TPM 2.0 PCR and security posture matrix

[PRD-0010](https://git.ncrmro.com/ncrmro/product/src/branch/main/prds/PRD-0010-ks-nas-2bay-photo-backup-trip-stories-pilot/prd.md) covers the two-bay KS NAS pilot. [PRD-0012](https://git.ncrmro.com/ncrmro/product/src/branch/main/prds/PRD-0012-keystone-fleet-os/prd.md) UC-6 targets first boot and pairing from an iPhone or Mac without a terminal, password entry or mandatory YubiKey. Only Essential is in scope for one NAS. The matrix describes expected behavior after enrollment. Recovery and approval flows are planned.

## PCR measurements

| PCR | Measurement | Typical benign trigger |
| --- | --- | --- |
| 0 | Core platform firmware code | BIOS or UEFI firmware update |
| 1 | Platform firmware configuration | UEFI settings, CPU, or RAM change |
| 2 | Option ROMs and UEFI driver code | Storage controller firmware update |
| 4 | Boot manager and EFI application code (currently unbound) | Bootloader upgrade |
| 7 | Secure Boot policy and verification authorities | Authorized Secure Boot key rotation or dbx update |
| 11 | Unified kernel image components and boot phases when measured by systemd (currently unbound) | Kernel or initrd update |
| 15 | LUKS volume key, machine-id, and filesystem/volume identity measured after unlock (credstore on ZFS hosts) | Reprovisioning the encrypted root or credstore |

Measurement references include [systemd-cryptenroll](https://man7.org/linux/man-pages/man1/systemd-cryptenroll.1.html) and [crypttab](https://man7.org/linux/man-pages/man5/crypttab.5.html).

## Security postures

| Posture | Scope | Profile | Initrd LUKS | Stage-2 credentials | Tailscale --encrypt-state | Unattended reboot |
| --- | --- | --- | --- | --- | --- | --- |
| essential | MVP | standard | `1+7` | `7+15` | Yes | Default. Unlock and release credentials when both stages match (`requirePin = false`). |
| protected | Deferred | — | — | — | Yes | Policy undecided. Additional owner factors are optional recovery paths. |
| hardened | Deferred | stringent | `0+1+2+7` | `0+1+2+7+15` | Yes | Not unattended when TPM PIN is enabled (`ks-config` `stringent` defaults `requireTpmPin = true`, stopping every reboot in initrd). Unattended only if `requirePin = false` and both stages match. |
| distributed | Deferred | multi-node quorum | — | — | Yes | Local policy applies per node. OpenBao also needs enough peers to unseal. |

A dash means no separate PCR policy is specified. See the [OS defaults](../../modules/os/default.nix), [enrollment and sealing](../../modules/os/tpm.nix) and [Tailscale state limits](../os/tailscale-state-encryption.md).

PRD-0012 TR-1 requires TPM-bound node identity. With `--encrypt-state`, the same intact TPM can recover Tailscale state across PCR drift. Reachability assumes readable state on an unlocked root, networking, and a running `tailscaled` independent of withheld Stage-2 credentials. An initrd stop prevents normal daemon startup. TPM loss or reset can require re-registration.

## Verify before unlocking

1. Show the boot issue and affected stage. Unauthenticated PCRs self-reported by the NAS are diagnostic only and do not prove integrity; trustworthy remote verification requires a fresh TPM quote signed by an enrolled attestation key (unresolved prerequisite) plus independent confirmation of maintenance against a trusted baseline. Missing evidence or unexplained changes must keep secrets locked.
2. After verification, authorize this specific unlock (bound to this NAS, stage, reviewed measurements, and a fresh challenge) with an enrolled Apple Secure Enclave key or optional YubiKey. For local offline recovery, restore trusted boot before entering the recovery kit after unexplained PCR 7 drift so recovery secrets are never entered into a tampered boot chain.
3. Re-seal only after explicit approval of the verified new baseline. Preserve existing recovery access and confirm the next unattended boot.

## Drift and recovery

Each row isolates one change on the original TPM. Real updates (especially BIOS updates) may change multiple PCRs or clear fTPM state. The table shows the first blocked stage. PCR 15 gates Stage-2 credentials only: an identical clone retains the same PCR 15 value, and without LUKS volume-key pinning (`fixate-volume-key=`, tracked as planned), a rogue root unlocked via password fallback can still unseal `1+7` or `0+1+2+7` LUKS keys.

| Event | Changed PCR | Essential blocks | Hardened blocks | Tailscale reachable after reboot? | Owner action |
| --- | --- | --- | --- | --- | --- |
| Normal reboot | None | None | None | Yes (Essential; initrd PIN if Hardened requirePin=true) | No approval needed on Essential. On Hardened with `requireTpmPin = true`, enter the TPM PIN at initrd. |
| OS, kernel, or bootloader update | 4/11 | None | None | Yes | No approval needed; PCRs 4 and 11 are currently unbound (an older kernel signed with a trusted Secure Boot key still satisfies 1+7). |
| BIOS firmware update | 0 | None | Initrd | Essential only | On Hardened, verify the firmware version and PCR change locally before recovery. Real BIOS updates may also change PCR 1/7 or clear fTPM. |
| UEFI configuration change | 1 | Initrd | Initrd | No | Restore prior settings or verify the intended change locally before recovery. |
| Secure Boot change or tampering | 7 | Initrd | Initrd | No | Reject unexplained changes. Restore trusted boot before entering recovery secrets, or verify an authorized key rotation locally. |
| Replacement root or credstore disk | None | Initrd | Initrd | No | No TPM2 token or `tailscaled.state` exists on the replacement disk. Recover and reprovision locally using the offline recovery kit. |
| Root or credstore clone with changed measurement | 15 | Stage-2 | Stage-2 | Conditional | If LUKS opened and `tailscaled.state` is readable, verify volume identity before releasing Stage-2 credentials; otherwise recover locally. |
| Lost iPhone | None | None | None | Yes | Use a second enrolled factor or the offline recovery kit. Revoke the lost device and pair a replacement. No PCR re-seal. |

## Planned acceptance tests

The [trust collector](../../modules/os/trust-collector.nix) reports posture. Its enrollment and PCR extension indicators alone cannot verify a boot. [ks/os#168](https://git.ncrmro.com/ks/os/issues/168) and [ks/os#173](https://git.ncrmro.com/ks/os/issues/173) cover fleet plan approval. They inform these checks without granting disk unlock authority.

Follow [ncrmro/research#168 (RQ-0168)](https://git.ncrmro.com/ncrmro/research/issues/168) for provisional software-vs-hardware evidence boundaries.

| Boundary | Who runs it and what it proves |
| --- | --- |
| software-sim | Subagents and CI use only isolated synthetic inputs, a simulated TPM (`swtpm`), a simulated hardware key (YubiKey fixture), and a software-emulated Apple Secure Enclave. No host signing bridges or real credentials. Simulation cannot establish physical presence, biometrics, or hardware key protection. |
| physical-hardware | Operator only. Never run in CI or by subagents. Record physical evidence separately. |

| Case | Scope | Status | Verification boundary | Requirement | Acceptance criterion |
| --- | --- | --- | --- | --- | --- |
| pairing | MVP | planned | software-sim | PRD-0012 UC-6, FR-20 | Pair a simulated Apple owner, issue an offline kit and recover from phone loss. Reject the revoked key. |
| bootstrap | MVP | planned | software-sim | PRD-0012 FR-19 | Repeat OpenBao bootstrap without replacing keys. Export only public anchors and reject registrar writes outside `ks-deploy-*` roles. |
| essential | MVP | planned | software-sim | PRD-0012 TR-1, SR-7 | Replay each Essential row under `swtpm`. Check unlock stage, Tailscale identity and reachability separately. Match the plain-language recovery state to declared and observed evidence, metrics and audit events. |
| approval | MVP | planned | software-sim | ks/os#168, ks/os#173, RQ-0168 | Verify simulated approvals against the reviewed action and boot evidence. Reject forged/unattested PCR evidence, unknown drift, cancellation, altered requests, expiry, replay and test roots under production policy. |
| apple | MVP | planned | physical-hardware | PRD-0012 FR-20, ks/os#173, RQ-0168 | Verify Apple Secure Enclave enrollment, Face ID or Touch ID gating, cancellation and recovery after biometric changes on both a physical iPhone and a physical Mac. |
| nas-hardware | MVP | planned | physical-hardware | PRD-0010, PRD-0012 TR-1, RQ-0168 | Verify unattended Essential reboot, PCR stability across OS updates, and real PCR drift recovery on the physical two-bay KS NAS hardware. |
| yubikey | Deferred | planned | physical-hardware | ks/os#168, RQ-0168 | Verify optional YubiKey presence, touch, configured PIN enforcement and recovery with a second enrolled factor. |
| deferred | Deferred | planned | software-sim | PRD-0012 TR-1, FR-20 | Replay Hardened drift (including TPM PIN gating), exercise optional recovery factors and deny distributed unseal below quorum. |
