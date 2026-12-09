> Run commands from `tests/weekly-release`. Set `KEYSTONE_SERVICES_DIR` to the companion `ks.systems/services` checkout at its NAS prototype PR. The recorded November 30 live results predate this repository split. No production schedule or host activation is enabled.

# Keystone automation lab

The OS-owned release and digital-twin harness, extracted from the Foundry-based experiment for developing weekly Keystone releases, customer update proposals, installed-system NAS upgrades, and Flux-managed applications. See [provenance](provenance.json) and the [implementation record](docs/changelog/2026-11-30-release-lab.md).

The lab runs real Forgejo Actions and real KVM guests. Component check statuses in the release-policy scenario are controlled fixtures. This repository has **not enabled production weekly releases or automatic host updates**. Promotion to Keystone repositories and the physical Maia test remain separate work described in [ownership and rollout](docs/ownership.md).

## Start the automation stack

Requires Linux with rootless Podman, `docker-compose`, Node 22+, Corepack, Nix with flakes, KVM, QEMU, OpenSSH and OpenSSL. Use an NVMe-backed workspace. No global container-engine reset is needed.

```sh
corepack pnpm install --frozen-lockfile
corepack pnpm seed-env
corepack pnpm run up
corepack pnpm check
corepack pnpm test
corepack pnpm run release:test
corepack pnpm run customer:test
```

`seed-env` creates fresh mode-0600 credentials. To reuse model provider configuration, explicitly pass `--providers-from /path/to/existing/.env`; only provider settings are copied. The release and customer scenarios do not call a model. Existing Foundry agent scenarios are preserved; see [the inherited harness](docs/foundry-origin.md) for their lifecycle and grading, using this lab's ports and paths.

- Forgejo: <http://localhost:23200>
- Browser convenience login: <http://keystone-automation.localhost:23201>
- RustFS console: <http://localhost:29201>

The project uses a separate rootless Podman socket, storage, volumes and network. Its runner can control that engine; use trusted fixtures. `corepack pnpm down` preserves volumes. Keep the checkout path stable after seeding because the engine socket is derived from it. All test credentials, VM disks and raw results remain ignored under `.local/` and `results/`.

## Build and test the NAS twin

```sh
nix build .#firmware --out-link .local/firmware
nix build .#nas-image .#nas-b .#nas-c --out-link .local/twin-build
nix build .#checks.x86_64-linux.nas .#checks.x86_64-linux.updater --no-link
python3 scripts/twin.py start
corepack pnpm run twin:test
SOURCE_RELEASE=release-b TARGET_RELEASE=release-c \
  RELEASE_ID=weekly-2026-11-30.3 TARGET_CLOSURE=.local/twin-build-2 \
  corepack pnpm run twin:test
```

The guest boots its installed UEFI bootloader from a qcow2 overlay. Its separate sparse 32 GiB data disk hosts `rpool/apps`. The image and Nix closures are reused. This does not use a direct QEMU kernel argument that would mask bootloader-update failures. Test signing keys and SSH keys are generated per instance. Never copy `nas/virtual-hardware.nix` onto physical hardware.

Named instances use `TWIN_NAME`, for example `python3 scripts/twin.py start --name trial --port 23323`, followed by `TWIN_NAME=trial ...`. Test HTTP/tunnel ports are fixed, so run scenarios serially. Inspect with `python3 scripts/twin.py ssh 'systemctl --failed'`; stop with `python3 scripts/twin.py stop` after work. Stopping preserves overlays and data. Each instance GC-roots its original base image. Existing overlays retain their installed system; use a fresh instance name to test a newly built image from scratch.

## Reconcile applications and verify monitoring

After the guest reaches release C:

```sh
python3 scripts/twin.py ssh \
  'KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl apply --server-side -f -' \
  < "$KEYSTONE_SERVICES_DIR/examples/nas/cluster/bootstrap/gotk-components.yaml"
corepack pnpm run cluster:seed
corepack pnpm run cluster:test
corepack pnpm run monitoring:test
```

Seeding creates a fresh private customer fixture in the lab's Forgejo and pins Flux to its exact commit. The dependency chain installs CloudNativePG, Immich, Valkey, Prometheus, Grafana, Loki and Alloy. Re-seeding selects a new fixture commit without deleting PVCs. It does not prune database storage.

The cluster test logs in to Immich, uploads a synthetic PNG, verifies the original bytes and generated thumbnail, restores a logical database dump into a separate database, reboots the guest and downloads the original again. The monitoring test checks host revision metrics and the Grafana dashboard, deliberately causes the stage service to fail, verifies its Prometheus series, Loki logs and Alertmanager webhook, then restores healthy updater status. Its webhook listener is local and test-only.

## Boundaries

The prototype updater stages signed manifests and Nix closures, respects Sunday 03:00–05:00 **host-local time**, defers for login sessions, verifies services/K3s and restores the prior generation on an activation/health error. The VM fixture disables session deferral so SSH-driven tests can run. Failed-boot recovery, application migration rollback, off-host backups and email delivery are not established by these tests. The updater's local artifact HTTP server runs only during the twin scenario; its daily staging timer will fail outside that scenario.

The current VM profile uses a separate fixture host manifest; connecting published component releases to customer-built host closures is still required before production. Local-path PVC sizes are requests, not ZFS quotas. The example capacity is suitable for tests. Application images are pinned; K3s system images follow the pinned K3s package. No public ingress or production tailnet routing is installed.

## Independent adoption

The `Validate` CI workflow runs TypeScript, release-policy and updater unit checks on
PRs, main pushes and Mondays at 08:00 UTC. It uses the locked development shell
and publishes no releases, customer PRs, or host changes. VM/Flux scenarios remain
explicit local tests until a dedicated NVMe/KVM runner and cleanup policy exist.

These stages can land independently: (1) weekly test-only canaries; (2) draft
candidate releases from actual component CI at immutable revisions; (3) customer
lock-update proposals with customer closure/twin checks; (4) explicitly opted-in
host updates. The publisher in this lab still uses fixture component statuses;
it must not be scheduled as the production release job. Keep the three extracted
PRs independent: OS unit checks need no services checkout; only live Flux tests
and the consumer overlay need the services example.
