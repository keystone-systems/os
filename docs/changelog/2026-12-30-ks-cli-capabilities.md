# Hardware key dashboard and CLI candidate notes

The packaged dashboard and the uv development UI group credentials by
purpose. Details retains slot policies and fingerprints. Help explains
attempt limits and what a certificate can prove.

The candidate preview now includes dashboard, details and help alongside
seven simulated enrollment screens. A Nix font configuration supplies a
monospace font on headless runners. The dry run uses git-cliff with
`packages/ks/cliff.toml` to write `ks-cli-preview/CHANGELOG.md` from
CLI and preview commits since the nearest reachable version tag, or all
matching history without a tag. No version tag or release is created.

Local verification used a read-only device snapshot and simulated enrollment.
Hosted artifact upload remains to be verified.
Observability: N/A. Product metrics: N/A.

The first successful hosted upload exposed a clipped footer on the runner.
Playwright now loads DejaVu Sans Mono directly from the pinned Nix package
and checks that all 100 terminal columns fit before saving each screenshot.
