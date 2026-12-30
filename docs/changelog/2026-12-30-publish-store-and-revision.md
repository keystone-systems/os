# Bind prebuilt `ks publish` outputs to their revision

`ks publish` checks each supplied prebuilt store path against the target
output evaluated from the Git revision that will appear in the signed manifest.
The check covers NixOS, Home Manager, and extra outputs and runs before
requesting signing credentials. Use `--source-store URI` or set
`NIX_BUILDER_STORE` to use a separate store for builds, closure checks, and
copies to the cache.

Remote publication verifies the committed manifest and its sidecars over
HTTPS using the fleet cache URL. Use `--verify-url` to select a different
public endpoint or `--skip-verify` to skip HTTPS readback explicitly.
Nix cache signature verification still runs when NARs are uploaded.

Local OpenBao browser login sends the same generated client nonce in both
OIDC requests. Nix subprocesses that copy and verify cache entries receive
no signing key in their environment. Nix copy uses a private signing key
file that is removed before cache verification.

Regression tests cover stale OS and wrong Home Manager closures, builder
store selection, readback defaults and overrides, the signing key environment,
and the OIDC nonce exchange. A Nix smoke test also resolved a quoted Home
Manager target in a nested flake at a pinned commit from a linked worktree,
and verified copying a fixture closure between separate Nix stores.

Observability: N/A

Product metrics: N/A
