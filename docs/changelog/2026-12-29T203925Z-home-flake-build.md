# Keep Home Manager builds from writing to the checkout

The user reconciler now supplies Git and OpenSSH when building personal
flakes from a system service. It asks Nix to leave the checkout's lock
file unchanged during builds and activation. Private inputs still require
access or a populated local store. No credentials are provisioned by the
service.

The Home Manager contract rejects a personal flake build that omits
`--no-write-lock-file`.

Observability: N/A

Product metrics: N/A
