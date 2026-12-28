# Hardware-approved fleet OS updates

This optional host capability is independent of CI deployment tickets. Enable
`keystone.security.operatorFleet` only on a trusted baseline, with a normal
operator user, a stable fleet identifier, a host mode (`boot` or `switch`)
and an explicit list of OpenSSH Ed25519 security-key public keys without
comments. Pin the same trusted operator keys on the participating hosts.
The consumer must set `system.configurationRevision` to the clean Git commit.
No SSH CA, forwarded agent, network listener or new sudo rule is needed.

The local socket is available to the configured user. It accepts bounded JSON
from the installed `ks-operator-fleet request` client. Transport can be local
or ordinary pinned SSH. The host holds its own private challenge state.
A second preparation replaces the first. There is one pending operation per
host. Prepare again after an interruption, expiry or conflicting operation.

1. Read status, build the closures and copy them through the existing trusted
   Nix transport. Compare declared storage classes and mountpoints. Check
   backups independently. A declared class cannot prove recoverability.
2. Prepare each changed host and assemble a single OS plan. The installed
   client signs the displayed canonical JSON with OpenSSH using an enrolled
   security-key handle. The namespace is `keystone-operator-os-v1`. A probe
   uses a different signed protocol and a separate challenge purpose.
3. Verify every target before applying. Each host independently checks the
   signature, nonce, lifetime (10 minutes for direct plans; up to 2 hours / 7200 s
   for `allowDeferredBuild` approve-before-build plans carrying an ephemeral
   initiating-host attestor key), fleet, host, mode, current and staged
   generations, revision and recursive store metadata digest. The digest
   covers paths, NAR hashes and references from the local Nix database.
4. Apply serially. Each host consumes its challenge before invoking the
   existing activation routine. A failure can leave earlier targets updated.
   Inspect running, booted and staged generations before replanning. Never
   resend a failed approval. A boot update requires a separate reboot.

Each host compares the candidate's declared operator account, security keys
and enabled machine activation configuration with its installed policy.
Missing or changed enrollment requires a separate privileged rollout. This
check covers declared settings only. A malicious OS can misrepresent its
policy or execute arbitrary code during activation.

The operator workstation, its checkout, the installed verifier and the Nix
stores are trusted. This does not sandbox a compromised operator account,
guarantee independent build provenance, protect an already privileged Nix
user, or prove the safety of arbitrary activation code. Approving an OS can
change root-level policy. Review the actual source and recovery plan. The
request protocol has no key enrollment or general shell operation.
The verifier requires the authenticated user presence flag reported by OpenSSH at DEBUG2. A changed diagnostic format fails closed. PIN policy depends on the device.

Run unit and VM checks:

- `node --test tests/operator-fleet.test.mjs tests/fleet-activation.test.mjs` (`[ci-offline]`)
- `nix build --no-link -L .#vmTests.operator-fleet-boot .#vmTests.operator-fleet-switch` (`[ci-vm]` in `vm-gates.yaml` — single-node VM with disposable test signer, verifies signed activation, `serviceHandler`, and local `ks_cli.heartbeat` staged/running deltas; does not prove hardware YubiKey touch or multi-host SSH)
- `nix build --no-link -L .#vmTests.ks-update` (`[ci-vm]` in `vm-gates.yaml` — two-node `admin` → `target` VM over CA-signed SSH user certificate and pinned host key with deferred-build signing, convergence no-op, and wrong-host-key/rogue-signer/substituted-closure rejections; stubs Nix evaluation/build and uses a disposable software signer in offline `boot` mode, so it does not prove real Nix builds, YubiKey touch, `switch` mode, or K8s services)

The production socket always rejects test software keys; the VM tests bind a
disposable signer only for the positive activation path after confirming the
production policy rejects it.

Activation and its postconditions run in the independent transient unit
`ks-fleet-activate.service`. If the socket or client disconnects, inspect
that unit's journal and the host generations before attempting a new plan.

## Optional service approval

A switch host may enroll a fixed executable as `serviceHandler`. The installed
executable path is part of enrollment. An absent handler denies services.
Install support on the signing workstation and all participating targets first.

Use the `keystone-operator-update-v2` namespace for exactly one service target.
That target adds `services` with an ordered, unique `components` list and
a SHA-256 `tree` fingerprint. For services alone both closure and digest must
be null. The signed revision identifies the service source in that case.
Other targets retain their normal OS fields. Probe, machine and OS-only
signatures cannot authorize service changes.

Only the service host receives the additional unsigned JSON array `bundle`
in the verify and apply requests (16 MiB total socket input cap; consumer
packaging stays bounded below that at 14 MiB). The installed trusted
handler receives JSON on stdin with tree, components, expires and bundle.
Its `verify` operation must check the signed tree, reject unsupported names
and avoid all mutations. Its `apply` operation must repeat those checks
before running privileged code. Never evaluate unverified bundle contents.
An attacker controls the transport. Treat approval of any executable content
in the tree as equivalent to approving root code.

The worker consumes the authorization before mutation and checks current and
staged generations after any switch. A service failure can leave the OS
updated. Inspect the unit journal and actual service state before replanning.
