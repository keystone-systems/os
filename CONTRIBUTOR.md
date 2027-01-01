# Contributor guide

The goal of every keystone contribution is a clean `ks update --lock` — your
change lands in keystone `main`, the consumer flake relocks, and the full system
rebuilds and deploys with no manual intervention. Everything below serves that
goal.

## Happy path

```
1. Develop in a worktree branch or consumer flake (never dirty main)
2. Push branch → PR on Forgejo → review (at least one)
3. Squash-merge to main
4. ks update --lock   ← pulls main, relocks, builds, pushes, deploys
```

`ks update --lock` is the finish line. If it succeeds, the feature is live on
every host that runs it. If it fails, something upstream wasn't validated.

## Where to develop

| Change type | Develop in | Why |
|---|---|---|
| Keystone module/package | Worktree branch off main | Keeps main checkout clean for `ks build` |
| Per-host or per-user config | Consumer flake (`ncrmro/nixos-config`) | Not a platform change |
| Experimental / exploratory | Consumer flake with `keystone.experimental = true` | Safe to iterate without affecting other adopters |

The main keystone checkout (`~/.keystone/repos/ncrmro/keystone/`) MUST stay on
`main` with a clean working tree. `ks build` and `ks update --dev` operate on
this checkout — a dirty tree produces unpredictable builds.

### Worktree branches

Worktrees live beside the primary checkout at `~/repos/ks.systems/<repo>.worktrees/<prefix>/<slug>`, preserving the slash from the branch name. Use Conventional Commit types (`docs`, `feat`, `fix`, `milestone`, `spec`, `spike`, `refactor`, `chore`, `test`, `ci`, `perf`, `build`); prefix the branch tail with `M{N}-` when the work is tied to a milestone.

```bash
git -C ~/repos/ks.systems/os worktree add ~/repos/ks.systems/os.worktrees/feat/M1-fde-namespace -b feat/M1-fde-namespace
cd ~/repos/ks.systems/os.worktrees/feat/M1-fde-namespace
# develop, commit, push
git push origin feat/M1-fde-namespace
```

Then open a pull request on Forgejo (see [Pull request workflow](#pull-request-workflow)).

`~/repos/ks.systems/os.worktrees/` is the single canonical worktree root. Do not create worktrees inside the primary checkout or under dotfile roots.

### Consumer flake changes

For changes specific to your fleet (host config, user preferences, secrets),
edit `ncrmro/nixos-config` directly. These don't need a keystone PR — just
commit and `ks update --lock`.

### Consumer flake resolution

`ks update` and `ks switch` resolve the consumer flake from a single
authoritative source: the NixOS option `keystone.systemFlake.path`, surfaced
at activation time as `/run/current-system/keystone-system-flake`.

- Default: `~/<adminUsername>/.keystone/repos/<adminUsername>/keystone-config`
- Override: `ks --flake <path> update` (explicit flag only — no CWD, env-var, or git-walk fallbacks)

When developing in a worktree, pass `--flake` explicitly:

```bash
ks --flake ~/repos/ks.systems/os.worktrees/<prefix>/<slug> update --dev
```

No shell exports, no `KEYSTONE_SYSTEM_FLAKE` env var, no `NIXOS_CONFIG_DIR`.

## Review before merge

Worktree branches MUST be reviewed by at least one reviewer (via PR) before merging
to main. This catches regressions early, creates an audit trail, and ensures the
change validates against CI before `ks update --lock` consumes it.

## Pull request workflow

Forgejo at `https://git.ncrmro.com/ks.systems` is the canonical forge: pull
requests, reviews, and merges happen there. The GitHub repositories under
`keystone-systems` are push-only mirrors — never open a pull request on
GitHub.

1. Push the branch and open a pull request against `main` on Forgejo, with a
   Conventional Commit title (`type(scope): subject`).
2. Wait for the required checks to go green. The Forgejo workflow
   `.forgejo/workflows/validate.yaml` runs the `flake-check`, `shellcheck`
   and `weekly-release-policy` jobs in parallel on pull requests.
3. Get at least one review and address the comments on follow-up commits.
4. Squash-merge to `main` and delete the branch.
5. Verify `main` is green on Forgejo, then push that exact `main` ref to the
   GitHub mirror's `main`. Do not create GitHub-only history.

### Issue and milestone linkage

Every PR MUST link to its originating issue and, when one exists for
the current work stream, be assigned to the milestone — milestones
are the unit of stakeholder-visible progress and an unassigned PR is
invisible on the project board.

Issue linkage lives in the PR body. Use a closing keyword
(`Closes` / `Fixes` / `Resolves`) ONLY if the PR fully resolves the issue;
the forge auto-closes the issue on merge. For partial work or PRs under a
tracking issue / epic, use a plain reference (`Part of #N`) instead so the
issue stays open after merge.

Milestone assignment is a separate field — no closing keyword in the body.
Set it on both the PR and its originating issue.

Cross-repo references MUST use `owner/repo#N`; bare `#N` is ambiguous.
If no milestone fits, check with the maintainers before creating one
— milestones are a product artifact, not an engineering convenience.
Merging a PR does not close its milestone; the forge closes a milestone
only when every contained issue is closed.

## After merge: `ks update --lock`

Once your PR is squash-merged to keystone `main`:

```bash
# From the consumer flake (nixos-config)
ks update --lock
```

This runs the full cycle: pull latest inputs, relock `flake.lock` (picking up
your keystone change), build, push lock, and deploy. Even when the local system
has `keystone.development = true`, `--lock` ensures the consumer flake lock
points to the merged commit — not the local checkout.

## Verifying changes

Before merging, validate your branch passes CI locally:

```bash
nix flake check --no-build  # Fast probe: evaluate outputs without building
nix flake check             # CI parity: the `flake-check` job runs exactly this
ks build                    # Home-manager profiles when host integration matters
```

`nix flake check` is the fast tier, close to a lint: module evaluation,
`nixfmt --check` and sandboxed script tests. Tests that boot a NixOS VM or take
long to evaluate are not flake checks and CI does not run them. Build one by
name, or a whole tier with `.all`:

```bash
nix build .#vmTests.unified-installer               # NixOS VM tests, need KVM
nix build .#buildTests.cached-user-share-evaluation  # slow evaluation
nix eval .#vmTests --apply builtins.attrNames        # list a tier
```

A new test goes in the `tests` set in `flake.nix`. Add its name to
`vmTestNames` or `buildTestNames` there to keep it out of `nix flake check`.

Contributors MUST run `ks build` when a change affects host integration, generated
assets, or behavior that isolated flake checks cannot validate.

For sops user-home secrets, contributors MUST ensure both sides of the contract are
updated together: the secret's sops file (`secrets/<host>.yaml`, or a
shared/service file with matching entries in `secrets/recipients.nix`) must be
encrypted to every host where that Home Manager user is installed, and the
corresponding `keystone.secrets.provided.<name>` declaration must exist on
each of those hosts.

### Validation commands

```bash
nix flake check --no-build  # Fast local probe
nix flake check             # CI parity
ks build                    # Build the system closure for the current host
ks update --dev             # Deploy the local checkout without pull/lock/push
ks update                   # Full: pull, lock, build, push, deploy
ks update --lock            # Same; --lock is the default and forces lock mode
ks switch                   # Fast deploy current local state
ks hardware-key doctor      # Audit hardware-key state against a host
```

### Full rollout, reboot, and post-rollout fleet audit

Before cutting a Release Candidate or publishing release announcements after a major Keystone rollout, contributors and operators MUST complete a full fleet convergence pass:

1. **Bump and lock consumer inputs:** Update the consumer flake lock (`nix flake update keystone` or `ks update --lock`) so every host builds the same `ks` Python CLI and OS/desktop/terminal/services revision.
2. **Update every host in the fleet:** Run `ks update` across all fleet hosts (workstations, laptops, servers/NAS, and offsite/VPS nodes) — no host may remain on a stale generation.
3. **Reboot every host in the fleet:** After the update, reboot each host and verify that `/run/current-system` resolves to the same generation as `/nix/var/nix/profiles/system`.
4. **Post-reboot fleet health audit:** Verify across every host and cluster before sign-off:
   - Zero failed systemd units (`systemctl --failed`) and zero unexpected failing Kubernetes pods/CronJobs.
   - Error logs and alert rates are clean/down in Loki and Prometheus.
   - The default `ks.systems/services` Prometheus/observability stack fits comfortably within a **16 GiB RAM** minimum host target (verify smallest-viable host memory/CPU headroom before tagging an RC).

### E2E testing

`bin/test-e2e` runs a VM test pipeline from the keystone repo.  It
generates a consumer-flake fixture from the default template, locks it
to the current keystone checkout, and delegates to the fixture's
`test-iso`. The fixture is cached at `/tmp/keystone-e2e-fixture/` and
refreshed automatically on each run.  See
[ISO and OS virtual machine testing](docs/testing/iso-os-virtual-machine.md)
for the full reference.

There are two paths; pick the one that matches your change:

**Direct qcow2 (2-10 min)** — NixOS modules, storage, boot chain,
anything below the installer:

```bash
bin/test-e2e --direct laptop --headless   # build + boot + SSH check, clean up
bin/test-e2e --direct --headless          # same; host defaults to 'laptop'
bin/test-e2e --direct laptop              # keep SPICE window open for debugging
```

**Full ISO + installer (20-30 min)** — ISO boot, `ks-fleet install`,
post-reboot desktop validation:

```bash
bin/test-e2e                  # Full e2e (build + boot + install + validate)
bin/test-e2e --build-only     # ISO build only (CI parity)
bin/test-e2e --clean          # Regenerate fixture before running
bin/test-e2e --no-build       # Reuse existing ISO
```

`bin/test-e2e` forwards user-supplied flags to `test-iso`, so anything
in `test-iso --help` (e.g. `--luks-passphrase`, `--port`, `--memory`)
generally works with `bin/test-e2e` too. It may also add wrapper
defaults such as `--dev` and a default mode (`--e2e --headless`) when
no mode flag is provided.

## Consumer-flake docs sync

User-facing docs that ship into every scaffolded `keystone-config` repo
(onboarding walkthrough, `mkSystemFlake` reference, ISO build + USB write,
secrets PAT setup) are **canonically located** in
`templates/default/docs/keystone/`. The keystone repo's own
`docs/keystone/` directory is a flat set of in-repo symlinks pointing back
into that template path.

Why the symlink direction is template → root and not root → template:
`nix flake new -t github:ncrmro/keystone` copies the template's contents
verbatim into the user's destination. A symlink in the template like
`../../docs/foo.md` would, after scaffolding, resolve relative to the
*user's* tree — where root `docs/` doesn't exist. Putting the canonical
files in the template guarantees the scaffolded user repo gets real files,
and the keystone repo's `docs/keystone/*` view stays in sync via the
filesystem at zero cost.

To add a new shared doc:

1. Create the canonical file at
   `templates/default/docs/keystone/<name>.md`.
2. Add a matching symlink in the same commit:
   `ln -s ../../templates/default/docs/keystone/<name>.md docs/keystone/<name>.md`.
3. `git add` both. Git tracks symlinks natively (mode 120000) on every
   platform we ship to. GitHub follows the symlink when rendering the file
   in its web UI, so the root path displays the same markdown as the
   template path.

This sync is *not* regenerated by `ks build` / `ks switch`. The docs are
hand-authored content.

## llm-agents input strategy

AI agent packages (`claude-code`, `gemini-cli`, `codex`, `opencode`) come from
the `llm-agents` input in `ks.systems/terminal`. Consumer flakes choose:

- **Nightly-latest**: follow `terminal/llm-agents`. Relocking the terminal
  product bumps agent versions automatically.
- **Stable**: declare independent `llm-agents` input and override with
  `terminal.inputs.llm-agents.follows = "llm-agents"`.

See the `ks.systems/terminal` editing guide for examples.

## VM testing

For the full automated ISO and desktop testing workflow, see
[ISO and OS virtual machine testing](docs/testing/iso-os-virtual-machine.md).

`bin/virtual-machine` is the canonical VM tool (Q35 + EDK2 SecureBoot + TPM + QXL).
The template e2e test (`./bin/test-iso --dev --headless --e2e`) validates the full
new-user journey. Changes to NixOS modules do NOT require an ISO rebuild — only
`ks` binary or installer module changes do.

`--post-install-reboot` creates a `post-install` qcow2 snapshot; restore with
`--restore <vm> post-install` to skip reinstallation when debugging. Consolidation
tracked in #339.
