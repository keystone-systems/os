# Faster fleet evaluation, fewer warnings, and walk-away `ks update`

## Summary

- **Lazy `build-iso` wrapper (`modules/installer.nix`)**: Stopped forcing
  `keystone.os.installer.isoImage.drvPath` during normal host evaluation.
  `build-iso` now resolves and builds the ISO derivation on demand at runtime
  via `--flake`, `KS_FLAKE`, or the current directory, while keeping
  `keystone.os.installer.isoImage` unchanged for `.#iso`.
- **Zero-extra-eval `passphrase-recovery` (`modules/os/storage.nix`)**:
  Replaced `specialisation.passphrase-recovery.configuration` (which triggered a
  full second NixOS evaluation and duplicated evaluation warnings) with a
  lightweight `$out/specialisation/passphrase-recovery` directory reusing the
  parent generation and an appended cpio `/etc/crypttab` initrd overlay that
  strips hardware unlock options (`fido2-device=*`, `tpm2-device=*`). Verified
  in QEMU (LVM `cryptroot` and ZFS `credstore`) and with both `systemd-boot`
  and Lanzaboote signed UKI generation.
- **AirPlay Avahi cleanup (`modules/os/airplay.nix`)**: Migrated deprecated
  `services.avahi.publish.*` options to `services.avahi.settings.publish.*`.
  PR #270 supplies the installer SSH Avahi migration and external SMART
  collector support.
- **Faster time-to-approval and walk-away `ks update`
  (`packages/ks/ks_cli/{signed_cache,operator_plan,update,sudo_session,publish}.py`)**:
  - Split signed-cache manifest verification (`resolve_os_closure(..., realize=False)`)
    from closure import so deferred signed plans verify revision-bound manifests
    before YubiKey approval and realize closures afterward.
  - Parallelized pre-approval generation reads and signed-cache probes.
  - Acquired `--sudo` sessions upfront and prevented post-approval interactive
    prompts (`KS_UPDATE_WALK_AWAY=1` propagated to consumer hooks; post-approval
    failures preserve completed receipts and print a recovery command).
  - Recorded `approvalReadyMs`, `approvalAcceptedMs`, and `publishCacheMs` in
    JSONL timing receipts.
- **Automatic cache publishing and client pulls**:
  - Passed `-s` (`--substitute-on-destination`) on all online `nix copy` SSH
    transfers (both signed-plan local builds and `--sudo` paths; omitted when
    `--offline`).
  - Added best-effort automatic cache publishing after clean-revision local
    builds (opt-out via `--no-publish-cache`, skipped when `--offline`).

## Validation

- The dotfiles preflight fixture now models non-interactive sudo validation
  and verifies the rejection case actually reached the preflight.
- Pinned Nixpkgs `d4f25a3` rejects `boot.initrd.systemd.enable = false`
  with `Scripted initrd has been removed.`

- `tests/unit/` (`test_ks_cli.py`, `test_os_signed_cache.py`,
  `test_ks_publish.py`): 132 unit tests passing.
- `tests/module/os-evaluation.nix`: OS evaluation suite, AirPlay, standalone
  ISO evaluation, and QEMU/systemd-boot/Lanzaboote `passphrase-recovery` checks
  passing.
- Across all 5 `ncrmro/ks-config` fleet hosts (`maia`, `mercury`,
  `ncrmro-laptop`, `ncrmro-workstation`, `ocean`) with eval cache disabled:
  - Cold evaluation wall time dropped from **255.51 s → 61.96 s (-75.8%)**.
  - Evaluation warnings dropped from **66 → 22 (-66.7%)** (remaining warnings
    are genuine physical YubiKey enrollment notices and upstream `ks/terminal`
    platform deprecations).

Observability: N/A (local CLI timing receipts extended with `approvalReadyMs`,
`approvalAcceptedMs`, `publishCacheMs`).
Product metrics: N/A.
