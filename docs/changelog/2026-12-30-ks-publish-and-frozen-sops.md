# 2026-12-30 — Add `ks publish` (OpenBao-first, zero SOPS) and freeze optional SOPS backend

## Summary

- Adds `ks publish` (`packages/ks/ks_cli/publish.py`, wired in `packages/ks/ks_cli/main.py`) as the unified host-agnostic Python CLI for both local workstation and CI (`--ci`) fleet Nix cache + signed channel publication:
  - Reads fleet config from `fleet-trust.json` (`cache`, `trustedPublicKeys`, `modes`, and `publish` block).
  - Uses OpenBao (`--signer openbao`, default) via a single Kanidm OIDC login locally (auto-revoked on exit) or Forgejo JWT OIDC in `--ci` mode to fetch S3 + Nix cache signing credentials from OpenBao KV (`secret/data/<kvPath>`) and issue ephemeral `pki_fleet_int` leaf certs — zero SOPS dependency.
  - Provides break-glass `--signer yubikey` (`packages/ks/sign_channel_leaf.py`) that auto-detects the connected enrolled YubiKey Root CA in PIV slot `9C`.
  - Verifies every published manifest offline using `ks_cli.signed_cache._verify_x509_chain`.
- Freezes legacy SOPS subcommands (`ks secrets edit|sync|rekey`) behind explicit `--legacy-sops` / `KS_LEGACY_SOPS=1` opt-in so OpenBao is the primary secrets backend.
- Adds unit tests in `tests/unit/test_ks_publish.py`.
