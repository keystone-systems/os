# Run OS checks on the consolidated runner

The legacy `native` runner label is no longer registered, so the OS checks and
issue routing move to `runner-latest`. Jobs there run under a mapped uid with no
passwd entry, which makes `ssh-keygen` abort; the userspace check now gives only
`ssh-keygen` an identity through nss_wrapper. The release-policy check keeps its
XDG and Corepack caches in the job's temporary directory because the runner's
shared `/tmp/ci-xdg` is not writable by every job.
