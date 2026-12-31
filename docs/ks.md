---
title: ks CLI reference
description: Command reference for the Keystone infrastructure CLI
---

# ks CLI reference

`ks` builds and deploys Keystone hosts, enrolls hardware keys, and manages
repository secrets. It is a stdlib-only Python CLI (`packages/ks/ks_cli/`)
that owns `ks update` directly and invokes optional consumer-defined service
hooks (`lib/ks_update/integration.py`) alongside `nixos-rebuild`,
`ks-operator-fleet`, `keystone-approve-exec`, and `ykman`/`ssh-keygen`.

A subcommand belongs in `ks` only when a Keystone module, or the documented
contributor workflow, invokes it. Anything else belongs in its own script
under `bin/`.

## Global behavior

- `HOSTS` is a comma-separated list such as `workstation,ocean`. When omitted,
  `ks build` and `ks switch` default to the current host; `ks update` defaults
  to all deployable fleet hosts declared in the flake.
- Remote hosts are deployed via signed operator plans (`ks-operator-fleet`) on
  enrolled fleets, or via explicit `--sudo` recovery over pinned SSH.
- Flake discovery reads `/run/current-system/keystone-system-flake` (written
  at activation time by `keystone.systemFlake`). The default is `/home/<admin>/repos/<admin>/ks-config`.
  Set `keystone.systemFlake.path` to change it, or pass `--flake <path>`
  for one fleet command. The working directory and `KS_FLAKE` are ignored.

## Global flags

- `--flake <PATH>`: consumer flake path.
- `-h`, `--help`, `help`: show usage.

## Commands

### Local Home Manager updates

[Build, apply or recover your terminal or desktop](keystone/client.md).
Use `ks update --client` for the signed-in user. Add `--dry-run` to print the
helper command, `--build` to build only or `--force` to bypass the cached
product and disabled-user check. Use `--home-flake` for a one-time source
or `--debug terminal` / `--debug desktop` for an OS-pinned fallback.

The positional spelling `ks update client` checks `fleet-trust.json` first.
It deploys the host if the fleet has a member named `client` and stops if
enrollment cannot be read. Use `ks update --host client` for that host.
An explicit `--flake` selects fleet operations.

#### GNOME integration options (proposed)

The CLI is available today. Two possible entry points for a future GNOME client are:

- A standalone Keystone Settings app discoverable from Overview could show
  the selected profile, last successful activation, build errors and recovery
  choices. Direct integration into GNOME System Settings would need separate
  support from the control center.
- A top-bar Quick Settings extension could show a text status and open that
  same view with a keyboard-accessible action. GNOME and Quattro could share
  a list of actions so both invoke the same client commands.

Both should identify the current user, preview the selected source and require
confirmation before replacing a profile. Keep fleet deployments out of these controls.

### `ks build`

```bash
ks build [HOSTS]
```

Build the system closure for each host and print the store paths.

### `ks switch`

```bash
ks switch [--boot] [HOSTS]
```

Build and activate the current local state. No pull, no relock, no push.

- `--boot`: register the generation for next boot instead of switching now.

### `ks update`

```bash
ks update [OPTIONS] [HOSTS]
```

Pull, plan, build, and deploy **all deployable fleet hosts** declared in the
flake (or an explicit comma-separated `HOSTS` subset), skipping unchanged
layers, using quiet NixOS output by default, and ending with a regional
before → after host heartbeat delta table (`ks_cli.heartbeat`: CPU/disk
temperatures where available or `N/A`, active/failed systemd units, and
running/staged OS revision deltas).

Key options (run `ks update --help` for the complete list):

- `--dry-run` / `--diff`: preview planned OS/service layers without pulling or activating.
- `--build`: prebuild target closures without activating or requesting sudo/YubiKey approval.
- `--prepare`: prepare an unsigned operator plan for remote/offline signing (`--remote-signature`).
- `--signed-plan`: default on enrolled fleets (`fleet-trust.json` `operatorApproval: true` on clean `main`); supports approve-before-build (`allowDeferredBuild`) with one YubiKey signature and pinned SSH transport.
- `--sudo`: explicit break-glass recovery over a held root sudo session.
- `--dev`: skip `git pull --ff-only`; deploy the local checkout.
- `--offline`: avoid network substitution/pulls where local closures exist.
- `--os-only` / `--services-only`: restrict reconciliation to OS closures or consumer-defined service layers.
- `--boot` / `--switch`: stage for next boot or switch immediately.
- `--wait-ci` / `--local-build`: check the verified signed OS cache first; if any needed host misses on a clean checkout and `--wait-ci` is enabled, wait for an active Foundry CI publishing run on `HEAD` before falling back locally. Pass `--local-build` to skip both signed cache lookup and CI waiting.
- `--verbose` / `-v`: stream full NixOS evaluation, build, and activation output (failures always print full diagnostics).

Non-dry-run invocations append a compact per-run timing receipt (`planMs`, `ciWaitMs`, `buildMs`, `activateMs`, `totalMs`, signed cache hits/misses, revision, and exit code) to `${XDG_STATE_HOME:-~/.local/state}/ks/timings.jsonl` (or `${KS_UPDATE_STATE_DIR}/timings.jsonl` when `KS_UPDATE_STATE_DIR` is set; override path or disable with `KS_TIMINGS_JSONL=""`).

#### Ownership model (OS first, optional consumer service hooks)

- **Host OS (`ks_cli.update`):** Updates enrolled NixOS fleet hosts against
  `/run/current-system` and `/nix/var/nix/profiles/system`, pinning temporary
  remote GC roots during copy/verify, and printing the regional `ks_cli.heartbeat`
  delta table. (`ks/os` itself stays 100% Kubernetes-free.)
- **Optional consumer services (`lib/ks_update/integration.py`):** A fleet repo
  may supply consumer planning, signed service bundle packaging, and admin
  reconciliation hooks (reconciling privileged resources outside Flux's scope
  while keeping routine Flux-managed manifests touchless).
- **Secrets (OpenBao + ESO / SOPS):** Runtime credentials reconcile via OpenBao
  and ESO; host-level bootstrap SOPS files use `ks secrets edit|sync|rekey`.

### `ks publish`

```bash
ks publish [--ci] [--host HOST]... [--no-home] [--extra-attr ATTR]...
           [--build-only [--json]] [--source-store URI]
           [--prebuilt-closure ATTR=STORE_PATH]... [--signer openbao|yubikey]
```

Canonical zero-SOPS fleet publisher shared by local workstations and Foundry CI (`--ci`). Reads `fleet-trust.json`, builds OS/Home/extra closures (retrying transient network/5xx fetches without retrying auth or deterministic sandbox failures), uploads signed NARs to S3 with recursive `nix store verify`, signs canonical OS and Home `manifest.json` payloads via ephemeral OpenBao `pki_fleet_int` (or break-glass `--signer yubikey`), and verifies HTTPS readback offline.

- `--build-only` (with optional `--json`): evaluate and realize the selected fleet closures without authenticating to OpenBao, uploading to S3, or signing manifests — suitable for PR validation and local prebuilds.

### `ks activate`

```bash
ks activate <STORE_PATH>
```

Activate a pre-built system closure. Refuses any path outside `/nix/store`.
This is the verb the privileged-approval allowlist grants — see
`keystone.security.privilegedApproval`.

### `ks approve`

```bash
ks approve --reason REASON -- COMMAND [ARG ...]
```

Run an allowlisted privileged command. `keystone-approve-exec` owns the
allowlist and is asked to validate the request first, so a rejected request
never raises an authentication prompt. Execution goes through `pkexec` in a
graphical session and `sudo` otherwise.

Requires `keystone.security.privilegedApproval.enable`.

### `ks secrets`

```bash
ks secrets edit FILE
ks secrets sync
ks secrets rekey
```

Manage repository and runtime secrets across both sops-encrypted and
OpenBao-backed flows:

- **sops-encrypted files** (`edit`, `sync`, `rekey`): open and re-encrypt
  bootstrap and host-level secrets committed in the fleet repository.
  Recipients come from the hardware-key registry — see `keystone.keys` and
  `hardwareKeyRegistrations.<name>.ageRecipients`.
- **OpenBao-backed flows**: runtime and cluster service credentials managed in
  OpenBao remain outside static sops ciphertexts, with `ks update` consumer
  hooks and External Secrets / OpenBao integrations syncing credentials under
  their own auth boundaries.

### `ks hardware-key`

```bash
ks hardware-key doctor [--host HOST] [--strict] [--json]
ks hardware-key register NAME [--serial SERIAL] [--owner USER] [--repo DIR]
```

`doctor` delegates to `bin/ks-hardware-key-audit`: it compares committed
hardware-key state with a live host and is read-only.

`register` enrolls a physically connected token. It reads the serial with
`ykman`, creates a resident `ed25519-sk` credential (two touches: one for the
credential, one for the PAM/U2F registration), reads the age recipient from
`age-plugin-yubikey`, and prints the three blocks a consumer flake needs:

```nix
keystone.hardwareKeys.<name> = "<serial>";
keystone.hardwareKeyRegistrations.<name> = {
  owner = "...";
  sshPublicKeys = [ ... ];
  pamU2f = [ ... ];
  ageRecipients = [ ... ];
};
# In modules/keys.nix:
keystone.keys.<owner>.hardwareKeys.<name> = {
  publicKey = "...";
  handleSource = ../hardware-keys/<name>;
};
```

The key handle is written to `<repo>/hardware-keys/<name>{,.pub}`. `register`
uses `../hardware-keys/<name>` when the repository has `modules/keys.nix`. It
uses `./hardware-keys/<name>` for a root-level Nix file. `register` never edits
the flake. A human reviews the blocks and commits them.

## Removed commands

`ks` was a Rust CLI until 2026-08-02. These subcommands went with it and were
not ported: `agent`, `agent-loop`, `agents`, `docs`, `doctor`, `grafana`,
`install`, `menu`, `notification`, `notify`, `photos`, `print`, `project`,
`screenshots`, `sync-agent-assets`, `sync-host-keys`, `task`, `template`.

Their replacements, where one exists:

| Removed | Use instead |
| --- | --- |
| `ks install` | `ks-fleet install` (nixos-anywhere against the ISO's sshd) |
| `ks menu update` | nothing — the Walker update menu is gated off |
