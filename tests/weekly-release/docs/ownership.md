# Repository ownership and production gates

This experiment validates implementation choices before moving reusable code upstream. The source Foundry experiment and PR 186 worktree are unchanged. This split adds separate review branches in OS, services and ks-config.

| Repository | Permanent responsibility | Experiment evidence / remaining work |
| --- | --- | --- |
| `ks.systems/os` | NAS profile, host updater, systemd scheduling, host inventory, minimal customer template, installed-system tests | `nas/`, `flake.nix` and `scripts/twin.py`; upstream module integration and boot-failure recovery remain |
| `ks.systems/os` CLI | `ks update` entrypoint | Manual update must select `main`; wire it to the same build/activation transaction without changing the stable automatic channel |
| `ks.systems/desktop` | Graphical product and desktop-specific validation | Continue following OS/terminal release revisions; no server/Flux logic belongs here |
| `ks.systems/services` | Versioned Flux platform/apps, pinned chart/image sets, monitoring and application migration/backup contracts | `cluster/`; separate shared bases from the customer overlay and validate SOPS/secret references before upstream promotion |
| Customer `ks-config` | Hardware, host identities/timezone, encrypted secrets, enabled applications, domains, backup targets and overrides | `release/promote.mjs` proves signed lock-only PRs; actual flake lock generation, host builds and automatic merge policy remain |
| Automation/foundry repository | Weekly orchestration, agent reviews/repair, deterministic gates and retained evidence | Real Actions publication tests and existing Foundry harness; scheduled production orchestration and component-build provenance remain |

## Intended release transaction

1. The weekly workflow resolves OS, terminal, desktop and services to immutable commits, runs their existing checks and produces a candidate manifest.
2. Agent reviews and bounded repairs produce inspectable evidence. Deterministic rules require the correct revision, required check producers and review provenance. A model cannot publish by itself.
3. Publish an immutable signed component manifest only after those gates pass. Repeating publication must yield the same assets and tag.
4. Propose a customer lock change. Customer hardware, app settings and secret references stay in their own files. Evaluate that customer's host configurations and build signed closures from those exact pins.
5. Run installed-system upgrade tests, application migration checks and a backup/restore test. Merge the customer change automatically only when its deterministic policy passes.
6. Publish a signed **customer-specific host manifest** binding each hostname to a closure and the matching immutable services/overlay commit. A host never consumes a generic release as though it were its own built configuration.
7. Hosts stage the closure ahead of the Sunday 03:00–05:00 local window. The host initiates deployment; Forgejo gets no inbound root access. Verify activation/reboot, reconcile the matching Flux revision, then emit the final host/application health state.

The experiment currently verifies steps 3 and 4 separately, and exercises the host/Flux mechanics in a disposable VM. It does not yet implement the complete connected transaction above. Required-check identity enforcement in the inherited agent harness is stronger than the initial component-status publisher fixture; carry that enforcement into the production publisher.

## Minimal customer configuration

The intended generated repository needs only these customer-owned inputs:

```text
flake.nix                       # imports the standard NAS profile
flake.lock                      # generated and reviewed component revisions
hosts/nas/hardware.nix          # generated hardware configuration
hosts/nas/default.nix           # unique hostId, hostname, timezone, pool/mounts
cluster/kustomization.yaml      # versioned services base + local patches
cluster/overrides/              # e.g. Immich storage capacity and domains
secrets/                       # encrypted SMTP, access and backup credentials
release.lock.json              # signed weekly component selection
```

A user selecting “NAS with Immich” should inherit K3s, Flux, the app/database dependency order, observability and the updater. They provide disk identity/mounts, hostname/timezone, an admin access path, secret recipients and a backup destination. Shared manifests must not contain personal ncrmro domains or credentials. Customer overlays must survive every release proposal; a generated update must never copy a whole template over their repository.

Email is configured through an Alertmanager Secret supplied by the customer, with webhook/email destinations remaining local policy. The current lab validates webhook delivery; SMTP delivery and credential references still need a captured-mail fixture. Production endpoints must use TLS/tailnet access policy. A functioning local ClusterIP endpoint is not evidence of production network policy.

## Maia first

Maia is the first physical reference after the connected transaction, backup/migration checks and a reviewed host closure are ready. Preserve existing pools and files. The twin's explicit blank-disk creation option is never enabled on Maia.

Read-only inspection confirmed the host was reachable and had no failed systemd units. Noninteractive sudo required a password and root SSH was denied. No activation or disk changes occurred. Prepare the concrete closure and deployment diff before handing activation to the user through their normal authorized access.

## CI storage contract

Run fixture containers, images, writable layers, workspaces, temporary files, Nix client cache and VM overlays on NVMe. Reuse immutable base qcow2 images and the shared signed Nix store. Do not upload unchanged NARs or restore a whole system closure merely to prove cache publication. Cold full-closure restore tests are explicitly dispatched using bounded NVMe scratch. Rebuildable runner data is thin-provisioned, capacity-limited and excluded from snapshots/replication.

The local Compose lab has independent storage under `.local/engine-storage` on the workstation's NVMe filesystem; it has no automatic capacity limit yet. Sparse VM disks are bounded in virtual size. ZFS data snapshots can accelerate controlled fixtures, but are not a substitute for a consistent database backup or a tested migration rollback. No measured write-amplification reduction is claimed by the elapsed-time tests.
