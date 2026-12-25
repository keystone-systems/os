# 2026-12-25 — Switch essential-digital-twin smoke job to ubuntu-slim

- Switched the Node-only `smoke` job in `.forgejo/workflows/essential-digital-twin.yaml` from `ubuntu-latest` to `${{ vars.CI_RUNNER || 'ubuntu-slim' }}` with pinned `actions/setup-node`.
- Left Nix/VM/Kata jobs (`validate.yaml` `flake-check`, `vm-gates.yaml`, and `essential-digital-twin.yaml` `kata`) on `ubuntu-latest`.
