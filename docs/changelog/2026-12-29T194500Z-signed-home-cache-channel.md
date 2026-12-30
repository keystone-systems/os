# Signed Home Manager cache channel (zero-eval `ks-home-apply`)

Added opt-in `keystone.os.homeManager.signedCache` support (`ks/os#242`) so
`ks-home-apply` and `ks update --client` can resolve, verify, substitute, and
activate CI-built Home Manager closures with zero local `nix eval` or
`nix build`:

- **Declarative NixOS trust contract (`modules/os/home-manager.nix`):**
  - Opt-in `keystone.os.homeManager.signedCache` (default `enable = false`,
    preserving offline/airgap appliance behavior) with credential-free HTTPS
    validation via `lib/binary-caches.nix`, fail-closed NixOS eval assertions,
    and immutable root-owned trust anchors under `/etc/keystone/home/trust/`.
  - Supports both dual-YubiKey OpenBao Root CA X.509 certificate chains
    (`rootCaFile` / `rootCaPem`, optional `allowedLeafSubjects` /
    `allowedLeafSanUris`) and OpenBao Transit KMS Cosign-compatible pinned
    public keys (`publicKeys`, `--tlog-upload=false`, zero Rekor dependency).
- **Lightweight offline verifier (`modules/os/scripts/ks-home-verify-manifest.py`):**
  - Uses `openssl` + stdlib Python 3 to verify X.509 chains (with `-no-CApath
    -no-CAstore`, validity window, non-CA leaf, and subject/SAN checks) and
    ECDSA P-256 / Ed25519 signatures over raw `schemaVersion: 1` manifest bytes,
    enforcing strict `(rev, attr, system, storePath)` bindings and optional
    `maxAgeSeconds`.
- **Zero-eval cache-first reconciliation & parallel `--build` (`modules/os/scripts/ks-home-apply.sh`, `packages/ks/ks_cli/main.py`):**
  - Resolves clean local/remote git revisions without invoking `nix eval`,
    fetches signed channel manifests, fails closed on any tamper/signature/CA
    error, cleanly falls back on cache miss (`404`/unreachable) or dirty local
    checkouts, substitutes with `nix copy --option require-sigs true`, and
    records `source`, `rev`, and `durationMs` in `home-applied.json`.
  - Added `--local-build` / `--dev` override to `ks-home-apply` and
    `ks update --client`.
  - Read-only `--build` no longer blocks on `home-apply.lock` while mutating
    activations remain strictly serialized per user.

- **Observability:** `ks-home-apply` records per-reconciliation `source`
  (`signed-cache`, `local-stamp`, `local-eval`), `rev`, and `durationMs` in
  `~/.local/state/keystone/home-applied.json` and logs
  `ks-home-apply: reconciled <user> from <flake> (source=..., <ms>ms)` to
  systemd journal (`ks-home-apply@<user>.service`). No Prometheus metrics or
  Grafana dashboards were modified (`ks/os` remains Alloy-free).
- **Product metrics:** N/A (host-local stamp provenance only; no DuckDB/Kimball
  tables or macros modified).
