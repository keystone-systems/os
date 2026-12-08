# Remove OS agents

Nix now manages only the host layer. Agent accounts, task loops, the scheduler, `agentctl`, the agents end-to-end package, their tests, specs (REQ-007, 012, 013, 014, 031) and docs are removed, along with the repository's `.claude`, `.agents` and `.deepreview` files and the `bin/claude` and `bin/gemini` wrappers. `keystone.os.agents`, `shared.agents` in `mkSystemFlake`, the `agents-e2e` package and the `check-agents` check no longer exist. The native Forgejo and mail modules keep their agent-provisioning code inert until those modules are retired.

`nix flake check --no-build` passes. No VM tests were run.

## Native Forgejo and mail modules removed

Forgejo and mail run in Kubernetes from `ks.systems/services`, so the
NixOS-native modules are gone:

- `keystone.os.gitServer` (`modules/os/git-server/`), including the Forgejo
  runner and the agent repository and token provisioning.
- `keystone.os.mail` (`modules/os/mail.nix`), including Stalwart and the agent
  mailbox provisioning.
- `keystone.server.services.{forgejo,mail}` and the `keystone.server.mail`
  placeholder.

`keystone.services.git.host` and `keystone.services.mail.host` remain as
registry metadata. They no longer enable any service.

**Breaking for a host that matched `keystone.services.mail.host`:** the module
used to create the `stalwart-mail` account and open TCP 25, 465, 587, 993 and
8082. A consumer that still needs those (for example to own a SOPS secret or
to reach a Kubernetes mail pod on host ports) must declare them itself.

## Stale mentions

Living docs, `CONTRIBUTOR.md`, the nested `AGENTS.md` guides, the Alloy log
pipeline and `bin/warm-cachix` no longer describe agents, the removed modules
or the GitHub pull-request flow. Not touched: `conventions/`, the agent panels
in the Grafana dashboards, and `docs/milestones/`.
