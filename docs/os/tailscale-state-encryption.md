# Tailscale TPM state encryption

Keystone defaults `keystone.os.tailscale.encryptState` to the value of
`keystone.os.tpm.enable`. This passes `--encrypt-state` to `tailscaled`.
The TPM option describes configuration, not hardware detection: a working TPM
2.0 must actually be accessible to the daemon. Set `encryptState = false` on
hosts without one, before enabling this default.

## Migration and evidence

The pinned nixpkgs Tailscale version evaluates to 1.104.5. Tailscale's
[secure node state documentation](https://tailscale.com/docs/features/secure-node-state-storage)
says Linux TPM support is available since 1.86, requires a working TPM 2.0,
and is enabled with `--encrypt-state` and a daemon restart. Its
[engineering article](https://tailscale.com/blog/encrypting-data-at-rest)
says existing state is automatically migrated to encrypted format on restart
and describes TPM-sealed keys and Linux device selection. It also describes
migration back to plaintext when encryption is disabled. These are upstream
claims, not a test of this particular package, host or TPM. Validate rollout
on a representative host with out-of-band access; verify state encryption and
successful restart before extending it to the fleet.

## Recovery and limitations

The state is bound to the same TPM. According to the upstream documentation,
TPM reset, loss or failure can prevent unsealing and stop the daemon. If the
TPM cannot be restored, recovery requires removing the old node, removing
`/var/lib/tailscale/tailscaled.state` and registering again; node identity and
keys are not recovered. Disabling the flag can migrate state to plaintext only
while the original TPM can still decrypt it. Secure any plaintext backups;
they contain node keys. TPM state encryption does not protect against an
attacker able to execute code as root on the running host. See the upstream
recovery instructions before taking destructive action.
