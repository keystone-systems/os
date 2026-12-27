# Digital twins

A twin boots real Keystone host configuration in a virtual machine. A node is
the `operating-system` module plus the host module `mkHost` builds. What a test
VM cannot provide is overridden, and each twin lists what it overrides and what
it does not cover yet. A twin is never a hand-written NixOS node that could
drift from what a host runs.

## Standard fleet

[`standard-fleet.nix`](standard-fleet.nix) boots the three host kinds as one
fleet:

| Host | Kind | Cluster role |
|---|---|---|
| `ocean` | `server` | K3s server, the only control plane |
| `workstation` | `workstation` | K3s agent, joins `ocean` |
| `laptop` | `laptop` | none; a client of the cluster |
| `mercury` | `server` | none; Headscale, the tailnet's coordination server |

Nix manages only the host layer. The cluster nodes join through
`keystone.os.k3s`, the module a real host uses. The twin proves that layer
boots and forms the cluster, and that a workload scheduled by Kubernetes is reachable from a client.

The hosts form a real tailnet. `mercury` runs Headscale behind nginx
([`headscale.nix`](headscale.nix)), and each host joins the way a real one
does: `tailscale up` with the flags Keystone's Tailscale module sets, then
approval on the coordination server. The addresses Headscale hands out are the
ones in `keystone.hosts.<name>.tailscaleIP`. K3s binds them, flannel runs over
`tailscale0`, and the laptop reaches the cluster at them. The test VLAN
underneath only carries the tailnet.

### What it asserts

1. All four hosts reach `multi-user.target` under their own hostname.
2. Every host joins the tailnet and gets the address the registry states for
   it. `ocean` carries `tag:server`, the laptop does not, and every host
   reaches every other one over the tailnet.
3. `k3s` is active on `ocean` and `workstation`, both nodes become `Ready`, and
   `ocean` is the only control plane.
4. `ocean` runs its pods on the host's containerd, not one K3s started.
5. `ocean` and `workstation` boot from the Keystone ZFS root: `/` and `/var`
   are `rpool/crypt/system` datasets and the pool is healthy. `laptop` does
   not.
6. A pod pinned to `workstation`, behind a NodePort Service, becomes `Ready` and
   its container runs on `workstation`.
7. On both nodes the snapshotter's dataset is mounted, image layers are ZFS
   datasets under it, and the overlay snapshotter holds nothing.
8. `laptop` has no `k3s` unit and is not a cluster node.
9. The cluster is on the tailnet only: the API port is refused on `ocean`'s
   LAN address, and flannel's tunnel runs over `tailscale0` on both nodes.
10. From `laptop`, `kubectl get nodes` shows both nodes `Ready` and `/readyz`
    answers, at `ocean`'s tailnet address.
11. From `laptop`, the workload answers through the NodePort on either node's
    tailnet address.

### Running

```sh
nix build -L .#vmTests.standard-fleet
```

It needs KVM and about 10 GB of free memory, and takes about two minutes once
the node closures are built. The first build compiles the ZFS kernel module. `nix flake check` does not run it.

### Overridden for the VM

- The installer does not run. [`zfs-root.nix`](zfs-root.nix) creates `rpool`
  on the VM's empty disk in the initrd, with the dataset names and mounts
  `modules/os/storage.nix` declares. The pool is not encrypted and has no
  credstore, and `/nix/store` is the test driver's shared store.
- Secure Boot and TPM enrollment are off: the VM has no firmware keys and no
  TPM.
- Headscale's certificate is self-signed and every host trusts it; a real
  fleet uses ACME. Headscale's own relay is the only one, because the sandbox
  reaches no public relay.
- The test script approves each host on `mercury`, where a person would.
- The K3s join token is a store file, not a sops secret.
- Container images are preloaded from the K3s air-gap archive, because the
  build sandbox has no network. On `ocean` a unit loads them into the host's
  containerd and names the sandbox image.
- The laptop reads the cluster with the admin kubeconfig copied from `ocean`.

### Not covered yet

- The terminal profile: the admin user has it off, because its `yazi` and
  `codex` packages do not build against the nixpkgs this repository pins.
- The graphical desktop: `workstation` and `laptop` boot headless.
- ZFS encryption, the credstore unlock and the Disko layout: see above.
- An ingress controller: the client reaches the workload through a NodePort.
- The tailnet's access rules: the policy accepts everything between hosts.
  Service tags, MagicDNS names and the DNS records Mercury serves are not
  exercised.
- The API server's audit and OIDC configuration.
- The kind builders: `mkServer`, `mkWorkstation`, `mkLaptop` and
  `mkSystemFlake` return evaluated systems, so the twin calls `mkHostModule`
  and repeats each kind's storage type.

## Two-bay NAS

[`nas-2bay.nix`](nas-2bay.nix) boots one `mkServer` host whose two drive bays
are a single mirrored root pool ([`tests/fixtures/nas`](../fixtures/nas)). The
VM has one disk per bay, and the initrd creates `rpool` as a mirror of both.

### What it asserts

1. The host reaches `multi-user.target`, `/` and `/var` are
   `rpool/crypt/system` datasets, and the pool is healthy.
2. `rpool` is one mirror of two members, both `ONLINE`.
3. One bay fails: the member is taken offline and its ZFS labels and partition
   table are erased. The pool is `DEGRADED`, data written earlier reads back
   unchanged, and new data can be written.
4. The host reboots on the remaining bay with the pool still `DEGRADED` and
   both files unchanged.
5. A blank drive replaces the failed one: the pool resilvers, a scrub finds no
   errors, both members are `ONLINE`, and both files are unchanged.

### Running

```sh
nix build -L .#vmTests.nas-2bay
```

The reboot on one bay spends about a minute in the initrd: NixOS waits up to
60 seconds for every pool member before it imports a degraded pool.

### Overridden for the VM

- The installer and Disko do not run; see the standard fleet above. The pool
  is not encrypted.
- The bays are two virtio disks of 4 GiB.
- The failed bay is the same virtual disk, erased. Nothing is unplugged.

### Not covered yet

- The boot loader: the VM boots its kernel directly, so this does not show
  that the remaining bay carries a bootable ESP.
- Installing this layout from the ISO: the app-driven installer takes one
  disk.
- The other two-bay layout in the fixture, `bootDrive` (an internal root drive
  and the bays as a mirrored data pool). It is evaluated in
  `tests/module/fleet-twin.nix` and not booted.
- K3s and the NAS services stack.

## Onboarding, Secure Boot, and TPM 2.0 recovery

[`onboarding-tpm-recovery.nix`](onboarding-tpm-recovery.nix) boots a real
Keystone OS LUKS2 + Lanzaboote + TPM 2.0 disk image under QEMU/KVM + OVMF
(UEFI Secure Boot in Setup Mode) + `swtpm` and exercises the post-install
onboarding and recovery lifecycle across five boots (it does not run the live
ISO or `keystone-installer` container):

1. Boot 1 (Setup Mode): unlocks with a non-public initial key (asserts
   `changeme` and `keystone` are rejected and non-root `--status` fails
   closed), runs `keystone-onboard` pass 1 to generate and verify the per-host
   recovery key without leaking it to stdout, wipes the bootstrap password
   slot, verifies Lanzaboote EFI signatures/payloads, and enrolls Secure Boot
   keys via `sbctl enroll-keys --microsoft` (exit `75`).
2. Boot 2 (enforced Secure Boot): unlocks with the saved recovery key, verifies
   `secureBootEnforced == true`, runs `keystone-onboard` pass 2 to bind TPM 2.0
   to `PCR 1+7`, and verifies `/var/lib/keystone/tpm-enrollment-complete`.
3. Boot 3 (unattended): verifies TPM 2.0 auto-unlock with zero passphrase
   input.
4. Boot 4 (PCR 1 / hardware change): alters RAM + SMBIOS, verifies TPM
   auto-unlock is blocked and falls back to the recovery key prompt, unlocks
   with the saved recovery key, and runs `keystone-onboard --re-enroll`.
5. Boot 5 (unattended restored): verifies TPM 2.0 auto-unlock is restored on
   the new hardware baseline.

```sh
nix build -L .#vmTests.onboarding-tpm-recovery
```
