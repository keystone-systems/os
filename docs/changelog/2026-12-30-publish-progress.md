# Show progress during fleet cache publishing

`ks publish` reports its stage and counts OS, Home Manager, and extra flake
targets together during builds. Interactive builds refresh elapsed time on one
line. CI and redirected output use plain stage logs. Dry runs identify local
manifest writes, and `--skip-nix-copy` identifies manifest-only publishing.

Manifest uploads suppress individual successful AWS CLI transfers and keep error
output. Offline tests cover build progress, publish modes, and upload failures.

Observability: N/A
Product metrics: N/A
