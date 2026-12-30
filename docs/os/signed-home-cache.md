# Signed Home Manager Cache Channel (Zero-Eval `ks-home-apply`)

Keystone OS supports an opt-in, cache-first Home Manager reconciliation path
(`keystone.os.homeManager.signedCache`) that activates CI-built Home Manager
generations with **zero local `nix eval` or `nix build`**, verified completely
offline against pinned fleet trust anchors.

By default, `keystone.os.homeManager.signedCache.enable` is `false` so
air-gapped and zero-CLI appliances keep their existing offline behavior without
change.

## Architecture & Trust Flow

```text
Forgejo Actions job (enable-openid-connect: true)
  │
  ├─ 1. Build homeConfigurations."<attr>".activationPackage
  │     and push closure to the signed Nix binary cache
  │
  ├─ 2. Exchange short-lived Forgejo OIDC JWT at OpenBao
  │     POST ${OPENBAO_ADDR}/v1/auth/jwt-forgejo/login
  │     → short-lived OpenBao token (2m TTL, zero static secrets)
  │
  ├─ 3. Sign manifest.json (schemaVersion: 1) via either custody posture:
  │     • Posture 0/1 (OpenBao Transit KMS):
  │         cosign sign-blob --tlog-upload=false --yes \
  │           --key hashivault://home-channel-signer \
  │           --output-signature manifest.json.sig manifest.json
  │     • Posture 2 (OpenBao PKI → Dual-YubiKey Root CA):
  │         Issue short-lived CI leaf cert chaining to the offline Root CA
  │         (published at https://example.com/.well-known/), sign manifest.json,
  │         and publish manifest.json.sig + manifest.json.cert (+ optional .chain)
  │
  └─ 4. Client host (`ks-home-apply` / `ks update --client`):
        • Resolves target 40-char git rev without `nix eval`
        • Fetches manifest + signature (+ cert chain) from channelUrl
        • Verifies signature offline via OpenSSL against /etc/keystone/home/trust/
        • Substitutes via `nix copy --option require-sigs true --from <substituter>`
        • Runs `"$storePath/activate"` with zero local Nix evaluation
```

All verification is **100% offline** with zero dependency on public
transparency logs (no Rekor) or third-party CI signing trust.

## Channel URL Layout & Manifest Schema (`v1`)

Channel entries are addressed by `(system, attr, rev)`:

```text
<channelUrl>/<system>/<attr>/<rev>/manifest.json
<channelUrl>/<system>/<attr>/<rev>/manifest.json.sig
<channelUrl>/<system>/<attr>/<rev>/manifest.json.cert    # X.509 leaf (+ optional intermediates)
<channelUrl>/<system>/<attr>/<rev>/manifest.json.chain   # optional separate intermediate chain
```

`manifest.json` uses strict schema version `1`:

```json
{
  "schemaVersion": 1,
  "rev": "0123456789abcdef0123456789abcdef01234567",
  "attr": "alice@workstation",
  "system": "x86_64-linux",
  "storePath": "/nix/store/0123456789abcdef0123456789abcdef-home-manager-generation",
  "timestamp": "2026-12-29T19:00:00Z",
  "outputs": {
    "hyprland-session-runtime": "/nix/store/fedcba9876543210fedcba9876543210-hyprland-session-runtime"
  }
}
```

- `manifest.json.sig` is a base64-encoded raw signature over the exact raw
  bytes of `manifest.json` (wire-compatible with both `cosign sign-blob
  --tlog-upload=false --output-signature` and `openssl dgst -sha256 -sign ... | base64`).
- `outputs` is optional; every listed output must be a strict `/nix/store/...`
  path and is also substituted with `require-sigs = true`.

See [artifact signing and build provenance](artifact-provenance.md) for the
relationship between manifests, closure signatures, OCI artifacts and build
attestations.

## NixOS Module Configuration

### Posture 2: Dual-YubiKey OpenBao Root CA (X.509 Cert-Chain Verification)

```nix
keystone.os.homeManager.signedCache = {
  enable = true;
  channelUrl = "https://cache.example.com/home-channels";
  substituter = "https://cache.example.com/nix-cache";
  rootCaFile = ./trust/openbao-root-ca.pem;
  allowedLeafSubjects = [ "CN=home-channel-signer.example.com" ];
  allowedLeafSanUris = [ "https://git.example.com/org/dotfiles" ];
  maxAgeSeconds = 604800; # optional: reject manifests older than 7 days
};
```

### Posture 0/1: OpenBao Transit KMS (`cosign-pub` Verification)

```nix
keystone.os.homeManager.signedCache = {
  enable = true;
  channelUrl = "https://cache.example.com/home-channels";
  # substituter defaults to the host's first usable binary cache when omitted
  publicKeys = [
    ./trust/home-channel-transit-v1.pub
  ];
};
```

Both postures can be enabled simultaneously during a custody migration or key
rotation. Trust anchors are materialized as root-owned, immutable Nix store
symlinks under `/etc/keystone/home/trust/` so unprivileged users cannot tamper
with pinned trust roots.

## Fail-Closed vs. Fallback Semantics

| Condition | Behavior |
| --- | --- |
| Manifest present + valid signature + valid chain/key + matching `(rev, attr, system)` | **Zero-eval hit:** substitutes with `nix copy --option require-sigs true` and activates directly. |
| Manifest absent (`HTTP 404`) or channel unreachable | **Clean fallback:** logs miss and runs local `nix build`. |
| Local git checkout has uncommitted changes (`git status --porcelain`) | **Clean fallback:** skips signed cache and runs local `nix build`. |
| `--local-build` / `--dev` or `--offline` passed | **Explicit override:** bypasses signed cache and runs local `nix build`. |
| Manifest present (`HTTP 200`) but missing `.sig`, invalid signature, tampered bytes, wrong CA, expired cert, subject/SAN mismatch, expired `maxAgeSeconds`, or `rev`/`attr`/`system`/`storePath` mismatch | **FAIL CLOSED:** exits non-zero immediately without substituting, activating, or falling back to local build. |

## Parallelizable `--build` & Escape Hatch

- Read-only `ks-home-apply --build` (and `ks update --client --build`) does not
  acquire or block on `home-apply.lock`, allowing pre-fetch and build checks to
  run concurrently with an active reconciliation.
- Mutating activations remain strictly serialized per user via `flock` on
  `~/.local/state/keystone/home-apply.lock`.
- To bypass the signed cache channel and evaluate locally:

```bash
ks update --client --local-build
# or
ks update --client --dev
```
