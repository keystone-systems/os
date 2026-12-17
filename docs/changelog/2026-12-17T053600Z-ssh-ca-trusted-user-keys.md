# Support short-lived SSH CA certificates

Added declarative SSH Certificate Authority support under `keystone.os.ssh`
(`modules/os/default.nix` and `modules/os/ssh.nix`) to enable short-lived
CA-signed SSH user certificates (for example from OpenBao):

- `keystone.os.ssh.trustedUserCaKeys` (`listOf str`, default `[]`): when
  non-empty, configures `services.openssh.settings.TrustedUserCAKeys` with a
  generated `trusted-user-ca-keys.pub` file containing the configured CA public
  keys.
- Static `keystone.hardwareKey.rootKeys` wiring remains untouched as an offline
  break-glass fallback.
- CA-backed `sudo` authorization is deferred to a follow-up change.
- Added `tests/module/ssh-ca-evaluation.nix` and wired it into
  `checks.x86_64-linux.ssh-ca-evaluation`.
