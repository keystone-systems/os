# Zero-eval OS signed cache channel & local RustFS CI substituter

Added opt-in `keystone.os.signedCache` (`modules/os/signed-cache.nix`) and
offline-verified OS closure resolution in `ks update`
(`packages/ks/ks_cli/signed_cache.py`, `packages/ks/ks_cli/update.py`), and
enabled the runner's configured local RustFS binary cache in `Validate /
flake-check`:

- **Declarative NixOS trust contract (`modules/os/signed-cache.nix`):**
  - Opt-in `keystone.os.signedCache` (default `enable = false`, preserving
    offline/airgap appliances) materializing immutable root-owned trust anchors
    under `/etc/keystone/os/trust/` and `/etc/keystone/os/signed-cache.json`.
  - Enforces credential-free HTTPS URLs (no query/fragment), immutable Nix path
    or PEM trust anchors, and valid substituters at eval time.
- **Offline verifier & zero-eval `ks update` (`packages/ks/ks_cli/signed_cache.py`, `packages/ks/ks_cli/update.py`):**
  - Resolves `<channelUrl>/<system>/<host>/<rev>/manifest.json` offline using
    `openssl verify -purpose codesign -x509_strict -no-CApath -no-CAstore`, DER
    SAN URI parsing, backslash-aware RFC 2253 DN matching, ECDSA P-256 /
    Ed25519 allowlist, strict Nix base32 store-path validation, and
    `nix copy --option require-sigs true`.
  - Fails closed on any tamper, signature, CA, schema, or staleness error;
    falls back cleanly on 404 miss, dirty checkout, `--dev`, `--offline`, or
    `--local-build`. Preserves `fleet-trust.json` / YubiKey human approval on
    activation.
- **CI RustFS cache adoption (`.forgejo/workflows/validate.yaml`):**
  - Removed `--option substituters https://cache.nixos.org` from `flake-check`
    so CI uses the runner's local RustFS `ncps` pull-through cache and fleet
    cache (`s3.ncrmro.com/keystone-cache`) with automatic `cache.nixos.org`
    fallback.

- **Observability:** `ks update` logs `<host>: resolved OS closure from signed cache (<storePath>, zero-eval)` on cache hits and `<host>: signed OS cache miss ...; falling back to local build` on misses. No Prometheus metrics or Grafana dashboards modified (`ks/os` remains Alloy-free).
- **Product metrics:** N/A (CLI/module contract only; no DuckDB/Kimball tables modified).
