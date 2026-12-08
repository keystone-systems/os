# Drop the runner-latest workflow workaround

`runner-latest` jobs now run as uid 1000 (the image's `ubuntu` account) in a
pod user namespace, with writable cache parents (ncrmro/ks-config#261). The OS
checks no longer need the nss_wrapper `ssh-keygen` shim or job-local XDG and
Corepack caches.
