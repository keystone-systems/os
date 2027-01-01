# Design Partners

These are the two concrete design partners we validate Keystone against today.
Keep all entries role-, hardware-, and workflow-focused (no private PII; this
repository mirrors publicly).

## 1. Operator Reference Fleet (`ncrmro` — User 1)

- **Role:** Product owner, Foundry operator, and alpha dogfooder (`PRD-0012`,
  `PRD-0016`).
- **Topology:** Multi-host NixOS fleet (`ocean` K3s/Foundry control plane +
  workstation + roaming laptop + offsite backup) managed declaratively via
  `ks-config`.
- **Release channel:** `ks/os` `main` / `v1.0.0`, `ks/services`
  `v0.1.0-alpha.*` signed via private OpenBao Transit KMS and mirrored to GHCR.
- **What breaks them (non-negotiables):**
  - Regression in USB/SSH+YubiKey install, TPM2+LUKS2 unlock, or laptop
    suspend/hibernate safety (`U1-1`, `U1-2`).
  - Headless SSH/mobile `ks update` or `ks-secrets` regressions, false
    convergence, or silent privilege escalation.
  - Dependency on GitHub Actions or third-party cloud CI for signing/trust.
- **Required reading:** [Thinking About Data and Storage](os/data-and-storage.md)
  and [Keystone Services: Storage Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/storage.md).

## 2. NAS Appliance Pilot Partner (`Pilot Partner A` — User 2)

- **Role:** First external consumer design partner for the 2-bay Keystone NAS
  photo-backup and Trip Stories pilot (`PRD-0010`).
- **Topology:** Single 2-bay pre-imaged NAS appliance on a home LAN + iPhone
  and laptop browser (Chrome/Safari). No terminal, no Nix, no YubiKey.
- **Release channel:** `ks/services` `v0.1.x` immutable signed OCI releases
  pulled from `oci://ghcr.io/keystone-systems/flux/services` and verified
  locally against `keystone-oci-cosign-pub`.
- **What breaks them (non-negotiables):**
  - Any Day-0 step requiring SSH, CLI commands, manual OpenBao unseal, or YAML.
  - Blind boot wait without immediate `ks_host_heartbeat` progress feedback in
    the browser onboarding flow (`U2-0`, `U2-1`, `U2-2`).
  - Unreliable iOS background photo backup/restore or silent permission
    expansion on personal photos (`U2-3`).

## Acceptance-Weighting Rule

- **Ship to `v0.1.0-alpha.*`** only when Operator Reference Fleet checks pass.
- **Promote to `v0.1.x` / `v1.0.0`** only when both partners' acceptance gates
  (`U1-*` and `U2-*`) are green and the change does not add friction to
  the under-5-minute zero-CLI NAS pilot experience.
