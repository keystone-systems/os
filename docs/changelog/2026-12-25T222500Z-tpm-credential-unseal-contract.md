# Enforce TPM `systemd-creds` logical credential name contract in `ks secrets seal-share`

## Summary
- Fixed the `systemd-creds encrypt` fallback path in `packages/ks/ks_cli/secrets.py` (`ks secrets seal-share --apply` and `ks secrets enroll-tpm` dry-run output) to pass `--name=<cred_name>` so both primary (`keystone-seal-credential`) and fallback paths embed the identical logical credential name (`openbao-share` for `openbao-share.cred`).
- Added `test_seal_share_apply_embeds_stem_name_in_primary_and_fallback` in `tests/unit/test_ks_cli.py` verifying primary and fallback naming parity.
