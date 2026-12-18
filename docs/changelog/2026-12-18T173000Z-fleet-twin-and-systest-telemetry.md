# Fleet Digital Twin Builder, `ks-systest` Telemetry, and Grafana Dashboard

- Added `lib.mkFleetTwin` (`lib/mk-fleet-twin.nix`) to compose evaluated `nixosConfigurations` through `lib.mkTwin`, enforce suite role prerequisites at eval time, expose `manifest` and `withSuites`, and emit structured phase/suite/`systemd-analyze` telemetry (`KS_SYSTEST_TELEMETRY_OUT` and `$out/telemetry.json`).
- Added a personal-config-free upstream fixture fleet (`tests/fixtures/fleet/default.nix`) and composable role-based test suites (`tests/twins/suites/`), migrating `tests/twins/standard-fleet.nix` onto `lib.mkFleetTwin`.
- Added `bin/ks-systest` (`packages.x86_64-linux.ks-systest`), a zero-dependency Python 3 runner that executes `.#vmTests.<scenario>.driver` outside the Nix sandbox, records timings and host resource usage, and optionally publishes low-cardinality Prometheus Remote Write metrics and Loki run events while refusing to publish `--dry-run` summaries via either `run` or `push`.
- Added the `dashboards/keystone-dashboard-systest.yaml` Grafana dashboard ConfigMap and `.forgejo/workflows/deploy-dashboards.yaml` OIDC deployment workflow.
