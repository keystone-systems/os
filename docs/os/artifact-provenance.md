# Artifact signing and build provenance

Publishing a public CA certificate at `/.well-known/root-ca.pem` provides a
discovery location. Confirm its SHA-256 fingerprint through an independent
channel before adding it to a verifier. Publish only approved public
certificates. Keep rehearsal certificates, device certificates, and ceremony
records out of production publication. Each hardware key generates an
independent CA root. A verifier can be configured to accept approved roots
for specific purposes.

## What each verification checks

| Artifact or statement | Verification |
| --- | --- |
| OCI image | Verify the image by digest. Build provenance names this digest as its subject. |
| Flux OCI release bundle | Verify the bundle by digest. The [current Flux runbook](https://git.ncrmro.com/ks/services/src/branch/main/docs/runbook/signed-flux-oci-releases.md) uses a pinned Cosign public key backed by OpenBao Transit. Verify referenced images separately. |
| Nix target manifest | Verify the publisher, revision, system, target and selected store path before substituting the closure. A build attestation can independently bind the manifest digest and closure identity to the build. |
| Nix store objects | Nix verifies cache signatures and content while fetching the closure. A verified manifest and complete signed closure allow supported updates to skip local evaluation and building. See the [Home Manager channel guide](signed-home-cache.md). |
| Human release approval | The human signs an approval statement for the digest under a distinct identity. Approval follows the applicable release policy. |

## Proposed rollout

1. Use the existing Forgejo OIDC and OpenBao Transit pattern for a confined
   build attestation signer. Start with one OCI image. Generate an in-toto
   [SLSA build-provenance statement](https://slsa.dev/spec/v1.2/build-provenance)
   with its digest, source revision, resolved inputs, builder and invocation.
   A trusted builder records what ran. OpenBao authenticates the workflow and
   signs the statement. Verify the signer, the subject digest and the required
   claims independently. A local build workflow should use a separate
   signing identity from hosted CI.
2. For per-run certificate identity, evaluate [private Sigstore and Fulcio](https://docs.sigstore.dev/cosign/system_config/custom_components/)
   with a dedicated code-signing intermediate issued offline by an approved
   hardware root. Verifiers pin the trusted CA material, OIDC issuer and
   allowed identity. Use a [trusted timestamp or log proof](https://docs.sigstore.dev/cosign/verifying/timestamps/)
   for verification after a short-lived signing certificate expires.
3. Apply the proven pattern to OCI release bundles and Nix manifests. Change
   verifier policy only after independent fingerprint confirmation and explicit
   approval. Keep the existing Transit public-key and Nix cache pins in place
   until the applicable transition is approved and verified.

## UEFI Secure Boot (UKI) signing custody constraint

Short-lived OpenBao PKI leaf certificates (`pki_*/issue/*` with minute-scale TTLs) MUST NOT be used as the UEFI Secure Boot `db` UKI signing model:

- EDK2's OpenSSL-backed Authenticode verifier (`CryptPkcs7VerifyCommon.c` `Pkcs7Verify` / `AuthenticodeVerify`) validates chains against `db` with `X509_V_FLAG_PARTIAL_CHAIN | X509_V_FLAG_NO_CHECK_TIME` and `X509_PURPOSE_ANY`, so a leaked ephemeral leaf private key remains valid indefinitely on that implementation unless explicitly revoked via `dbx`.
- Conversely, firmware implementations that enforce certificate `NotAfter` create an operational boot-failure compatibility risk for short-lived leaves (while UEFI `dbt`/RFC 3161 timestamps govern `dbx` time-based revocation rather than extending leaf validity).

Higher-custody central UKI signing therefore keeps the Secure Boot `PK` offline on hardware custody (with `KEK` separately authorizing `db`/`dbx` updates), delegates UKI signing through a **non-exportable** hardware- or HSM/Transit-backed signing oracle (such as OpenBao Transit or PKCS#11 paired with `systemd-sbsign` v258+ external/offline signatures and a UEFI-supported asymmetric algorithm for `db`), gates release signing on explicit human release approval, and treats `dbx` updates as the revocation mechanism. Host-local `sbctl` keys remain the default baseline until central UKI custody and OVMF/hardware boot evidence are proven end-to-end.
