# Standard fleet twin

`nix build -L .#vmTests.standard-fleet` boots the three host kinds as one fleet
of virtual machines: `ocean` (server, K3s control plane), `workstation`
(workstation, K3s agent) and `laptop` (laptop, a client outside the cluster).
It proves the host layer boots and forms a two-node cluster, that a pod
scheduled by Kubernetes runs on the agent, and that the laptop reaches both the
cluster API and the workload over the network.

Each node is the `operating-system` module plus the host module `mkHost`
builds, with Secure Boot and TPM enrollment off. `keystone.lib` now exports
that host module as `mkHostModule`, because a VM test node takes a module and
not an evaluated system.

## K3s host module

`keystone.os.k3s` is the host layer of a cluster node: its role, its fleet
addresses from the `keystone.hosts` registry, and whether containerd is K3s's
own or the host's. Both twin nodes join through it, `ocean` on the host's
containerd as the real Ocean does.

Hosts are looked up in the registry by `hostname`. Cluster ports open on the
cluster interface only; a server also opens the API port on `cni0`, so pods
can reach it.

Every K3s node with a ZFS root now uses containerd's ZFS snapshotter, whether
or not it sets `keystone.os.k3s`. This is the policy `ks-config` carried in
`modules/keystone/os/k3s-zfs.nix`; that copy can go once its lock moves here.
Ocean and the workstation evaluate to the same K3s unit, containerd settings
and dataset registry with the local copy removed.

Ocean cannot adopt `keystone.os.k3s` as it stands: its registry lists
`rpool/crypt/containerd` as an observed dataset, and its own containerd
settings would be declared twice. That is a separate change.

## ZFS root in the twin

`ocean` and `workstation` boot from `rpool/crypt/system`, created in the
initrd on the VM's empty disk. The pool is not encrypted and the installer and
Disko do not run. The twin asserts that image layers are ZFS datasets and
that the overlay snapshotter holds nothing.

## Tailnet in the twin

A fourth host, `mercury`, runs Headscale. Every host joins with the flags
Keystone's Tailscale module sets and is approved on `mercury`. K3s binds the
tailnet addresses from the registry and flannel runs over `tailscale0`; the
twin asserts the API port is refused on the LAN. Headscale 0.29 rejects
advertised tags on a pre-auth key, so the twin uses the approval flow a real
host uses.

## Fleet kernel ZFS module

The fleet kernel's ZFS module did not build against the pinned nixpkgs: it was
built without the kernel module make flags, so its modules had no signing
certificates and the kernel module tree failed. `lib/kernel-zfs.nix` now
passes them. Any host on the fleet kernel with ZFS was affected.

## Not covered

The twin is headless. The terminal profile, the desktop, tailnet access rules,
ZFS encryption and an ingress controller are not covered; `tests/twins/README.md`
lists what is overridden and what is missing. The terminal profile is off
because its `yazi` and `codex` packages do not build against the nixpkgs this
repository pins. It is a VM test, so `nix flake check` does not run it.
