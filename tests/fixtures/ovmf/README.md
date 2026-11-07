# OVMF Setup Mode measurement fixture

Captured November 7, 2026 from the independent disposable Keystone Secure Boot
validation VM. This binary contains public firmware/boot measurements only; no
private keys, recovery material, enrolled owner identity or production host state.
It is the original 2,989-byte TPM2 event log; preserving its original bytes is
necessary to validate its measurement digests and replay.

- Guest firmware: EDK II, edk2-stable202408-prebuilt.qemu.org, August 13, 2024.
- SecureBoot=0, SetupMode=1; PK, KEK, db and dbx initially absent.
- 33 parsed records; PCR7 has five policy variables followed by a zero separator.
- Observed TPM SHA-256 PCR7:
  `65caf8dd1e0ea7a6347b635d2b379c93b9a1351edc2afc3ecda700e534eb3068`.
- Fixture SHA-256: `0d66d4859604ca4dcd5371466247d3e4261e2c40b021941572fbd80372244ce1`.

The regression proves parsing and replay of this captured Setup Mode baseline.
It does not establish Secure Boot enforcement, successful future-policy TPM
unlock, hardware attestation or compatibility with arbitrary OVMF versions.
Those require the separately recorded real signed-boot integration checks.

Run from the OS repository:

```sh
OVMF_REAL_BASELINE="$PWD/tests/fixtures/ovmf/edk2-202408-setup-eventlog.bin" \
  python3 -O tests/module/test-ovmf-pcr7.py modules/os/scripts/ovmf-pcr7.py
```

The explicit environment path lets the Nix check supply the fixture as its own
store input rather than relying on the script's source-tree location.
