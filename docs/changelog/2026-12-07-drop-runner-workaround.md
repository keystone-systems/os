# Drop the runner-latest workflow workaround

The `forgejo-job` image used by `runner-latest` now gives the job uid an
account and pre-creates writable cache roots (ncrmro/ks-config#251). The OS
checks no longer need the nss_wrapper `ssh-keygen` shim or job-local XDG and
Corepack caches.
