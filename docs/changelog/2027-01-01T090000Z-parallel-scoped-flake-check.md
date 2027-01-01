# Parallel, path-scoped `Validate / flake-check` runner

## Summary

- **Parallel LPT-ordered check & full schema runner** ([`bin/ks-flake-check`](../../bin/ks-flake-check)): Replaces serial single-threaded `nix flake check` (~10m 25s in CI) with a bounded 3-worker parallel runner. On full runs, runs `nix flake check --no-build --no-update-lock-file --keep-going` (preserving 100% of Nix's schema validation across all recognized outputs and systems) concurrently alongside LPT-ordered builds of all `checks.x86_64-linux.*`.
- **Sound, fail-closed PR path scoping** ([`.forgejo/workflows/validate.yaml`](../../.forgejo/workflows/validate.yaml)): Uses `git diff --no-renames --name-only -z` so renames report both old and new paths, scopes hygiene-only docs strictly to `docs/changelog/*.md` (so check-consumed docs like `docs/os/pcr-posture-matrix.md` run the full suite), keeps `templates/` and `tests/module/*.nix` on the full path, and fails closed if any required check name is missing or discovery fails.

Observability: N/A
Product metrics: N/A
