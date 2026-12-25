# 2026-12-25 — Clarify host OS vs. service authentication boundaries

- Updated `docs/index.md`, `docs/os/remote-administration.md`, `docs/os/tpm-enrollment.md`, and `docs/os/hardware-keys.md` to clarify host-layer authentication and trust boundaries (Secure Boot, TPM2 disk unlock, hardware keys, signed deployment plans, and SSH) and cross-link `ks/services` on a need-to-know basis for browser passkey onboarding, OIDC, and secret brokering.
- Removed the `k3s.service` example reference from `docs/os/remote-administration.md` (`sshd.service`) to keep `ks/os` documentation Kubernetes-free.
- Updated NAS zero-CLI onboarding copy in `docs/index.md` to avoid assuming universal `.local` HTTPS trust on all clients and to link directly to the `ks/services` appliance onboarding contract.
- Replaced personal YubiKey serial numbers and operator-specific identifiers in `docs/os/hardware-keys.md` with synthetic placeholders (`12345678`, `87654321`, `operator`).
