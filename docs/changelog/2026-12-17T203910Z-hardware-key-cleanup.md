# Hardware Key Module Cleanup

- Removed stale LUKS and PAM U2F sudo TODOs and commented-out options from `modules/os/hardware-key.nix` (FIDO2 LUKS enrollment now lives in `modules/os/tpm.nix`).
- Extracted `lib/hardware-key-ref.nix` to deduplicate `username/keyname` reference parsing, validation, and public-key resolution across `modules/os/hardware-key.nix` and `modules/installer.nix` with full backwards compatibility.
