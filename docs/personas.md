# Primary Personas

Weigh every architecture, UX, security, and test decision across `ks/os` and
`ks/services` against Keystone's two primary personas. Both must run on **one
shared platform** (NixOS + OpenBao + Flux) — never fork into divergent stacks.

## User 1 — Fleet / Foundry Operator (`PRD-0012`)

- **Who:** Technical operator managing a multi-host fleet (workstation, laptop,
  server/NAS, offsite/VPS) and a private Foundry (Forgejo + OpenBao + Flux +
  Kanidm + Envoy).
- **Install & Day-0 trust:** USB installer ISO (`ks/os` `native-usb-installer`)
  or remote SSH bare-metal install with UEFI Secure Boot (`lanzaboote`),
  LUKS2 + TPM2 + YubiKey FIDO2 enrollment, and recovery-key escrow.
- **Day-2 loop:** Declarative Git + Nix + `ks update` (signed fleet plans or
  headless SSH `--sudo`), OpenBao Transit KMS signing inside private infra,
  touchless Flux reconciliation for service overlays, and inter-node ZFS
  replication.
- **Hard constraints:**
  - `ks/os` stays 100% Kubernetes-free and Alloy-free (pure host OS, ZFS,
    LUKS2/TPM2/FIDO2, Secure Boot, installer, signed fleet activation).
  - Zero third-party CI signing trust (GitHub/GHCR is an untrusted mirror).
  - Routine Flux-only edits must not require YubiKey touches or `vault-admin`.
- **Required reading:** [Thinking About Data and Storage](os/data-and-storage.md)
  and [Keystone Services: Storage Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/storage.md).

## User 2 — NAS Appliance / Services User (`PRD-0010`)

- **Who:** Non-DevOps homeowner or family user who wants a private 2-bay NAS
  for automatic phone photo backup (Immich), Trip Stories, and device backups
  with Synology-grade simplicity.
- **Install & Day-0 trust:** Pre-imaged appliance that boots directly into
  `ks/os` + `ks/services` (K3s + OpenBao TPM2 auto-unseal + Kanidm + Envoy +
  LAN mDNS). **Zero SSH, zero Nix, zero Git, zero YubiKey required.**
- **Day-2 loop:** Browser/Chrome-first local onboarding (`https://keystone.local`
  + QR code + Passkey enrollment + live `ks_host_heartbeat` signs of life)
  paired with iOS/Immich mobile background photo sync; Flux automatically
  verifies and reconciles signed `v0.1.x` OCI releases from GHCR.
- **Hard constraints:**
  - Cold-start to working photo backup in under 5 minutes with zero CLI.
  - Updates must never silently expand personal-data access (photos, mail,
    backups) without explicit owner consent.
  - All verification works offline/LAN-only without private Foundry access.

## Decision-Weighting Rule

Before proposing or merging any change, ask:
1. **Does it preserve User 2's zero-CLI appliance contract** (no manual YAML,
   SSH, or unseal steps)?
2. **Does it preserve User 1's sovereign operator escape hatch** (declarative
   overrides, hardware-backed trust, signed provenance)?
3. **Which release gate proves it** (`U1-1`/`U1-2` for `ks/os`,
   `U2-0`..`U2-4` for `ks/services`)?
