# Hardware-backed remote administration

Keystone uses the host's existing OpenSSH server, a separate Unix account for each enrolled credential, and an on-demand dispatcher. There is no administration listener. Native apps, Android clients and agents use the same protocol. Hardware providers are client concerns; an SSH key type or provider label does not attest that a key resides in a Secure Enclave or StrongBox.

```nix
keystone.security.remoteAdministration = {
  enable = true;
  credentials.macbook = { publicKey = null; description = "Owner Mac"; };
  actions = [ "service-status" ];
};
keystone.security.privilegedApproval.commands = lib.mkAfter [{
  name = "service-status";
  displayName = "Read service status";
  reason = "Inspect server health";
  match = "exact";
  argv = [ "${pkgs.systemd}/bin/systemctl" "show" "sshd.service" "--property=ActiveState,SubState,MainPID" ];
}];
```

A slot named `macbook` creates `ks-admin-macbook`. Its home is root-owned and empty, its only authentication method is public key, and forwarding, PTY and user rc execution are disabled. It is never added to wheel. These keys are separate from `keystone.keys.*.allKeys` and the existing root/hardware-key registry. Existing administrator access is preserved.

An existing root administrator enrolls a public key into a configured null-key slot:

```sh
sudo /run/current-system/sw/bin/keystone-admin --enroll macbook < device.pub
sudo /run/current-system/sw/bin/keystone-admin --revoke macbook
```

Mutable enrollment is stored atomically in `/var/lib/keystone-admin/credentials.json`, root-only, and survives rebuilds. Alternatively set `credentials.macbook.publicKey` declaratively. Declarative keys take precedence; changing one requires a configuration update. A runtime revocation blocks even a declarative key until an administrator explicitly reenrolls it. Enrollment/rotation/revocation kills that credential account's existing sessions. Declaration removal/key replacement terminates sessions before the user activation phase. Already authorized root commands and systemd jobs may continue: revocation prevents further authorization, not rollback of work already approved.

The client pins the host's SSH public key through a trusted console or existing administrator connection. Network location or Tailnet membership alone does not establish trust. Each privileged action uses a fresh SSH connection, with confirmation and provider authentication on the client. The server authenticates the key and enforces its command allowlist; it cannot attest the originating app, its prompt text, or a separate biometric gesture per command. No custom operation-signing challenge or API bearer token is required.

## Protocol v1

Execute exactly `keystone-admin-v1` over SSH, send one bounded JSON request on stdin, then send EOF. Read a JSON envelope from stdout; SSH diagnostics remain stderr. No shell fragments, environment overrides or arbitrary arguments are accepted.

```json
{"version":1,"operation":"capabilities","client":{"name":"Keystone","version":"0.1.0"}}
{"version":1,"operation":"host-info"}
{"version":1,"operation":"execute","actionID":"service-status","reason":"Investigate health"}
{"version":1,"operation":"job-status","jobID":"SERVER_GENERATED_ID"}
```

Responses are `{"version":1,"ok":true,"result":...}` or `{"version":1,"ok":false,"error":{"code":"rejected","message":"..."}}` with nonzero command exit on rejection. Capabilities include protocolVersion, hostname and actions (id/name/reason/argv/systemdUnit). Host information contains hostname, OS, architecture, CPU count, memory bytes, uptime, K3s state and observation time. Execution returns exitStatus/stdout/stderr and optional jobID. Job status has the same result shape; systemd state is in stdout. Requests are bounded to 64 KiB, response stdout to 1 MiB and stderr to 16 KiB. Synchronous execution is bounded to 60 seconds.

Remote action names reference the existing privilegedApproval command catalog. Only exact root commands with immutable Nix-store executables can be exposed. Each has a generated no-argument wrapper and a matching NOPASSWD sudo rule. The dispatcher cannot obtain an unrestricted sudo shell. NOPASSWD removes a second server-side password prompt; SSH authentication still requires the registered client credential.

## Durable jobs

Declare a predefined systemd oneshot template and map the action to it:

```nix
keystone.security.remoteAdministration.durableJobs.maintenance = "keystone-maintenance@.service";
# The corresponding shared command uses exact argv:
# [ "${pkgs.systemd}/bin/systemctl" "start" "--no-block" "keystone-maintenance@.service" ]
systemd.services."keystone-maintenance@".serviceConfig = {
  Type = "oneshot";
  RemainAfterExit = true;
  ExecStart = "${pkgs.coreutils}/bin/true";
};
```

The server generates the instance identifier, starts only that declared template, and persists a root-owned job record. Clients cannot supply unit names, ExecStart, properties or instance IDs for execution. Unique instances prevent concurrent jobs from overwriting each other's status. Results can be queried after disconnect/reconnect; retained units and job records should be included in an operator's retention policy. This interface does not grant arbitrary `systemd-run` access.

## Audit and provider compatibility

OpenSSH VERBOSE logging records the authenticated public-key fingerprint. The dispatcher reads OpenSSH's ExposeAuthInfo data for request audit and records credential account, host, operation, action, timestamp and reported client metadata. Root helpers record registered key fingerprint and action start/finish status. No stdin bodies, command output, private key or recovery material is logged. App/version/agent fields are explicitly client-reported.

Apple clients use Secure Enclave P-256 SSH keys; Android clients should use hardware-backed Android Keystore/StrongBox where supported; YubiKey clients can use OpenSSH FIDO2 `-sk` credentials. Enroll each independently. Actual client/OS/device combinations need physical verification. A separate recovery administrator credential should be enrolled before depending on a single device.

SSH authenticates an enrolled administrator credential. The host dispatcher permits only configured actions, and an enrolled host independently verifies a signed deployment plan before activation. A successful SSH login grants neither a deployment signature nor application credentials. See [Keystone Services: Identity, Access, and Secret Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/identity-and-access.md) for application sign-in, OIDC, and brokered secret issuance.

## Deferred remote disk unlock

The existing `remote-unlock.nix` initrd SSH module is the starting point. The product story is: detect a host waiting for unlock after an update, inspect available boot/PCR/update diagnostics, review what changed, and explicitly authorize recovery. Unknown causes must remain unknown. Authenticated pre-boot networking, a trustworthy pre-boot host identity and a separately enrolled LUKS/key-release mechanism are prerequisites. An ordinary SSH authentication signature does not itself decrypt the disk. Do not enable or change disk enrollment as part of routine administration rollout.


## Unified installer operations

Fresh installation uses the same fixed SSH command. See `docs/native-usb-installer.md`.
The installer module adds narrowly scoped structured `installer-*` requests and its
own root dispatcher; it does not expand arbitrary action argv or generic sudo rights.
Only explicit bootstrap identity/enrollment is password-authenticated. Owner/recovery
operations match the SSH-authenticated key fingerprint to the current enrolled key.

## Approving another administrator device

The fixed SSH JSON interface adds `device-info` and `device-enroll`. Enrollment is
available only to an already authenticated credential whose declaration has
`canEnroll = true`. Its target must be a separately declared runtime credential
with `enrollmentTarget = true` and `publicKey = null`. It cannot replace an occupied
slot, the owner, or the recovery credential. New credentials get the host's normal
remote action allowlist; `canEnroll` separately controls further enrollment.

For example, explicitly enable an approver and one target slot:

```nix
keystone.security.remoteAdministration = {
  credentials.owner.canEnroll = true;
  credentials.macbook = {
    publicKey = null;
    enrollmentTarget = true;
    canEnroll = true;
    description = "Additional administrator device";
  };
};
```

The unified SSH installer declares four device slots by default. Existing installed
systems need an OS update before apps can use these operations. There is no new
persistent daemon or unrestricted sudo permission: a no-argument, root-owned
helper accepts bounded JSON and rechecks `SUDO_USER`, current credential state and
the authenticated fingerprint forwarded by the fixed SSH dispatcher under the
ledger lock. `hostKeyFile` must name the actual public SSH host identity.

`device-info` returns that host identity, hostname, the caller's enrollment
permission, registered devices (excluding the separate recovery credential), and
available slots. It also reports whether explicit software-debug enrollment is
permitted. Device labels and provider names are reported metadata, not attestation.

`device-enroll` accepts `payload` with exactly:

- `id`: 32 lowercase hex characters; single-use within the validity window.
- `expires`: integer Unix timestamp, later than server time and at most 15 minutes
  ahead (Apple clients generate ten-minute requests).
- `hostPublicKey`: the public key of this host, checked independently by the helper.
- `slot`: a host-declared available enrollment target.
- `publicKey`: one validated OpenSSH public key, without authorized-key options.
- `label`: a bounded device label.
- `scope`: exactly `host-administration`.
- `credentialKind`: bounded provider metadata. Reported `software-debug` requires
  `allowSoftwareDebug = true`, which itself requires an explicit experimental host or installer flag.

Approval uses a fresh SSH authentication, with no custom per-action signature.
The helper atomically persists the new key and bounded replay history, fsyncs the
ledger and directory, and audits approver identity, target slot/key fingerprint
and request ID. The caller receives the slot, restricted SSH username and enrolled
fingerprint. The new device must independently authenticate before its app marks
it connected. An interrupted client never automatically resubmits enrollment;
query the device roster first. Existing root enrollment/revocation commands remain
available, and revocation terminates the affected account's sessions.
