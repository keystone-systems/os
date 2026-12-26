# Document Stage-2 TPM `systemd-creds` logical naming and verification

## Summary
- Added a **Stage-2 TPM Credentials (`systemd-creds`)** section to `docs/os/tpm-enrollment.md` documenting `ks secrets seal-share --apply`, the `.cred` suffix vs. embedded `--name=<stem>` contract (`openbao-share` for `openbao-share.cred`), and the non-printing `systemd-creds --name=openbao-share decrypt ... >/dev/null` verification command.
