# Enable TPM-encrypted Tailscale state by default on TPM hosts

Added `keystone.os.tailscale.encryptState` (defaulting to
`keystone.os.tpm.enable`) to `modules/os/tailscale.nix` so `tailscaled`
automatically runs with `--encrypt-state` on TPM-enabled Keystone OS hosts,
binding `tailscaled.state` to the host TPM 2.0 chip (`/dev/tpmrm0`).

- Hosts with `keystone.os.tpm.enable = true` (the Keystone OS default) now
  encrypt `tailscaled.state` via TPM 2.0 out of the box.
- Hosts with `keystone.os.tpm.enable = false` (such as VPSes or non-TPM VMs)
  default `encryptState` to `false`.
- Hosts can override `keystone.os.tailscale.encryptState` explicitly in either
  direction.
- Added `tests/module/tailscale-tpm-evaluation.nix` and wired it into
  `checks.<system>.tailscale-tpm-evaluation`.
- Documented upstream migration evidence and TPM recovery limitations in
  `docs/os/tailscale-state-encryption.md`.
