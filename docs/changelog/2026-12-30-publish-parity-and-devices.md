# Publish immutable signed channels and register fleet devices

`ks publish` reserves the complete signed payload with a conditional S3 write.
Concurrent publishers and retries use that reservation to upload the signature
and certificate files before conditionally committing the manifest. An existing
publication must match the requested closure and pass the fleet CA verification.
Dry runs use the same ordering with atomic local files.

CI can pass `--prebuilt-closure FLAKE_ATTR=STORE_PATH` once per realized target.
For example, set `FLAKE_ATTR` to
`nixosConfigurations.workstation.config.system.build.toplevel` and pass the
corresponding closure built for the publishing revision. Publication checks the
closure in the current Nix store without evaluating the flake output.
`--verify-url https://cache.example.org/bucket` optionally reads back the
manifest and all three sidecars and verifies the target and signature. Remote
publication requires an AWS CLI with conditional `s3api put-object` support.

The CLI check now runs the publisher and intermediate signing tests. The OS and
Home Manager cache tests share loopback HTTP and CA fixtures while exercising
their respective consumers independently.

`keystone.devices` records verified public identities for phones, tablets and
other devices that never enter NixOS fleet builds. SSH keys feed the existing
user key registry. The projection exposes Syncthing and tailnet enrollment data
for downstream consumers. Private key material is rejected.

The CLI and sandboxed Home Manager checks passed. A module evaluation
confirmed key projection and rejection of test private material.

## Observability

N/A

## Product metrics

N/A
