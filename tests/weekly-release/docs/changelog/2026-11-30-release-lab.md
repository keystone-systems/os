# Weekly releases, NAS twin and Flux automation lab

Implemented an isolated experiment from the recorded Foundry source. No production host, canonical Keystone component repository, personal ks-config deployment or source Foundry worktree was modified. Repository ownership and the remaining production gates are documented in [ownership.md](../ownership.md).

## Changes and rationale

- Dedicated rootless Podman engine and Compose storage/network/ports preserve the source Foundry lab. Fresh lab credentials stay outside Git. The job image reuses its locked dependencies, and its build context contains only the Dockerfile and three dependency files. Runner registration is reused across scenarios.
- Real Forgejo Actions validate named component status fixtures, publish immutable signed manifests, resume matching publication attempts and reject a failed required check. Component revisions and release assets cannot be silently replaced. The signing implementation uses Node's Ed25519 primitives.
- Signed customer release proposals modify only `release.lock.json`, preserve customer overrides and return the same PR on retry. The fixture PR remains unmerged. Production customer builds and automatic merge policy are deliberately not represented as completed.
- A NixOS NAS profile enables K3s, native node metrics and ZFS-backed application storage. Only the disposable VM configuration enables blank-disk provisioning. Physical machines must explicitly configure existing storage and unique host identity.
- The updater verifies signed host manifests, roots staged closures against garbage collection, rejects previously applied release replays, observes the host-local weekly window, checks services/K3s and restores the prior generation after an activation/health failure. It records status in Prometheus textfiles and journald. A boot verifier handles persisted reboot transactions. Failed-boot fallback remains a production gate.
- The installed-system twin uses the actual UEFI bootloader, a reusable immutable qcow2 base, writable root overlay and separate sparse ZFS data disk. This exercises generation selection across reboot.
- Standard Flux controllers reconcile commit-pinned customer fixtures. Helm releases install CloudNativePG, Immich, Valkey and the Prometheus/Grafana/Loki/Alloy/Alertmanager stack. All 21 distinct application/operator/controller image references observed in the running Pods were digest-pinned, including the PostgreSQL extension image; K3s system images remain part of the pinned K3s distribution.
- The fleet dashboard shows running revisions, update state/failure, host availability, disk writes/free space and update logs. A real stage-service failure was recorded and delivered to a local webhook. Recovery restored healthy updater status.

## Validation

Machine-readable evidence: [2026-11-30.json](../validation/2026-11-30.json).

- TypeScript check passed; 25 JavaScript/TypeScript tests and 5 Python updater tests passed.
- NixOS VM storage creation/compression/reboot-persistence test passed.
- Warm Actions publication plus idempotent retry: 15.147 seconds. Correct required-check rejection: 6.808 seconds. These include fixture setup; they do not measure component build time.
- Installed-system A→B and B→C upgrades passed in 50.075 and 51.333 seconds, with 1.768 and 1.303 second closure transfers from the warm store. Exact closure, boot identity, ZFS data and K3s readiness were checked. A final fresh-image rerun with candidate GC-rooting and explicit signature-error grading passed in 49.344 seconds (1.760 second transfer).
- Customer update proposal passed lock-only, unchanged-main, idempotency and signature-tamper checks.
- Immich upload/download byte equality, local logical database restore and post-reboot download passed in 102.300 seconds. A second run adding valid-PNG thumbnail generation passed in 141.455 seconds, including recovery from the normal database/app startup ordering after reboot. Every test PVC was under `/srv/keystone/apps` on `rpool/apps`.
- Host revision query, Grafana dashboard, induced failure metric, Loki journal logs, webhook notification and recovery passed in 106.456 seconds.
- Browser convenience login, normal-port header spoof rejection, private repository access and token authentication passed.

Failed attempts remain in local result files and are summarized in the evidence record. They exposed the whole-disk ZFS import problem, the initial root-disk PVC placement, chart-specific digest formatting, an inherited Alertmanager route, the read-only database-container `/tmp`, an oversized build context and repeated runner registration. The tests were repaired with the implementations; expected failure checks were not removed.

## Security and operational limits

The Compose endpoints bind to workstation loopback. The NAS VM uses user-mode networking with a loopback-only SSH forward; app/monitoring services are ClusterIP-only, and tests reach them through SSH tunnels. External internet clients cannot directly reach these test listeners. Local workstation users remain in the lab trust boundary. The browser convenience endpoint deliberately authenticates the local owner and must remain on loopback.

The Actions runner controls the dedicated rootless engine. Separate storage is isolation from other experiments, not a sandbox for hostile jobs. Model credentials are not required by these release tests; inherited live-agent workflows still need their own provider configuration. Flux has cluster-management privileges and a lab repository credential. The lab bot has broader fixture-repository permissions than a production deploy key should have. Alloy reads host journal files. No vulnerability scanner, image attestation verification or live adversarial security evaluation was run; digest verification establishes artifact identity, not absence of vulnerabilities.

The prototype is not a production weekly updater yet. Remaining gates include trusted check-producer identity, customer closure publication connected to component releases, app migration/backup orchestration, off-host restore, failed-boot recovery, SMTP delivery, customer secret/override packaging, capacity enforcement and Maia deployment. Maia's normal-user SSH was available, but root SSH and noninteractive sudo were unavailable; its configuration and disks were left untouched.

The app API and backup assumptions were checked against the [pinned Immich v3.2.0 OpenAPI schema](https://github.com/immich-app/immich/blob/v3.2.0/open-api/immich-openapi-specs.json) and [upstream backup documentation](https://docs.immich.app/administration/backup-and-restore/). A database-only restore does not prove recovery of uploaded media; this test separately verifies the media across reboot, and off-host recovery remains outstanding.
