# Enroll two independent PIV root CAs

Add an interactive Linux `ks secrets init-root-ca` command for registered
devices, plus a temporary nftables guard with systemd cleanup. The packaged
guide explains physical isolation and interruption recovery. The CLI records
local evidence without publishing certificates or changing trust. Enrollment
is permanent and requires per-device confirmation.

The installed CLI built locally. The disposable NixOS guest in
`nix build --no-link .#vmTests.root-ca` verified network blocking for IPv4
and IPv6, continued loopback access and restoration after success,
interruption and controller death. Simulated PIV devices exercised both
certificate signatures and repeat enrollment. Physical signing, the full
15-minute timeout and manufacturer attestation verification remain unverified.

Observability: N/A

Product metrics: N/A

Recheck the firewall around interactive PIN entry and final token removal so an expired guard interrupts enrollment.

Accept the single verb `GENERATE` after device verification and retry typos in place. Preserve explicit cancellation and the original device-specific phrase.

Show remaining PIV attempts, compare entries locally and stop on a rejected PIN without retrying or exposing a traceback.

Add a read-only `ks secrets tui` with live PIV retry counts and slot status. Show PIN and PUK attempts before enrollment. Preserve noninteractive status and stop reading when a card is busy.

Add an opt-in fleet comparison for FIDO2 boot options, recorded token IDs and root SSH key authorization. Local header inspection is separately requested. No remote logins or storage changes.

Interactive Linux `ks secrets` opens the hardware dashboard. Press **e**
to review roles, isolate, enroll and record independent fingerprints.
The same ceremony powers the line prompts and curses wizard. A lock
prevents concurrent enrollment, and incorrect swaps can be corrected
before authentication. Noninteractive status and snapshots remain read-only.
The VM exercises cancellation, a wrong device, and guided simulated enrollment.
Physical PIN entry, touch and independent fingerprint checks remain local.
