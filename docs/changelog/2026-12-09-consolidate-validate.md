# Fast flake check and a single Validate workflow

`nix flake check` is now the fast tier, close to a lint, and passes again.
Forgejo CI is one workflow, `.forgejo/workflows/validate.yaml`, with three
parallel jobs: `flake-check`, `shellcheck` and `weekly-release-policy`.

## What moved out of `checks`

- `vmTests` (NixOS VM tests, need KVM): `remote-administration`,
  `theme-hook-transaction`, `unified-installer`, `zfs-dataset-migration`.
- `buildTests` (slow): `cached-user-share-evaluation`, which evaluates about
  sixty NixOS systems and takes over a minute on its own.

Both are under `legacyPackages.x86_64-linux`, each with an `.all` link farm.
CI builds neither tier. The VM tests were moved as they were and not run.

The `check-eval`, `check-ks` and `check-scripts` aggregates are gone. They
existed for the GitHub matrix jobs. `checks` gains `formatting`
(`nixfmt --check` over every `.nix` file) and `binary-cache-merge`, which was
defined but never exposed.

## Stale references fixed

- `lib/kernel-zfs.nix` built the pinned 7.2.8 kernel from `pkgs.linux_7_1`,
  which nixpkgs removed. It now starts from `pkgs.linux_latest`; the version,
  source and ZFS pairing are unchanged. Evaluated only, not built or booted.
- `examples/hosts/ks-demo-luks` set `boot.initrd.systemd.enable`, which the
  pinned nixpkgs rejects as having no effect.
- `cached-user-share-evaluation` compared `tailscaled.wants` to a one-element
  list. nixpkgs now adds `network-online.target`, so the assertion tests
  membership. Its script-content assertions read the generated scripts during
  evaluation, which `--no-build` cannot do; they now run as `grep` in the
  build.
- `tests/flake.nix` imported the deleted `agent-isolation` and
  `agent-evaluation` tests.

## Removed

- `.github/workflows/`, `.github/actions/nix-check` and `.github/.deepreview`.
  GitHub is a push-only mirror. This drops the GitHub ISO release, flake input
  bump and cache warming workflows; no Forgejo replacement exists yet.
- `.forgejo/workflows/native.yml` and `bin/check-native.sh`. Every test the
  script ran is also a flake check.

## Left alone

- `.forgejo/workflows/issue-triage.yml` is the agent workflow and is unchanged.
- `tests/module/terminal-sandbox-binary-caches.nix` is still not exposed. It
  imports `self.homeModules.terminal`, which moved to `ks.systems/terminal`.
- ShellCheck runs at `--severity=error`, as `bin/pre-commit` does. Below that
  level there is one warning and six notes, including SC2251 in
  `tests/ks-dotfiles-preflight.sh`, where a `! grep` assertion cannot fail the
  test.

## Follow-up for the owner

Required status checks change from `OS native checks / verify` to
`Validate / flake-check` and `Validate / shellcheck`. Branch protection was
not edited.

## Review cleanup

- `tests/module/terminal-sandbox-binary-caches.nix` is deleted. It tested a
  Home Manager module that moved to `ks.systems/terminal` and no longer
  evaluated here.
- Coverage note: `cached-user-share-evaluation` no longer runs in CI because
  it sits in `buildTests`.
