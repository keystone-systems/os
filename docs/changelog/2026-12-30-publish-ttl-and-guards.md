# Harden `ks publish` authentication and validation

`ks publish` acquires its OpenBao signing session after Nix cache upload
and recursive verification, so long uploads cannot consume the two-minute CI
token lifetime before leaf issuance. When cache credentials come from OpenBao,
a separate session fetches them before upload.

Publication checks an explicit revision against Git HEAD and requires a clean
checkout for remote publication. Prebuilt NixOS closures must carry the target
host's name. S3 and HTTPS readback failures report sanitized stderr, and the
AWS CLI environment omits the Nix cache signing key.

Unit tests cover authentication order and failure paths, swapped closures,
revision validation, subprocess credential isolation, and error diagnostics.

## Observability

N/A

## Product metrics

N/A
