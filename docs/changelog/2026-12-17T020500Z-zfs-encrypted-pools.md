# Standardize secondary encrypted ZFS pool unlock in keystone.os.storage.encryptedPools

Added `modules/os/zfs-encrypted-pools.nix` (`keystone.os.storage.encryptedPools.<name>`)
to standardize unlocking secondary encrypted ZFS data pools (`<pool>/credstore` ->
`<pool>/crypt`) across Keystone OS hosts and KS NAS appliances:

- Mirrors `rpool/credstore`'s ephemeral LUKS2 -> ZFS key lifecycle: attaches
  `<pool>/credstore` via TPM2 first (`tpm2-device=auto,headless=true`) with
  FIDO2 YubiKey / passphrase fallback (`fido2-device=auto,token-timeout=15,tries=3`),
  loads the raw key via `zfs load-key`, and immediately unmounts + detaches.
- Automatically stages required pools before `keystone-zfs-fleet-datasets.service`
  and `k3s.service` so OpenEBS ZFS LocalPV never starts against locked datasets.
- Supports `optional = true` pools via a non-blocking `OnBootSec` timer after
  `multi-user.target` with `ConditionPathExists`.
- Added `tests/module/encrypted-pools-evaluation.nix` wired into
  `checks.<system>.encrypted-pools-evaluation`.
