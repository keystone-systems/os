# Weekly release prototype review

Fixed a pending-reboot state bug: daily staging no longer overwrites an unfinished
transaction, and repeated activation checks boot artifacts before claiming health.
Kernel modules and kernel parameters now participate in the reboot decision.
Regression tests cover staging and repeated activation with reboot disabled/enabled.
Removed an unused Python import.

Added the extracted policy/updater suite to native PR/main CI and a Monday 08:00 UTC
schedule. It uses the locked Nix development shell and frozen pnpm lock. This is a
test-only canary; it neither publishes releases nor deploys hosts. Documented the
independent progression from scheduled tests to draft candidates, customer proposals,
and opt-in adoption. Full VM/Flux scheduling still requires a dedicated NVMe/KVM
runner and lifecycle cleanup. Production activation and failed-boot fallback remain
out of scope.

Validation: TypeScript and all 25 JavaScript/TypeScript tests passed in the locked
CI shell with pnpm 10.24.0; the rebuilt updater check passed all seven tests. The
NAS Nix check resolved successfully from the repository root (cached VM result).
Both root and subdirectory nested-flake entrypoints work. No fresh installed-system
VM/Flux scenario or production deployment was run during this review.
